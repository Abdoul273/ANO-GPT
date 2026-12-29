#!/usr/bin/env python3
"""Serveur GPU Computer-Use (UI-TARS-1.5-7B / Qwen3-VL / Holo3) + tunnel Cloudflare pour Google Colab.

Tourne sur un GPU Colab T4 (16 Go VRAM gratuit) ou L4/A100 et expose une API
OpenAI-compatible `/v1/chat/completions` + `/health` protégée par Bearer token.

Utilisation dans Colab :
  - Via le CLI local : `./scripts/ano-gui-colab start`
  - Ou directement dans un notebook Colab : `!python /content/colab_uitars_server.py`
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_MODEL = os.environ.get("UITARS_MODEL", "ByteDance-Seed/UI-TARS-1.5-7B")
PORT = int(os.environ.get("UITARS_PORT", "8000"))
READY_FILE = Path(os.environ.get("UITARS_READY_FILE", "/tmp/ano_uitars_ready.json"))
TOKEN = os.environ.get("UITARS_API_KEY", "") or secrets.token_urlsafe(24)


def _coord_space_for_model(model_id: str) -> str:
    low = (model_id or "").lower()
    if any(tok in low for tok in ("holo3", "qwen3-vl", "qwen3.5", "qwen3_vl")):
        return "norm1000"
    return "pixel"


def _log(msg: str) -> None:
    print(f"[UI-TARS-Colab] {msg}", flush=True)


def _ensure_dependencies(model_id: str) -> None:
    needed = []
    for mod, pkg in (
        ("bitsandbytes", "bitsandbytes"),
        ("accelerate", "accelerate"),
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("qwen_vl_utils", "qwen-vl-utils"),
    ):
        try:
            __import__(mod)
        except ImportError:
            needed.append(pkg)
    low = (model_id or "").lower()
    if any(tok in low for tok in ("holo3", "qwen3-vl", "qwen3.5")):
        needed.append("transformers")
    if needed:
        _log(f"Installation des paquets requis : {', '.join(needed)}...")
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "--upgrade", *needed],
            check=True,
        )

    if shutil.which("cloudflared") is None:
        _log("Téléchargement de cloudflared...")
        cf_bin = Path("/usr/local/bin/cloudflared")
        url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
        urllib.request.urlretrieve(url, str(cf_bin))
        cf_bin.chmod(0o755)


def _load_model(model_id: str):
    import torch
    import transformers
    from transformers import AutoProcessor, BitsAndBytesConfig

    if not torch.cuda.is_available():
        raise RuntimeError(
            "Aucun GPU CUDA détecté sur cette session Colab. "
            "Active un GPU T4/L4/A100 (Exécution → Modifier le type d'exécution)."
        )

    gpu_name = torch.cuda.get_device_name(0)
    cc_major = torch.cuda.get_device_capability(0)[0]
    compute_dtype = torch.bfloat16 if cc_major >= 8 else torch.float16
    _log(f"GPU détecté : {gpu_name} (compute={compute_dtype}) — chargement {model_id} en 4-bit NF4...")

    bnb_config = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=compute_dtype,
    )
    processor = AutoProcessor.from_pretrained(model_id, trust_remote_code=True)
    model_cls = getattr(transformers, "AutoModelForImageTextToText", None)
    if model_cls is None:
        model_cls = transformers.Qwen2_5_VLForConditionalGeneration
    model = model_cls.from_pretrained(
        model_id,
        quantization_config=bnb_config,
        device_map="auto",
        torch_dtype=compute_dtype,
        trust_remote_code=True,
    )
    model.eval()
    vram_gb = torch.cuda.memory_allocated(0) / (1024 ** 3)
    _log(f"Modèle chargé en VRAM ({vram_gb:.2f} Go).")
    return model, processor, gpu_name


def _decode_data_url(url: str):
    from PIL import Image

    if url.startswith("data:"):
        _, b64 = url.split(",", 1)
        return Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    with urllib.request.urlopen(url, timeout=10) as resp:
        return Image.open(io.BytesIO(resp.read())).convert("RGB")


def _build_app(model, processor, model_id: str, gpu_name: str):
    import torch
    from fastapi import FastAPI, Header, HTTPException
    from pydantic import BaseModel

    app = FastAPI(title="ANO-GPT UI-TARS Colab Server")
    infer_lock = threading.Lock()

    class ChatRequest(BaseModel):
        model: str = model_id
        messages: List[Dict[str, Any]]
        max_tokens: int = 180
        temperature: float = 0.0

    def _check_auth(authorization: str | None) -> None:
        if not TOKEN:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        if not secrets.compare_digest(authorization.split(" ", 1)[1].strip(), TOKEN):
            raise HTTPException(status_code=403, detail="Invalid token")

    coord_space = _coord_space_for_model(model_id)

    @app.get("/health")
    def health():
        return {"status": "ok", "model": model_id, "gpu": gpu_name, "coord_space": coord_space}

    @app.get("/v1/models")
    def list_models(authorization: str | None = Header(default=None)):
        _check_auth(authorization)
        return {"object": "list", "data": [{"id": model_id, "object": "model"}]}

    @app.post("/v1/chat/completions")
    def chat_completions(req: ChatRequest, authorization: str | None = Header(default=None)):
        _check_auth(authorization)
        started = time.monotonic()
        images = []
        qwen_messages = []

        for msg in req.messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if isinstance(content, str):
                qwen_messages.append({"role": role, "content": [{"type": "text", "text": content}]})
                continue
            parts = []
            for item in content:
                itype = item.get("type")
                if itype == "text":
                    parts.append({"type": "text", "text": str(item.get("text", ""))})
                elif itype == "image_url":
                    img_url = str((item.get("image_url") or {}).get("url") or "")
                    if img_url:
                        img = _decode_data_url(img_url)
                        images.append(img)
                        parts.append({"type": "image", "image": img})
            qwen_messages.append({"role": role, "content": parts})

        prompt_text = processor.apply_chat_template(
            qwen_messages, tokenize=False, add_generation_prompt=True
        )

        with infer_lock, torch.inference_mode():
            inputs = processor(
                text=[prompt_text],
                images=images if images else None,
                padding=True,
                return_tensors="pt",
            ).to(model.device)

            gen_kwargs: Dict[str, Any] = {
                "max_new_tokens": max(32, min(512, int(req.max_tokens or 180))),
                "do_sample": bool(req.temperature and req.temperature > 0.05),
            }
            if gen_kwargs["do_sample"]:
                gen_kwargs["temperature"] = float(req.temperature)

            output_ids = model.generate(**inputs, **gen_kwargs)
            trimmed = output_ids[0][inputs.input_ids.shape[1]:]
            answer = processor.decode(trimmed, skip_special_tokens=True).strip()

        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            "id": f"uitars-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_id,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": answer},
                    "finish_reason": "stop",
                }
            ],
            "latency_ms": elapsed_ms,
        }

    return app


def _start_cloudflare_tunnel(port: int) -> tuple[subprocess.Popen, str]:
    proc = subprocess.Popen(
        ["cloudflared", "tunnel", "--protocol", "http2", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    url = ""
    deadline = time.monotonic() + 35.0
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
            continue
        m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
        if m:
            url = m.group(0)
            break
    if not url:
        proc.terminate()
        raise RuntimeError("Impossible d'obtenir une URL trycloudflare.com.")

    # Draine stdout en continu pour éviter le blocage du pipe OS (64 Ko) après plusieurs requêtes
    def _drain_stdout() -> None:
        assert proc.stdout is not None
        for _ in proc.stdout:
            pass

    threading.Thread(target=_drain_stdout, daemon=True).start()
    return proc, url


def main() -> None:
    _ensure_dependencies(DEFAULT_MODEL)
    model, processor, gpu_name = _load_model(DEFAULT_MODEL)
    app = _build_app(model, processor, DEFAULT_MODEL, gpu_name)

    import uvicorn

    server_thread = threading.Thread(
        target=lambda: uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning"),
        daemon=True,
    )
    server_thread.start()

    # Attend que FastAPI écoute localement
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.25)

    tunnel_proc, public_url = _start_cloudflare_tunnel(PORT)
    info = {
        "url": public_url,
        "token": TOKEN,
        "model": DEFAULT_MODEL,
        "gpu": gpu_name,
        "coord_space": _coord_space_for_model(DEFAULT_MODEL),
        "started_at": int(time.time()),
    }
    READY_FILE.write_text(json.dumps(info, indent=2), encoding="utf-8")

    _log("=" * 64)
    _log(f"PRÊT sur {gpu_name} !")
    _log(f"ANOGPT_UITARS_READY {json.dumps(info)}")
    _log("Commande fish à coller sur ton PC si lancé depuis le navigateur :")
    _log(f"  ./scripts/ano-gui-colab set-url {public_url} {TOKEN} --model {DEFAULT_MODEL}")
    _log("=" * 64)

    try:
        while tunnel_proc.poll() is None:
            time.sleep(2.0)
    except KeyboardInterrupt:
        pass
    finally:
        tunnel_proc.terminate()


if __name__ == "__main__":
    main()
