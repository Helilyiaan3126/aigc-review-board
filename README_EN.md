# AIGC Director Review Board

English | [简体中文](./README.md)

A **zero-dependency standalone director review & asset provenance workbench** for AIGC video pipelines (ComfyUI, MiniMax H3, Seedance, etc.). Reads your project disk state read-only without polluting your asset directory, streams candidate takes smoothly via HTTP 206 `Range` requests, and binds every shot strictly to the real reference images and prompts recorded in its execution receipt.

> **Status**: `v0.1.0` (Production-ready local workbench; ships with a zero-copyright synthetic `demo_project` so you can boot and inspect it in 10 seconds).

---

## Architecture

```mermaid
flowchart LR
    D["Project Disk (Read-Only)<br/>assets/ + outputs/*_receipt.json"] --> S["scanner.py<br/>Provenance Resolver & Media Whitelist"]
    S --> H["server.py (Stdlib HTTP + 206 Range)<br/>127.0.0.1:8197"]
    H <--> UI["web/index.html<br/>Storyboard / Assets / Canvas / Compare"]
    H --> R["data/review_state.json<br/>Atomic Director Verdicts & Notes"]
    H --> E["/api/export?fmt=csv|json"]
```

## Key Features

- **100% Honest Provenance Binding**: Each take renders only the exact `input_files` and prompt verified from its `*_receipt.json` or mapped ComfyUI `.api.json`. External renders without receipts are explicitly marked as external—never fabricated.
- **Zero-Flicker Real-Time Review**: No background polling loops. Typing director notes or toggling `pass / rework / hold` updates local DOM in-place and saves atomically without interrupting video playback.
- **Three Synchronized Views + A/B Compare**: Switch seamlessly between Storyboard Wall, Reverse-Indexed Asset Library (`used_by` backlinks), and Pan/Zoom Infinite Canvas, plus side-by-side take comparison in the drawer.
- **Zero Python Dependencies**: Pure Python 3.11+ standard library (`ffprobe` is optional for resolution/duration probing).

## Moving and comparing takes

After moving a take into the approved folder for its shot, refresh the scan. If the saved SHA-256 uniquely identifies the moved file, the shot selection and review notes follow it. The scan also checks reference files against their receipts and flags missing or changed inputs.

Open the A/B view for two takes of one shot to compare their profile, seed, frame count, reference slots and Chinese prompt text. The storyboard shows the actual number of shots in the scan.

## Quick Start

1. **Clone & run tests**:
   ```bash
   git clone https://github.com/Helilyiaan3126/aigc-review-board.git
   cd aigc-review-board
   python -m unittest discover -s tests -v
   ```
2. **Start the server on the built-in synthetic demo**:
   ```bash
   python server.py
   ```
   Open **`http://127.0.0.1:8197`** in your browser.
3. **Point to your own AIGC project**:
   Copy `config.example.json` to `config.json` (git-ignored) and set `project_root`, `comfy_input_root`, and `shot_catalog`. Click **Refresh Scan** in the top bar anytime new renders land on disk.

## Configuration Schema (`config.example.json`)

| Key | Description | Default |
|---|---|---|
| `board_name` | Header & page title | `"AIGC Director Review Board · Demo"` |
| `host` / `port` | Local bind address | `"127.0.0.1"` / `8197` |
| `project_root` | Root containing `assets/` and `outputs/` | `"./demo_project"` |
| `shot_catalog` | List of `[shot_id, title, time_span]` entries | 3 demo shots (`S01`–`S03`) |

## License

[MIT](./LICENSE) © 2026 HeLilyian3126
