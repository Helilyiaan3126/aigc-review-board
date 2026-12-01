"""Ground-truth project scanner & provenance resolver for AIGC-ReviewBoard.

Reads the real state of a creative project without touching or polluting the
project folder. Every video take's bound assets and prompt come strictly from
its actual `*_receipt.json` or verified legacy ComfyUI workflow JSON; external
renders (e.g. Seedance 2.5) are honestly marked as external with no fabricated
local binding.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

BOARD_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = BOARD_ROOT / "config.json"
EXAMPLE_CONFIG_PATH = BOARD_ROOT / "config.example.json"
PROBE_CACHE_PATH = BOARD_ROOT / "data" / "probe_cache.json"

FFPROBE = shutil.which("ffprobe")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".ogg"}
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv"}
ALLOWED_ASSET_EXTS = IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS

DEFAULT_SHOT_CATALOG: list[tuple[str, str, str]] = [
    ("S01", "Opening Establishing Shot", "00:00.0–00:02.0"),
    ("S02", "Character Close-Up", "00:02.0–00:04.5"),
    ("S03", "Finale Pull-Back", "00:04.5–00:07.0"),
]


def resolve_config_path(config_path: Path | str | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser().resolve()
    return CONFIG_PATH if CONFIG_PATH.is_file() else EXAMPLE_CONFIG_PATH


def load_config(config_path: Path | str | None = None) -> dict[str, Any]:
    cfg_path = resolve_config_path(config_path)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict):
        raise ValueError(f"Config must be a JSON object: {cfg_path}")
    return cfg


def _resolve_cfg_path(raw: str | None, base_dir: Path = BOARD_ROOT) -> Path | None:
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (base_dir / p).resolve()


def _safe_resolve(candidate: Path) -> Path | None:
    if "\x00" in str(candidate):
        return None
    try:
        return candidate.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _is_within_roots(candidate: Path, allowed_roots: list[Path]) -> bool:
    resolved = _safe_resolve(candidate)
    if resolved is None:
        return False
    return any(resolved.is_relative_to(root) for root in allowed_roots)


def get_shot_catalog(cfg: dict[str, Any]) -> list[tuple[str, str, str]]:
    raw_catalog = cfg.get("shot_catalog")
    if not isinstance(raw_catalog, list) or not raw_catalog:
        return list(DEFAULT_SHOT_CATALOG)
    catalog: list[tuple[str, str, str]] = []
    for item in raw_catalog:
        if isinstance(item, dict):
            sid = str(item.get("shot_id") or "").strip()
            title = str(item.get("title") or sid).strip()
            tspan = str(item.get("time_span") or "").strip()
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            sid = str(item[0]).strip()
            title = str(item[1]).strip()
            tspan = str(item[2]).strip() if len(item) >= 3 else ""
        else:
            continue
        if sid:
            catalog.append((sid, title, tspan))
    return catalog or list(DEFAULT_SHOT_CATALOG)


def _file_token(path: Path) -> str:
    norm = str(path.resolve()).lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _content_fingerprint(path: Path) -> str:
    st = path.stat()
    h = hashlib.sha256()
    h.update(str(st.st_size).encode())
    with path.open("rb") as f:
        h.update(f.read(65536))
    return h.hexdigest()[:16]


def _load_probe_cache() -> dict[str, Any]:
    if PROBE_CACHE_PATH.is_file():
        try:
            loaded = json.loads(PROBE_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            pass
    return {}


def _save_probe_cache(cache: dict[str, Any]) -> None:
    PROBE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROBE_CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PROBE_CACHE_PATH)


def probe_media(path: Path, cache: dict[str, Any]) -> dict[str, Any]:
    st = path.stat()
    key = f"{str(path.resolve()).lower()}|{st.st_size}|{int(st.st_mtime)}"
    if key in cache:
        return cache[key]
    info: dict[str, Any] = {
        "width": None,
        "height": None,
        "duration": None,
        "fps": None,
        "has_audio": False,
        "size_mb": round(st.st_size / (1024 * 1024), 2),
        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
    }
    if FFPROBE:
        try:
            r = subprocess.run(
                [FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                capture_output=True, text=True, timeout=12, check=True,
            )
            data = json.loads(r.stdout)
            for s in data.get("streams") or []:
                if s.get("codec_type") == "video" and info["width"] is None:
                    info["width"] = s.get("width")
                    info["height"] = s.get("height")
                    fps_raw = str(s.get("r_frame_rate") or "24/1")
                    if "/" in fps_raw:
                        n, d = fps_raw.split("/")
                        info["fps"] = round(float(n) / float(d), 2) if float(d) else 24
                    else:
                        info["fps"] = float(fps_raw)
                elif s.get("codec_type") == "audio":
                    info["has_audio"] = True
            dur = (data.get("format") or {}).get("duration")
            if dur is not None:
                info["duration"] = round(float(dur), 2)
        except Exception:
            pass
    cache[key] = info
    return info


def _build_legacy_image_index(proj_root: Path, grave_tv2: Path | None, comfy_input: Path | None) -> dict[str, Path]:
    """Index real PNG files for resolving legacy workflow LoadImage filenames."""
    idx: dict[str, Path] = {}
    search_roots: list[Path] = [proj_root / "assets"]
    if comfy_input is not None:
        search_roots.append(comfy_input)
    if grave_tv2 is not None:
        search_roots.extend([
            grave_tv2 / "shot_assets_v6_ready",
            grave_tv2 / "h3_20shots_5s" / "generated_stills",
            grave_tv2 / "single_shot_pack_v6",
        ])
    for root in search_roots:
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                idx.setdefault(p.name.lower(), p)
    return idx


def _resolve_legacy_image(raw_name: str, img_idx: dict[str, Path]) -> Path | None:
    base = Path(raw_name).name.lower()
    if base in img_idx:
        return img_idx[base]
    # Strip known legacy upload prefixes (e.g. <proj>_S06_p0_, <proj>_t1_img_)
    stripped = re.sub(r"^[a-z]{1,4}_(?:s\d+_p\d+|t\d+_img)_", "", base)
    if stripped in img_idx:
        return img_idx[stripped]
    for k, v in img_idx.items():
        if k.endswith(stripped):
            return v
    return None


def _parse_legacy_workflow(wf_path: Path, img_idx: dict[str, Path]) -> dict[str, Any] | None:
    try:
        g = json.loads(wf_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(g, dict):
        return None
    prompt_zh = ""
    width = height = frames = seed = None
    profile_hint = "legacy_h3"
    refs: list[dict[str, Any]] = []

    # Detect ref2va vs fl2va and extract prompt/params
    for nid, node in g.items():
        if not isinstance(node, dict):
            continue
        ct = node.get("class_type", "")
        inp = node.get("inputs")
        if not isinstance(inp, dict):
            inp = {}
        if ct in ("MiniMaxH3ReferenceToVideo", "MiniMaxH3ImageToVideo"):
            prompt_zh = str(inp.get("prompt") or "")
            width = inp.get("width")
            height = inp.get("height")
            frames = inp.get("length")
            profile_hint = "legacy_ref2va" if "Reference" in ct else "legacy_fl2va"
            # Follow connected LoadImage nodes in exact slot order
            slot_keys = (
                ["ref_images.ref_image_0", "ref_images.ref_image_1", "ref_images.ref_image_2", "ref_images.ref_image_3"]
                if "Reference" in ct
                else ["first_frame", "last_frame"]
            )
            for idx_s, sk in enumerate(slot_keys):
                link = inp.get(sk)
                if isinstance(link, list) and link:
                    ref_nid = str(link[0])
                    ref_node = g.get(ref_nid)
                    ref_inputs = ref_node.get("inputs") if isinstance(ref_node, dict) else None
                    raw_img = str((ref_inputs or {}).get("image") or "") if isinstance(ref_inputs, dict) else ""
                    if raw_img:
                        resolved = _resolve_legacy_image(raw_img, img_idx)
                        slot_lbl = f"图{idx_s + 1} ({sk.split('.')[-1]})"
                        refs.append({
                            "slot": slot_lbl,
                            "raw_name": raw_img,
                            "resolved_path": resolved,
                        })
        elif ct == "RandomNoise" and inp.get("noise_seed") is not None:
            seed = inp.get("noise_seed")
        elif ct == "KiSelfLiftH3Sampler":
            if inp.get("seed") is not None:
                seed = inp.get("seed")
            profile_hint = "legacy_u32_selflift_1080p"

    return {
        "profile": profile_hint,
        "prompt_zh": prompt_zh,
        "width": width,
        "height": height,
        "frames": frames,
        "seed": seed,
        "refs": refs,
        "workflow_file": str(wf_path),
    }


def _classify_take_label(rel: Path, is_winner: bool) -> tuple[str, str, int]:
    """Return (group_tag, human_label, sort_priority)."""
    parts = rel.parts
    top = parts[0] if parts else ""
    name = rel.name
    if top == "01_approved":
        return "approved", f"已通过定片 · {rel.stem}", 10
    if top == "02_baseline_for_rework":
        return "baseline", f"历史基准/候选 · {rel.stem}", 60
    if len(parts) == 2:
        # e.g. S11/S11.mp4
        return "winner", "★ 当前优选成片", 15
    sub = parts[1] if len(parts) >= 2 else ""
    mapping = {
        "v3_iter2": ("iter", "v3_iter2 · 二轮高清精修", 20),
        "v2_iter1": ("iter", "v2_iter1 · 一轮迭代", 30),
        "v1_baseline": ("iter", "v1_baseline · 本轮首版", 40),
        "v4_fast480p": ("fast", "v4_fast480p · 480P 极速试拍", 50),
    }
    if sub in mapping:
        tag, lbl, prio = mapping[sub]
        if is_winner:
            return "winner", f"★ {lbl} (当前推荐)", 15
        return tag, lbl, prio
    return "other", f"{sub}/{name}", 55


def scan_project(config_path: Path | str | None = None) -> tuple[dict[str, Any], dict[str, Path]]:
    """Scan project assets and video takes. Returns (payload, media_whitelist_map)."""
    cfg_file = resolve_config_path(config_path)
    cfg = load_config(cfg_file)
    cfg_base = cfg_file.parent
    proj_root = _resolve_cfg_path(cfg.get("project_root"), cfg_base) or (BOARD_ROOT / "demo_project").resolve()
    grave_tv2 = _resolve_cfg_path(cfg.get("legacy_graveyard_tv2"), cfg_base)
    comfy_input = _resolve_cfg_path(cfg.get("comfy_input_root"), cfg_base)
    raw_legacy_map = cfg.get("legacy_workflow_map")
    legacy_workflow_map: dict[str, str] = raw_legacy_map if isinstance(raw_legacy_map, dict) else {}
    shot_catalog = get_shot_catalog(cfg)
    out_root = proj_root / "outputs"
    assets_root = proj_root / "assets"

    allowed_asset_roots: list[Path] = [proj_root]
    if comfy_input is not None:
        allowed_asset_roots.append(comfy_input)
    if grave_tv2 is not None:
        allowed_asset_roots.append(grave_tv2)

    cache = _load_probe_cache()
    media_map: dict[str, Path] = {}

    def register_media(p: Path) -> str:
        resolved = p.resolve()
        tok = _file_token(resolved)
        media_map[tok] = resolved
        return tok

    # 1. Scan all project assets under <project_root>/assets
    assets_by_token: dict[str, dict[str, Any]] = {}
    asset_groups = [
        ("characters_makeup", "角色槽位1妆容卡", assets_root / "characters" / "makeup", "image"),
        ("characters_sheets", "角色三视图定稿", assets_root / "characters" / "sheets", "image"),
        ("scenes", "9:16 竖屏场景定稿", assets_root / "scenes", "image"),
        ("generated", "本轮新增 GPT 关键静图 (A02–A09)", assets_root / "generated", "image"),
        ("generated_iter_fix", "迭代修图专项关键帧 (F01–F06)", assets_root / "generated" / "iter_fix", "image"),
        ("voices", "角色首选音色配音", assets_root / "voices", "audio"),
    ]
    for gkey, glabel, folder, mtype in asset_groups:
        if not folder.is_dir():
            continue
        for p in sorted(folder.iterdir()):
            if not p.is_file() or not _is_within_roots(p, [proj_root]):
                continue
            ext = p.suffix.lower()
            if mtype == "image" and ext not in IMAGE_EXTS:
                continue
            if mtype == "audio" and ext not in AUDIO_EXTS:
                continue
            p_res = p.resolve()
            tok = register_media(p_res)
            st = p_res.stat()
            assets_by_token[tok] = {
                "token": tok,
                "name": p_res.name,
                "group": gkey,
                "group_label": glabel,
                "media_type": mtype,
                "rel_path": str(p_res.relative_to(proj_root)),
                "abs_path": str(p_res),
                "url": f"/api/media/{tok}",
                "size_kb": round(st.st_size / 1024, 1),
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "used_by": [],
            }

    legacy_img_idx = _build_legacy_image_index(proj_root, grave_tv2, comfy_input)

    def ensure_asset_entry(p: Path, fallback_group: str = "legacy_verified_refs") -> dict[str, Any]:
        p_res = p.resolve()
        tok = register_media(p_res)
        if tok not in assets_by_token:
            st = p_res.stat()
            try:
                rel = str(p_res.relative_to(proj_root))
            except ValueError:
                rel = f"[历史溯源原图] {p_res.name}"
            assets_by_token[tok] = {
                "token": tok,
                "name": p_res.name,
                "group": fallback_group,
                "group_label": "历史定片实际绑定原图（墓碑/Input溯源）",
                "media_type": "image",
                "rel_path": rel,
                "abs_path": str(p_res),
                "url": f"/api/media/{tok}",
                "size_kb": round(st.st_size / 1024, 1),
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "used_by": [],
            }
        return assets_by_token[tok]

    # 2. Build shots index from configured shot_catalog
    shots: dict[str, dict[str, Any]] = {}
    for sid, title, tspan in shot_catalog:
        winner_note = ""
        wtxt = out_root / sid / "WINNER.txt"
        if wtxt.is_file() and _is_within_roots(wtxt, [proj_root]):
            winner_note = wtxt.read_text(encoding="utf-8", errors="replace").strip()
        shots[sid] = {
            "shot_id": sid,
            "title": title,
            "time_span": tspan,
            "winner_note": winner_note,
            "takes": [],
        }

    # Pre-compute top-level WINNER fingerprints per shot to deduplicate exact copy of v3_iter2/v2_iter1
    top_winner_fp: dict[str, str] = {}
    for sid in shots:
        top_mp4 = out_root / sid / f"{sid}.mp4"
        if _is_within_roots(top_mp4, [proj_root]) and top_mp4.is_file():
            top_winner_fp[sid] = _content_fingerprint(top_mp4)

    deliverables: list[dict[str, Any]] = []

    # 3. Scan every mp4 under outputs/
    all_mp4s = [
        p for p in sorted(out_root.rglob("*.mp4"))
        if p.is_file() and _is_within_roots(p, [proj_root])
    ] if out_root.is_dir() else []
    # Track matched subfolder takes so we know whether top-level Sxx/Sxx.mp4 was already merged
    matched_winner_sids: set[str] = set()
    # First pass: collect non-top-level or non-duplicate takes
    ordered_mp4s = [p for p in all_mp4s if not (len(p.relative_to(out_root).parts) == 2 and p.relative_to(out_root).parts[0] in shots)]
    top_level_mp4s = [p for p in all_mp4s if len(p.relative_to(out_root).parts) == 2 and p.relative_to(out_root).parts[0] in shots]

    for mp4 in ordered_mp4s + top_level_mp4s:
        rel = mp4.relative_to(out_root)
        parts = rel.parts
        top = parts[0]

        if top == "deliverables":
            tok = register_media(mp4)
            pm = probe_media(mp4, cache)
            deliverables.append({
                "id": tok,
                "name": mp4.name,
                "rel_path": str(Path("outputs") / rel),
                "url": f"/api/media/{tok}",
                "probe": pm,
            })
            continue

        # Determine which shot(s) this mp4 belongs to
        target_sids: list[str] = []
        if top in shots:
            target_sids = [top]
        elif "S18-S20" in mp4.name:
            target_sids = [sid for sid in ("S18", "S19", "S20") if sid in shots]
        else:
            m = re.search(r"(S\d{2})", mp4.name)
            if m and m.group(1) in shots:
                target_sids = [m.group(1)]

        if not target_sids:
            continue

        fp = _content_fingerprint(mp4)
        # Skip duplicate top-level Sxx/Sxx.mp4 if its exact copy inside v2/v3 was already promoted as winner
        if len(parts) == 2 and top in matched_winner_sids:
            continue

        is_winner = False
        if len(target_sids) == 1 and target_sids[0] in top_winner_fp and top == target_sids[0] and len(parts) >= 3:
            if fp == top_winner_fp[target_sids[0]]:
                is_winner = True
                matched_winner_sids.add(target_sids[0])
        elif len(parts) == 2 and top in shots:
            is_winner = True

        # Provenance & ground-truth asset binding
        rcpt_path = mp4.with_name(mp4.stem + "_receipt.json")
        provenance = "external_no_receipt"
        provenance_label = "外部生成（无本地 ComfyUI 绑定回执）"
        profile = ""
        prompt_zh = ""
        seed = None
        frames = None
        elapsed_sec = None
        finished_at = None
        compile_hash = ""
        bound_assets: list[dict[str, Any]] = []

        if rcpt_path.is_file() and _is_within_roots(rcpt_path, [proj_root]):
            rcpt: dict[str, Any] | None = None
            try:
                parsed_rcpt = json.loads(rcpt_path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed_rcpt, dict):
                    rcpt = parsed_rcpt
            except (OSError, json.JSONDecodeError, ValueError):
                rcpt = None

            if rcpt is None:
                provenance = "receipt_invalid"
                provenance_label = f"回执解析失败 ({rcpt_path.name})"
            else:
                provenance = "receipt_verified"
                provenance_label = "实测回执验真 (receipt.json)"
                profile = str(rcpt.get("profile") or "")
                prompt_zh = str(rcpt.get("prompt_zh") or "")
                seed = rcpt.get("seed")
                frames = rcpt.get("frames")
                elapsed_sec = rcpt.get("elapsed_sec")
                finished_at = rcpt.get("finished_at")
                compile_hash = str(rcpt.get("compile_hash") or "")
                raw_inputs = rcpt.get("input_files")
                for item in raw_inputs if isinstance(raw_inputs, list) else []:
                    if not isinstance(item, dict):
                        continue
                    raw_src = str(item.get("source_path") or "").strip()
                    if not raw_src:
                        continue
                    slot_label = str(item.get("slot") or "参考图")
                    sha_val = str(item.get("sha256") or "")
                    src_raw = Path(raw_src)
                    is_abs = src_raw.is_absolute()
                    src = _safe_resolve(src_raw if is_abs else (proj_root / src_raw))
                    roots_to_check = allowed_asset_roots if is_abs else [proj_root]
                    if src is None or not any(src.is_relative_to(root) for root in roots_to_check):
                        bound_assets.append({
                            "slot": slot_label,
                            "token": None,
                            "name": src_raw.name or raw_src,
                            "rel_path": "[blocked: outside project root]",
                            "url": "",
                            "sha256": sha_val,
                            "exists": False,
                            "blocked": True,
                        })
                        continue
                    if src.suffix.lower() not in ALLOWED_ASSET_EXTS:
                        bound_assets.append({
                            "slot": slot_label,
                            "token": None,
                            "name": src.name,
                            "rel_path": "[blocked: unsupported media type]",
                            "url": "",
                            "sha256": sha_val,
                            "exists": False,
                            "blocked": True,
                        })
                        continue
                    if src.is_file():
                        a = ensure_asset_entry(src)
                        bound_assets.append({
                            "slot": slot_label,
                            "token": a["token"],
                            "name": a["name"],
                            "rel_path": a["rel_path"],
                            "url": a["url"],
                            "sha256": sha_val,
                            "exists": True,
                        })
                    else:
                        bound_assets.append({
                            "slot": slot_label,
                            "token": None,
                            "name": src.name,
                            "rel_path": raw_src,
                            "url": "",
                            "sha256": sha_val,
                            "exists": False,
                        })
        elif grave_tv2 is not None and mp4.name in legacy_workflow_map:
            wf_path = _safe_resolve(grave_tv2 / str(legacy_workflow_map[mp4.name]))
            if wf_path is not None and _is_within_roots(wf_path, [grave_tv2]) and wf_path.is_file():
                lw = _parse_legacy_workflow(wf_path, legacy_img_idx)
                if lw is None:
                    provenance = "receipt_invalid"
                    provenance_label = f"历史工作流解析失败 ({wf_path.name})"
                else:
                    provenance = "legacy_workflow_verified"
                    provenance_label = f"历史工作流验真 ({wf_path.name})"
                    profile = lw["profile"]
                    prompt_zh = lw["prompt_zh"]
                    seed = lw["seed"]
                    frames = lw["frames"]
                    for ritem in lw["refs"]:
                        rp = ritem["resolved_path"]
                        if rp and rp.is_file() and _is_within_roots(rp, allowed_asset_roots):
                            a = ensure_asset_entry(rp)
                            bound_assets.append({
                                "slot": ritem["slot"],
                                "token": a["token"],
                                "name": a["name"],
                                "rel_path": a["rel_path"],
                                "url": a["url"],
                                "sha256": "",
                                "exists": True,
                            })
                        else:
                            bound_assets.append({
                                "slot": ritem["slot"],
                                "token": None,
                                "name": ritem["raw_name"],
                                "rel_path": f"[未找到原图] {ritem['raw_name']}",
                                "url": "",
                                "sha256": "",
                                "exists": False,
                            })
        elif "sd25" in mp4.name.lower():
            provenance = "external_sd25"
            provenance_label = "Seedance 2.5 云端生成（无本地 ComfyUI 节点绑定，绝不伪造参考图）"
            profile = "seedance_2.5"

        tok = register_media(mp4)
        pm = probe_media(mp4, cache)
        group_tag, label, prio = _classify_take_label(rel, is_winner)

        for sid in target_sids:
            t_id = f"{sid}_{tok[:8]}"
            take_obj = {
                "take_id": t_id,
                "shot_id": sid,
                "label": label,
                "group_tag": group_tag,
                "is_winner": is_winner,
                "is_approved_dir": top == "01_approved",
                "sort_prio": prio,
                "filename": mp4.name,
                "rel_path": str(Path("outputs") / rel),
                "url": f"/api/media/{tok}",
                "probe": pm,
                "provenance": provenance,
                "provenance_label": provenance_label,
                "profile": profile,
                "seed": seed,
                "frames": frames,
                "elapsed_sec": elapsed_sec,
                "finished_at": finished_at or pm["mtime"],
                "compile_hash": compile_hash,
                "prompt_zh": prompt_zh,
                "bound_assets": bound_assets,
            }
            shots[sid]["takes"].append(take_obj)
            # Record real reverse usage on each bound asset
            for ba in bound_assets:
                if ba["token"] and ba["token"] in assets_by_token:
                    assets_by_token[ba["token"]]["used_by"].append({
                        "shot_id": sid,
                        "take_id": t_id,
                        "take_label": label,
                        "slot": ba["slot"],
                    })

    # Sort takes inside each shot: approved / winner first, then v3 -> v2 -> v1 -> v4 -> baseline
    shot_list = []
    for sid, _, _ in shot_catalog:
        s = shots[sid]
        s["takes"].sort(key=lambda t: (t["sort_prio"], -(t["probe"].get("width") or 0), t["filename"]))
        shot_list.append(s)

    _save_probe_cache(cache)

    payload = {
        "board_name": cfg.get("board_name") or "AIGC Director Review Board",
        "project_id": cfg.get("project_id") or proj_root.name,
        "project_root": cfg.get("project_root") or str(proj_root),
        "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "stats": {
            "total_shots": len(shot_list),
            "shots_with_takes": sum(1 for s in shot_list if s["takes"]),
            "total_takes": sum(len(s["takes"]) for s in shot_list),
            "verified_takes": sum(
                1 for s in shot_list for t in s["takes"]
                if t["provenance"] in ("receipt_verified", "legacy_workflow_verified")
            ),
            "total_assets": len(assets_by_token),
            "total_deliverables": len(deliverables),
        },
        "deliverables": deliverables,
        "shots": shot_list,
        "assets": list(assets_by_token.values()),
    }
    return payload, media_map


if __name__ == "__main__":
    data, mmap = scan_project()
    print(json.dumps(data["stats"], ensure_ascii=False, indent=2))
    for s in data["shots"]:
        print(f"{s['shot_id']}: {len(s['takes'])} takes -> " + ", ".join(f"{t['label']}({len(t['bound_assets'])}refs)" for t in s["takes"]))
