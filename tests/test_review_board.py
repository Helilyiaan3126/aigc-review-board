"""Unit and HTTP integration tests for AIGC Director Review Board."""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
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

    def test_load_config_falls_back_to_example(self) -> None:
        missing_cfg = self.tmp_dir / "missing_config.json"
        with mock.patch.object(scanner, "CONFIG_PATH", missing_cfg):
            cfg = scanner.load_config()
        self.assertEqual(cfg["project_id"], "demo-project")
        self.assertEqual(len(scanner.get_shot_catalog(cfg)), 3)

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

    def scan_fixture(self):
        project = self.tmp_dir / "project"
        shutil.copytree(BOARD_ROOT / "demo_project", project)
        cfg = dict(scanner.load_config(), project_root=str(project))
        self.enterContext(mock.patch.object(scanner, "load_config", return_value=cfg))
        self.enterContext(mock.patch.object(scanner, "PROBE_CACHE_PATH", self.tmp_dir / "cache.json"))
        self.enterContext(mock.patch.object(server, "STATE_PATH", self.tmp_dir / "reviews.json"))
        return project

    def test_winner_copy_does_not_hide_sibling_candidate_or_its_receipt(self):
        project = self.scan_fixture()
        shot_dir = project / "outputs/S01"
        iteration = shot_dir / "v1_baseline/S01_take1.mp4"
        shutil.copyfile(iteration, shot_dir / "S01.mp4")
        candidate = shot_dir / "alternate.mp4"
        candidate.write_bytes(b"alternate cut")
        (shot_dir / "alternate_receipt.json").write_text(
            json.dumps({"prompt_zh": "Alternate framing"}), "utf8"
        )

        shot = server.refresh_scan()["shots"][0]
        self.assertCountEqual([t["filename"] for t in shot["takes"]], [iteration.name, candidate.name])
        winner, alternate = shot["takes"]
        self.assertTrue(winner["is_winner"])
        self.assertEqual(winner["filename"], iteration.name)
        self.assertFalse(alternate["is_winner"])
        self.assertEqual(alternate["prompt_zh"], "Alternate framing")
        saved = json.loads(server.STATE_PATH.read_text("utf8"))
        self.assertEqual(saved["shots"]["S01"]["picked_take_id"], winner["take_id"])

    def test_only_the_named_shot_master_seeds_a_root_level_pick(self):
        project = self.scan_fixture()
        shot_dir = project / "outputs/S01"
        (shot_dir / "alternate.mp4").write_bytes(b"alternate cut")

        shot = server.refresh_scan()["shots"][0]
        alternate = next(t for t in shot["takes"] if t["filename"] == "alternate.mp4")
        self.assertFalse(alternate["is_winner"])
        self.assertNotEqual(alternate["group_tag"], "winner")
        self.assertNotIn("S01", server._load_review_state()["shots"])

        (shot_dir / "S01.mp4").write_bytes(b"director cut")
        shot = server.refresh_scan()["shots"][0]
        winners = [t for t in shot["takes"] if t["is_winner"]]
        self.assertEqual([t["filename"] for t in winners], ["S01.mp4"])
        self.assertEqual(server._load_review_state()["shots"]["S01"]["picked_take_id"], winners[0]["take_id"])

    def test_receipt_prefix_and_reference_drift(self):
        project = self.scan_fixture()
        receipt = next((project / "outputs/S01").rglob("*_receipt.json"))
        data = json.loads(receipt.read_text("utf8"))
        ref = data["input_files"][0]
        image = project / ref["source_path"]
        ref["sha256"] = hashlib.sha256(image.read_bytes()).hexdigest()[:12]
        receipt.write_text(json.dumps(data), "utf8")
        for status, stale in [("verified", False), ("drifted", True), ("missing", True)]:
            shot = scanner.scan_project()[0]["shots"][0]
            take = shot["takes"][0]
            self.assertEqual(take["bound_assets"][0]["hash_status"], status)
            self.assertEqual(take["stale_asset_count"], int(stale))
            self.assertEqual(shot["has_stale_assets"], stale)
            if status == "verified":
                image.write_bytes(image.read_bytes() + b"changed")
            elif status == "drifted":
                image.unlink()

    def test_refresh_rebinds_saved_reviews_after_move(self):
        project = self.scan_fixture()
        original = server.refresh_scan()["shots"][0]["takes"][0]
        tid, digest = original["take_id"], original["content_sha256"]
        reviews = {"shots": {"S01": {"picked_take_id": tid, "picked_content_sha256": digest}},
                   "takes": {tid: {"note": "keep", "content_sha256": digest}}}
        server.STATE_PATH.write_text(json.dumps(reviews), "utf8")
        video = project / original["rel_path"]
        approved = project / "outputs/01_approved"
        approved.mkdir()
        video.rename(approved / video.name)
        moved = server.refresh_scan()["shots"][0]["takes"][0]["take_id"]
        saved = json.loads(server.STATE_PATH.read_text("utf8"))
        self.assertNotEqual(tid, moved)
        self.assertEqual(saved["shots"]["S01"]["picked_take_id"], moved)
        self.assertEqual(saved["takes"], {moved: reviews["takes"][tid]})

    def test_storyboard_count_and_recipe_diff_rendering(self):
        html = (BOARD_ROOT / "web/index.html").read_text("utf8")
        self.assertIn("全部 ${shots.length} 镜", html)
        self.assertIn("${recipeDiff(tA, tB)}", html)

    def test_http_server_endpoints_range_and_persistence(self) -> None:
        probe_cache = self.tmp_dir / "probe_cache.json"
        state_file = self.tmp_dir / "review_state.json"

        with (
            mock.patch.object(scanner, "PROBE_CACHE_PATH", probe_cache),
            mock.patch.object(server, "STATE_PATH", state_file),
        ):
            server.refresh_scan()
            srv = ThreadingHTTPServer(("127.0.0.1", 0), server.ReviewHandler)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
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
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
