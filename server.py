"""Standalone Director Review Workbench server (http://127.0.0.1:8197).

Features:
- Ground-truth project scanning (via scanner.py) without modifying project files
- HTTP Range streaming (206 Partial Content) for smooth video scrubbing
- Real-time persistent director edits saved atomically to data/review_state.json
- Zero background polling; client edits update locally with zero DOM flicker
- One-click CSV / JSON export of director decisions & real asset bindings
"""
from __future__ import annotations

import csv
import io
import json
import mimetypes
import re
import sys
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BOARD_ROOT = Path(__file__).resolve().parent
if str(BOARD_ROOT) not in sys.path:
    sys.path.insert(0, str(BOARD_ROOT))

from scanner import load_config, scan_project, update_stale_flag

WEB_INDEX = BOARD_ROOT / "web" / "index.html"
STATE_PATH = BOARD_ROOT / "data" / "review_state.json"

_LOCK = threading.RLock()
_PROJECT_DATA: dict[str, Any] = {}
_MEDIA_MAP: dict[str, Path] = {}
_REVIEW_STATE: dict[str, Any] = {"shots": {}, "takes": {}}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_review_state() -> dict[str, Any]:
    if STATE_PATH.is_file():
        try:
            d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("shots", {})
                d.setdefault("takes", {})
                return d
        except Exception:
            pass
    return {"shots": {}, "takes": {}}


def _save_review_state() -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(_REVIEW_STATE, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _take_index(data: dict[str, Any]) -> dict[str, dict]:
    return {t["take_id"]: t for s in data["shots"] for t in s["takes"]}


def _rebind_moved_takes(data: dict[str, Any]) -> bool:
    takes = _take_index(data)
    changed = False

    def resolve(tid, digest, sid, allow_other_shots=False):
        if tid in takes:
            return takes[tid]
        matches = [t for t in takes.values() if digest and t["content_sha256"] == digest]
        local = [t for t in matches if t["shot_id"] == sid]
        candidates = local or (matches if allow_other_shots else [])
        return candidates[0] if len(candidates) == 1 else None

    for sid, record in _REVIEW_STATE["shots"].items():
        tid = record.get("picked_take_id")
        digest = record.get("picked_content_sha256")
        take = resolve(tid, digest, sid)
        if take and (tid != take["take_id"] or not digest):
            record.update(picked_take_id=take["take_id"], picked_content_sha256=take["content_sha256"])
            changed = True

    reviews = _REVIEW_STATE["takes"]
    for tid, record in list(reviews.items()):
        digest = record.get("content_sha256")
        take = resolve(tid, digest, tid.split("_", 1)[0], allow_other_shots=True)
        if not take:
            continue
        new_id = take["take_id"]
        if new_id != tid and new_id not in reviews:
            reviews[new_id] = reviews.pop(tid)
            changed = True
        if not digest:
            record["content_sha256"] = take["content_sha256"]
            changed = True
    return changed


def _seed_initial_defaults(project_data: dict[str, Any]) -> bool:
    """Only seed defaults for shots that have no saved director state yet."""
    changed = False
    for s in project_data.get("shots") or []:
        sid = s["shot_id"]
        if sid not in _REVIEW_STATE["shots"]:
            approved_takes = [t for t in s["takes"] if t.get("is_approved_dir")]
            winner_takes = [t for t in s["takes"] if t.get("is_winner")]
            if approved_takes:
                _REVIEW_STATE["shots"][sid] = {
                    "status": "pass",
                    "picked_take_id": approved_takes[0]["take_id"],
                    "picked_content_sha256": approved_takes[0]["content_sha256"],
                    "note": "",
                    "updated_at": _now_str(),
                }
                changed = True
            elif winner_takes:
                _REVIEW_STATE["shots"][sid] = {
                    "status": "",
                    "picked_take_id": winner_takes[0]["take_id"],
                    "picked_content_sha256": winner_takes[0]["content_sha256"],
                    "note": "",
                    "updated_at": _now_str(),
                }
                changed = True
    return changed


def refresh_scan() -> dict[str, Any]:
    global _PROJECT_DATA, _MEDIA_MAP, _REVIEW_STATE
    with _LOCK:
        _REVIEW_STATE = _load_review_state()
        data, mmap = scan_project()
        _PROJECT_DATA = data
        _MEDIA_MAP = mmap
        rebound = _rebind_moved_takes(data)
        if _seed_initial_defaults(data) or rebound:
            _save_review_state()
        for shot in data["shots"]:
            update_stale_flag(shot, _REVIEW_STATE)
        return data


class ReviewHandler(BaseHTTPRequestHandler):
    server_version = "AIGCReviewBoard/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[review-board] {self.address_string()} - {fmt % args}\n")

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def _serve_media(self, token: str) -> None:
        with _LOCK:
            path = _MEDIA_MAP.get(token)
        if not path or not path.is_file():
            self._send_json({"error": "media not found"}, status=404)
            return

        size = path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "video/mp4" if path.suffix.lower() == ".mp4" else "application/octet-stream"

        range_hdr = self.headers.get("Range")
        if range_hdr:
            m = re.match(r"bytes=(\d*)-(\d*)", range_hdr.strip())
            if m:
                start = int(m.group(1)) if m.group(1) else 0
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                with path.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                            return
                        remaining -= len(chunk)
                return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        with path.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return

    def _export_reviews(self, fmt: str) -> None:
        with _LOCK:
            data = _PROJECT_DATA
            rev_shots = _REVIEW_STATE.get("shots") or {}
            rev_takes = _REVIEW_STATE.get("takes") or {}

            rows = []
            for s in data.get("shots") or []:
                sid = s["shot_id"]
                sr = rev_shots.get(sid) or {}
                picked_id = sr.get("picked_take_id") or (s["takes"][0]["take_id"] if s["takes"] else "")
                picked_take = next((t for t in s["takes"] if t["take_id"] == picked_id), s["takes"][0] if s["takes"] else None)
                tr = rev_takes.get(picked_id) or {}
                bound_str = " | ".join(
                    f"{a['slot']}:{a['name']}" for a in (picked_take["bound_assets"] if picked_take else [])
                )
                rows.append({
                    "shot_id": sid,
                    "title": s["title"],
                    "status": sr.get("status") or "",
                    "picked_take_label": picked_take["label"] if picked_take else "",
                    "picked_file": picked_take["rel_path"] if picked_take else "",
                    "provenance": picked_take["provenance_label"] if picked_take else "",
                    "real_bound_assets": bound_str,
                    "director_note": sr.get("note") or "",
                    "take_note": tr.get("note") or "",
                    "takes_count": len(s["takes"]),
                    "updated_at": sr.get("updated_at") or "",
                })

        if fmt == "json":
            raw = json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="director_review_export.json"')
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "镜号", "镜头名称", "审片结论", "选定成片", "成片路径",
            "绑定溯源", "实际绑定参考图", "导演镜头意见", "单条成片批注", "候选总数", "更新时间",
        ])
        for r in rows:
            writer.writerow([
                r["shot_id"], r["title"], r["status"], r["picked_take_label"], r["picked_file"],
                r["provenance"], r["real_bound_assets"], r["director_note"], r["take_note"],
                r["takes_count"], r["updated_at"],
            ])
        raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="director_review_export.csv"')
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            raw = WEB_INDEX.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/health":
            with _LOCK:
                self._send_json({"ok": True, "stats": _PROJECT_DATA.get("stats", {})})
            return

        if path == "/api/data":
            if qs.get("rescan", ["0"])[0] == "1":
                refresh_scan()
            with _LOCK:
                self._send_json({
                    "project": _PROJECT_DATA,
                    "reviews": _REVIEW_STATE,
                })
            return

        if path == "/api/export":
            fmt = (qs.get("fmt") or ["csv"])[0].lower()
            self._export_reviews(fmt)
            return

        if path.startswith("/api/media/"):
            token = path.split("/")[3]
            self._serve_media(token)
            return

        self._send_json({"error": f"Not found: {path}"}, status=404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/api/rescan":
            data = refresh_scan()
            with _LOCK:
                self._send_json({"ok": True, "project": data, "reviews": _REVIEW_STATE})
            return

        if path == "/api/review":
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON: {exc}"}, status=400)
                return
            ts = _now_str()
            with _LOCK:
                scope = body.get("scope") or "shot"
                if scope == "shot":
                    sid = str(body.get("shot_id") or "").strip()
                    if not sid:
                        self._send_json({"error": "missing shot_id"}, status=400)
                        return
                    cur = _REVIEW_STATE["shots"].get(sid) or {"status": "", "picked_take_id": "", "note": ""}
                    for k in ("status", "picked_take_id", "note"):
                        if k in body:
                            cur[k] = body[k]
                    cur["updated_at"] = ts
                    if "picked_take_id" in body:
                        take = _take_index(_PROJECT_DATA).get(cur["picked_take_id"])
                        cur["picked_content_sha256"] = take["content_sha256"] if take else ""
                    _REVIEW_STATE["shots"][sid] = cur
                elif scope == "take":
                    tid = str(body.get("take_id") or "").strip()
                    if not tid:
                        self._send_json({"error": "missing take_id"}, status=400)
                        return
                    cur = _REVIEW_STATE["takes"].get(tid) or {"verdict": "", "note": ""}
                    for k in ("verdict", "note"):
                        if k in body:
                            cur[k] = body[k]
                    cur["updated_at"] = ts
                    take = _take_index(_PROJECT_DATA).get(tid)
                    if take:
                        cur["content_sha256"] = take["content_sha256"]
                    _REVIEW_STATE["takes"][tid] = cur
                else:
                    self._send_json({"error": "invalid scope"}, status=400)
                    return
                for shot in _PROJECT_DATA["shots"]:
                    update_stale_flag(shot, _REVIEW_STATE)
                _save_review_state()
                self._send_json({"ok": True, "saved_at": ts, "record": cur})
            return

        self._send_json({"error": f"Not found: {path}"}, status=404)


def main() -> None:
    cfg = load_config()
    refresh_scan()
    host = cfg.get("host", "127.0.0.1")
    port = int(cfg.get("port", 8197))
    srv = ThreadingHTTPServer((host, port), ReviewHandler)
    print(f"[review-board] Ready at http://{host}:{port}  (project: {cfg['project_root']})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
