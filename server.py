"""Standalone Director Review Workbench server (http://127.0.0.1:8197).

Features:
- Ground-truth project scanning (via scanner.py) without modifying project files
- RFC 9110 HTTP Range streaming (206 Partial Content / 416) for smooth video scrubbing
- Real-time persistent director edits saved atomically to data/review_state.json
- Zero background polling; client edits update locally with zero DOM flicker
- One-click CSV / JSON export of director decisions & real asset bindings
"""
from __future__ import annotations

import argparse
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

from scanner import load_config, scan_project

WEB_INDEX = BOARD_ROOT / "web" / "index.html"
STATE_PATH = BOARD_ROOT / "data" / "review_state.json"

MAX_JSON_BODY_BYTES = 1024 * 1024
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_CONTENT_LENGTH_RX = re.compile(r"^\d+$")
_RANGE_SPEC_RX = re.compile(r"^(\d*)-(\d*)$")

_LOCK = threading.RLock()
_CONFIG_PATH: Path | None = None
_PROJECT_DATA: dict[str, Any] = {}
_MEDIA_MAP: dict[str, Path] = {}
_REVIEW_STATE: dict[str, Any] = {"shots": {}, "takes": {}}


class _RequestError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_byte_range(range_hdr: str, size: int) -> tuple[str, int, int] | tuple[str]:
    """Parse a single RFC 9110 byte-range-spec against `size`.

    Returns:
      - `("ignore",)` for unknown range units, multi-ranges, or invalid syntax (serve 200 OK).
      - `("unsatisfiable",)` for valid single byte ranges that cannot be satisfied (serve 416).
      - `("ok", start, end)` with inclusive byte offsets (serve 206).
    """
    stripped = range_hdr.strip()
    if not stripped[:6].lower() == "bytes=":
        return ("ignore",)
    spec = stripped[6:].strip()
    if "," in spec:
        return ("ignore",)
    m = _RANGE_SPEC_RX.fullmatch(spec)
    if not m:
        return ("ignore",)
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return ("ignore",)
    if size <= 0:
        return ("unsatisfiable",)
    max_digits = len(str(size))
    if not start_s:
        norm_end = end_s.lstrip("0")
        if not norm_end:
            return ("unsatisfiable",)
        if len(norm_end) > max_digits:
            return ("ok", 0, size - 1)
        suffix = int(norm_end)
        return ("ok", max(0, size - suffix), size - 1)
    norm_start = start_s.lstrip("0") or "0"
    if len(norm_start) > max_digits:
        return ("unsatisfiable",)
    start = int(norm_start)
    if start >= size:
        return ("unsatisfiable",)
    if not end_s:
        return ("ok", start, size - 1)
    norm_end = end_s.lstrip("0") or "0"
    if len(norm_end) > max_digits:
        return ("ok", start, size - 1)
    end = int(norm_end)
    if end < start:
        return ("unsatisfiable",)
    return ("ok", start, min(end, size - 1))


def _sanitize_csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES) or text.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _validate_review_fields(body: dict[str, Any], allowed_keys: tuple[str, ...]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for key in allowed_keys:
        if key in body:
            val = body[key]
            if val is not None and not isinstance(val, str):
                raise _RequestError(400, f"Field '{key}' must be a string")
            updates[key] = "" if val is None else val
    return updates


def _load_review_state() -> dict[str, Any]:
    if STATE_PATH.is_file():
        try:
            d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                shots = d.get("shots")
                takes = d.get("takes")
                return {
                    "shots": {k: v for k, v in shots.items() if isinstance(v, dict)} if isinstance(shots, dict) else {},
                    "takes": {k: v for k, v in takes.items() if isinstance(v, dict)} if isinstance(takes, dict) else {},
                }
        except Exception:
            pass
    return {"shots": {}, "takes": {}}


def _save_review_state() -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(_REVIEW_STATE, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _seed_initial_defaults(project_data: dict[str, Any]) -> None:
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
                    "note": "",
                    "updated_at": _now_str(),
                }
                changed = True
            elif winner_takes:
                _REVIEW_STATE["shots"][sid] = {
                    "status": "",
                    "picked_take_id": winner_takes[0]["take_id"],
                    "note": "",
                    "updated_at": _now_str(),
                }
                changed = True
    if changed:
        _save_review_state()


def refresh_scan(config_path: Path | str | None = None) -> dict[str, Any]:
    global _PROJECT_DATA, _MEDIA_MAP, _REVIEW_STATE
    with _LOCK:
        _REVIEW_STATE = _load_review_state()
        effective_cfg = config_path if config_path is not None else _CONFIG_PATH
        data, mmap = scan_project(effective_cfg)
        _PROJECT_DATA = data
        _MEDIA_MAP = mmap
        _seed_initial_defaults(data)
        return data


class ReviewHandler(BaseHTTPRequestHandler):
    server_version = "AIGCReviewBoard/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[review-board] {self.address_string()} - {fmt % args}\n")

    def _send_bytes(
        self,
        raw: bytes,
        content_type: str,
        status: int = 200,
        *,
        head_only: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only and raw:
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

    def _send_json(self, obj: Any, status: int = 200, *, head_only: bool = False) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            raw,
            "application/json; charset=utf-8",
            status=status,
            head_only=head_only,
            extra_headers={"Cache-Control": "no-store"},
        )

    def _read_json(self) -> dict[str, Any]:
        raw_lens = self.headers.get_all("Content-Length") or []
        if not raw_lens:
            return {}
        cleaned_lens = [v.strip() for v in raw_lens]
        if len(set(cleaned_lens)) > 1:
            raise _RequestError(400, "Conflicting Content-Length headers")
        stripped_len = cleaned_lens[0]
        if not _CONTENT_LENGTH_RX.fullmatch(stripped_len):
            raise _RequestError(400, "Invalid Content-Length header")
        norm_len = stripped_len.lstrip("0") or "0"
        if len(norm_len) > len(str(MAX_JSON_BODY_BYTES)):
            self.close_connection = True
            raise _RequestError(413, f"Request body exceeds limit of {MAX_JSON_BODY_BYTES} bytes")
        n = int(norm_len)
        if n > MAX_JSON_BODY_BYTES:
            self.close_connection = True
            raise _RequestError(413, f"Request body exceeds limit of {MAX_JSON_BODY_BYTES} bytes")
        if n == 0:
            return {}
        raw = self.rfile.read(n)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _RequestError(400, f"Invalid UTF-8 body: {exc}") from exc
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _RequestError(400, f"Invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise _RequestError(400, "JSON payload must be an object")
        return parsed

    def _stream_file(self, path: Path, start: int, length: int) -> None:
        with path.open("rb") as f:
            if start > 0:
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

    def _serve_media(self, token: str, *, head_only: bool = False) -> None:
        with _LOCK:
            path = _MEDIA_MAP.get(token)
        if not path or not path.is_file():
            self._send_json({"error": "media not found"}, status=404, head_only=head_only)
            return

        size = path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "video/mp4" if path.suffix.lower() == ".mp4" else "application/octet-stream"

        range_hdr = self.headers.get("Range")
        if range_hdr is not None:
            parsed = _parse_byte_range(range_hdr, size)
            if parsed[0] == "unsatisfiable":
                self.send_response(416)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed[0] == "ok":
                _, start, end = parsed
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                if not head_only:
                    self._stream_file(path, start, length)
                return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        if not head_only and size > 0:
            self._stream_file(path, 0, size)

    def _export_reviews(self, fmt: str, *, head_only: bool = False) -> None:
        if fmt not in ("csv", "json"):
            self._send_json({"error": f"Unsupported export format: {fmt}"}, status=400, head_only=head_only)
            return

        with _LOCK:
            data = _PROJECT_DATA
            rev_shots = _REVIEW_STATE.get("shots") or {}
            rev_takes = _REVIEW_STATE.get("takes") or {}

            rows = []
            for s in data.get("shots") or []:
                sid = s["shot_id"]
                raw_sr = rev_shots.get(sid) if isinstance(rev_shots, dict) else None
                sr = raw_sr if isinstance(raw_sr, dict) else {}
                picked_id = sr.get("picked_take_id") or (s["takes"][0]["take_id"] if s["takes"] else "")
                picked_take = next(
                    (t for t in s["takes"] if t["take_id"] == picked_id),
                    s["takes"][0] if s["takes"] else None,
                )
                effective_take_id = picked_take["take_id"] if picked_take else picked_id
                raw_tr = rev_takes.get(effective_take_id) if isinstance(rev_takes, dict) else None
                tr = raw_tr if isinstance(raw_tr, dict) else {}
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
            self._send_bytes(
                raw,
                "application/json; charset=utf-8",
                head_only=head_only,
                extra_headers={"Content-Disposition": 'attachment; filename="director_review_export.json"'},
            )
            return

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "镜号", "镜头名称", "审片结论", "选定成片", "成片路径",
            "绑定溯源", "实际绑定参考图", "导演镜头意见", "单条成片批注", "候选总数", "更新时间",
        ])
        for r in rows:
            writer.writerow([
                _sanitize_csv_cell(r["shot_id"]),
                _sanitize_csv_cell(r["title"]),
                _sanitize_csv_cell(r["status"]),
                _sanitize_csv_cell(r["picked_take_label"]),
                _sanitize_csv_cell(r["picked_file"]),
                _sanitize_csv_cell(r["provenance"]),
                _sanitize_csv_cell(r["real_bound_assets"]),
                _sanitize_csv_cell(r["director_note"]),
                _sanitize_csv_cell(r["take_note"]),
                _sanitize_csv_cell(r["takes_count"]),
                _sanitize_csv_cell(r["updated_at"]),
            ])
        raw = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self._send_bytes(
            raw,
            "text/csv; charset=utf-8",
            head_only=head_only,
            extra_headers={"Content-Disposition": 'attachment; filename="director_review_export.csv"'},
        )

    def _handle_read(self, *, head_only: bool) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            raw = WEB_INDEX.read_bytes()
            self._send_bytes(
                raw,
                "text/html; charset=utf-8",
                head_only=head_only,
                extra_headers={"Cache-Control": "no-store"},
            )
            return

        if path == "/api/health":
            with _LOCK:
                self._send_json({"ok": True, "stats": _PROJECT_DATA.get("stats", {})}, head_only=head_only)
            return

        if path == "/api/data":
            if not head_only and qs.get("rescan", ["0"])[0] == "1":
                refresh_scan()
            with _LOCK:
                self._send_json(
                    {"project": _PROJECT_DATA, "reviews": _REVIEW_STATE},
                    head_only=head_only,
                )
            return

        if path == "/api/export":
            fmt = (qs.get("fmt") or ["csv"])[0].strip().lower()
            self._export_reviews(fmt, head_only=head_only)
            return

        if path.startswith("/api/media/"):
            token = path.removeprefix("/api/media/")
            if not token or "/" in token:
                self._send_json({"error": f"Not found: {path}"}, status=404, head_only=head_only)
                return
            self._serve_media(token, head_only=head_only)
            return

        self._send_json({"error": f"Not found: {path}"}, status=404, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_read(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_read(head_only=True)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/api/rescan":
            data = refresh_scan()
            with _LOCK:
                self._send_json({"ok": True, "project": data, "reviews": _REVIEW_STATE})
            return

        if path == "/api/review":
            try:
                body = self._read_json()
                raw_scope = body.get("scope")
                scope = "shot" if raw_scope is None or raw_scope == "" else raw_scope
                if not isinstance(scope, str):
                    raise _RequestError(400, "invalid scope")
                ts = _now_str()
                with _LOCK:
                    if scope == "shot":
                        raw_sid = body.get("shot_id")
                        if not isinstance(raw_sid, str) or not raw_sid.strip():
                            raise _RequestError(400, "missing shot_id")
                        sid = raw_sid.strip()
                        updates = _validate_review_fields(body, ("status", "picked_take_id", "note"))
                        raw_cur = _REVIEW_STATE["shots"].get(sid)
                        cur = dict(raw_cur) if isinstance(raw_cur, dict) else {"status": "", "picked_take_id": "", "note": ""}
                        cur.update(updates)
                        cur["updated_at"] = ts
                        _REVIEW_STATE["shots"][sid] = cur
                        _save_review_state()
                        self._send_json({"ok": True, "saved_at": ts, "record": cur})
                        return
                    if scope == "take":
                        raw_tid = body.get("take_id")
                        if not isinstance(raw_tid, str) or not raw_tid.strip():
                            raise _RequestError(400, "missing take_id")
                        tid = raw_tid.strip()
                        updates = _validate_review_fields(body, ("verdict", "note"))
                        raw_cur = _REVIEW_STATE["takes"].get(tid)
                        cur = dict(raw_cur) if isinstance(raw_cur, dict) else {"verdict": "", "note": ""}
                        cur.update(updates)
                        cur["updated_at"] = ts
                        _REVIEW_STATE["takes"][tid] = cur
                        _save_review_state()
                        self._send_json({"ok": True, "saved_at": ts, "record": cur})
                        return
                    raise _RequestError(400, "invalid scope")
            except _RequestError as exc:
                self._send_json({"error": exc.message}, status=exc.status)
                return

        self._send_json({"error": f"Not found: {path}"}, status=404)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone AIGC Director Review Board server")
    parser.add_argument("--host", default=None, help="Bind host address (default: config host or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: config port or 8197)")
    parser.add_argument("--config", type=Path, default=None, help="Path to JSON configuration file")
    args = parser.parse_args(argv)
    if args.port is not None and not (0 <= args.port <= 65535):
        parser.error("--port must be between 0 and 65535")
    return args


def main(argv: list[str] | None = None) -> None:
    global _CONFIG_PATH
    args = parse_args(argv)
    _CONFIG_PATH = args.config.expanduser().resolve() if args.config else None
    cfg = load_config(_CONFIG_PATH)
    refresh_scan(_CONFIG_PATH)
    host = args.host or cfg.get("host") or "127.0.0.1"
    port = args.port if args.port is not None else int(cfg.get("port", 8197))
    srv = ThreadingHTTPServer((host, port), ReviewHandler)
    print(f"[review-board] Ready at http://{host}:{port}  (project: {cfg.get('project_root', './demo_project')})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
