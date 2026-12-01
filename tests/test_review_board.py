"""Unit and HTTP integration tests for AIGC Director Review Board."""
from __future__ import annotations

import csv
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import contextmanager, redirect_stderr
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from unittest import mock

BOARD_ROOT = Path(__file__).resolve().parents[1]
if str(BOARD_ROOT) not in sys.path:
    sys.path.insert(0, str(BOARD_ROOT))

import scanner
import server


class ReviewBoardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @contextmanager
    def _running_server(self, config_path: Path | None = None) -> Iterator[tuple[str, int, Path]]:
        probe_cache = self.tmp_dir / "probe_cache.json"
        state_file = self.tmp_dir / "review_state.json"
        with (
            mock.patch.object(scanner, "PROBE_CACHE_PATH", probe_cache),
            mock.patch.object(server, "STATE_PATH", state_file),
            mock.patch.object(server, "_CONFIG_PATH", config_path),
        ):
            server.refresh_scan(config_path)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), server.ReviewHandler)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{port}", port, state_file
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2)

    def _raw_request(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest(method, path, skip_accept_encoding=True)
            req_headers = headers or {}
            for k, v in req_headers.items():
                conn.putheader(k, v)
            if body is not None and not any(k.lower() == "content-length" for k in req_headers):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            if body:
                try:
                    conn.send(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _write_custom_project_config(self, proj_root: Path, shots: list[list[str]] | None = None) -> Path:
        cfg_file = self.tmp_dir / "custom_config.json"
        cfg = {
            "board_name": "Synthetic Test Board",
            "host": "127.0.0.1",
            "port": 8199,
            "project_id": "synthetic-test",
            "project_root": str(proj_root),
            "shot_catalog": shots or [
                ["S01", "First Shot", "00:00-00:02"],
                ["S02", "Second Shot", "00:02-00:04"],
                ["S03", "Third Shot", "00:04-00:06"],
            ],
            "legacy_workflow_map": {},
        }
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        return cfg_file

    def test_load_config_falls_back_to_example(self) -> None:
        missing_cfg = self.tmp_dir / "missing_config.json"
        with mock.patch.object(scanner, "CONFIG_PATH", missing_cfg):
            cfg = scanner.load_config()
        self.assertEqual(cfg["project_id"], "demo-project")
        self.assertEqual(len(scanner.get_shot_catalog(cfg)), 3)

    def test_load_config_explicit_path_and_cli_parse_args(self) -> None:
        proj_root = self.tmp_dir / "proj"
        cfg_file = self._write_custom_project_config(proj_root)

        cfg = scanner.load_config(cfg_file)
        self.assertEqual(cfg["project_id"], "synthetic-test")

        with self.assertRaises(FileNotFoundError):
            scanner.load_config(self.tmp_dir / "does_not_exist.json")

        default_args = server.parse_args([])
        self.assertIsNone(default_args.host)
        self.assertIsNone(default_args.port)
        self.assertIsNone(default_args.config)

        custom_args = server.parse_args(["--host", "127.0.0.1", "--port", "9012", "--config", str(cfg_file)])
        self.assertEqual(custom_args.host, "127.0.0.1")
        self.assertEqual(custom_args.port, 9012)
        self.assertEqual(custom_args.config, cfg_file)

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            server.parse_args(["--port", "70000"])

    def test_scan_project_resolves_demo_receipts_and_assets(self) -> None:
        probe_cache = self.tmp_dir / "probe_cache.json"
        with mock.patch.object(scanner, "PROBE_CACHE_PATH", probe_cache):
            payload, media_map = scanner.scan_project()

        self.assertEqual(payload["project_id"], "demo-project")
        self.assertEqual(payload["stats"]["total_shots"], 3)
        self.assertEqual(payload["stats"]["shots_with_takes"], 2)
        self.assertEqual(payload["stats"]["total_takes"], 2)
        self.assertEqual(payload["stats"]["verified_takes"], 2)
        self.assertGreaterEqual(payload["stats"]["total_assets"], 2)
        self.assertTrue(probe_cache.is_file())

        s01 = next(s for s in payload["shots"] if s["shot_id"] == "S01")
        self.assertEqual(len(s01["takes"]), 1)
        take = s01["takes"][0]
        self.assertEqual(take["provenance"], "receipt_verified")
        self.assertEqual(len(take["bound_assets"]), 1)
        self.assertTrue(take["bound_assets"][0]["exists"])
        self.assertIn(take["bound_assets"][0]["token"], media_map)

    def test_scan_handles_missing_dirs_broken_receipts_and_path_traversal(self) -> None:
        proj_root = self.tmp_dir / "isolated_proj"
        cfg_file = self._write_custom_project_config(proj_root)
        probe_cache = self.tmp_dir / "probe_cache.json"

        # 1. Missing project/outputs/assets directories should scan cleanly without crashing
        with mock.patch.object(scanner, "PROBE_CACHE_PATH", probe_cache):
            empty_payload, empty_media = scanner.scan_project(cfg_file)
        self.assertEqual(empty_payload["stats"]["total_takes"], 0)
        self.assertEqual(empty_payload["stats"]["total_assets"], 0)
        self.assertEqual(empty_media, {})

        # 2. Populate project with valid asset, outside file, traversal receipt, and corrupt receipts
        outside_file = self.tmp_dir / "outside_secret.png"
        outside_file.write_bytes(b"NOT_FOR_BOARD")

        valid_scene = proj_root / "assets" / "scenes" / "S01_valid.png"
        valid_scene.parent.mkdir(parents=True, exist_ok=True)
        valid_scene.write_bytes(b"\x89PNG\r\n\x1a\n")

        s01_dir = proj_root / "outputs" / "S01" / "v1_baseline"
        s01_dir.mkdir(parents=True, exist_ok=True)
        (s01_dir / "S01_t1.mp4").write_bytes(b"0123456789")
        (s01_dir / "S01_t1_receipt.json").write_text(
            json.dumps({
                "profile": "test_profile",
                "prompt_zh": "Safe test prompt",
                "input_files": [
                    {"slot": "Valid", "source_path": "assets/scenes/S01_valid.png"},
                    {"slot": "RelTraversal", "source_path": "../outside_secret.png"},
                    {"slot": "AbsOutside", "source_path": str(outside_file)},
                ],
            }),
            encoding="utf-8",
        )

        s02_dir = proj_root / "outputs" / "S02" / "v1_baseline"
        s02_dir.mkdir(parents=True, exist_ok=True)
        (s02_dir / "S02_broken.mp4").write_bytes(b"abcdefghij")
        (s02_dir / "S02_broken_receipt.json").write_text("{corrupt json", encoding="utf-8")

        s03_dir = proj_root / "outputs" / "S03" / "v1_baseline"
        s03_dir.mkdir(parents=True, exist_ok=True)
        (s03_dir / "S03_nondict.mp4").write_bytes(b"klmnopqrst")
        (s03_dir / "S03_nondict_receipt.json").write_text("[1, 2, 3]", encoding="utf-8")

        with mock.patch.object(scanner, "PROBE_CACHE_PATH", probe_cache):
            payload, media_map = scanner.scan_project(cfg_file)

        self.assertEqual(payload["stats"]["total_takes"], 3)
        self.assertEqual(payload["stats"]["verified_takes"], 1)

        # Outside file must never enter media_map
        self.assertNotIn(outside_file.resolve(), set(media_map.values()))

        s01_take = next(s for s in payload["shots"] if s["shot_id"] == "S01")["takes"][0]
        self.assertEqual(s01_take["provenance"], "receipt_verified")
        by_slot = {a["slot"]: a for a in s01_take["bound_assets"]}
        self.assertTrue(by_slot["Valid"]["exists"])
        self.assertIn(by_slot["Valid"]["token"], media_map)

        for blocked_slot in ("RelTraversal", "AbsOutside"):
            entry = by_slot[blocked_slot]
            self.assertFalse(entry["exists"])
            self.assertTrue(entry.get("blocked"))
            self.assertIsNone(entry["token"])
            self.assertEqual(entry["url"], "")

        s02_take = next(s for s in payload["shots"] if s["shot_id"] == "S02")["takes"][0]
        s03_take = next(s for s in payload["shots"] if s["shot_id"] == "S03")["takes"][0]
        self.assertEqual(s02_take["provenance"], "receipt_invalid")
        self.assertEqual(s03_take["provenance"], "receipt_invalid")

    def test_http_server_endpoints_range_and_persistence(self) -> None:
        with self._running_server() as (base, _port, state_file):
            with urllib.request.urlopen(f"{base}/") as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("AIGC Director Review Board", html)

            with urllib.request.urlopen(f"{base}/api/health") as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["ok"])

            with urllib.request.urlopen(f"{base}/api/data") as resp:
                data = json.loads(resp.read().decode("utf-8"))
                shots = data["project"]["shots"]
                self.assertEqual(len(shots), 3)
                s01_take = shots[0]["takes"][0]
                media_url = s01_take["url"]

            # Range streaming check (HTTP 206 Partial Content)
            req = urllib.request.Request(f"{base}{media_url}", headers={"Range": "bytes=0-3"})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(len(resp.read()), 4)

            # Persist shot review
            payload = json.dumps({
                "scope": "shot",
                "shot_id": "S01",
                "status": "pass",
                "picked_take_id": s01_take["take_id"],
                "note": "Lighting matches reference frame",
            }).encode("utf-8")
            post_req = urllib.request.Request(
                f"{base}/api/review",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post_req) as resp:
                saved = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["record"]["status"], "pass")

            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["shots"]["S01"]["status"], "pass")

            with urllib.request.urlopen(f"{base}/api/export?fmt=json") as resp:
                exported = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(exported), 3)
                self.assertEqual(exported[0]["status"], "pass")

            with urllib.request.urlopen(f"{base}/api/export?fmt=csv") as resp:
                csv_bytes = resp.read()
                self.assertIn(b"S01", csv_bytes)

    def test_http_range_suffix_open_invalid_zero_byte_and_head(self) -> None:
        proj_root = self.tmp_dir / "range_proj"
        s01_dir = proj_root / "outputs" / "S01" / "v1_baseline"
        s02_dir = proj_root / "outputs" / "S02" / "v1_baseline"
        s01_dir.mkdir(parents=True, exist_ok=True)
        s02_dir.mkdir(parents=True, exist_ok=True)
        (s01_dir / "S01_ten.mp4").write_bytes(b"0123456789")
        (s02_dir / "S02_empty.mp4").write_bytes(b"")
        cfg_file = self._write_custom_project_config(proj_root)

        with self._running_server(cfg_file) as (base, port, _state_file):
            with urllib.request.urlopen(f"{base}/api/data") as resp:
                data = json.loads(resp.read().decode("utf-8"))
            ten_url = data["project"]["shots"][0]["takes"][0]["url"]
            empty_url = data["project"]["shots"][1]["takes"][0]["url"]

            # Full GET on 10-byte file
            st, hdrs, body = self._raw_request(port, "GET", ten_url)
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("accept-ranges"), "bytes")
            self.assertEqual(hdrs.get("content-length"), "10")
            self.assertEqual(body, b"0123456789")

            # Suffix byte range: bytes=-4 -> last 4 bytes
            st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": "bytes=-4"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 6-9/10")
            self.assertEqual(hdrs.get("content-length"), "4")
            self.assertEqual(body, b"6789")

            # Suffix larger than file size -> entire file per RFC 9110
            st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": "bytes=-50"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 0-9/10")
            self.assertEqual(body, b"0123456789")

            # Open-ended range: bytes=6-
            st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": "bytes=6-"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 6-9/10")
            self.assertEqual(hdrs.get("content-length"), "4")
            self.assertEqual(body, b"6789")

            # Explicit range clamping end beyond file size
            st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": "bytes=7-999"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 7-9/10")
            self.assertEqual(body, b"789")

            # Out-of-bounds, inverted, or zero-suffix ranges -> 416 with Content-Range: bytes */10
            for bad_range in (
                "bytes=10-",
                "bytes=10-12",
                "bytes=5-2",
                "bytes=-0",
                f"bytes={'9' * 5000}-",
            ):
                st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": bad_range})
                self.assertEqual(st, 416, f"Expected 416 for Range={bad_range[:24]!r}, got {st}")
                self.assertEqual(hdrs.get("content-range"), "bytes */10")
                self.assertEqual(body, b"")

            # Huge (>4300-digit) end or suffix clamps cleanly without int_max_str_digits ValueError
            st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": f"bytes=0-{'9' * 5000}"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 0-9/10")
            self.assertEqual(body, b"0123456789")

            st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": f"bytes=-{'9' * 5000}"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 0-9/10")
            self.assertEqual(body, b"0123456789")

            # RFC 9110 §14.2: unknown range units, multi-ranges, and syntactically invalid specs serve 200 OK
            for ignored_range in (
                "items=0-3",
                "bytes=0-1, 2-3",
                "bytes=-",
                "bytes=abc-def",
                "bytes=0-3junk",
            ):
                st, hdrs, body = self._raw_request(port, "GET", ten_url, headers={"Range": ignored_range})
                self.assertEqual(st, 200, f"Expected 200 for Range={ignored_range!r}, got {st}")
                self.assertEqual(hdrs.get("content-length"), "10")
                self.assertEqual(body, b"0123456789")

            # 0-byte media: 200 without Range, 416 with bytes */0 for any Range
            st, hdrs, body = self._raw_request(port, "GET", empty_url)
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("accept-ranges"), "bytes")
            self.assertEqual(hdrs.get("content-length"), "0")
            self.assertEqual(body, b"")

            for empty_range in ("bytes=0-0", "bytes=0-", "bytes=-1"):
                st, hdrs, body = self._raw_request(port, "GET", empty_url, headers={"Range": empty_range})
                self.assertEqual(st, 416)
                self.assertEqual(hdrs.get("content-range"), "bytes */0")
                self.assertEqual(body, b"")

            # HEAD requests on /, /api/health, /api/media/<token> (full, range, 404)
            expected_index_len = str(len(server.WEB_INDEX.read_bytes()))
            st, hdrs, body = self._raw_request(port, "HEAD", "/")
            self.assertEqual(st, 200)
            self.assertIn("text/html", hdrs.get("content-type", ""))
            self.assertEqual(hdrs.get("content-length"), expected_index_len)
            self.assertEqual(body, b"")

            st, hdrs, body = self._raw_request(port, "HEAD", "/api/health")
            self.assertEqual(st, 200)
            self.assertIn("application/json", hdrs.get("content-type", ""))
            self.assertGreater(int(hdrs.get("content-length", "0")), 0)
            self.assertEqual(body, b"")

            st, hdrs, body = self._raw_request(port, "HEAD", ten_url)
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("accept-ranges"), "bytes")
            self.assertEqual(hdrs.get("content-length"), "10")
            self.assertEqual(body, b"")

            st, hdrs, body = self._raw_request(port, "HEAD", ten_url, headers={"Range": "bytes=2-5"})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get("content-range"), "bytes 2-5/10")
            self.assertEqual(hdrs.get("content-length"), "4")
            self.assertEqual(body, b"")

            st, _hdrs, body = self._raw_request(port, "HEAD", "/api/media/doesnotexist")
            self.assertEqual(st, 404)
            self.assertEqual(body, b"")

            st, _hdrs, body = self._raw_request(port, "HEAD", f"{ten_url}/extra")
            self.assertEqual(st, 404)
            self.assertEqual(body, b"")

    def test_http_json_hardening_take_scope_and_csv_export_security(self) -> None:
        with self._running_server() as (base, port, state_file):
            with urllib.request.urlopen(f"{base}/api/data") as resp:
                data = json.loads(resp.read().decode("utf-8"))
            s01_take_id = data["project"]["shots"][0]["takes"][0]["take_id"]
            s02_take_id = data["project"]["shots"][1]["takes"][0]["take_id"]

            # Oversized body (> 1 MiB) -> 413 Payload Too Large
            oversized = b'{"note":"' + (b"a" * server.MAX_JSON_BODY_BYTES) + b'"}'
            st, _hdrs, body = self._raw_request(
                port,
                "POST",
                "/api/review",
                body=oversized,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st, 413)
            self.assertIn("exceeds limit", json.loads(body.decode("utf-8"))["error"])

            # Malformed & negative Content-Length -> 400
            for bad_cl in ("-5", "abc", "+10", ""):
                st, _hdrs, _body = self._raw_request(
                    port,
                    "POST",
                    "/api/review",
                    headers={"Content-Type": "application/json", "Content-Length": bad_cl},
                )
                self.assertEqual(st, 400, f"Expected 400 for Content-Length={bad_cl!r}, got {st}")

            # Malformed JSON & non-object JSON payloads -> 400 (never 500)
            for bad_body in (b"{bad json", b"[1, 2, 3]", b'"string"', b"123", b"null", b"true"):
                st, _hdrs, _body = self._raw_request(
                    port,
                    "POST",
                    "/api/review",
                    body=bad_body,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 400, f"Expected 400 for body={bad_body!r}, got {st}")

            # Non-string field value & invalid scope -> 400
            for bad_obj in (
                {"scope": "unknown", "shot_id": "S01"},
                {"scope": "take"},
                {"scope": "shot", "shot_id": "S01", "note": ["not", "a", "string"]},
            ):
                st, _hdrs, _body = self._raw_request(
                    port,
                    "POST",
                    "/api/review",
                    body=json.dumps(bad_obj).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 400)

            # Take-scope review persistence & CSV formula payloads
            formula_cases = [
                ("shot", {"scope": "shot", "shot_id": "S01", "status": "rework", "note": "=CMD|' /C calc'!A0"}),
                ("take", {"scope": "take", "take_id": s01_take_id, "verdict": "hold", "note": "+1+1"}),
                ("shot", {"scope": "shot", "shot_id": "S02", "status": "hold", "note": "-2+3"}),
                ("take", {"scope": "take", "take_id": s02_take_id, "verdict": "pass", "note": "@SUM(1,1)"}),
                ("shot", {"scope": "shot", "shot_id": "S03", "status": "pass", "note": "\t=1+1"}),
            ]
            for _kind, obj in formula_cases:
                st, _hdrs, body = self._raw_request(
                    port,
                    "POST",
                    "/api/review",
                    body=json.dumps(obj).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 200)
                parsed = json.loads(body.decode("utf-8"))
                self.assertTrue(parsed["ok"])

            # Verify take-scope persistence on disk and in /api/data
            persisted = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["takes"][s01_take_id]["verdict"], "hold")
            self.assertEqual(persisted["takes"][s01_take_id]["note"], "+1+1")
            self.assertEqual(persisted["takes"][s02_take_id]["verdict"], "pass")
            self.assertEqual(persisted["takes"][s02_take_id]["note"], "@SUM(1,1)")

            # Verify CSV formula neutralization
            st, hdrs, csv_raw = self._raw_request(port, "GET", "/api/export?fmt=csv")
            self.assertEqual(st, 200)
            self.assertIn("text/csv", hdrs.get("content-type", ""))
            rows = list(csv.reader(io.StringIO(csv_raw.decode("utf-8-sig"))))
            by_shot = {r[0]: r for r in rows[1:]}
            # Columns: 7 = director_note, 8 = take_note
            self.assertEqual(by_shot["S01"][7], "'=CMD|' /C calc'!A0")
            self.assertEqual(by_shot["S01"][8], "'+1+1")
            self.assertEqual(by_shot["S02"][7], "'-2+3")
            self.assertEqual(by_shot["S02"][8], "'@SUM(1,1)")
            self.assertEqual(by_shot["S03"][7], "'\t=1+1")
            # Safe cells are not altered; leading LF and leading-whitespace formula triggers are neutralized
            self.assertEqual(by_shot["S01"][0], "S01")
            self.assertEqual(by_shot["S03"][2], "pass")
            self.assertEqual(server._sanitize_csv_cell("\r=HYPERLINK()"), "'\r=HYPERLINK()")
            self.assertEqual(server._sanitize_csv_cell("\n=1+1"), "'\n=1+1")
            self.assertEqual(server._sanitize_csv_cell("  =1+1"), "'  =1+1")
            self.assertEqual(server._sanitize_csv_cell("  +1+1"), "'  +1+1")

            # Huge (>4300-digit) Content-Length -> 413; duplicate conflicting Content-Length -> 400
            st, _hdrs, _body = self._raw_request(
                port,
                "POST",
                "/api/review",
                headers={"Content-Type": "application/json", "Content-Length": "9" * 5000},
            )
            self.assertEqual(st, 413)

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.putrequest("POST", "/api/review", skip_accept_encoding=True)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", "10")
                conn.putheader("Content-Length", "20")
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400)
            finally:
                conn.close()

            # Verify JSON export preserves raw un-prefixed strings
            st, _hdrs, json_raw = self._raw_request(port, "GET", "/api/export?fmt=json")
            self.assertEqual(st, 200)
            exported_json = {r["shot_id"]: r for r in json.loads(json_raw.decode("utf-8"))}
            self.assertEqual(exported_json["S01"]["director_note"], "=CMD|' /C calc'!A0")
            self.assertEqual(exported_json["S01"]["take_note"], "+1+1")

            # Verify invalid export format returns 400
            for bad_fmt in ("xml", "xlsx", "tsv"):
                st, _hdrs, err_raw = self._raw_request(port, "GET", f"/api/export?fmt={bad_fmt}")
                self.assertEqual(st, 400)
                self.assertIn("Unsupported export format", json.loads(err_raw.decode("utf-8"))["error"])

            # Corrupt non-dict shot/take entries in review_state.json do not crash export or review POST
            state_file.write_text(
                json.dumps({"shots": {"S01": "corrupted_string"}, "takes": {s01_take_id: "corrupted"}}),
                encoding="utf-8",
            )
            server.refresh_scan()
            st, _hdrs, _body = self._raw_request(port, "GET", "/api/export?fmt=json")
            self.assertEqual(st, 200)
            st, _hdrs, _body = self._raw_request(
                port,
                "POST",
                "/api/review",
                body=json.dumps({"scope": "shot", "shot_id": "S01", "status": "hold"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(st, 200)

    def test_web_index_has_xss_safe_escaping_helpers(self) -> None:
        html = server.WEB_INDEX.read_text(encoding="utf-8")
        self.assertIn("function escJsAttr(", html)
        self.assertIn("&#39;", html)
        self.assertIn("CSS.escape", html)
        self.assertNotIn("全部 20 镜", html)
        self.assertNotIn("openLightbox('${", html)

    def test_scan_blocks_nul_paths_non_media_inputs_and_junction_top_winner(self) -> None:
        import subprocess

        proj_root = self.tmp_dir / "sec_proj"
        (proj_root / "assets" / "scenes").mkdir(parents=True, exist_ok=True)
        (proj_root / "assets" / "scenes" / "secret_notes.txt").write_text("private notes", encoding="utf-8")
        (proj_root / "assets" / "scenes" / "valid_ref.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        s02_dir = proj_root / "outputs" / "S02" / "v1_baseline"
        s02_dir.mkdir(parents=True, exist_ok=True)
        (s02_dir / "S02_t1.mp4").write_bytes(b"video_bytes")
        (s02_dir / "S02_t1_receipt.json").write_text(
            json.dumps({
                "profile": "test",
                "prompt_zh": "safe",
                "input_files": [
                    {"slot": "NullByte", "source_path": "assets/bad\x00name.png"},
                    {"slot": "NonMedia", "source_path": "assets/scenes/secret_notes.txt"},
                    {"slot": "ValidPng", "source_path": "assets/scenes/valid_ref.png"},
                ],
            }),
            encoding="utf-8",
        )

        # Junction / symlinked outputs/S01 -> outside directory must never be hashed or registered
        outside_s01 = self.tmp_dir / "outside_s01"
        outside_s01.mkdir(parents=True, exist_ok=True)
        outside_top = outside_s01 / "S01.mp4"
        outside_top.write_bytes(b"OUTSIDE_SECRET_MP4")
        outputs_dir = proj_root / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        s01_link = outputs_dir / "S01"
        if sys.platform == "win32":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(s01_link), str(outside_s01)], check=True, capture_output=True)
        else:
            os.symlink(outside_s01, s01_link, target_is_directory=True)

        # Legacy workflow map with NUL byte must not crash scan_project
        legacy_dir = self.tmp_dir / "legacy_wf"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        s03_dir = proj_root / "outputs" / "S03" / "v1_baseline"
        s03_dir.mkdir(parents=True, exist_ok=True)
        (s03_dir / "S03_leg.mp4").write_bytes(b"leg_video")

        cfg_file = self.tmp_dir / "sec_cfg.json"
        cfg_file.write_text(
            json.dumps({
                "board_name": "Sec Test",
                "host": "127.0.0.1",
                "port": 8199,
                "project_id": "sec-test",
                "project_root": str(proj_root),
                "grave_tv2_root": str(legacy_dir),
                "shot_catalog": [
                    ["S01", "S1", "0-1"],
                    ["S02", "S2", "1-2"],
                    ["S03", "S3", "2-3"],
                ],
                "legacy_workflow_map": {"S03_leg.mp4": "bad\x00wf.json"},
            }),
            encoding="utf-8",
        )
        probe_cache = self.tmp_dir / "sec_probe.json"
        with (
            mock.patch.object(scanner, "PROBE_CACHE_PATH", probe_cache),
            mock.patch.object(scanner, "_content_fingerprint", wraps=scanner._content_fingerprint) as fp_spy,
        ):
            payload, media_map = scanner.scan_project(cfg_file)

        # Ensure outside junction target was never opened/hashed or exposed via media_map
        hashed_paths = [call.args[0].resolve() for call in fp_spy.call_args_list]
        self.assertNotIn(outside_top.resolve(), hashed_paths)
        self.assertNotIn(outside_top.resolve(), set(media_map.values()))
        self.assertNotIn((proj_root / "assets" / "scenes" / "secret_notes.txt").resolve(), set(media_map.values()))

        s02_take = next(s for s in payload["shots"] if s["shot_id"] == "S02")["takes"][0]
        by_slot = {a["slot"]: a for a in s02_take["bound_assets"]}
        self.assertTrue(by_slot["NullByte"].get("blocked"))
        self.assertFalse(by_slot["NullByte"]["exists"])
        self.assertTrue(by_slot["NonMedia"].get("blocked"))
        self.assertFalse(by_slot["NonMedia"]["exists"])
        self.assertIsNone(by_slot["NonMedia"]["token"])
        self.assertTrue(by_slot["ValidPng"]["exists"])


if __name__ == "__main__":
    unittest.main()
