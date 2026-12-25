# ANO-GPT — repères techniques

Les règles de travail (périmètre, tests, quota) sont globales et vivent dans
`~/.codex/AGENTS.md`. Ce fichier ne garde que ce qui est propre à ce projet.

- **Machine modeste** : 2 cœurs, 11 Go, Wayland/Hyprland. Qt tourne sur le
  thread principal et l'audio dans un thread asyncio — **ils partagent le
  GIL**. Toute animation ou tout traitement lourd côté interface se paie
  directement sur la voix.
- **Une seule carte** : `core/map_render.py`, plein cadre. Ne jamais en
  introduire une seconde.
- **L'assistant ne doit jamais s'entendre lui-même** : en mode full-duplex
  (par défaut), la voix d'ANO est soustraite hors GIL par WebRTC AEC3
  PipeWire (`anogpt_mic_aec` + `anogpt_speaker_aec`, voir `core/audio_router.py`
  et `core/audio_engine.py`), ou bypassée uniquement sur casque détecté. Sans
  AEC ni casque, le repli half-duplex coupe le micro pendant la parole.
- Le socket de contrôle (`core/ipc.py`) est le pont vers les agents MCP
  (`anogpt_mcp.py`, `core/tool_bridge.py`).
- Antigravity (`agy`) lit `~/.gemini/config/mcp_config.json`, **pas** celui de
  `~/.gemini/antigravity-cli/`.

- **Navigateur unique : Google Chrome** pour toutes les ouvertures web et OAuth.
  Utiliser core/browser_policy.py, jamais Firefox ni un autre navigateur en repli.
- **Système hôte : Arch Linux (EndeavourOS)** : Toutes les commandes système demandées ou exécutées doivent impérativement être adaptées pour Arch Linux (`sudo pacman -S`, `yay -S`). Ne jamais utiliser `apt`, `apt-get`, `dpkg`, `dnf` ni des chaînes de repli multi-distribution (`|| sudo apt ...`).
