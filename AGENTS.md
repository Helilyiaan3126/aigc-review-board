# AGENTS.md — `aigc-review-board`

Guidelines for AI coding assistants working on this repository.

## Architecture
- `scanner.py`: Read-only scanner that discovers project assets under `<project_root>/assets` and renders under `<project_root>/outputs`, binding each take strictly to its `*_receipt.json` or configured legacy ComfyUI workflow JSON.
- `server.py`: Zero-dependency `ThreadingHTTPServer` serving `web/index.html`, `/api/data`, `/api/media/<token>` (with `Range` 206 support), `/api/review` (atomic write to `data/review_state.json`), and `/api/export`.
- `config.example.json`: Default portable configuration pointing to `./demo_project`. Copy to `config.json` (git-ignored) to point at your real local AIGC project.

## Engineering Rules
1. Keep the server zero-dependency (Python 3.11+ stdlib only; `ffprobe` is optional).
2. Never fabricate asset bindings for external generations without a real receipt or workflow JSON.
3. Run tests and hygiene checks before committing:
   ```bash
   python -m unittest discover -s tests -v
   python scripts/check_hygiene.py --root .
   ```
