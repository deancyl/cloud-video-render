"""Unit and integration tests for cloud-video-render."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image

TOOL_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = TOOL_ROOT / "src"
WORKER_DIR = SRC_DIR / "worker"
for p in (SRC_DIR, WORKER_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import drive_client
import gemini_assets
import packager
from ai_enhancers import AnimeUpscaler, NeuralLipSyncAdapter
from cloud_engine import analyze_audio_visemes_v11, find_ffmpeg, find_ffprobe, render_from_manifest
from worker_bootstrap import _safe_extract_zip


def _make_dummy_wav(path: Path, dur_sec: float = 1.2, sr: int = 48000) -> None:
    n = int(dur_sec * sr)
    t = np.linspace(0, dur_sec, n, endpoint=False)
    sig = (np.sin(2 * np.pi * 440.0 * t) * 8000.0).astype(np.int16)
    stereo = np.column_stack([sig, sig])
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())


def _make_dummy_mp4(path: Path, width: int = 320, height: int = 180, fps: int = 25, n_frames: int = 30) -> None:
    from cloud_engine import detect_video_encoder

    ff = find_ffmpeg()
    _, _, aux_args = detect_video_encoder(ff)
    cmd = [
        ff, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
        *aux_args,
        str(path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    for i in range(n_frames):
        fr = np.full((height, width, 3), (30, 80 + (i * 4) % 120, 160), dtype=np.uint8)
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("Failed creating dummy mp4")


class TestDriveClient(unittest.TestCase):
    def test_resumable_upload_and_atomic_download(self) -> None:
        creds = MagicMock()
        creds.valid = True
        creds.token = "tok-123"
        creds.refresh_token = "ref-123"

        client = drive_client.DriveClient(creds, quota_project_id="proj-1")

        init_resp = MagicMock()
        init_resp.status_code = 200
        init_resp.headers = {"Location": "https://upload.example.com/session-1"}

        put_resp = MagicMock()
        put_resp.status_code = 200
        put_resp.json.return_value = {"id": "file-xyz", "name": "bundle.zip", "webViewLink": "https://drive/file-xyz"}

        dl_resp = MagicMock()
        dl_resp.status_code = 200
        dl_resp.headers = {"Content-Length": "11"}
        dl_resp.iter_content.return_value = [b"hello ", b"world"]
        dl_resp.__enter__ = lambda s: s
        dl_resp.__exit__ = lambda *a: None

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "test.bin"
            src.write_bytes(b"abc123")
            with patch.object(client.http, "request", side_effect=[init_resp, dl_resp]) as req_mock, \
                 patch.object(client.http, "put", return_value=put_resp) as put_mock:
                up = client.upload_file_resumable(src, "bundle.zip", parent_id="folder-1")
                self.assertEqual(up["id"], "file-xyz")
                self.assertEqual(req_mock.call_args_list[0].kwargs["headers"]["X-Goog-User-Project"], "proj-1")
                self.assertEqual(put_mock.call_args.kwargs["headers"]["X-Goog-User-Project"], "proj-1")

                dest = Path(td) / "out.bin"
                client.download_file("file-xyz", dest)
                self.assertEqual(dest.read_bytes(), b"hello world")


class TestGeminiAssetsBridge(unittest.TestCase):
    def test_stops_immediately_on_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            bridge_dir = tdir / "gweb"
            (bridge_dir / "data").mkdir(parents=True)
            (bridge_dir / "data" / "daemon.json").write_text(
                json.dumps({"host": "127.0.0.1", "port": 18790, "token": "sec"}),
                encoding="utf-8",
            )
            manifest = tdir / "manifest.json"
            manifest.write_text(
                json.dumps({
                    "gemini_assets": [
                        {"id": "img1", "mode": "image", "target_path": "missing.jpg", "prompt": "draw"},
                    ]
                }),
                encoding="utf-8",
            )
            health_resp = MagicMock(status_code=200, headers={"content-type": "application/json"})
            health_resp.json.return_value = {"ok": True, "app": "gemini-web-bridge"}
            err_resp = MagicMock(status_code=429, headers={"content-type": "application/json"}, text="rate limited")
            err_resp.json.return_value = {"ok": False, "error": {"code": "CIRCUIT_BREAKER_OPEN", "message": "breaker open"}}

            with patch("gemini_assets.requests.get", return_value=health_resp), \
                 patch("gemini_assets.requests.post", return_value=err_resp) as post_mock:
                with self.assertRaises(gemini_assets.GeminiAssetsError) as ctx:
                    gemini_assets.prepare_missing_assets(manifest, bridge_dir)
                self.assertEqual(ctx.exception.code, "CIRCUIT_BREAKER_OPEN")
                self.assertEqual(post_mock.call_count, 1)


class TestPackagerAndZipSlip(unittest.TestCase):
    def test_bundle_roundtrip_and_zip_slip_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            wav_p = tdir / "vo.wav"
            vid_p = tdir / "clip.mp4"
            _make_dummy_wav(wav_p, 1.0)
            vid_p.write_bytes(b"fake-mp4-bytes")

            manifest_p = tdir / "manifest.json"
            manifest_p.write_text(
                json.dumps({
                    "version": 1,
                    "master_audio": str(wav_p),
                    "assets": {},
                    "segments": [{"id": "s1", "t0": 0.0, "t1": 0.8, "kind": "ai_scene", "video": str(vid_p), "sub": "hi"}],
                }),
                encoding="utf-8",
            )
            out_zip = tdir / "bundle.zip"
            res = packager.build_job_bundle(manifest_p, out_zip)
            self.assertEqual(res["file_count"], 3)
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("manifest.json", names)
                self.assertIn("assets/audio/vo.wav", names)
                self.assertIn("assets/video/clip.mp4", names)

            evil_zip = tdir / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../outside.txt", "pwned")
            with self.assertRaises(RuntimeError):
                _safe_extract_zip(evil_zip, tdir / "extract_dst")


class TestCloudEngineAndEnhancers(unittest.TestCase):
    def test_enhancer_fallbacks_and_mini_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            # 1. Verify Upscaler & NeuralLipSync safe fallbacks & viseme analyzer
            wav_vis = tdir / "vis.wav"
            _make_dummy_wav(wav_vis, 0.8)
            sm_o, sm_r, last_act = analyze_audio_visemes_v11(str(wav_vis), 20, fps=25)
            self.assertEqual(len(sm_o), 20)
            self.assertEqual(len(sm_r), 20)
            self.assertGreater(last_act, 0)

            upscaler = AnimeUpscaler(mode="realesrgan", model_dir=tdir / "models")
            # Either CUDA unavailable or test fallback path when disabled
            sample_img = np.zeros((180, 320, 3), dtype=np.uint8)
            resized = upscaler.resize_bgr(sample_img, (640, 360))
            self.assertEqual(resized.shape, (360, 640, 3))

            adapter = NeuralLipSyncAdapter(mode="wav2lip", min_face_ratio=0.60, model_dir=tdir / "models")
            self.assertEqual(adapter.measure_face_detection_ratio([sample_img]), 0.0)
            self.assertFalse(adapter.try_render_clip(clip_id="c1", src_path="nonexistent.mp4", wav_path="a.wav", clip_len=1.0, out_mp4="o.mp4"))

            # 2. End-to-end 2-segment mini MP4 render
            bdir = tdir / "bundle"
            bdir.mkdir()
            wav_p = bdir / "vo.wav"
            bgm_p = bdir / "bgm.wav"
            vid_p = bdir / "scene.mp4"
            ov_p = bdir / "badge.png"
            _make_dummy_wav(wav_p, 1.8)
            _make_dummy_wav(bgm_p, 2.5)
            _make_dummy_mp4(vid_p, width=320, height=180, fps=25, n_frames=40)

            ov = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
            ov_arr = np.array(ov)
            ov_arr[10:40, 10:120] = [200, 16, 46, 220]
            Image.fromarray(ov_arr, mode="RGBA").save(ov_p)

            manifest_p = bdir / "manifest.json"
            manifest_p.write_text(
                json.dumps({
                    "version": 1,
                    "width": 640,
                    "height": 360,
                    "fps": 25,
                    "trans_frames": 4,
                    "master_audio": "vo.wav",
                    "bgm": "bgm.wav",
                    "assets": {},
                    "segments": [
                        {
                            "id": "seg1",
                            "t0": 0.0,
                            "t1": 0.7,
                            "trans": "studio_bloom",
                            "kind": "ai_scene",
                            "video": "scene.mp4",
                            "start_s": 0.0,
                            "fit_full": True,
                            "overlays": [["badge.png", 0.0, 0.0]],
                            "sub": "测试一段",
                        },
                        {
                            "id": "seg2",
                            "t0": 0.7,
                            "t1": 1.4,
                            "trans": None,
                            "kind": "ai_scene",
                            "video": "scene.mp4",
                            "start_s": 0.2,
                            "fit_full": False,
                            "overlays": [["badge.png", 0.0, 0.0]],
                            "sub": "测试二段",
                        },
                    ],
                }),
                encoding="utf-8",
            )

            progress_events = []

            def _track(stage: str, pct: float, msg: str, extra: dict | None = None) -> None:
                progress_events.append((stage, pct, msg, dict(extra or {})))

            out_mp4 = tdir / "out.mp4"
            res = render_from_manifest(
                manifest_path=manifest_p,
                bundle_dir=bdir,
                output_mp4=out_mp4,
                work_dir=tdir / "work",
                upscale_mode="none",
                lipsync_mode="2d",
                progress_cb=_track,
            )
            self.assertTrue(res["ok"])
            comp_done = [
                ex for st, _pct, _m, ex in progress_events
                if st == "compositing" and ex.get("completed_segments", 0) > 0
            ]
            self.assertEqual(len(comp_done), 2)
            self.assertEqual(comp_done[-1]["completed_segments"], 2)
            self.assertEqual(comp_done[-1]["total_segments"], 2)
            self.assertGreater(comp_done[-1]["total_frames"], 0)
            self.assertEqual(comp_done[-1]["completed_frames"], comp_done[-1]["total_frames"])
            self.assertIn("eta_sec", comp_done[0])
            self.assertIsInstance(comp_done[0]["eta_sec"], (int, float))
            self.assertGreater(comp_done[-1].get("fps_effective", 0.0), 0.0)
            self.assertTrue(out_mp4.exists())
            self.assertGreater(out_mp4.stat().st_size, 5000)

            ffprobe = find_ffprobe(find_ffmpeg())
            if ffprobe:
                probe = subprocess.run(
                    [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,width,height", "-of", "json", str(out_mp4)],
                    capture_output=True, text=True, check=True,
                )
                streams = json.loads(probe.stdout).get("streams", [])
                types = {s["codec_type"] for s in streams}
                self.assertEqual(types, {"video", "audio"})
                v_stream = [s for s in streams if s["codec_type"] == "video"][0]
                self.assertEqual((v_stream["width"], v_stream["height"]), (640, 360))


class TestPluginBundleContract(unittest.TestCase):
    ALLOWED_PLUGIN_KEYS = {
        "name",
        "displayName",
        "description",
        "version",
        "logo",
        "suggestedPrompts",
        "author",
        "homepage",
        "repository",
        "disabled",
    }

    def test_plugin_manifest_logo_skill_and_installer_contract(self) -> None:
        plugin_path = TOOL_ROOT / "plugin.json"
        self.assertTrue(plugin_path.exists(), f"Missing {plugin_path}")
        meta = json.loads(plugin_path.read_text(encoding="utf-8-sig"))
        self.assertEqual(meta.get("name"), "cloud-video-render")
        self.assertEqual(meta.get("displayName"), "Cloud Video Render")
        self.assertEqual(meta.get("version"), "2.0.2")
        self.assertEqual(meta.get("logo"), "assets/logo.svg")
        self.assertTrue(set(meta.keys()).issubset(self.ALLOWED_PLUGIN_KEYS))
        prompts = meta.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        self.assertTrue(all(isinstance(p, str) and p.strip() for p in prompts))

        logo_path = TOOL_ROOT / "assets" / "logo.svg"
        self.assertTrue(logo_path.exists(), f"Missing {logo_path}")
        logo_txt = logo_path.read_text(encoding="utf-8-sig")
        self.assertIn("<svg", logo_txt)
        self.assertIn('viewBox="0 0 128 128"', logo_txt)

        skill_path = TOOL_ROOT / "skills" / "cloud-video-render" / "SKILL.md"
        self.assertTrue(skill_path.exists(), f"Missing {skill_path}")
        skill_lines = skill_path.read_text(encoding="utf-8-sig").splitlines()
        self.assertLessEqual(len(skill_lines), 120)
        skill_text = "\n".join(skill_lines)
        self.assertIn("name: cloud-video-render", skill_text)
        self.assertIn("/colab-video", skill_text)
        self.assertIn("run.ps1", skill_text)
        self.assertIn("stop.ps1", skill_text)
        self.assertIn("cost_aware", skill_text)
        self.assertIn("--force-replace", skill_text)
        self.assertIn("--self-destruct", skill_text)
        self.assertIn("colab/", skill_text)
        self.assertIn("CPU", skill_text)
        self.assertIn("eta_sec", skill_text)
        self.assertNotIn("free_user", skill_text)

        example_cfg = TOOL_ROOT / "config" / "config.example.json"
        self.assertTrue(example_cfg.exists(), f"Missing {example_cfg}")

        installer = TOOL_ROOT / "install.ps1"
        self.assertTrue(installer.exists(), f"Missing {installer}")
        inst_text = installer.read_text(encoding="utf-8-sig")
        self.assertIn("Push-Location", inst_text)
        self.assertIn("Pop-Location", inst_text)
        self.assertNotIn(r".gemini\config\config.json", inst_text)

    def test_installer_syncs_to_temp_target_and_preserves_cwd(self) -> None:
        installer = TOOL_ROOT / "install.ps1"
        self.assertTrue(installer.exists(), f"Missing {installer}")
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "installed-plugin"
            caller_cwd = Path(td)
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(installer),
                    "-TargetDir",
                    str(target),
                    "-SkipDoctor",
                ],
                cwd=str(caller_cwd),
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertTrue((target / "plugin.json").exists())
            self.assertTrue((target / "README.md").exists())
            self.assertTrue((target / "assets" / "logo.svg").exists())
            self.assertTrue((target / "skills" / "cloud-video-render" / "SKILL.md").exists())


class TestV11MultiAccountAndSafety(unittest.TestCase):
    def test_drive_folder_path_and_prefix_lock(self) -> None:
        import main as cli_main

        creds = MagicMock()
        creds.valid = True
        creds.token = "tok-1"
        creds.refresh_token = "ref-1"
        dc = drive_client.DriveClient(creds, quota_project_id="p1")

        with patch.object(dc, "ensure_folder", side_effect=["id-colab", "id-cvr", "id-job"]) as mock_ef:
            leaf = dc.ensure_folder_path(["colab", "cloud-video-render", "job-1"])
            self.assertEqual(leaf, "id-job")
            self.assertEqual(
                [c.args for c in mock_ef.call_args_list],
                [("colab",), ("cloud-video-render",), ("job-1",)],
            )
            self.assertEqual(
                [c.kwargs.get("parent_id") for c in mock_ef.call_args_list],
                [None, "id-colab", "id-cvr"],
            )

        with self.assertRaises(drive_client.DriveClientError):
            dc.ensure_folder_path(["colab", "..", "evil"])

        # Prefix lock: locked_drive_prefixes MUST enforce colab/cloud-video-render even if drive_root_paths is tampered
        lock_cfg = {"locked_drive_prefixes": {"pro_user": ["colab", "cloud-video-render"]}}
        self.assertEqual(cli_main.resolve_drive_root_path(lock_cfg, "pro_user"), ["colab", "cloud-video-render"])
        self.assertEqual(
            cli_main.resolve_drive_root_path({**lock_cfg, "drive_root_paths": {"pro_user": ["bad_root"]}}, "pro_user"),
            ["colab", "cloud-video-render"],
        )
        self.assertEqual(cli_main.resolve_drive_root_path({}, "free_user"), ["Antigravity_Cloud_Video_Renders"])

        # Account-scoped quota project lookup must not leak free_user's project to pro_user
        cfg = {"drive_quota_project": "sample-gcp-project-1", "drive_quota_projects": {"free_user": "sample-gcp-project-1"}}
        self.assertEqual(cli_main.resolve_quota_project_for_account(cfg, "free_user"), "sample-gcp-project-1")
        self.assertIsNone(cli_main.resolve_quota_project_for_account(cfg, "pro_user"))

    def test_ensure_runtime_refuses_to_kill_foreign_session(self) -> None:
        from colab_launcher import ColabLauncher, ColabLauncherError

        launcher = object.__new__(ColabLauncher)
        launcher.bridge_dir = TOOL_ROOT.parent / "colab-bridge"
        launcher.venv_python = Path(sys.executable)

        active_asr = [
            {"account": "pro_user", "session_name": "asr-task", "hardware": "T4", "managed": True, "endpoint": "ep-asr"}
        ]
        with patch.object(launcher, "list_runtimes", return_value={"runtimes": active_asr}), \
             patch.object(launcher, "_call_bridge") as mock_rpc:
            with self.assertRaises(ColabLauncherError) as ctx:
                launcher.ensure_runtime(account="pro_user", gpu="L4", session_name="cvr-render", force_replace=False)
            self.assertEqual(ctx.exception.code, "RUNTIME_CONFLICT")
            self.assertIn("asr-task", str(ctx.exception))
            mock_rpc.assert_not_called()

        # Only when force_replace=True may it stop and replace
        with patch.object(launcher, "list_runtimes", return_value={"runtimes": active_asr}), \
             patch.object(launcher, "_call_bridge", side_effect=[
                 {"ok": True},
                 {"session_name": "cvr-render", "hardware": "L4", "endpoint": "ep-new"},
             ]) as mock_rpc:
            rt = launcher.ensure_runtime(account="pro_user", gpu="L4", session_name="cvr-render", force_replace=True)
            self.assertEqual(rt["endpoint"], "ep-new")
            self.assertEqual(mock_rpc.call_args_list[0].args[0], "stop_runtime")

        # Only reuse cvr-* sessions, never asr-task even if hardware matches
        with patch.object(launcher, "list_runtimes", return_value={"runtimes": active_asr}):
            with self.assertRaises(ColabLauncherError):
                launcher.ensure_runtime(account="pro_user", gpu="T4", session_name="cvr-render", force_replace=False)

    def test_cost_aware_account_selection_and_self_destruct_defaults(self) -> None:
        import main as cli_main

        launcher = MagicMock()
        launcher.list_accounts.return_value = {
            "accounts": [
                {"account": "free_user", "tier": "free", "ccu_balance": 0.0, "cooldowns": {}},
                {"account": "pro_user", "tier": "pro", "ccu_balance": 199.5, "cooldowns": {}},
            ]
        }
        launcher.ensure_runtime.side_effect = lambda **kw: {
            "reused": False,
            "session_name": kw["session_name"],
            "hardware": kw.get("gpu") or "CPU",
            "endpoint": "ep-test",
        }

        alloc_t4 = cli_main.allocate_runtime_with_fallback(
            launcher,
            requested_gpu="T4",
            upscale_mode="none",
            explicit_account=None,
            default_account="free_user",
        )
        self.assertEqual((alloc_t4["account"], alloc_t4["tier"]), ("free_user", "free"))

        alloc_l4 = cli_main.allocate_runtime_with_fallback(
            launcher,
            requested_gpu="L4",
            upscale_mode="none",
            explicit_account=None,
            default_account="free_user",
        )
        self.assertEqual((alloc_l4["account"], alloc_l4["tier"]), ("pro_user", "pro"))

        self.assertTrue(cli_main.resolve_self_destruct(tier="pro", explicit_flag=None))
        self.assertFalse(cli_main.resolve_self_destruct(tier="free", explicit_flag=None))
        self.assertFalse(cli_main.resolve_self_destruct(tier="pro", explicit_flag=False))
        self.assertTrue(cli_main.resolve_self_destruct(tier="free", explicit_flag=True))

    def test_remote_self_unassign_and_strip_ansi(self) -> None:
        import worker_bootstrap

        creds = MagicMock()
        creds.valid = True
        creds.token = "tok-pro"
        creds.refresh_token = "ref-pro"

        get_resp = MagicMock(status_code=200, text=")]}'\n{\"token\": \"xsrf-999\"}")
        post_resp = MagicMock(status_code=200, text="")

        with patch("requests.get", return_value=get_resp) as m_get, \
             patch("requests.post", return_value=post_resp) as m_post:
            ok = worker_bootstrap.remote_self_unassign(creds, "gpu-l4-ep-123")
            self.assertTrue(ok)
            self.assertIn("/tun/m/unassign/gpu-l4-ep-123", m_get.call_args.args[0])
            self.assertEqual(m_post.call_args.kwargs["headers"]["X-Goog-Colab-Token"], "xsrf-999")
            self.assertEqual(m_post.call_args.kwargs["headers"]["Authorization"], "Bearer tok-pro")

        dirty = "\x1b[32mOK\x1b[0m\r10%|\r100%| done\nline2"
        cleaned = worker_bootstrap.strip_ansi(dirty)
        self.assertNotIn("\x1b", cleaned)
        self.assertIn("OK", cleaned)
        self.assertIn("line2", cleaned)


class TestV12ResilienceAndEta(unittest.TestCase):
    def test_gpu_normalization_and_three_tier_cpu_fallback(self) -> None:
        import colab_launcher
        import main as cli_main

        for raw in (None, "", "none", "NONE", "cpu", "CPU", "null", " NULL "):
            self.assertEqual(colab_launcher.normalize_gpu_option(raw), "CPU")
        self.assertEqual(colab_launcher.normalize_gpu_option("t4"), "T4")
        self.assertEqual(colab_launcher.normalize_gpu_option(" l4 "), "L4")

        # Case 1: Explicit Free account hits live 503 on T4 -> auto-downgrades to Free CPU (cvr-cpu + libx264)
        launcher = MagicMock()
        launcher.list_accounts.return_value = {
            "accounts": [
                {"account": "free_user", "tier": "free", "ccu_balance": 0.0, "cooldowns": {}},
                {"account": "pro_user", "tier": "pro", "ccu_balance": 199.5, "cooldowns": {}},
            ]
        }

        def _ensure_explicit_503(*, account: str, gpu: str | None, session_name: str, force_replace: bool):
            if gpu == "T4":
                raise colab_launcher.ColabLauncherError(
                    "HTTP 503: Service Unavailable",
                    code="COLAB_API_ERROR",
                    details={"account": account, "status_code": 503},
                )
            return {"reused": False, "session_name": session_name, "hardware": "CPU", "endpoint": "ep-cpu-1"}

        launcher.ensure_runtime.side_effect = _ensure_explicit_503
        alloc = cli_main.allocate_runtime_with_fallback(
            launcher,
            requested_gpu="T4",
            upscale_mode="none",
            explicit_account="free_user",
            default_account="free_user",
            low_ccu_threshold=15.0,
            force_replace=False,
            allow_cpu_fallback=True,
            explicit_self_destruct=None,
            preferred_encoder=None,
        )
        self.assertEqual(alloc["account"], "free_user")
        self.assertEqual(alloc["gpu"], "CPU")
        self.assertEqual(alloc["session_name"], "cvr-cpu")
        self.assertEqual(alloc["preferred_encoder"], "libx264")
        self.assertFalse(alloc["self_destruct"])
        self.assertTrue(alloc["fallback_used"])
        self.assertIn("CPU", alloc["fallback_reason"])

        # Case 2: Auto routing (no --account): Free T4 hits 503, Pro has foreign asr-task (RUNTIME_CONFLICT) ->
        # must skip Pro without killing asr-task and fall back to Free CPU!
        calls = []

        def _ensure_auto_skip_conflict(*, account: str, gpu: str | None, session_name: str, force_replace: bool):
            calls.append((account, gpu, session_name))
            if account == "free_user" and gpu == "T4":
                raise colab_launcher.ColabLauncherError("503", code="COLAB_API_ERROR", details={"status_code": 503})
            if account == "pro_user":
                raise colab_launcher.ColabLauncherError("active asr-task", code="RUNTIME_CONFLICT")
            return {"reused": False, "session_name": session_name, "hardware": "CPU", "endpoint": "ep-cpu-2"}

        launcher.ensure_runtime.side_effect = _ensure_auto_skip_conflict
        alloc2 = cli_main.allocate_runtime_with_fallback(
            launcher,
            requested_gpu="T4",
            upscale_mode="none",
            explicit_account=None,
            default_account="free_user",
            low_ccu_threshold=15.0,
            force_replace=False,
            allow_cpu_fallback=True,
            explicit_self_destruct=None,
            preferred_encoder=None,
        )
        self.assertEqual(alloc2["account"], "free_user")
        self.assertEqual(alloc2["gpu"], "CPU")
        self.assertEqual(alloc2["session_name"], "cvr-cpu")
        self.assertTrue(alloc2["fallback_used"])
        self.assertEqual(calls, [
            ("free_user", "T4", "cvr-render"),
            ("pro_user", "T4", "cvr-render"),
            ("free_user", None, "cvr-cpu"),
        ])

        # Case 3: Upscale enabled + no Pro + Free T4 in 503 -> must refuse CPU fallback!
        launcher.list_accounts.return_value = {
            "accounts": [
                {"account": "free_user", "tier": "free", "ccu_balance": 0.0, "cooldowns": {}},
            ]
        }
        launcher.ensure_runtime.side_effect = colab_launcher.ColabLauncherError(
            "HTTP 503", code="COLAB_API_ERROR", details={"status_code": 503}
        )
        with self.assertRaises(colab_launcher.ColabLauncherError) as ctx:
            cli_main.allocate_runtime_with_fallback(
                launcher,
                requested_gpu="T4",
                upscale_mode="realesrgan",
                explicit_account=None,
                default_account="free_user",
                low_ccu_threshold=15.0,
                force_replace=False,
                allow_cpu_fallback=True,
                explicit_self_destruct=None,
                preferred_encoder=None,
            )
        self.assertEqual(ctx.exception.code, "GPU_UNAVAILABLE_FOR_UPSCALE")

        # Case 4: Primary account already has foreign RUNTIME_CONFLICT -> never silently downgrade to CPU
        launcher.ensure_runtime.side_effect = colab_launcher.ColabLauncherError(
            "foreign session active", code="RUNTIME_CONFLICT"
        )
        with self.assertRaises(colab_launcher.ColabLauncherError) as ctx2:
            cli_main.allocate_runtime_with_fallback(
                launcher,
                requested_gpu="T4",
                upscale_mode="none",
                explicit_account="free_user",
                default_account="free_user",
                low_ccu_threshold=15.0,
                force_replace=False,
                allow_cpu_fallback=True,
                explicit_self_destruct=None,
                preferred_encoder=None,
            )
        self.assertEqual(ctx2.exception.code, "RUNTIME_CONFLICT")

    def test_worker_log_noise_suppression_configured(self) -> None:
        import logging
        import worker_bootstrap

        worker_bootstrap.configure_quiet_third_party_loggers()
        for name in ("urllib3", "requests", "PIL", "googleapiclient", "google.auth.transport"):
            self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING)


class TestV20KernelAndDesktopStudio(unittest.TestCase):
    def test_transport_error_detection_and_colab_cli_version_probe(self) -> None:
        import colab_launcher

        self.assertTrue(colab_launcher.is_transport_error("SSLEOFError: EOF occurred in violation of protocol"))
        self.assertTrue(colab_launcher.is_transport_error("ProxyError: remote end closed connection"))
        self.assertFalse(colab_launcher.is_transport_error("HTTP 412 Too many assignments"))

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / ".venv" / "Lib" / "site-packages" / "google_colab_cli-0.7.9.dist-info"
            sp.mkdir(parents=True)
            info_old = colab_launcher.detect_colab_cli_info(Path(td))
            self.assertEqual(info_old["colab_cli_version"], "0.7.9")
            self.assertTrue(info_old["colab_cli_outdated"])

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / ".venv" / "Lib" / "site-packages" / "google_colab_cli-0.8.2.dist-info"
            sp.mkdir(parents=True)
            info_ok = colab_launcher.detect_colab_cli_info(Path(td))
            self.assertEqual(info_ok["colab_cli_version"], "0.8.2")
            self.assertFalse(info_ok["colab_cli_outdated"])

    def test_wav2lip_blocks_cpu_fallback_and_passes_wait_timeout(self) -> None:
        import colab_launcher
        import main as cli_main

        launcher = MagicMock()
        launcher.list_accounts.return_value = {
            "accounts": [{"account": "free_user", "tier": "free", "ccu_balance": 0.0, "cooldowns": {}}]
        }
        seen_kwargs = []

        def _fail_503(**kwargs):
            seen_kwargs.append(kwargs)
            raise colab_launcher.ColabLauncherError("NO_RUNTIMES", code="NO_RUNTIMES")

        launcher.ensure_runtime.side_effect = _fail_503
        with self.assertRaises(colab_launcher.ColabLauncherError) as ctx:
            cli_main.allocate_runtime_with_fallback(
                launcher,
                requested_gpu="T4",
                upscale_mode="none",
                lipsync_mode="wav2lip",
                explicit_account=None,
                default_account="free_user",
                allow_cpu_fallback=True,
                wait_timeout_sec=300,
            )
        self.assertEqual(ctx.exception.code, "GPU_UNAVAILABLE_FOR_AI_ENHANCE")
        self.assertEqual(len(seen_kwargs), 1)
        self.assertEqual(seen_kwargs[0].get("wait_timeout_sec"), 300)

    def test_drive_preflight_three_state_guidance(self) -> None:
        creds = MagicMock()
        creds.valid = True
        creds.token = "tok-1"
        creds.refresh_token = "ref-1"

        # 1. No active project -> CREATE_GCP_PROJECT
        r_empty = MagicMock(status_code=200)
        r_empty.json.return_value = {"projects": []}
        with patch("drive_client.requests.get", return_value=r_empty):
            with self.assertRaises(drive_client.DriveClientError) as ctx1:
                drive_client.resolve_and_enable_drive_quota_project(creds, account="free_u")
            self.assertEqual(ctx1.exception.code, "CREATE_GCP_PROJECT")
            self.assertEqual(ctx1.exception.action_required["code"], "CREATE_GCP_PROJECT")

        # 2. TOS not accepted -> ACCEPT_GCP_TOS
        r_disabled = MagicMock(status_code=200)
        r_disabled.json.return_value = {"state": "DISABLED"}
        r_tos = MagicMock(status_code=403, text="UREQ_TOS_NOT_ACCEPTED terms/universal")
        with patch("drive_client.requests.get", return_value=r_disabled), \
             patch("drive_client.requests.post", return_value=r_tos):
            with self.assertRaises(drive_client.DriveClientError) as ctx2:
                drive_client.resolve_and_enable_drive_quota_project(creds, preferred_project_id="proj-1", account="pro_u")
            self.assertEqual(ctx2.exception.code, "ACCEPT_GCP_TOS")
            self.assertIn("terms/universal", ctx2.exception.action_required["url"])

    def test_desktop_shell_build_id_run_gui_vbs_ascii_and_fastapi_routes(self) -> None:
        from fastapi.testclient import TestClient
        import desktop_shell
        import gui_server

        # Pure ASCII no-BOM check on run-gui.vbs
        vbs_path = TOOL_ROOT / "run-gui.vbs"
        self.assertTrue(vbs_path.exists())
        vbs_bytes = vbs_path.read_bytes()
        self.assertFalse(vbs_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(b < 128 for b in vbs_bytes), "run-gui.vbs must be pure ASCII")

        # compute_disk_build_id watches .js as well as .py
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            js_f = root / "app.js"
            js_f.write_text("console.log(1);", encoding="utf-8")
            b1 = desktop_shell.compute_disk_build_id(root)
            js_f.write_text("console.log(12345);", encoding="utf-8")
            b2 = desktop_shell.compute_disk_build_id(root)
            self.assertNotEqual(b1, b2)

        # FastAPI studio routes contract
        fake_launcher = MagicMock()
        fake_launcher.list_accounts.return_value = {
            "accounts": [
                {"account": "free_user", "tier": "free", "ccu_balance": 0.0},
                {"account": "pro_user", "tier": "pro", "ccu_balance": 199.5},
            ]
        }
        fake_launcher.list_runtimes.return_value = {"runtimes": []}
        fake_launcher.stop_all_runtimes.return_value = {"ok": True, "accounts": []}

        with patch("main.load_tool_config", return_value={"locked_drive_prefixes": {"pro_user": ["colab", "cloud-video-render"]}}):
            app = gui_server.create_app(launcher_override=fake_launcher)
        client = TestClient(app)

        h = client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()["app"], "cloud-video-render")
        self.assertIn("buildStale", h.json())

        with patch("main.load_tool_config", return_value={"locked_drive_prefixes": {"pro_user": ["colab", "cloud-video-render"]}}):
            boot = client.get("/api/bootstrap")
        self.assertEqual(boot.status_code, 200)
        bdata = boot.json()
        self.assertEqual(len(bdata["presets"]), 3)
        self.assertEqual(len(bdata["accounts"]), 2)
        deancyl_acc = next(a for a in bdata["accounts"] if a["account"] == "pro_user")
        self.assertEqual(deancyl_acc["drive_root_path"], "colab/cloud-video-render")

        stop_r = client.post("/api/runtimes/stop-all")
        self.assertEqual(stop_r.status_code, 200)
        self.assertTrue(stop_r.json()["ok"])

        logs_r = client.get("/api/logs?since=0")
        self.assertEqual(logs_r.status_code, 200)
        self.assertGreaterEqual(logs_r.json()["last_seq"], 1)

    def test_persistent_bridge_worker_ping_and_crash_recovery(self) -> None:
        import colab_launcher

        bridge_dir = TOOL_ROOT.parent / "colab-bridge"
        if not (bridge_dir / ".venv" / "Scripts" / "python.exe").exists():
            self.skipTest("colab-bridge .venv not present in standalone test environment")

        launcher = colab_launcher.ColabLauncher(bridge_dir)
        try:
            res1 = launcher._call_bridge("ping", {}, timeout=20.0)
            self.assertEqual(res1, {"pong": True})
            self.assertIsNotNone(launcher._worker)
            # Simulate abrupt subprocess crash -> must auto-recycle and succeed on next call
            launcher._worker._proc.kill()
            launcher._worker._proc.wait(timeout=5)
            res2 = launcher._call_bridge("ping", {}, timeout=20.0)
            self.assertEqual(res2, {"pong": True})
        finally:
            launcher.close()

    def test_job_id_traversal_blocked_and_gui_runtime_info_roundtrip(self) -> None:
        from fastapi.testclient import TestClient
        import desktop_shell
        import gui_server
        import main as cli_main

        self.assertEqual(cli_main.validate_job_id("cvr-20261218-120000-ab12cd"), "cvr-20261218-120000-ab12cd")
        for bad in ("../config", "..\\..\\secret", "evil/job", "not-cvr-123"):
            with self.assertRaises(ValueError):
                cli_main.validate_job_id(bad)

        fake_launcher = MagicMock()
        app = gui_server.create_app(launcher_override=fake_launcher)
        client = TestClient(app)

        r1 = client.post("/api/jobs/..%2F..%2Fconfig/open-output")
        self.assertIn(r1.status_code, (400, 404))
        r1b = client.post("/api/jobs/..config/open-output")
        self.assertEqual(r1b.status_code, 400)
        r2 = client.get("/api/jobs/bad_id/status")
        self.assertEqual(r2.status_code, 400)

        with tempfile.TemporaryDirectory() as td:
            ddir = Path(td)
            desktop_shell.write_gui_runtime_info(ddir, port=18816, url="http://127.0.0.1:18816")
            info = desktop_shell.read_gui_runtime_info(ddir)
            self.assertEqual(info["port"], 18816)
            self.assertEqual(info["url"], "http://127.0.0.1:18816")
            desktop_shell.clear_gui_runtime_info(ddir, only_pid=os.getpid())
            self.assertEqual(desktop_shell.read_gui_runtime_info(ddir), {})

    def test_submit_409_conflict_auto_clears_and_drive_preflight_route(self) -> None:
        from fastapi.testclient import TestClient
        import gui_server

        fake_launcher = MagicMock()
        app = gui_server.create_app(launcher_override=fake_launcher)
        client = TestClient(app)

        # Case 1: Active running job stays running -> HTTP 409 ACTIVE_JOB_CONFLICT
        running_rec = {"job_id": "cvr-20261218-000001-aaaaaa", "status": "running"}
        with patch.object(gui_server, "_list_local_jobs", return_value=[running_rec]), \
             patch.object(gui_server, "_sync_single_job_from_drive", return_value=running_rec):
            r409 = client.post("/api/jobs/submit", json={"manifest": "dummy.json"})
            self.assertEqual(r409.status_code, 409)
            self.assertEqual(r409.json()["code"], "ACTIVE_JOB_CONFLICT")

        # Case 2: Drive preflight returns structured 3-state action_required
        err = drive_client.DriveClientError(
            "TOS required",
            code="ACCEPT_GCP_TOS",
            status_code=403,
            action_required={"code": "ACCEPT_GCP_TOS", "url": "https://console.developers.google.com/terms/universal"},
        )
        with patch.object(gui_server, "load_credentials_from_file", return_value=MagicMock()), \
             patch.object(gui_server, "resolve_and_enable_drive_quota_project", side_effect=err):
            rp = client.post("/api/drive/preflight", json={"account": "demo_acc"})
            self.assertEqual(rp.status_code, 200)
            pdata = rp.json()
            self.assertFalse(pdata["ok"])
            self.assertEqual(pdata["action_required"]["code"], "ACCEPT_GCP_TOS")

    def test_isolated_wait_for_gpu_and_upload_bytes_clean_cwd(self) -> None:
        import colab_launcher

        launcher = object.__new__(colab_launcher.ColabLauncher)
        launcher.bridge_dir = TOOL_ROOT.parent / "colab-bridge"
        launcher.venv_python = Path(sys.executable)
        seen_isolated = []

        def _fake_call(action, params=None, timeout=180.0, *, isolated=False):
            seen_isolated.append((action, isolated))
            return {"session_name": "cvr-render", "hardware": "T4", "endpoint": "ep-1"}

        with patch.object(launcher, "list_runtimes", return_value={"runtimes": []}), \
             patch.object(launcher, "_call_bridge", side_effect=_fake_call):
            launcher.ensure_runtime(account="acc1", gpu="T4", wait_timeout_sec=300)
            launcher.ensure_runtime(account="acc1", gpu="T4", wait_timeout_sec=0)
        self.assertEqual(seen_isolated, [("create_runtime", True), ("create_runtime", False)])

        creds = MagicMock(valid=True, token="tok", refresh_token="ref")
        dc = drive_client.DriveClient(creds, quota_project_id="p1")
        with tempfile.TemporaryDirectory() as td:
            old_cwd = os.getcwd()
            os.chdir(td)
            try:
                seen_paths = []
                with patch.object(dc, "upload_file_resumable", side_effect=lambda p, *a, **kw: (seen_paths.append(Path(p)), {"id": "f1"})[1]):
                    res = dc.upload_bytes_resumable(b'{"ok":true}', "status.json", parent_id="dir1")
                self.assertEqual(res["id"], "f1")
                self.assertEqual(list(Path(td).iterdir()), [])
                self.assertFalse(seen_paths[0].exists())
            finally:
                os.chdir(old_cwd)

    def test_submit_job_detached_stops_newly_allocated_runtime_on_failure(self) -> None:
        import main as cli_main

        fake_launcher = MagicMock()
        alloc_new = {
            "account": "acc_pro",
            "tier": "pro",
            "requested_gpu": "L4",
            "gpu": "L4",
            "fallback_used": False,
            "fallback_reason": None,
            "session_name": "cvr-render",
            "runtime_endpoint": "ep-pro-1",
            "runtime_reused": False,
            "self_destruct": True,
            "preferred_encoder": "h264_nvenc",
        }
        with patch.object(cli_main, "allocate_runtime_with_fallback", return_value=alloc_new), \
             patch.object(cli_main, "load_credentials_from_file", return_value=MagicMock()), \
             patch.object(cli_main, "resolve_and_enable_drive_quota_project", side_effect=RuntimeError("drive boom")):
            with self.assertRaisesRegex(RuntimeError, "drive boom"):
                cli_main.submit_job_detached(
                    {"default_colab_account": "acc_pro"},
                    manifest="dummy.json",
                    explicit_account="acc_pro",
                    gpu="L4",
                    upscale="none",
                    lipsync="2d",
                    reuse_bundle=None,
                    preferred_encoder=None,
                    force_replace=False,
                    explicit_self_destruct=True,
                    launcher_override=fake_launcher,
                )
        fake_launcher.stop_runtime.assert_called_once_with(account="acc_pro", session_name="cvr-render")

        # Reused runtime must NOT be stopped on submission failure
        fake_launcher.reset_mock()
        alloc_reused = {**alloc_new, "runtime_reused": True}
        with patch.object(cli_main, "allocate_runtime_with_fallback", return_value=alloc_reused), \
             patch.object(cli_main, "load_credentials_from_file", return_value=MagicMock()), \
             patch.object(cli_main, "resolve_and_enable_drive_quota_project", side_effect=RuntimeError("drive boom 2")):
            with self.assertRaisesRegex(RuntimeError, "drive boom 2"):
                cli_main.submit_job_detached(
                    {"default_colab_account": "acc_pro"},
                    manifest="dummy.json",
                    explicit_account="acc_pro",
                    gpu="L4",
                    upscale="none",
                    lipsync="2d",
                    reuse_bundle=None,
                    preferred_encoder=None,
                    force_replace=False,
                    explicit_self_destruct=True,
                    launcher_override=fake_launcher,
                )
        fake_launcher.stop_runtime.assert_not_called()

    def test_packager_rejects_missing_master_audio_without_hardcoded_user_path(self) -> None:
        src_text = (SRC_DIR / "packager.py").read_text(encoding="utf-8-sig")
        self.assertNotIn("C:\\Users\\sample_user", src_text)
        self.assertNotIn("uploaded_media_1795766775994", src_text)
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"CVR_MASTER_AUDIO": ""}, clear=False):
                with self.assertRaises(packager.PackagerError) as ctx:
                    packager.generate_v14_beta2_manifest(Path(td), Path(td) / "out.json")
            self.assertIn("master_audio_path", str(ctx.exception).lower())

    def test_worker_upload_list_includes_split_modules(self) -> None:
        main_src = (SRC_DIR / "main.py").read_text(encoding="utf-8-sig")
        self.assertIn('"audio_viseme.py"', main_src)
        self.assertTrue((WORKER_DIR / "audio_viseme.py").is_file())


if __name__ == "__main__":
    unittest.main()
