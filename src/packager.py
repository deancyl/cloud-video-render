"""Manifest builder (1:1 V14 Beta2) and deterministic asset bundler."""

from __future__ import annotations

import copy
import json
import os
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

STORE_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".jpg", ".jpeg", ".png", ".webp", ".mp3", ".aac"}


class PackagerError(RuntimeError):
    """Error raised during manifest generation or bundle creation."""


def _posix_rel_join(*parts: str) -> str:
    return "/".join(p.strip("/\\") for p in parts if p)


def _resolve_source_path(raw: Optional[str], base_dir: Path) -> Optional[Path]:
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p.resolve()
    return (base_dir / p).resolve()


def _build_v14_segments(
    v7_root: Path,
    *,
    mini: bool = False,
) -> List[Dict[str, Any]]:
    dir_kf = v7_root / "01_纯净关键帧_喂视频模型"
    dir_vid = v7_root / "06_AI动态视频片段_进剪映"
    beta_root = v7_root / "07_V14_Beta测试视觉包"
    beta_ov = beta_root / "03_透明动效贴纸_Beta"
    beta_sfx = beta_root / "05_Beta提示音效"
    beta2_kin = beta_root / "02_演播镂空底板_Beta" / "kinetic"

    ov = lambda n: str((beta_ov / n).resolve())
    kin = lambda n: str((beta2_kin / n).resolve())
    vid = lambda n: str((dir_vid / n).resolve())
    kf = lambda n: str((dir_kf / n).resolve())
    sfx_core = str((beta_sfx / "sfx_core_reveal.wav").resolve())
    sfx_aux = str((beta_sfx / "sfx_aux_shift.wav").resolve())

    if mini:
        # 2-segment (~7.2s) fast verification manifest (greeting host + S3_1 720p AI scene)
        return [
            {
                "id": "V14_01_Open",
                "t0": 0.000,
                "t1": 2.900,
                "trans": "studio_bloom",
                "pin_badge": None,
                "kind": "host_scene",
                "host_src": "greeting",
                "overlays": [[ov("O0_open_beta.png"), 0.12, 0.25]],
                "sub": "年末冲刺三方，为什么全行都在抓？",
            },
            {
                "id": "V14_04_S3_1",
                "t0": 10.380,
                "t1": 14.700,
                "trans": None,
                "pin_badge": None,
                "kind": "ai_scene",
                "sfx": sfx_core,
                "video": vid("V_K3_1_enter.mp4"),
                "start_s": 1.60,
                "fit_full": False,
                "overlays": [[ov("O3_step1_beta.png"), 0.0, 0.0]],
                "sub": "★ 核心重点一 · 支行市场：多进企，每次务必带券商！",
            },
        ]

    return [
        {
            "id": "V14_01_Open", "t0": 0.000, "t1": 2.900,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "host_scene", "host_src": "greeting",
            "overlays": [[ov("O0_open_beta.png"), 0.12, 0.25]],
            "sub": "年末冲刺三方，为什么全行都在抓？",
        },
        {
            "id": "V14_02_B1", "t0": 2.900, "t1": 7.330,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "host_cutout_kinetic", "host_src": "explain",
            "shell_png": kin("B1_shell.png"), "start_s": 0.0,
            "kinetic_cards": [
                [kin("B1_card_0.png"), 0.22],
                [kin("B1_card_1.png"), 1.32],
                [kin("B1_card_2.png"), 2.48],
            ],
            "overlays": [[ov("O1_why_beta.png"), 0.0, 0.0]],
            "sub": "任务基数少 · 拿分上量快 · 年末百元留存稳！",
        },
        {
            "id": "V14_03_Hook", "t0": 7.330, "t1": 10.380,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "dual_cinema_hook", "sfx": sfx_core,
            "overlays": [[ov("O_roadmap_badge_beta.png"), 0.0, 0.0]],
            "sub": "打赢冲刺战，最核心抓好这两件事：",
        },
        {
            "id": "V14_04_S3_1", "t0": 10.380, "t1": 14.700,
            "trans": "glide_dissolve", "pin_badge": None,
            "kind": "ai_scene", "sfx": sfx_core,
            "video": vid("V_K3_1_enter.mp4"), "start_s": 1.60, "fit_full": False,
            "overlays": [[ov("O3_step1_beta.png"), 0.0, 0.0]],
            "sub": "★ 核心重点一 · 支行市场：多进企，每次务必带券商！",
        },
        {
            "id": "V14_05_S3_2", "t0": 14.700, "t1": 17.960,
            "trans": "glide_dissolve", "pin_badge": None,
            "kind": "ai_scene",
            "video": vid("V_K3_2_gifts.mp4"), "start_s": 2.00, "fit_full": False,
            "overlays": [[ov("O3_step2_beta.png"), 0.0, 0.0]],
            "sub": "提前备齐多档礼品，摆台吸睛引流！",
        },
        {
            "id": "V14_06_S3_3", "t0": 17.960, "t1": 22.920,
            "trans": "chapter_glow_wipe", "pin_badge": None,
            "kind": "ai_scene",
            "video": vid("V_K3_3_queue.mp4"), "start_s": 3.80, "fit_full": False,
            "overlays": [[ov("O3_step3_speech_beta.png"), 0.0, 0.0], [ov("O3_slogan_pop.png"), 2.95, 0.25]],
            "sub": "开卡无感顺带三方并动账！记住：这周进企带券商了吗？",
        },
        {
            "id": "V14_07_S2", "t0": 22.920, "t1": 31.680,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "ai_scene", "sfx": sfx_core,
            "video": vid("V_K2_lobby.mp4"), "start_s": 0.0, "fit_full": True,
            "overlays": [
                [ov("O2_title_beta.png"), 0.0, 0.0],
                [ov("O2_gift_callout.png"), 2.35, 0.30],
                [ov("O2_client_tags.png"), 4.35, 0.32],
            ],
            "sub": "★ 核心重点二 · 支行厅堂：摆礼首面拦截，盯标签手机扫码！",
        },
        {
            "id": "V14_08_AuxIntro", "t0": 31.680, "t1": 34.320,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "tri_cinema_aux", "sfx": sfx_aux,
            "overlays": [[ov("O_aux_intro_beta.png"), 0.0, 0.0]],
            "sub": "两大主战之外，再看三大协同：",
        },
        {
            "id": "V14_09_B4", "t0": 34.320, "t1": 39.070,
            "trans": "studio_bloom", "pin_badge": ov("O4_wealth_beta.png"),
            "kind": "host_cutout_kinetic", "host_src": "explain",
            "shell_png": kin("B4_shell.png"), "start_s": 1.8,
            "kinetic_cards": [
                [kin("B4_card_0.png"), 1.55],
                [kin("B4_card_1.png"), 3.15],
            ],
            "overlays": [[ov("O4_wealth_beta.png"), 0.0, 0.0]],
            "sub": "协同 ① 支行财富：金葵花 1 户 = 2 户，私行 1 户 = 6 户！",
        },
        {
            "id": "V14_10_K4", "t0": 39.070, "t1": 42.090,
            "trans": "chapter_glow_wipe", "pin_badge": None,
            "kind": "scene_k4_anim", "still_img": kf("K4_wealth_vip_call.jpg"),
            "overlays": [[ov("O4_wealth_beta.png"), 0.0, 0.0]],
            "sub": "精准电联高净值客群，多倍拿分！",
        },
        {
            "id": "V14_11_S5_P", "t0": 42.090, "t1": 45.960,
            "trans": "glide_dissolve", "pin_badge": ov("O5_campus_beta.png"),
            "kind": "ai_scene",
            "video": vid("V_K5_plaza.mp4"), "start_s": 1.60, "fit_full": False,
            "overlays": [[ov("O5_campus_beta.png"), 0.0, 0.0]],
            "sub": "协同 ② 支行入校：广场路演办好模拟盘大赛！",
        },
        {
            "id": "V14_12_S5_L", "t0": 45.960, "t1": 48.760,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "ai_scene",
            "video": vid("V_K5_lecture.mp4"), "start_s": 2.00, "fit_full": False,
            "overlays": [[ov("O5_campus_beta.png"), 0.0, 0.0], [ov("O5_offer_badge.png"), 0.35, 0.25]],
            "sub": "优胜同学直接赢取券商实习！",
        },
        {
            "id": "V14_13_B6", "t0": 48.760, "t1": 52.520,
            "trans": "studio_bloom", "pin_badge": ov("O6_database_beta.png"),
            "kind": "host_cutout_kinetic", "host_src": "explain",
            "shell_png": kin("B6_shell.png"), "start_s": 3.2,
            "kinetic_cards": [
                [kin("B6_card_0.png"), 1.20],
                [kin("B6_card_1.png"), 2.45],
            ],
            "overlays": [[ov("O6_database_beta.png"), 0.0, 0.0]],
            "sub": "协同 ③ 支行数据库：锁定新开未达标名单！",
        },
        {
            "id": "V14_14_K6", "t0": 52.520, "t1": 54.780,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "scene_k6_anim", "still_img": kf("K6_database_followup.jpg"),
            "overlays": [[ov("O6_database_beta.png"), 0.0, 0.0]],
            "sub": "逐户回访，稳稳达标！",
        },
        {
            "id": "V14_15_B7", "t0": 54.780, "t1": 60.690,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "host_cutout_kinetic", "host_src": "encourage",
            "shell_png": kin("B7_shell.png"), "start_s": 0.0,
            "kinetic_cards": [
                [kin("B7_card_0.png"), 2.45],
                [kin("B7_card_1.png"), 3.25],
                [kin("B7_card_2.png"), 4.10],
            ],
            "overlays": [[ov("O7_comp_beta.png"), 0.0, 0.0]],
            "sub": "同步开展「三方归仓」限时活动：优秀机构与个人，得礼品 · 捧奖杯！",
        },
        {
            "id": "V14_16_Recap", "t0": 60.690, "t1": 64.880,
            "trans": "studio_bloom", "pin_badge": None,
            "kind": "dual_cinema_recap", "sfx": sfx_core,
            "overlays": [[ov("O_close_badge_beta.png"), 0.0, 0.0]],
            "sub": "记住最核心两件事：进企带券商，厅堂码拦截！",
        },
        {
            "id": "V14_17_Close", "t0": 64.880, "t1": 67.000,
            "trans": None, "pin_badge": None,
            "kind": "hero_close",
            "overlays": [[ov("O8_final_beta.png"), 0.0, 0.0]],
            "sub": "全员协同，赢战收官！",
        },
    ]


def generate_v14_beta2_manifest(
    ai_video_dir: Path | str,
    out_manifest_path: Path | str,
    *,
    master_audio_path: Optional[Path | str] = None,
    font_path: Optional[Path | str] = None,
    mini: bool = False,
) -> Path:
    root = Path(ai_video_dir).resolve()
    lib_dir = root / "宣导视频16x9素材库"
    v7_root = lib_dir / "V7剪映与视频模型生产包"
    dir_kf = v7_root / "01_纯净关键帧_喂视频模型"
    dir_vid = v7_root / "06_AI动态视频片段_进剪映"

    env_vo = str(os.environ.get("CVR_MASTER_AUDIO") or "").strip()
    if master_audio_path:
        vo_path = Path(master_audio_path).resolve()
    elif env_vo:
        vo_path = Path(env_vo).resolve()
    else:
        candidates = [
            lib_dir / "master_vo.wav",
            v7_root / "master_vo.wav",
        ]
        found = next((c.resolve() for c in candidates if c.is_file()), None)
        if found is None:
            raise PackagerError(
                "master_audio_path is required (pass --master-audio, set CVR_MASTER_AUDIO, or place master_vo.wav under workspace)."
            )
        vo_path = found
    if not vo_path.exists():
        raise PackagerError(f"Master VO audio not found: {vo_path}")

    f_path = Path(font_path).resolve() if font_path else Path(r"C:\Windows\Fonts\msyhbd.ttc")
    bgm_path = (lib_dir / "V5_现代金融轻律动商务伴奏_95s.mp3").resolve()

    assets: Dict[str, Optional[str]] = {
        "i0": str((lib_dir / "I0_chibi_bald_banker_master.jpg").resolve()),
        "i4": str((lib_dir / "I4_award_stage_background.jpg").resolve()),
        "k0_encourage": str((dir_kf / "K0_host_encourage.jpg").resolve()),
        "k4_still": str((dir_kf / "K4_wealth_vip_call.jpg").resolve()),
        "k6_still": str((dir_kf / "K6_database_followup.jpg").resolve()),
        "v_k0_explain": str((dir_vid / "V_K0_explain.mp4").resolve()),
        "v_k0_greeting": str((dir_vid / "V_K0_greeting.mp4").resolve()),
        "v_k0_encourage": str((dir_vid / "V_K0_encourage.mp4").resolve()) if (dir_vid / "V_K0_encourage.mp4").exists() else None,
        "v_k3_1_enter": str((dir_vid / "V_K3_1_enter.mp4").resolve()),
        "v_k3_2_gifts": str((dir_vid / "V_K3_2_gifts.mp4").resolve()),
        "v_k3_3_queue": str((dir_vid / "V_K3_3_queue.mp4").resolve()),
        "v_k2_lobby": str((dir_vid / "V_K2_lobby.mp4").resolve()),
        "v_k5_plaza": str((dir_vid / "V_K5_plaza.mp4").resolve()),
    }
    if mini:
        assets = {
            "v_k0_greeting": str((dir_vid / "V_K0_greeting.mp4").resolve()),
        }

    master_ref = str((lib_dir / "I0_chibi_bald_banker_master.jpg").resolve())
    gemini_assets = [
        {
            "id": "v_k0_greeting",
            "mode": "video",
            "target_path": str((dir_vid / "V_K0_greeting.mp4").resolve()),
            "files": [str((dir_kf / "K0_host_greeting.jpg").resolve())],
            "prompt": "Animate this exact 2.5D flat-shaded business illustration smoothly in 16:9 widescreen: the bald banker with round glasses smiles warmly, waves gently, and returns hands cleanly without background music.",
        },
        {
            "id": "v_k3_1_enter",
            "mode": "video",
            "target_path": str((dir_vid / "V_K3_1_enter.mp4").resolve()),
            "files": [str((dir_kf / "K3_1_market_enter_with_broker.jpg").resolve()), master_ref],
            "prompt": "Animate this 2.5D Q-version business scene smoothly in 16:9: the banker and broker partner stride confidently into the modern corporate lobby while HR welcomes them, subtle ambient motion, no text distortion, no music.",
        },
    ]

    manifest = {
        "version": 1,
        "project_name": "cmb_v14_beta2_mini" if mini else "cmb_v14_beta2_full",
        "width": 1920,
        "height": 1080,
        "fps": 25,
        "trans_frames": 12,
        "host_box": [1220, 140, 1830, 880],
        "master_audio": str(vo_path),
        "bgm": str(bgm_path) if (bgm_path.exists() and not mini) else None,
        "font_bold": str(f_path) if f_path.exists() else None,
        "mix": {
            "vo_volume": 1.78,
            "bgm_db": -14.0,
            "fade_in_sec": 0.6,
            "fade_out_sec": 3.0,
        },
        "assets": assets,
        "segments": _build_v14_segments(v7_root, mini=mini),
        "gemini_assets": gemini_assets,
    }

    out_p = Path(out_manifest_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_p.with_name(f".{out_p.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, out_p)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return out_p


def build_job_bundle(manifest_path: Path | str, out_zip_path: Path | str) -> Dict[str, Any]:
    """Package only files actually referenced by manifest into a self-contained portable zip."""
    mpath = Path(manifest_path).resolve()
    raw = json.loads(mpath.read_text(encoding="utf-8-sig"))
    base_dir = Path(raw["base_dir"]).resolve() if raw.get("base_dir") else mpath.parent
    portable = copy.deepcopy(raw)
    portable.pop("base_dir", None)
    portable.pop("gemini_assets", None)

    path_map: Dict[Path, str] = {}
    used_arcnames: set[str] = set()

    def register_file(raw_path: Optional[str], category: str, *, required: bool = True) -> Optional[str]:
        resolved = _resolve_source_path(raw_path, base_dir)
        if resolved is None:
            if required:
                raise PackagerError(f"Missing required path for category={category}")
            return None
        if not resolved.exists() or not resolved.is_file():
            if required:
                raise PackagerError(f"Referenced asset file not found: {resolved}")
            return None
        if resolved in path_map:
            return path_map[resolved]

        candidate = _posix_rel_join("assets", category, resolved.name)
        if candidate in used_arcnames:
            candidate = _posix_rel_join("assets", category, f"{len(used_arcnames):03d}_{resolved.name}")
        used_arcnames.add(candidate)
        path_map[resolved] = candidate
        return candidate

    portable["master_audio"] = register_file(raw.get("master_audio"), "audio", required=True)
    if raw.get("bgm"):
        portable["bgm"] = register_file(raw.get("bgm"), "audio", required=False)
    if raw.get("font_bold"):
        portable["font_bold"] = register_file(raw.get("font_bold"), "fonts", required=False)

    new_assets: Dict[str, Optional[str]] = {}
    for k, v in (raw.get("assets") or {}).items():
        is_opt = k == "v_k0_encourage"
        cat = "video" if str(v or "").lower().endswith((".mp4", ".mov", ".mkv")) else "img"
        new_assets[k] = register_file(v, cat, required=(v is not None and not is_opt))
    portable["assets"] = new_assets

    for seg in portable.get("segments") or []:
        if seg.get("sfx"):
            seg["sfx"] = register_file(seg["sfx"], "sfx", required=False)
        if seg.get("pin_badge"):
            seg["pin_badge"] = register_file(seg["pin_badge"], "overlays", required=True)
        if seg.get("shell_png"):
            seg["shell_png"] = register_file(seg["shell_png"], "shells", required=True)
        if seg.get("still_img"):
            seg["still_img"] = register_file(seg["still_img"], "img", required=True)
        if seg.get("video"):
            seg["video"] = register_file(seg["video"], "video", required=True)
        if seg.get("kinetic_cards"):
            seg["kinetic_cards"] = [
                [register_file(kp, "shells", required=True), float(t_in)]
                for kp, t_in in seg["kinetic_cards"]
            ]
        if seg.get("overlays"):
            seg["overlays"] = [
                [register_file(op, "overlays", required=True), float(st_in), float(fd)]
                for op, st_in, fd in seg["overlays"]
            ]

    out_zip = Path(out_zip_path).resolve()
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = out_zip.with_name(f".{out_zip.name}.{uuid.uuid4().hex[:8]}.tmp")

    total_raw_bytes = 0
    try:
        with zipfile.ZipFile(tmp_zip, "w", allowZip64=True) as zf:
            manifest_bytes = json.dumps(portable, ensure_ascii=False, indent=2).encode("utf-8")
            zinfo = zipfile.ZipInfo("manifest.json")
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zinfo, manifest_bytes)

            for src_path, arcname in path_map.items():
                total_raw_bytes += src_path.stat().st_size
                ctype = zipfile.ZIP_STORED if src_path.suffix.lower() in STORE_EXTENSIONS else zipfile.ZIP_DEFLATED
                zf.write(src_path, arcname=arcname, compress_type=ctype)
        os.replace(tmp_zip, out_zip)
    finally:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass

    return {
        "bundle_zip": str(out_zip),
        "file_count": len(path_map) + 1,
        "total_raw_bytes": total_raw_bytes,
        "zip_size_bytes": out_zip.stat().st_size,
    }
