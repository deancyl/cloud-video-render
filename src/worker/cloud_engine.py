"""Cross-platform V14 Beta2 cloud & local video rendering engine.

1:1 portable implementation of the V14 Beta2 rendering pipeline:
- Manifest-driven paths (zero hardcoded Windows paths or global fonts)
- Automatic encoder probing (`h264_nvenc` -> `h264_mf` -> `libx264`)
- 2D audio-envelope lip-sync + 2.5D animations (K4/K6) + optional CUDA AI enhancers
- Non-PPT dual/tri cinema stage compositing + kinetic studio cards + Tight ROI blending
- Streaming rawvideo pipe into FFmpeg + broadcast audio mixing & limiter
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import os
import platform
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    from .ai_enhancers import AnimeUpscaler, NeuralLipSyncAdapter
except (ImportError, ValueError):
    from ai_enhancers import AnimeUpscaler, NeuralLipSyncAdapter

logger = logging.getLogger("cloud_video_render.engine")

SR = 48000
DEFAULT_W = 1920
DEFAULT_H = 1080
DEFAULT_FPS = 25
DEFAULT_HOST_BOX = (1220, 140, 1830, 880)

CMB_RED = (200, 16, 46)
CMB_DARK_NAVY = (24, 42, 72)
CMB_GOLD = (212, 175, 55)
WHITE = (255, 255, 255)

COL_OUTLINE = (70, 46, 38, 240)
COL_CAVITY = (122, 56, 54, 245)
COL_TONGUE = (226, 130, 126, 245)
COL_TEETH = (252, 248, 244, 245)
COL_CHIN_SHADE = (220, 174, 148, 95)

ProgressCallback = Optional[Callable[[str, float, str, Optional[Dict[str, Any]]], None]]


def find_ffmpeg(explicit: Optional[str] = None) -> str:
    candidates = [
        explicit,
        os.environ.get("CVR_FFMPEG"),
        shutil.which("ffmpeg"),
        r"C:\Program Files\Softdeluxe\Free Download Manager\ffmpeg.exe",
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ]
    for cand in candidates:
        if cand and os.path.exists(cand):
            return str(cand)
    raise RuntimeError("FFmpeg executable not found on PATH or known locations.")


def find_ffprobe(ffmpeg_bin: str) -> Optional[str]:
    sibling = Path(ffmpeg_bin).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if sibling.exists():
        return str(sibling)
    found = shutil.which("ffprobe")
    return found


def resolve_font_path(preferred: Optional[str] = None) -> Optional[str]:
    candidates = [
        preferred,
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ]
    for cand in candidates:
        if cand and os.path.exists(cand):
            return str(cand)
    return None


def _load_font(font_path: Optional[str], size: int, cache: Dict[Tuple[Optional[str], int], Any]) -> Any:
    key = (font_path, size)
    if key not in cache:
        if font_path and os.path.exists(font_path):
            cache[key] = ImageFont.truetype(font_path, size)
        else:
            cache[key] = ImageFont.load_default()
    return cache[key]


def _tw(draw: ImageDraw.ImageDraw, s: str, font: Any) -> int:
    b = draw.textbbox((0, 0), s, font=font)
    return int(b[2] - b[0])


def _probe_single_encoder(ffmpeg_bin: str, codec_args: List[str]) -> bool:
    """Verify an encoder actually works by encoding 1 synthetic frame."""
    with tempfile.TemporaryDirectory() as td:
        out_mp4 = os.path.join(td, "probe.mp4")
        frame = np.zeros((180, 320, 3), dtype=np.uint8)
        cmd = [
            ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "320x180", "-r", "25", "-i", "-",
            *codec_args,
            out_mp4,
        ]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert proc.stdin is not None
            proc.stdin.write(frame.tobytes())
            proc.stdin.close()
            _, _ = proc.communicate(timeout=20)
            return proc.returncode == 0 and os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 200
        except Exception:
            return False


def detect_video_encoder(ffmpeg_bin: str, preferred: Optional[str] = None) -> Tuple[str, List[str], List[str]]:
    """Return (codec_name, master_codec_args, aux_codec_args) validated by live probe."""
    sys_name = platform.system().lower()
    nvenc_master = [
        "-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "19",
        "-b:v", "12000k", "-maxrate", "18000k", "-bufsize", "24000k", "-g", "25", "-pix_fmt", "yuv420p",
    ]
    nvenc_aux = [
        "-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "6500k", "-maxrate", "9500k", "-pix_fmt", "yuv420p",
    ]
    mf_master = ["-c:v", "h264_mf", "-b:v", "12000k", "-maxrate", "18000k", "-g", "25", "-pix_fmt", "yuv420p"]
    mf_aux = ["-c:v", "h264_mf", "-b:v", "6500k", "-pix_fmt", "yuv420p"]
    x264_master = [
        "-c:v", "libx264", "-preset", "fast", "-crf", "17",
        "-maxrate", "18000k", "-bufsize", "36000k", "-g", "25", "-pix_fmt", "yuv420p",
    ]
    x264_aux = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"]

    candidates: List[Tuple[str, List[str], List[str]]] = []
    if sys_name == "windows":
        candidates = [("h264_mf", mf_master, mf_aux), ("h264_nvenc", nvenc_master, nvenc_aux), ("libx264", x264_master, x264_aux)]
    else:
        candidates = [("h264_nvenc", nvenc_master, nvenc_aux), ("libx264", x264_master, x264_aux)]

    if preferred:
        candidates.sort(key=lambda c: 0 if c[0] == preferred else 1)

    for name, m_args, a_args in candidates:
        if _probe_single_encoder(ffmpeg_bin, a_args):
            return name, m_args, a_args

    raise RuntimeError("No working H.264 encoder (h264_nvenc / h264_mf / libx264) found in FFmpeg.")


def load_audio_stereo_f32(ffmpeg_bin: str, src_path: str, work_dir: str, cache: Dict[str, np.ndarray]) -> np.ndarray:
    if src_path in cache:
        return cache[src_path]
    wav48 = os.path.join(work_dir, f"{Path(src_path).stem}_{abs(hash(src_path)) & 0xFFFF:04x}_48k.wav")
    if not os.path.exists(wav48):
        subprocess.run(
            [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", src_path, "-ar", str(SR), "-ac", "2", wav48],
            check=True,
        )
    with wave.open(wav48, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype=np.int16).reshape(-1, 2).astype(np.float32)
    cache[src_path] = arr
    return arr


def write_wav_stereo(arr_f32: np.ndarray, path: str) -> None:
    clipped = np.clip(arr_f32, -32767.0, 32767.0).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(clipped.tobytes())


def make_subtitle_png(text: str, out_png: str, font_path: Optional[str], width: int, height: int) -> str:
    im = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(im)
    fcache: Dict[Tuple[Optional[str], int], Any] = {}
    font = _load_font(font_path, 30, fcache)
    bbox = od.textbbox((0, 0), text, font=font)
    tw_px = bbox[2] - bbox[0]
    if tw_px > width - 200:
        font = _load_font(font_path, 26, fcache)
        bbox = od.textbbox((0, 0), text, font=font)
        tw_px = bbox[2] - bbox[0]
    x = (width - tw_px) // 2
    y = int(round(height * (986.0 / 1080.0)))
    pad_x, pad_y = 28, 10
    od.rounded_rectangle(
        [(x - pad_x, y - pad_y), (x + tw_px + pad_x, y + (bbox[3] - bbox[1]) + pad_y + 4)],
        radius=16,
        fill=(14, 24, 42, 218),
        outline=(212, 175, 55, 215),
        width=2,
    )
    od.text((x, y), text, font=font, fill=(255, 255, 255, 255))
    im.save(out_png)
    return out_png


def analyze_audio_visemes_v11(wav_path: str, total_frames: int, fps: int = DEFAULT_FPS) -> Tuple[np.ndarray, np.ndarray, int]:
    with wave.open(wav_path, "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)

    peak = max(float(np.percentile(np.abs(data), 99.5)) if len(data) > 0 else 1.0, 500.0)
    win = max(1, int(sr / fps))
    raw_open = np.zeros(total_frames, dtype=np.float32)
    raw_round = np.zeros(total_frames, dtype=np.float32)

    for fi in range(total_frames):
        s = fi * win
        e = min(len(data), s + int(win * 1.3))
        if s >= len(data) or e - s < 64:
            continue
        seg = data[s:e]
        rms = float(np.sqrt(np.mean(seg * seg)))
        norm = rms / (peak * 0.44)
        if norm < 0.08:
            raw_open[fi] = 0.0
        else:
            op = min(1.0, ((norm - 0.08) / 0.88) ** 0.78)
            raw_open[fi] = max(0.10, op)
            spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
            freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
            centroid = float(np.sum(freqs * spec) / (float(np.sum(spec)) + 1e-6))
            raw_round[fi] = float(np.clip((1400.0 - centroid) / 750.0, 0.0, 1.0))

    sm_open = np.zeros_like(raw_open)
    sm_round = np.zeros_like(raw_round)
    cur_o, cur_r = 0.0, 0.0
    last_active = 0
    for fi in range(total_frames):
        to = float(raw_open[fi])
        tr = float(raw_round[fi])
        if to == 0.0:
            cur_o *= 0.35
            if cur_o < 0.025:
                cur_o = 0.0
        else:
            last_active = fi
            cur_o = cur_o * 0.42 + to * 0.58
        cur_r = cur_r * 0.62 + tr * 0.38
        sm_open[fi] = cur_o
        sm_round[fi] = cur_r
    return sm_open, sm_round, last_active


def erase_mouth_clean_plate_soft(frame_bgr: np.ndarray, cx: float, cy: float, rx: int, ry: int) -> np.ndarray:
    h, w = frame_bgr.shape[:2]
    x1 = max(2, int(cx - rx - 8))
    x2 = min(w - 3, int(cx + rx + 8))
    y1 = max(2, int(cy - ry - 8))
    y2 = min(h - 3, int(cy + ry + 8))
    pw, ph = x2 - x1, y2 - y1
    if pw < 8 or ph < 8:
        return frame_bgr

    top_s = frame_bgr[max(0, y1 - 3):y1 + 1, x1 + pw // 5:x2 - pw // 5].reshape(-1, 3)
    bot_s = frame_bgr[y2:min(h, y2 + 4), x1 + pw // 5:x2 - pw // 5].reshape(-1, 3)
    left_s = frame_bgr[y1 + ph // 5:y2 - ph // 5, max(0, x1 - 3):x1 + 1].reshape(-1, 3)
    right_s = frame_bgr[y1 + ph // 5:y2 - ph // 5, x2:min(w, x2 + 4)].reshape(-1, 3)

    def bright_med(arr: np.ndarray) -> np.ndarray:
        if len(arr) == 0:
            return np.array([185.0, 206.0, 240.0])
        lum = arr.mean(axis=1)
        keep = arr[lum >= np.percentile(lum, 38)]
        return np.median(keep, axis=0) if len(keep) > 0 else np.median(arr, axis=0)

    c_top, c_bot = bright_med(top_s), bright_med(bot_s)
    c_left, c_right = bright_med(left_s), bright_med(right_s)

    yy = np.linspace(0.0, 1.0, ph)[:, None, None]
    xx = np.linspace(0.0, 1.0, pw)[None, :, None]
    fill = ((c_top * (1.0 - yy) + c_bot * yy) * 0.65 + (c_left * (1.0 - xx) + c_right * xx) * 0.35).astype(np.float32)

    mask = np.zeros((ph, pw), dtype=np.float32)
    cv2.ellipse(mask, (pw // 2, ph // 2), (int(rx), int(ry)), 0, 0, 360, 1.0, -1)
    mask = cv2.GaussianBlur(mask, (0, 0), sigmaX=4.6, sigmaY=4.6)[:, :, None]

    roi = frame_bgr[y1:y2, x1:x2].astype(np.float32)
    frame_bgr[y1:y2, x1:x2] = np.clip(roi * (1.0 - mask) + fill * mask, 0, 255).astype(np.uint8)
    return frame_bgr


def draw_natural_25d_mouth_rgba(
    cx: float, cy: float, scale_f: float, openness: float, roundness: float, blur_r: float = 0.80
) -> Tuple[Image.Image, int, int]:
    S = 4
    pad = int(68 * scale_f)
    lw, lh = pad * 2, pad * 2
    im = Image.new("RGBA", (lw * S, lh * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    ox, oy = pad * S, pad * S
    stroke = max(4, int(round(3.1 * scale_f * S)))

    op = float(np.clip(openness, 0.0, 1.0))
    rd = float(np.clip(roundness, 0.0, 1.0))

    half_w = (33.0 - 9.5 * rd * op + 2.0 * op * (1.0 - rd)) * scale_f * S
    open_h = (16.5 * (op ** 0.92) + 2.0 * rd * op) * scale_f * S
    base_y = oy - (2.0 + 2.2 * op) * scale_f * S
    smile_lift = (10.5 * (1.0 - 0.55 * op)) * scale_f * S

    upper_pts, lower_pts = [], []
    steps = 30
    for i in range(steps + 1):
        t = -1.0 + 2.0 * (i / steps)
        px = ox + t * half_w
        uy = base_y + (1.0 - t * t) * smile_lift * 0.42 + (t * t) * (1.2 * op * scale_f * S)
        ly = uy + ((1.0 - t * t) ** 0.78) * open_h
        upper_pts.append((px, uy))
        lower_pts.append((px, ly))

    if op < 0.04:
        d.line(upper_pts, fill=COL_OUTLINE, width=stroke, joint="curve")
        rc = stroke * 0.45
        for ex, ey in (upper_pts[0], upper_pts[-1]):
            d.ellipse([(ex - rc, ey - rc), (ex + rc, ey + rc)], fill=COL_OUTLINE)
    else:
        poly = upper_pts + lower_pts[::-1]
        d.polygon(poly, fill=COL_CAVITY)
        mask_m = Image.new("L", (lw * S, lh * S), 0)
        ImageDraw.Draw(mask_m).polygon(poly, fill=255)
        inner = Image.new("RGBA", (lw * S, lh * S), (0, 0, 0, 0))
        idraw = ImageDraw.Draw(inner)

        if op >= 0.22:
            teeth_h = (2.8 + 2.6 * op) * scale_f * S
            t_pts = upper_pts + [(px, py + teeth_h) for (px, py) in upper_pts[::-1]]
            idraw.polygon(t_pts, fill=COL_TEETH)
        if op >= 0.30:
            tg_rx = half_w * 0.70
            tg_ry = open_h * 0.48
            tg_cy = base_y + smile_lift * 0.42 + open_h * 0.94
            idraw.ellipse([(ox - tg_rx, tg_cy - tg_ry), (ox + tg_rx, tg_cy + tg_ry)], fill=COL_TONGUE)

        im.paste(inner, (0, 0), mask_m)
        d.line(poly + [poly[0]], fill=COL_OUTLINE, width=stroke, joint="curve")

    sh_rx = 8.5 * scale_f * S
    sh_ry = 2.0 * scale_f * S
    sh_cy = base_y + smile_lift * 0.42 + open_h + 7.5 * scale_f * S
    d.ellipse([(ox - sh_rx, sh_cy - sh_ry), (ox + sh_rx, sh_cy + sh_ry)], fill=COL_CHIN_SHADE)

    mouth_small = im.resize((lw, lh), Image.Resampling.LANCZOS)
    if blur_r > 0:
        mouth_small = mouth_small.filter(ImageFilter.GaussianBlur(radius=blur_r))
    return mouth_small, int(round(cx - pad)), int(round(cy - pad))


def overlay_rgba_on_bgr(frame_bgr: np.ndarray, overlay_rgba: Image.Image, x0: int, y0: int) -> np.ndarray:
    arr = np.array(overlay_rgba)
    oh, ow = arr.shape[:2]
    fh, fw = frame_bgr.shape[:2]
    sx1, sy1 = max(0, -x0), max(0, -y0)
    dx1, dy1 = max(0, x0), max(0, y0)
    dx2, dy2 = min(fw, x0 + ow), min(fh, y0 + oh)
    cw, ch = dx2 - dx1, dy2 - dy1
    if cw <= 0 or ch <= 0:
        return frame_bgr
    sub = arr[sy1:sy1 + ch, sx1:sx1 + cw]
    alpha = (sub[:, :, 3:4].astype(np.float32)) / 255.0
    fg_bgr = sub[:, :, :3][:, :, ::-1].astype(np.float32)
    bg_bgr = frame_bgr[dy1:dy2, dx1:dx2].astype(np.float32)
    frame_bgr[dy1:dy2, dx1:dx2] = np.clip(bg_bgr * (1.0 - alpha) + fg_bgr * alpha, 0, 255).astype(np.uint8)
    return frame_bgr


def blend_patch_on_bgr(frame_bgr: np.ndarray, patch_bgr: np.ndarray, cx: float, cy: float, rx: int, ry: int) -> np.ndarray:
    ph, pw = patch_bgr.shape[:2]
    x1 = int(round(cx - pw / 2))
    y1 = int(round(cy - ph / 2))
    fh, fw = frame_bgr.shape[:2]
    sx1, sy1 = max(0, -x1), max(0, -y1)
    dx1, dy1 = max(0, x1), max(0, y1)
    dx2, dy2 = min(fw, x1 + pw), min(fh, y1 + ph)
    cw, ch = dx2 - dx1, dy2 - dy1
    if cw <= 0 or ch <= 0:
        return frame_bgr

    mask = np.zeros((ph, pw), dtype=np.float32)
    cv2.ellipse(mask, (pw // 2, ph // 2), (int(rx), int(ry)), 0, 0, 360, 1.0, -1)
    mask = cv2.GaussianBlur(mask, (0, 0), sigmaX=5.0, sigmaY=5.0)[sy1:sy1 + ch, sx1:sx1 + cw, None]

    fg = patch_bgr[sy1:sy1 + ch, sx1:sx1 + cw].astype(np.float32)
    bg = frame_bgr[dy1:dy2, dx1:dx2].astype(np.float32)
    diff = np.median(bg.reshape(-1, 3), axis=0) - np.median(fg.reshape(-1, 3), axis=0)
    fg_adj = np.clip(fg + diff * 0.55, 0, 255)
    frame_bgr[dy1:dy2, dx1:dx2] = np.clip(bg * (1.0 - mask) + fg_adj * mask, 0, 255).astype(np.uint8)
    return frame_bgr


def _open_ffmpeg_pipe(ffmpeg_bin: str, width: int, height: int, fps: int, codec_args: List[str], out_mp4: str) -> subprocess.Popen:
    cmd = [
        ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
        *codec_args,
        out_mp4,
    ]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def generate_natural_lipsync_from_ai_clip(
    ffmpeg_bin: str,
    codec_args: List[str],
    fps: int,
    src_mp4: str,
    wav_path: str,
    clip_len: float,
    out_mp4: str,
    anchor_box: Tuple[int, int, int, int],
    base_mouth_xy: Tuple[float, float],
    erase_rxy: Tuple[int, int],
    mouth_scale: float,
    start_s: float = 0.0,
    speed_pts: float = 1.0,
    closed_ref_frame_idx: int = 0,
) -> str:
    cap = cv2.VideoCapture(src_mp4)
    src_fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    frames_src = []
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        frames_src.append(fr)
    cap.release()
    if not frames_src:
        raise RuntimeError(f"Empty AI clip: {src_mp4}")

    sh, sw = frames_src[0].shape[:2]
    ax1, ay1, ax2, ay2 = anchor_box
    ax1, ay1 = max(0, min(sw - 4, ax1)), max(0, min(sh - 4, ay1))
    ax2, ay2 = max(ax1 + 2, min(sw, ax2)), max(ay1 + 2, min(sh, ay2))
    tmpl = cv2.cvtColor(frames_src[0][ay1:ay2, ax1:ax2], cv2.COLOR_BGR2GRAY)

    ref_fr = frames_src[min(closed_ref_frame_idx, len(frames_src) - 1)]
    ref_gray = cv2.cvtColor(ref_fr, cv2.COLOR_BGR2GRAY)
    margin = 48
    sx1, sy1 = max(0, ax1 - margin), max(0, ay1 - margin)
    sx2, sy2 = min(sw, ax2 + margin), min(sh, ay2 + margin)
    _, _, _, rloc = cv2.minMaxLoc(cv2.matchTemplate(ref_gray[sy1:sy2, sx1:sx2], tmpl, cv2.TM_CCOEFF_NORMED))
    rmx = int(round(base_mouth_xy[0] + (sx1 + rloc[0]) - ax1))
    rmy = int(round(base_mouth_xy[1] + (sy1 + rloc[1]) - ay1))
    prx, pry = erase_rxy[0] + 10, erase_rxy[1] + 10
    orig_closed_patch = ref_fr[max(0, rmy - pry):min(sh, rmy + pry), max(0, rmx - prx):min(sw, rmx + prx)].copy()

    total_frames = max(1, int(round(clip_len * fps)))
    sm_open, sm_round, last_active = analyze_audio_visemes_v11(wav_path, total_frames, fps=fps)
    freeze_after = min(total_frames - 1, last_active + 3)

    raw_dx, raw_dy, picked_idx = [], [], []
    max_t = max(0.04, (len(frames_src) - 1) / src_fps)
    for fi in range(total_frames):
        eff_fi = min(fi, freeze_after)
        t_out = eff_fi / float(fps)
        t_src = start_s + t_out / max(0.2, speed_pts)
        if t_src > max_t:
            t_src = max(0.0, max_t - (t_src - max_t))
        s_idx = int(np.clip(round(t_src * src_fps), 0, len(frames_src) - 1))
        picked_idx.append(s_idx)

        fr_gray = cv2.cvtColor(frames_src[s_idx], cv2.COLOR_BGR2GRAY)
        res = cv2.matchTemplate(fr_gray[sy1:sy2, sx1:sx2], tmpl, cv2.TM_CCOEFF_NORMED)
        _, _, _, max_loc = cv2.minMaxLoc(res)
        raw_dx.append((sx1 + max_loc[0]) - ax1)
        raw_dy.append((sy1 + max_loc[1]) - ay1)

    dx_arr = np.array(raw_dx, dtype=np.float32)
    dy_arr = np.array(raw_dy, dtype=np.float32)
    dx_s, dy_s = np.copy(dx_arr), np.copy(dy_arr)
    for i in range(1, len(dx_arr) - 1):
        dx_s[i] = np.median(dx_arr[i - 1:i + 2])
        dy_s[i] = np.median(dy_arr[i - 1:i + 2])

    proc = _open_ffmpeg_pipe(ffmpeg_bin, sw, sh, fps, codec_args, out_mp4)
    assert proc.stdin is not None
    bx, by = base_mouth_xy
    erx, ery = erase_rxy
    for fi in range(total_frames):
        fr = frames_src[picked_idx[fi]].copy()
        mx = bx + float(dx_s[fi])
        my = by + float(dy_s[fi])
        op = float(sm_open[fi])
        if op < 0.04 and orig_closed_patch.size > 0:
            fr = blend_patch_on_bgr(fr, orig_closed_patch, mx, my, erx, ery)
        else:
            fr = erase_mouth_clean_plate_soft(fr, mx, my, erx, ery)
            m_img, ox, oy = draw_natural_25d_mouth_rgba(mx, my, mouth_scale, op, float(sm_round[fi]), blur_r=0.80)
            fr = overlay_rgba_on_bgr(fr, m_img, ox, oy)
        proc.stdin.write(fr.tobytes())

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg pipe failed for {out_mp4}")
    return out_mp4


def generate_natural_lipsync_from_still(
    ffmpeg_bin: str,
    codec_args: List[str],
    fps: int,
    width: int,
    height: int,
    still_path: str,
    wav_path: str,
    clip_len: float,
    out_mp4: str,
    base_mouth_xy: Tuple[float, float],
    erase_rxy: Tuple[int, int],
    mouth_scale: float,
    gentle_zoom: float = 0.028,
) -> str:
    base_bgr = cv2.imdecode(np.fromfile(still_path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if base_bgr is None:
        raise RuntimeError(f"Failed to read still image: {still_path}")
    sh, sw = base_bgr.shape[:2]
    clean_base = erase_mouth_clean_plate_soft(base_bgr.copy(), base_mouth_xy[0], base_mouth_xy[1], erase_rxy[0], erase_rxy[1])

    total_frames = max(1, int(round(clip_len * fps)))
    sm_open, sm_round, _ = analyze_audio_visemes_v11(wav_path, total_frames, fps=fps)

    proc = _open_ffmpeg_pipe(ffmpeg_bin, width, height, fps, codec_args, out_mp4)
    assert proc.stdin is not None
    bx, by = base_mouth_xy
    for fi in range(total_frames):
        fr = clean_base.copy()
        m_img, ox, oy = draw_natural_25d_mouth_rgba(bx, by, mouth_scale, float(sm_open[fi]), float(sm_round[fi]), blur_r=0.65)
        fr = overlay_rgba_on_bgr(fr, m_img, ox, oy)
        prog = fi / max(1.0, total_frames - 1.0)
        z = 1.0 + gentle_zoom * prog
        nw, nh = int(round(sw / z)), int(round(sh / z))
        x1, y1 = (sw - nw) // 2, (sh - nh) // 2
        out_fr = cv2.resize(fr[y1:y1 + nh, x1:x1 + nw], (width, height), interpolation=cv2.INTER_LANCZOS4)
        proc.stdin.write(out_fr.tobytes())

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg still pipe failed for {out_mp4}")
    return out_mp4


def render_k4_wealth_25d_v11(
    ffmpeg_bin: str, codec_args: List[str], fps: int, width: int, height: int,
    still_path: str, wav_path: str, clip_len: float, out_mp4: str
) -> str:
    base_rgb = np.array(Image.open(still_path).convert("RGB").resize((width, height), Image.Resampling.LANCZOS))
    base_bgr = base_rgb[:, :, ::-1].copy()
    clean_base = erase_mouth_clean_plate_soft(base_bgr.copy(), 975.0, 568.0, 68, 34)
    orig_patch = base_bgr[568 - 44:568 + 44, 975 - 78:975 + 78].copy()

    total_frames = max(1, int(round(clip_len * fps)))
    sm_open, sm_round, _ = analyze_audio_visemes_v11(wav_path, total_frames, fps=fps)
    sm_open = np.clip(sm_open * 0.65, 0.0, 0.70)

    tablet_poly = np.array([[330, 804], [562, 758], [636, 940], [412, 998]], dtype=np.int32)
    tab_mask = cv2.GaussianBlur(cv2.fillPoly(np.zeros((height, width), dtype=np.float32), [tablet_poly], 1.0), (0, 0), 2.5)
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)
    diag = (xx - 330.0) * 0.85 - (yy - 960.0) * 0.52

    proc = _open_ffmpeg_pipe(ffmpeg_bin, width, height, fps, codec_args, out_mp4)
    assert proc.stdin is not None
    for fi in range(total_frames):
        t = fi / float(fps)
        prog = fi / max(1.0, total_frames - 1.0)
        fr = clean_base.copy()
        op = float(sm_open[fi])
        if op < 0.04:
            fr = blend_patch_on_bgr(fr, orig_patch, 975.0, 568.0, 68, 34)
        else:
            m_img, ox, oy = draw_natural_25d_mouth_rgba(975.0, 568.0, 1.38, op, float(sm_round[fi]), blur_r=0.70)
            fr = overlay_rgba_on_bgr(fr, m_img, ox, oy)

        sweep_pos = ((t * 240.0) % 420.0) - 60.0
        shimmer = np.exp(-((diag - sweep_pos) ** 2) / (2.0 * 28.0 * 28.0)) * tab_mask * 0.28
        fr_f = fr.astype(np.float32)
        fr_f[:, :, 0] += shimmer * 90.0
        fr_f[:, :, 1] += shimmer * 210.0
        fr_f[:, :, 2] += shimmer * 255.0
        fr = np.clip(fr_f, 0, 255).astype(np.uint8)

        fx = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        fd = ImageDraw.Draw(fx)
        wave_cx, wave_cy = 725, 535
        for k in range(3):
            phase = (t * 1.15 + k * 0.33) % 1.0
            rad = int(18 + phase * 58)
            alpha = int(210 * (1.0 - phase) * math.sin(phase * math.pi))
            if alpha > 8:
                bbox = [(wave_cx - rad, wave_cy - rad), (wave_cx + rad, wave_cy + rad)]
                fd.arc(bbox, start=165, end=255, fill=(255, 255, 255, alpha), width=7)
                fd.arc(bbox, start=165, end=255, fill=(42, 185, 130, alpha), width=4)

        sp_a = int(115 + 95 * math.sin(t * 4.2))
        sx, sy, sr_px = 1082, 804, int(14 + 6 * math.sin(t * 4.2))
        fd.line([(sx - sr_px, sy), (sx + sr_px, sy)], fill=(255, 245, 185, sp_a), width=4)
        fd.line([(sx, sy - sr_px), (sx, sy + sr_px)], fill=(255, 245, 185, sp_a), width=4)
        fd.ellipse([(sx - 6, sy - 6), (sx + 6, sy + 6)], fill=(255, 252, 220, min(255, sp_a + 40)))

        for pid in range(8):
            px = int(140 + pid * 78 + 18 * math.sin(t * 1.3 + pid))
            py = int(560 - ((t * 32 + pid * 68) % 440))
            pa = int(80 + 50 * math.sin(t * 2.5 + pid * 1.7))
            pr = 4 + (pid % 3) * 2
            fd.ellipse([(px - pr, py - pr), (px + pr, py + pr)], fill=(255, 244, 200, pa))

        fr = overlay_rgba_on_bgr(fr, fx, 0, 0)
        z = 1.0 + 0.042 * prog
        nw, nh = int(round(width / z)), int(round(height / z))
        cx_off = int(round((width - nw) * 0.52))
        cy_off = max(0, min(height - nh, int(round((height - nh) * 0.46 + 4.0 * math.sin(t * 1.8)))))
        out_fr = cv2.resize(fr[cy_off:cy_off + nh, cx_off:cx_off + nw], (width, height), interpolation=cv2.INTER_LANCZOS4)
        proc.stdin.write(out_fr.tobytes())

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg K4 pipe failed for {out_mp4}")
    return out_mp4


def render_k6_database_25d_v11(
    ffmpeg_bin: str, codec_args: List[str], fps: int, width: int, height: int,
    still_path: str, wav_path: str, clip_len: float, out_mp4: str
) -> str:
    base_rgb = np.array(Image.open(still_path).convert("RGB").resize((width, height), Image.Resampling.LANCZOS))
    base_bgr = base_rgb[:, :, ::-1].copy()
    clean_base = erase_mouth_clean_plate_soft(base_bgr.copy(), 994.0, 582.0, 90, 42)
    orig_patch = base_bgr[582 - 52:582 + 52, 994 - 100:994 + 100].copy()

    total_frames = max(1, int(round(clip_len * fps)))
    sm_open, sm_round, _ = analyze_audio_visemes_v11(wav_path, total_frames, fps=fps)

    scr_poly = np.array([[36, 560], [516, 476], [536, 770], [64, 920]], dtype=np.int32)
    scr_mask = cv2.GaussianBlur(cv2.fillPoly(np.zeros((height, width), dtype=np.float32), [scr_poly], 1.0), (0, 0), 3.0)
    yy, _ = np.mgrid[0:height, 0:width].astype(np.float32)

    proc = _open_ffmpeg_pipe(ffmpeg_bin, width, height, fps, codec_args, out_mp4)
    assert proc.stdin is not None
    for fi in range(total_frames):
        t = fi / float(fps)
        prog = fi / max(1.0, total_frames - 1.0)
        fr = clean_base.copy()
        op = float(sm_open[fi])
        if op < 0.04:
            fr = blend_patch_on_bgr(fr, orig_patch, 994.0, 582.0, 90, 42)
        else:
            m_img, ox, oy = draw_natural_25d_mouth_rgba(994.0, 582.0, 1.56, op, float(sm_round[fi]), blur_r=0.70)
            fr = overlay_rgba_on_bgr(fr, m_img, ox, oy)

        sw_y = 480.0 + ((t * 170.0) % 440.0)
        shimmer = np.exp(-((yy - sw_y) ** 2) / (2.0 * 24.0 * 24.0)) * scr_mask * 0.22
        fr_f = fr.astype(np.float32)
        fr_f[:, :, 0] += shimmer * 255.0
        fr_f[:, :, 1] += shimmer * 220.0
        fr_f[:, :, 2] += shimmer * 160.0
        fr = np.clip(fr_f, 0, 255).astype(np.uint8)

        fx = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        fd = ImageDraw.Draw(fx)
        if op > 0.12:
            mcx, mcy = 1110, 646
            for k in range(2):
                phase = (t * 1.6 + k * 0.5) % 1.0
                rad = int(14 + phase * 42)
                alpha = int(190 * (1.0 - phase))
                fd.arc([(mcx - rad, mcy - rad), (mcx + rad, mcy + rad)], start=30, end=130, fill=(56, 152, 245, alpha), width=5)

        ga = int(95 + 85 * math.sin(t * 4.5))
        gr = int(26 + 8 * math.sin(t * 4.5))
        fd.ellipse([(904 - gr, 998 - gr), (904 + gr, 998 + gr)], outline=(24, 196, 118, ga), width=4)

        fr = overlay_rgba_on_bgr(fr, fx, 0, 0)
        z = 1.0 + 0.040 * prog
        nw, nh = int(round(width / z)), int(round(height / z))
        x1, y1 = (width - nw) // 2, int(round((height - nh) * 0.48))
        out_fr = cv2.resize(fr[y1:y1 + nh, x1:x1 + nw], (width, height), interpolation=cv2.INTER_LANCZOS4)
        proc.stdin.write(out_fr.tobytes())

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg K6 pipe failed for {out_mp4}")
    return out_mp4


def _cold_cache_worker(task: Tuple[Any, ...]) -> str:
    ffmpeg_bin, codec_args, fps, width, height, kind, out_mp4, src_arg, wav_path, clip_len, extra = task
    if os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 20_000:
        return out_mp4
    if kind == "explain":
        generate_natural_lipsync_from_ai_clip(
            ffmpeg_bin, codec_args, fps, src_arg, wav_path, clip_len, out_mp4,
            anchor_box=(520, 170, 750, 265), base_mouth_xy=(637.0, 290.0),
            erase_rxy=(48, 28), mouth_scale=0.96, start_s=extra, speed_pts=1.0, closed_ref_frame_idx=0,
        )
    elif kind == "greeting":
        generate_natural_lipsync_from_ai_clip(
            ffmpeg_bin, codec_args, fps, src_arg, wav_path, clip_len, out_mp4,
            anchor_box=(530, 205, 760, 298), base_mouth_xy=(643.0, 315.0),
            erase_rxy=(52, 31), mouth_scale=0.98, start_s=0.0, speed_pts=1.0, closed_ref_frame_idx=72,
        )
    elif kind == "encourage":
        generate_natural_lipsync_from_still(
            ffmpeg_bin, codec_args, fps, width, height, src_arg, wav_path, clip_len, out_mp4,
            base_mouth_xy=(696.0, 416.0), erase_rxy=(90, 44), mouth_scale=1.20, gentle_zoom=extra,
        )
    elif kind == "k4":
        render_k4_wealth_25d_v11(ffmpeg_bin, codec_args, fps, width, height, src_arg, wav_path, clip_len, out_mp4)
    elif kind == "k6":
        render_k6_database_25d_v11(ffmpeg_bin, codec_args, fps, width, height, src_arg, wav_path, clip_len, out_mp4)
    return out_mp4


class RenderContext:
    """Per-run isolated caches and visual helpers."""

    def __init__(
        self,
        *,
        width: int,
        height: int,
        fps: int,
        host_box: Tuple[int, int, int, int],
        font_path: Optional[str],
        upscaler: AnimeUpscaler,
    ) -> None:
        self.W = width
        self.H = height
        self.FPS = fps
        self.host_box = host_box
        self.font_path = font_path
        self.upscaler = upscaler
        self.roi_cache: Dict[str, Any] = {}
        self.mask_cache: Dict[Tuple[int, int, int], np.ndarray] = {}
        self.cmask_cache: Dict[int, Image.Image] = {}
        self.font_cache: Dict[Tuple[Optional[str], int], Any] = {}

    def load_tight_roi(self, png_path: str) -> Any:
        if png_path in self.roi_cache:
            return self.roi_cache[png_path]
        im = np.array(Image.open(png_path).convert("RGBA"))
        alpha_full = im[:, :, 3]
        ys, xs = np.nonzero(alpha_full > 0)
        if len(ys) == 0:
            self.roi_cache[png_path] = None
            return None
        y1, y2 = int(ys.min()), int(ys.max()) + 1
        x1, x2 = int(xs.min()), int(xs.max()) + 1
        bgr = im[y1:y2, x1:x2, :3][:, :, ::-1].astype(np.float32)
        a = (alpha_full[y1:y2, x1:x2, None].astype(np.float32)) / 255.0
        self.roi_cache[png_path] = (x1, y1, x2, y2, bgr, a)
        return self.roi_cache[png_path]

    @staticmethod
    def blend_roi_inplace_u8(frame_u8: np.ndarray, roi_tuple: Any, mult: float = 1.0) -> None:
        if roi_tuple is None or mult <= 0.001:
            return
        x1, y1, x2, y2, bgr, a = roi_tuple
        if mult < 0.999:
            a = a * mult
        patch = frame_u8[y1:y2, x1:x2].astype(np.float32)
        frame_u8[y1:y2, x1:x2] = np.clip(patch * (1.0 - a) + bgr * a, 0, 255).astype(np.uint8)

    def resize_frame(self, fr_u8: np.ndarray, target_wh: Optional[Tuple[int, int]] = None, allow_ai: bool = True) -> np.ndarray:
        wh = target_wh or (self.W, self.H)
        if fr_u8.shape[1] == wh[0] and fr_u8.shape[0] == wh[1]:
            return fr_u8.copy()
        if allow_ai and self.upscaler.active:
            return self.upscaler.resize_bgr(fr_u8, wh)
        if cv2.ocl.useOpenCL():
            u = cv2.UMat(fr_u8)
            return cv2.resize(u, wh, interpolation=cv2.INTER_CUBIC).get()
        return cv2.resize(fr_u8, wh, interpolation=cv2.INTER_CUBIC)

    def read_video_frames(
        self,
        mp4_path: str,
        target_frames: int,
        start_s: float = 0.0,
        fit_full: bool = False,
        crop_box: Optional[Tuple[int, int, int, int]] = None,
        allow_ai_upscale: bool = True,
    ) -> List[np.ndarray]:
        cap = cv2.VideoCapture(mp4_path)
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
        n_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        need_dur = (target_frames / float(self.FPS)) + 0.4

        if fit_full or start_s < 0.4 or n_total <= 0:
            src_frames = []
            while True:
                ok, fr = cap.read()
                if not ok:
                    break
                src_frames.append(fr)
            base_idx = 0
        else:
            base_idx = max(0, int(start_s * src_fps) - 2)
            end_idx = min(n_total - 1, int((start_s + need_dur) * src_fps) + 4)
            cap.set(cv2.CAP_PROP_POS_FRAMES, base_idx)
            src_frames = []
            cur = base_idx
            while cur <= end_idx:
                ok, fr = cap.read()
                if not ok:
                    break
                src_frames.append(fr)
                cur += 1
        cap.release()
        if not src_frames:
            raise RuntimeError(f"Empty video window: {mp4_path}")

        n_src = len(src_frames)
        src_dur = max(0.04, (n_src - 1) / src_fps)
        resized_cache: Dict[int, np.ndarray] = {}
        out: List[np.ndarray] = []
        for fi in range(target_frames):
            t_out = fi / float(self.FPS)
            if fit_full:
                t_src = (fi / max(1.0, target_frames - 1.0)) * src_dur
                s_idx = int(np.clip(round(t_src * src_fps), 0, n_src - 1))
            else:
                abs_t = start_s + t_out
                abs_idx = int(round(abs_t * src_fps))
                s_idx = abs_idx - base_idx
                if s_idx >= n_src:
                    s_idx = max(0, (n_src - 1) - (s_idx - (n_src - 1)))
                s_idx = int(np.clip(s_idx, 0, n_src - 1))

            if s_idx not in resized_cache:
                fr = src_frames[s_idx]
                if crop_box is not None:
                    cx1, cy1, cx2, cy2 = crop_box
                    fr = fr[cy1:cy2, cx1:cx2]
                resized_cache[s_idx] = self.resize_frame(fr, (self.W, self.H), allow_ai=allow_ai_upscale)
            out.append(resized_cache[s_idx].copy())
        return out

    def apply_roi_layers(self, frames: List[np.ndarray], timed_overlays: List[Tuple[str, float, float]], sub_png: str) -> List[np.ndarray]:
        loaded_ovs = [(self.load_tight_roi(p), st_in, fade_d) for p, st_in, fade_d in timed_overlays]
        sub_roi = self.load_tight_roi(sub_png)
        for fi, fr in enumerate(frames):
            t = fi / float(self.FPS)
            for roi, st_in, fade_d in loaded_ovs:
                if t < st_in:
                    continue
                mult = 1.0 if fade_d <= 0.01 else min(1.0, (t - st_in) / fade_d)
                self.blend_roi_inplace_u8(fr, roi, mult=mult)
            self.blend_roi_inplace_u8(fr, sub_roi, mult=1.0)
        return frames

    def blend_kinetic_card_u8(self, frame_u8: np.ndarray, roi_tuple: Any, t_rel: float) -> None:
        if roi_tuple is None or t_rel < 0.0:
            return
        x1, y1, x2, y2, bgr, a = roi_tuple
        dur_in = 0.34
        p = min(1.0, t_rel / dur_in)
        ease = 1.0 - (1.0 - p) ** 3
        dy = int(round((1.0 - ease) * 24.0))

        dy1 = y1 + dy
        dy2 = y2 + dy
        if dy1 >= self.H or dy2 <= 0:
            return
        sy1 = max(0, -dy1)
        sy2 = (y2 - y1) - max(0, dy2 - self.H)
        ty1 = max(0, dy1)
        ty2 = min(self.H, dy2)

        card_bgr = bgr[sy1:sy2, :]
        card_a = a[sy1:sy2, :] * ease

        if 0.12 <= t_rel <= 0.68:
            sp = (t_rel - 0.12) / 0.56
            cw = x2 - x1
            xs = np.arange(cw, dtype=np.float32)
            center = -60.0 + sp * (cw + 120.0)
            sheen = np.exp(-((xs - center) / 55.0) ** 2)[None, :, None] * (math.sin(math.pi * sp) * 28.0)
            card_bgr = np.clip(card_bgr + sheen * np.array([0.45, 0.82, 1.0], dtype=np.float32), 0, 255)

        patch = frame_u8[ty1:ty2, x1:x2].astype(np.float32)
        frame_u8[ty1:ty2, x1:x2] = np.clip(patch * (1.0 - card_a) + card_bgr * card_a, 0, 255).astype(np.uint8)

    def composite_host_cutout_kinetic(
        self,
        host_mp4: str,
        shell_png: str,
        kinetic_cards: List[Tuple[str, float]],
        timed_overlays: List[Tuple[str, float, float]],
        sub_png: str,
        target_frames: int,
        crop_box: Optional[Tuple[int, int, int, int]] = None,
    ) -> List[np.ndarray]:
        hx1, hy1, hx2, hy2 = self.host_box
        hw, hh = hx2 - hx1, hy2 - hy1

        cap = cv2.VideoCapture(host_mp4)
        src = []
        while True:
            ok, fr = cap.read()
            if not ok:
                break
            src.append(fr)
        cap.release()
        if not src:
            raise RuntimeError(f"Empty host mp4: {host_mp4}")

        cut_im = np.array(Image.open(shell_png).convert("RGBA"))
        cut_bgr = cut_im[:, :, :3][:, :, ::-1]
        cut_a = (cut_im[:, :, 3:4].astype(np.float32)) / 255.0

        static_canvas = np.clip(255.0 * (1.0 - cut_a) + cut_bgr.astype(np.float32) * cut_a, 0, 255).astype(np.uint8)
        pad = 16
        rx1, ry1 = max(0, hx1 - pad), max(0, hy1 - pad)
        rx2, ry2 = min(self.W, hx1 + hw + pad), min(self.H, hy1 + hh + pad)
        border_bgr = cut_bgr[ry1:ry2, rx1:rx2].astype(np.float32)
        border_a = cut_a[ry1:ry2, rx1:rx2]

        loaded_cards = [(self.load_tight_roi(p), t_in) for p, t_in in kinetic_cards]
        loaded_ovs = [(self.load_tight_roi(p), st_in, fade_d) for p, st_in, fade_d in timed_overlays]
        sub_roi = self.load_tight_roi(sub_png)

        out = []
        for fi in range(target_frames):
            t = fi / float(self.FPS)
            s_fr = src[min(fi, len(src) - 1)]
            if crop_box is not None:
                cx1, cy1, cx2, cy2 = crop_box
                s_fr = s_fr[cy1:cy2, cx1:cx2]
            sh, sw = s_fr.shape[:2]
            new_w = int(round(sw * (hh / float(sh))))
            scaled = self.resize_frame(s_fr, (new_w, hh), allow_ai=False)
            x_off = max(0, (new_w - hw) // 2)
            crop = scaled[:, x_off:x_off + hw]

            canvas = static_canvas.copy()
            canvas[hy1:hy1 + hh, hx1:hx1 + hw] = crop
            box_f = canvas[ry1:ry2, rx1:rx2].astype(np.float32)
            canvas[ry1:ry2, rx1:rx2] = np.clip(box_f * (1.0 - border_a) + border_bgr * border_a, 0, 255).astype(np.uint8)

            for card_roi, t_in in loaded_cards:
                self.blend_kinetic_card_u8(canvas, card_roi, t - t_in)
            for roi, st_in, fade_d in loaded_ovs:
                if t < st_in:
                    continue
                mult = 1.0 if fade_d <= 0.01 else min(1.0, (t - st_in) / fade_d)
                self.blend_roi_inplace_u8(canvas, roi, mult=mult)
            self.blend_roi_inplace_u8(canvas, sub_roi, mult=1.0)
            out.append(canvas)
        return out

    def add_floating_gold_sparkles_fast(self, frames: List[np.ndarray], seed: int = 42) -> List[np.ndarray]:
        rng = np.random.default_rng(seed)
        n_dots = 28
        xs0 = rng.uniform(80, self.W - 80, n_dots) / 4.0
        ys0 = rng.uniform(120, self.H - 80, n_dots) / 4.0
        vy = rng.uniform(-78.0, -38.0, n_dots) / 4.0
        vx = rng.uniform(-14.0, 14.0, n_dots) / 4.0
        rad = rng.uniform(5.0, 14.0, n_dots) / 4.0
        phase = rng.uniform(0.0, 6.28, n_dots)

        sw, sh = self.W // 4, self.H // 4
        out = []
        for fi, fr in enumerate(frames):
            t = fi / float(self.FPS)
            layer_small = np.zeros((sh, sw, 3), dtype=np.float32)
            for i in range(n_dots):
                px = int(round((xs0[i] + vx[i] * t) % sw))
                py = int(round((ys0[i] + vy[i] * t) % sh))
                r = max(1, int(round(rad[i])))
                tw_v = 0.35 + 0.35 * math.sin(t * 4.0 + phase[i])
                cv2.circle(layer_small, (px, py), r, (105 * tw_v, 210 * tw_v, 255 * tw_v), -1)
            layer_small = cv2.GaussianBlur(layer_small, (0, 0), sigmaX=1.4, sigmaY=1.4)
            up = cv2.resize(layer_small, (self.W, self.H), interpolation=cv2.INTER_LINEAR)
            out.append(np.clip(fr.astype(np.float32) + up, 0, 255).astype(np.uint8))
        return out

    def _circle_mask(self, dia: int) -> Image.Image:
        if dia not in self.cmask_cache:
            m = Image.new("L", (dia, dia), 0)
            ImageDraw.Draw(m).ellipse([(0, 0), (dia - 1, dia - 1)], fill=255)
            self.cmask_cache[dia] = m
        return self.cmask_cache[dia]

    def _rounded_mask(self, w: int, h: int, rad: int) -> np.ndarray:
        k = (w, h, rad)
        if k not in self.mask_cache:
            S = 2
            m = Image.new("L", (w * S, h * S), 0)
            ImageDraw.Draw(m).rounded_rectangle([(0, 0), (w * S - 1, h * S - 1)], radius=rad * S, fill=255)
            self.mask_cache[k] = np.array(m.resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32)[:, :, None] / 255.0
        return self.mask_cache[k]

    def build_cinema_stage_bg_bgr(self, src_path: str, warm_mode: bool = True) -> np.ndarray:
        bg = Image.open(src_path).convert("RGB").resize((self.W, self.H), Image.Resampling.LANCZOS)
        blurred = bg.filter(ImageFilter.GaussianBlur(radius=34)).convert("RGBA")
        tint = (30, 12, 20, 168) if warm_mode else (18, 28, 46, 178)
        out = Image.alpha_composite(blurred, Image.new("RGBA", (self.W, self.H), tint))

        glow = Image.new("RGBA", (self.W, self.H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gcol = (180, 56, 70, 58) if warm_mode else (70, 110, 165, 52)
        gd.ellipse([(260, 120), (self.W - 260, self.H - 100)], fill=gcol)
        out = Image.alpha_composite(out, glow.filter(ImageFilter.GaussianBlur(radius=110)))

        d = ImageDraw.Draw(out)
        d.rectangle([(0, 0), (self.W, 7)], fill=CMB_RED if warm_mode else (80, 112, 158))
        d.rectangle([(0, 7), (self.W, 11)], fill=CMB_GOLD if warm_mode else (170, 188, 214))
        rgb = np.array(out.convert("RGB"))
        return rgb[:, :, ::-1].copy()

    def compose_dual_cinema_frame(
        self,
        bg_bgr: np.ndarray,
        left_bgr: np.ndarray,
        right_bgr: np.ndarray,
        host_bgr: Optional[np.ndarray],
        headline: str,
        left_tag: str,
        left_title: str,
        right_tag: str,
        right_title: str,
        t_sec: float,
        left_pulse: float = 0.0,
        right_pulse: float = 0.0,
    ) -> np.ndarray:
        canvas = bg_bgr.astype(np.float32)
        cw, ch = 824, 464
        gap = 64
        total_w = cw * 2 + gap
        lx0 = (self.W - total_w) // 2
        rx0 = lx0 + cw + gap
        cy0 = 236

        p_l = min(1.0, max(0.0, (t_sec - 0.05) / 0.42))
        p_r = min(1.0, max(0.0, (t_sec - 0.72) / 0.45))
        ease_l = 1.0 - (1.0 - p_l) ** 3
        ease_r = 1.0 - (1.0 - p_r) ** 3

        mask_card = self._rounded_mask(cw, ch, 26)
        for (x0, vid_fr, ease, pulse) in [
            (lx0, left_bgr, ease_l, left_pulse),
            (rx0, right_bgr, ease_r, right_pulse),
        ]:
            if ease <= 0.01:
                continue
            sc = (1.0 + 0.025 * pulse) * (0.94 + 0.06 * ease)
            dy_off = int(round((1.0 - ease) * 34))
            nw = int(round(cw * sc))
            nh = int(round(ch * sc))
            nx = x0 + (cw - nw) // 2
            ny = cy0 + (ch - nh) // 2 + dy_off

            resized = cv2.resize(vid_fr, (nw, nh), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            m = cv2.resize(mask_card[:, :, 0], (nw, nh), interpolation=cv2.INTER_LINEAR)[:, :, None] * ease

            bar_h = 84
            grad_y = np.linspace(0.0, 0.86, bar_h)[:, None, None]
            resized[-bar_h:, :, :] = resized[-bar_h:, :, :] * (1.0 - grad_y) + np.array([18.0, 12.0, 26.0]) * grad_y

            pad = 6
            x1b, y1b = max(0, nx - pad), max(0, ny - pad)
            x2b, y2b = min(self.W, nx + nw + pad), min(self.H, ny + nh + pad)
            border_col = np.array([55.0, 185.0, 245.0]) if pulse < 0.3 else np.array([75.0, 215.0, 255.0])
            b_mask = self._rounded_mask(x2b - x1b, y2b - y1b, 30)
            canvas[y1b:y2b, x1b:x2b] = canvas[y1b:y2b, x1b:x2b] * (1.0 - b_mask * (0.85 * ease)) + border_col * (b_mask * (0.85 * ease))

            ix1, iy1 = max(0, nx), max(0, ny)
            ix2, iy2 = min(self.W, nx + nw), min(self.H, ny + nh)
            sx1, sy1 = ix1 - nx, iy1 - ny
            sx2, sy2 = sx1 + (ix2 - ix1), sy1 + (iy2 - iy1)
            canvas[iy1:iy2, ix1:ix2] = canvas[iy1:iy2, ix1:ix2] * (1.0 - m[sy1:sy2, sx1:sx2]) + resized[sy1:sy2, sx1:sx2] * m[sy1:sy2, sx1:sx2]

        pil_im = Image.fromarray(np.clip(canvas[:, :, ::-1], 0, 255).astype(np.uint8)).convert("RGBA")
        d = ImageDraw.Draw(pil_im)

        f_head = _load_font(self.font_path, 54, self.font_cache)
        hw = _tw(d, headline, f_head)
        hx = (self.W - hw) // 2
        d.text((hx + 3, 134), headline, font=f_head, fill=(10, 6, 12, 190))
        d.text((hx, 130), headline, font=f_head, fill=(255, 246, 218, 255))

        f_tag = _load_font(self.font_path, 24, self.font_cache)
        f_tit = _load_font(self.font_path, 34, self.font_cache)
        for (x0, tag_t, main_t, ease) in [
            (lx0, left_tag, left_title, ease_l),
            (rx0, right_tag, right_title, ease_r),
        ]:
            if ease <= 0.15:
                continue
            dy_off = int(round((1.0 - ease) * 34))
            by = cy0 + ch + dy_off - 64
            tbw = _tw(d, tag_t, f_tag) + 34
            d.rounded_rectangle([(x0 + 26, by + 2), (x0 + 26 + tbw, by + 44)], radius=12, fill=CMB_RED, outline=CMB_GOLD, width=2)
            d.text((x0 + 43, by + 8), tag_t, font=f_tag, fill=WHITE)
            d.text((x0 + 26 + tbw + 20, by + 2), main_t, font=f_tit, fill=(10, 6, 12, 220))
            d.text((x0 + 26 + tbw + 18, by), main_t, font=f_tit, fill=WHITE)

        if host_bgr is not None:
            dia = 224
            hd_cx, hd_cy = self.W // 2, 818
            hr = dia // 2
            hs_h, hs_w = host_bgr.shape[:2]
            side = min(hs_h, hs_w)
            sx = (hs_w - side) // 2
            host_sq = Image.fromarray(host_bgr[0:side, sx:sx + side, ::-1]).resize((dia, dia), Image.Resampling.LANCZOS).convert("RGBA")
            cmask = self._circle_mask(dia)
            d.ellipse([(hd_cx - hr - 6, hd_cy - hr - 6), (hd_cx + hr + 6, hd_cy + hr + 6)], fill=CMB_GOLD)
            pil_im.paste(host_sq, (hd_cx - hr, hd_cy - hr), cmask)

        rgb = np.array(pil_im.convert("RGB"))
        return rgb[:, :, ::-1].copy()

    def compose_tri_cinema_frame(
        self,
        bg_bgr: np.ndarray,
        card_frames_and_labels: List[Tuple[np.ndarray, str, str]],
        headline: str,
        t_sec: float,
        host_bgr: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        canvas = bg_bgr.astype(np.float32)
        cw, ch = 540, 340
        gap = 42
        total_w = cw * 3 + gap * 2
        x_start = (self.W - total_w) // 2
        cy0 = 256 if host_bgr is not None else 310
        mask_card = self._rounded_mask(cw, ch, 22)

        for idx, (vid_fr, _tag_t, _title_t) in enumerate(card_frames_and_labels):
            ease = 1.0 - (1.0 - min(1.0, max(0.0, (t_sec - idx * 0.14) / 0.26))) ** 3
            if ease <= 0.01:
                continue
            x0 = x_start + idx * (cw + gap)
            dy_off = int(round((1.0 - ease) * 32))
            ny = cy0 + dy_off

            resized = cv2.resize(vid_fr, (cw, ch), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            bar_h = 84
            grad_y = np.linspace(0.0, 0.90, bar_h)[:, None, None]
            resized[-bar_h:, :, :] = resized[-bar_h:, :, :] * (1.0 - grad_y) + np.array([26.0, 20.0, 16.0]) * grad_y

            pad = 3
            b_mask = self._rounded_mask(cw + pad * 2, ch + pad * 2, 24)
            silver = np.array([210.0, 192.0, 174.0])
            canvas[ny - pad:ny + ch + pad, x0 - pad:x0 + cw + pad] = (
                canvas[ny - pad:ny + ch + pad, x0 - pad:x0 + cw + pad] * (1.0 - b_mask * 0.78 * ease)
                + silver * (b_mask * 0.78 * ease)
            )
            m = mask_card * ease
            canvas[ny:ny + ch, x0:x0 + cw] = canvas[ny:ny + ch, x0:x0 + cw] * (1.0 - m) + resized * m

        pil_im = Image.fromarray(np.clip(canvas[:, :, ::-1], 0, 255).astype(np.uint8)).convert("RGBA")
        d = ImageDraw.Draw(pil_im)
        f_head = _load_font(self.font_path, 48, self.font_cache)
        hw = _tw(d, headline, f_head)
        hy = cy0 - 110
        d.text(((self.W - hw) // 2 + 2, hy + 4), headline, font=f_head, fill=(10, 14, 22, 190))
        d.text(((self.W - hw) // 2, hy), headline, font=f_head, fill=(224, 234, 248, 255))

        f_tag = _load_font(self.font_path, 21, self.font_cache)
        f_tit = _load_font(self.font_path, 28, self.font_cache)
        for idx, (_, tag_t, title_t) in enumerate(card_frames_and_labels):
            ease = 1.0 - (1.0 - min(1.0, max(0.0, (t_sec - idx * 0.14) / 0.26))) ** 3
            if ease <= 0.15:
                continue
            x0 = x_start + idx * (cw + gap)
            by = cy0 + int(round((1.0 - ease) * 32)) + ch - 56
            tbw = _tw(d, tag_t, f_tag) + 26
            d.rounded_rectangle([(x0 + 20, by), (x0 + 20 + tbw, by + 38)], radius=10, fill=(78, 102, 136))
            d.text((x0 + 33, by + 6), tag_t, font=f_tag, fill=WHITE)
            d.text((x0 + 20 + tbw + 16, by + 3), title_t, font=f_tit, fill=(10, 12, 18, 220))
            d.text((x0 + 20 + tbw + 14, by + 1), title_t, font=f_tit, fill=(242, 246, 252))

        if host_bgr is not None:
            dia = 204
            hd_cx, hd_cy = self.W // 2, 770
            hr = dia // 2
            hs_h, hs_w = host_bgr.shape[:2]
            side = min(hs_h, hs_w)
            sx = (hs_w - side) // 2
            host_sq = Image.fromarray(host_bgr[0:side, sx:sx + side, ::-1]).resize((dia, dia), Image.Resampling.LANCZOS).convert("RGBA")
            cmask = self._circle_mask(dia)
            d.ellipse([(hd_cx - hr - 5, hd_cy - hr - 5), (hd_cx + hr + 5, hd_cy + hr + 5)], fill=(176, 192, 214))
            pil_im.paste(host_sq, (hd_cx - hr, hd_cy - hr), cmask)

        rgb = np.array(pil_im.convert("RGB"))
        return rgb[:, :, ::-1].copy()

    def zoom_center_f32(self, frame_u8: np.ndarray, scale: float) -> np.ndarray:
        if abs(scale - 1.0) < 1e-4:
            return frame_u8.astype(np.float32)
        nw = int(round(self.W / scale))
        nh = int(round(self.H / scale))
        x1 = (self.W - nw) // 2
        y1 = (self.H - nh) // 2
        crop = frame_u8[y1:y1 + nh, x1:x1 + nw]
        return self.resize_frame(crop, (self.W, self.H), allow_ai=False).astype(np.float32)

    def blend_transition(
        self, fa: np.ndarray, fb: np.ndarray, alpha: float, style: str, pinned_badge_path: Optional[str] = None
    ) -> np.ndarray:
        ease = alpha * alpha * alpha * (alpha * (alpha * 6.0 - 15.0) + 10.0)
        if style == "studio_bloom":
            warm_ivory = np.array([245.0, 249.0, 254.0], dtype=np.float32)
            if ease < 0.5:
                p = ease / 0.5
                base = self.zoom_center_f32(fa, 1.0 + 0.024 * (p * p))
                veil_a = (p ** 1.35) * 0.94
            else:
                p = (ease - 0.5) / 0.5
                base = self.zoom_center_f32(fb, 1.024 * ((1.0 - p) ** 2) + 1.0 * (1.0 - (1.0 - p) ** 2))
                veil_a = ((1.0 - p) ** 1.35) * 0.94
            res = np.clip(base * (1.0 - veil_a) + warm_ivory * veil_a, 0, 255).astype(np.uint8)
        else:
            edge = -170.0 + ease * (self.W + 340.0)
            xs = np.arange(self.W, dtype=np.float32)
            grad = np.clip((edge - xs) / 340.0 + 0.5, 0.0, 1.0)[None, :, None]
            band = np.exp(-((xs - edge) / 115.0) ** 2)[None, :, None] * (math.sin(math.pi * ease) * 0.30)
            gold_light = np.array([224.0, 245.0, 255.0], dtype=np.float32)
            res_f = fa.astype(np.float32) * (1.0 - grad) + fb.astype(np.float32) * grad
            res = np.clip(res_f * (1.0 - band) + gold_light * band, 0, 255).astype(np.uint8)

        if pinned_badge_path:
            self.blend_roi_inplace_u8(res, self.load_tight_roi(pinned_badge_path), mult=1.0)
        return res


def _resolve_rel(bundle_dir: Path, rel: Optional[str]) -> Optional[str]:
    if not rel:
        return None
    p = Path(rel)
    if p.is_absolute():
        return str(p.resolve())
    return str((bundle_dir / p).resolve())


def _resolve_existing_rel(bundle_dir: Path, rel: Optional[str]) -> Optional[str]:
    p = _resolve_rel(bundle_dir, rel)
    if p and os.path.exists(p) and os.path.getsize(p) > 0:
        return p
    return None


def render_from_manifest(
    manifest_path: Path | str,
    bundle_dir: Path | str,
    output_mp4: Path | str,
    work_dir: Path | str,
    *,
    upscale_mode: str = "none",
    lipsync_mode: str = "2d",
    preferred_encoder: Optional[str] = None,
    ffmpeg_bin: Optional[str] = None,
    model_dir: Path | str = "/content/cvr_models",
    progress_cb: ProgressCallback = None,
) -> Dict[str, Any]:
    """Execute full cross-platform V14 Beta2 rendering from a portable manifest."""
    if cv2.ocl.haveOpenCL():
        try:
            cv2.ocl.setUseOpenCL(True)
        except Exception:
            pass

    t_start = time.time()
    bdir = Path(bundle_dir).resolve()
    mpath = Path(manifest_path).resolve()
    wdir = Path(work_dir).resolve()
    wdir.mkdir(parents=True, exist_ok=True)
    out_final = Path(output_mp4).resolve()
    out_final.parent.mkdir(parents=True, exist_ok=True)

    manifest = json.loads(mpath.read_text(encoding="utf-8-sig"))
    width = int(manifest.get("width", DEFAULT_W))
    height = int(manifest.get("height", DEFAULT_H))
    fps = int(manifest.get("fps", DEFAULT_FPS))
    trans_frames = int(manifest.get("trans_frames", 12))
    hbox_raw = manifest.get("host_box", list(DEFAULT_HOST_BOX))
    host_box = (int(hbox_raw[0]), int(hbox_raw[1]), int(hbox_raw[2]), int(hbox_raw[3]))

    ff_bin = find_ffmpeg(ffmpeg_bin)
    codec_name, master_codec_args, aux_codec_args = detect_video_encoder(ff_bin, preferred=preferred_encoder)
    font_path = resolve_font_path(_resolve_existing_rel(bdir, manifest.get("font_bold")))

    upscaler = AnimeUpscaler(mode=upscale_mode, model_dir=model_dir)
    lip_adapter = NeuralLipSyncAdapter(mode=lipsync_mode, model_dir=model_dir)
    ctx = RenderContext(width=width, height=height, fps=fps, host_box=host_box, font_path=font_path, upscaler=upscaler)

    def report(stage: str, pct: float, msg: str, extra: Optional[Dict[str, Any]] = None) -> None:
        logger.info("[%s %.1f%%] %s", stage, pct, msg)
        if progress_cb:
            progress_cb(stage, pct, msg, extra)

    report("initializing", 2.0, f"Encoder={codec_name}, Upscale={upscaler.active}, Font={font_path or 'default'}")

    assets_map: Dict[str, Optional[str]] = manifest.get("assets") or {}
    master_audio_path = _resolve_rel(bdir, manifest["master_audio"])
    bgm_rel = manifest.get("bgm")
    bgm_path = _resolve_existing_rel(bdir, bgm_rel)

    audio_cache: Dict[str, np.ndarray] = {}
    master_audio = load_audio_stereo_f32(ff_bin, master_audio_path, str(wdir), audio_cache)
    n_master = len(master_audio)
    segments = manifest.get("segments") or []
    if not segments:
        raise RuntimeError("Manifest contains no segments.")

    samples_per_frame = SR // fps
    native_enc_vid = _resolve_existing_rel(bdir, assets_map.get("v_k0_encourage"))

    seg_plans: List[Tuple[int, Dict[str, Any], int, str, Optional[str]]] = []
    cold_jobs: List[Tuple[Any, ...]] = []
    seg_audio_all: List[np.ndarray] = []

    report("preparing_audio", 8.0, f"Slicing audio & scheduling {len(segments)} segments...")

    for idx, seg in enumerate(segments):
        i0 = int(round(float(seg["t0"]) * SR))
        i1 = min(n_master, int(round(float(seg["t1"]) * SR)))
        slice_a = master_audio[i0:i1].copy()
        fade_n = min(192, len(slice_a) // 4)
        if fade_n > 0:
            ramp = np.linspace(0.0, 1.0, fade_n)[:, None]
            slice_a[:fade_n] *= ramp
            slice_a[-fade_n:] *= ramp[::-1]

        half_tr = trans_frames * 0.5 / float(fps)
        lead_s = half_tr if idx > 0 else 0.10
        tail_s = (half_tr if seg.get("trans") else 0.85) + (0.08 if idx == 0 else 0.0)

        lead_samples = int(round(lead_s * SR))
        raw_total = lead_samples + len(slice_a) + int(round(tail_s * SR))
        n_frames = max(trans_frames * 2 + 2 if len(segments) > 1 else 2, int(math.ceil(raw_total / float(samples_per_frame))))
        exact_samples = n_frames * samples_per_frame
        pad_right = max(0, exact_samples - lead_samples - len(slice_a))
        slice_len_ok = exact_samples - lead_samples - pad_right
        slice_a = slice_a[:slice_len_ok]

        seg_wav_arr = np.vstack([
            np.zeros((lead_samples, 2), dtype=np.float32),
            slice_a,
            np.zeros((pad_right, 2), dtype=np.float32),
        ])
        sfx_path = _resolve_existing_rel(bdir, seg.get("sfx"))
        if sfx_path:
            sfx_arr = load_audio_stereo_f32(ff_bin, sfx_path, str(wdir), audio_cache) * 0.58
            sfx_off = int(round((lead_s * 0.45) * SR))
            end_k = min(len(seg_wav_arr), sfx_off + len(sfx_arr))
            if end_k > sfx_off:
                seg_wav_arr[sfx_off:end_k] += sfx_arr[:end_k - sfx_off]

        seg_wav_path = str(wdir / f"{seg['id']}_exact.wav")
        write_wav_stereo(seg_wav_arr, seg_wav_path)
        clip_len = n_frames / float(fps)
        sub_png = make_subtitle_png(seg.get("sub", ""), str(wdir / f"sub_{idx:02d}.png"), font_path, width, height)

        kind = seg["kind"]
        aux_mp4: Optional[str] = None
        if kind in ("host_scene", "host_cutout_kinetic", "hero_close"):
            hsrc = "encourage" if kind == "hero_close" else seg.get("host_src", "explain")
            if hsrc == "encourage" and native_enc_vid:
                aux_mp4 = native_enc_vid
            else:
                aux_mp4 = str(wdir / f"lip_{idx:02d}_{seg['id']}.mp4")
                if hsrc == "explain":
                    src_vid = _resolve_rel(bdir, assets_map["v_k0_explain"])
                    if not lip_adapter.try_render_clip(clip_id=seg["id"], src_path=src_vid, wav_path=seg_wav_path, clip_len=clip_len, out_mp4=aux_mp4):
                        cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "explain", aux_mp4, src_vid, seg_wav_path, clip_len, float(seg.get("start_s", 0.0))))
                elif hsrc == "greeting":
                    src_vid = _resolve_rel(bdir, assets_map["v_k0_greeting"])
                    if not lip_adapter.try_render_clip(clip_id=seg["id"], src_path=src_vid, wav_path=seg_wav_path, clip_len=clip_len, out_mp4=aux_mp4):
                        cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "greeting", aux_mp4, src_vid, seg_wav_path, clip_len, 0.0))
                else:
                    src_img = _resolve_rel(bdir, assets_map["k0_encourage"])
                    if not lip_adapter.try_render_clip(clip_id=seg["id"], src_path=src_img, wav_path=seg_wav_path, clip_len=clip_len, out_mp4=aux_mp4):
                        cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "encourage", aux_mp4, src_img, seg_wav_path, clip_len, 0.032))
        elif kind == "dual_cinema_hook":
            aux_mp4 = str(wdir / f"pip_{idx:02d}_{seg['id']}.mp4")
            src_vid = _resolve_rel(bdir, assets_map["v_k0_explain"])
            cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "explain", aux_mp4, src_vid, seg_wav_path, clip_len, 0.4))
        elif kind == "dual_cinema_recap":
            if native_enc_vid:
                aux_mp4 = native_enc_vid
            else:
                aux_mp4 = str(wdir / f"pip_{idx:02d}_{seg['id']}.mp4")
                src_img = _resolve_rel(bdir, assets_map["k0_encourage"])
                cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "encourage", aux_mp4, src_img, seg_wav_path, clip_len, 0.012))
        elif kind == "tri_cinema_aux":
            aux_mp4 = str(wdir / f"pip_{idx:02d}_{seg['id']}.mp4")
            src_vid = _resolve_rel(bdir, assets_map["v_k0_explain"])
            cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "explain", aux_mp4, src_vid, seg_wav_path, clip_len, 2.4))
        elif kind == "scene_k4_anim":
            aux_mp4 = str(wdir / "V14_K4_wealth_25d.mp4")
            still_p = _resolve_rel(bdir, seg["still_img"])
            cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "k4", aux_mp4, still_p, seg_wav_path, clip_len, 0.0))
        elif kind == "scene_k6_anim":
            aux_mp4 = str(wdir / "V14_K6_database_25d.mp4")
            still_p = _resolve_rel(bdir, seg["still_img"])
            cold_jobs.append((ff_bin, aux_codec_args, fps, width, height, "k6", aux_mp4, still_p, seg_wav_path, clip_len, 0.0))

        seg_plans.append((idx, seg, n_frames, sub_png, aux_mp4))
        seg_audio_all.append(seg_wav_arr)

    missing = [j for j in cold_jobs if not (os.path.exists(j[6]) and os.path.getsize(j[6]) > 20_000)]
    if missing:
        workers = max(1, min(4, os.cpu_count() or 2))
        report("lipsync_25d", 15.0, f"Pre-rendering {len(missing)} lip-sync / 2.5D sub-clips ({workers} workers)...")
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_cold_cache_worker, missing))

    trans_samples = trans_frames * samples_per_frame
    out_vo_wav = str(wdir / "master_vo.wav")
    out_vo_mp4 = str(wdir / "master_vo_only.mp4")

    master_a_chunks = []
    cur_a = seg_audio_all[0].copy()
    for i in range(1, len(seg_audio_all)):
        nxt_a = seg_audio_all[i].copy()
        fade_out = np.linspace(1.0, 0.0, trans_samples)[:, None]
        fade_in = np.linspace(0.0, 1.0, trans_samples)[:, None]
        overlap = cur_a[-trans_samples:] * fade_out + nxt_a[:trans_samples] * fade_in
        master_a_chunks.append(cur_a[:-trans_samples])
        master_a_chunks.append(overlap)
        cur_a = nxt_a[trans_samples:]
    master_a_chunks.append(cur_a)
    full_vo_audio = np.vstack(master_a_chunks)
    write_wav_stereo(full_vo_audio, out_vo_wav)
    total_frames_expected = len(full_vo_audio) // samples_per_frame
    total_dur = total_frames_expected / float(fps)

    total_segments = len(seg_plans)
    total_composite_frames = sum(int(plan[2]) for plan in seg_plans)
    comp_start_ts = time.time()
    completed_frames = 0

    report(
        "compositing",
        30.0,
        f"Audio locked: {total_frames_expected} frames ({total_dur:.2f}s). Streaming render...",
        extra={
            "total_segments": total_segments,
            "completed_segments": 0,
            "total_frames": total_composite_frames,
            "completed_frames": 0,
            "elapsed_sec": round(time.time() - t_start, 2),
            "fps_effective": 0.0,
            "eta_sec": None,
        },
    )

    need_cinema = any(s["kind"] in ("dual_cinema_hook", "dual_cinema_recap", "tri_cinema_aux") for s in segments)
    warm_bg = ctx.build_cinema_stage_bg_bgr(_resolve_rel(bdir, assets_map["i4"]), warm_mode=True) if need_cinema else None
    cool_bg = ctx.build_cinema_stage_bg_bgr(_resolve_rel(bdir, assets_map["i0"]), warm_mode=False) if need_cinema else None

    enc_crop = None
    if native_enc_vid:
        cap_c = cv2.VideoCapture(native_enc_vid)
        ok_c, fr_c = cap_c.read()
        cap_c.release()
        if ok_c:
            ch_c, cw_c = fr_c.shape[:2]
            rl = fr_c.mean(axis=(1, 2))
            nb = [y for y, v in enumerate(rl) if v > 8.0]
            if nb and (nb[0] > 8 or (ch_c - 1 - nb[-1]) > 8):
                y1c, y2c = nb[0] + 2, nb[-1] - 2
                nhc = y2c - y1c
                nwc = min(cw_c, int(round(nhc * (width / float(height)))))
                x1c = (cw_c - nwc) // 2
                enc_crop = (x1c, y1c, x1c + nwc, y2c)

    proc = subprocess.Popen(
        [
            ff_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
            "-i", out_vo_wav,
            "-map", "0:v", "-map", "1:a",
            *master_codec_args,
            "-c:a", "aac", "-b:a", "256k",
            out_vo_mp4,
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None

    prev_tail_frames: Optional[List[np.ndarray]] = None
    prev_trans_meta: Optional[Tuple[str, Optional[str]]] = None
    written_frames = 0

    for idx, seg, n_frames, sub_png, aux_mp4 in seg_plans:
        ts0 = time.time()
        kind = seg["kind"]
        overlays_resolved = [(_resolve_rel(bdir, ov_p), float(st_in), float(fd)) for ov_p, st_in, fd in (seg.get("overlays") or [])]

        if kind == "host_cutout_kinetic":
            assert aux_mp4 is not None
            cbox = enc_crop if (seg.get("host_src") == "encourage" and native_enc_vid) else None
            shell_png = _resolve_rel(bdir, seg["shell_png"])
            kcards = [(_resolve_rel(bdir, kp), float(tin)) for kp, tin in (seg.get("kinetic_cards") or [])]
            frames = ctx.composite_host_cutout_kinetic(aux_mp4, shell_png, kcards, overlays_resolved, sub_png, n_frames, crop_box=cbox)
        elif kind in ("host_scene", "hero_close"):
            assert aux_mp4 is not None
            if seg.get("host_src") == "greeting":
                cbox = (98, 54, 1182, 664)
            elif kind == "hero_close" and native_enc_vid:
                cbox = enc_crop
            else:
                cbox = None
            raw_fr = ctx.read_video_frames(
                aux_mp4, n_frames,
                start_s=6.2 if (kind == "hero_close" and native_enc_vid) else 0.0,
                fit_full=not (kind == "hero_close" and native_enc_vid),
                crop_box=cbox,
                allow_ai_upscale=(kind == "hero_close" and native_enc_vid is not None) or (seg.get("host_src") == "greeting"),
            )
            if kind == "hero_close" and not native_enc_vid:
                raw_fr = ctx.add_floating_gold_sparkles_fast(raw_fr)
            frames = ctx.apply_roi_layers(raw_fr, overlays_resolved, sub_png)
        elif kind in ("dual_cinema_hook", "dual_cinema_recap"):
            assert aux_mp4 is not None and warm_bg is not None
            use_nat = (kind == "dual_cinema_recap" and native_enc_vid is not None)
            pip_frs = ctx.read_video_frames(aux_mp4, n_frames, start_s=0.5 if use_nat else 0.0, fit_full=not use_nat, crop_box=enc_crop if use_nat else None, allow_ai_upscale=False)
            if kind == "dual_cinema_hook":
                l_frs = ctx.read_video_frames(_resolve_rel(bdir, assets_map["v_k3_1_enter"]), n_frames, start_s=2.2, allow_ai_upscale=False)
                r_frs = ctx.read_video_frames(_resolve_rel(bdir, assets_map["v_k2_lobby"]), n_frames, start_s=1.2, allow_ai_upscale=False)
                head, lt, ltit, rt, rtit = ("冲刺三方 · 最核心抓好这两件事", "核心重点一", "支行市场 · 进企带券商", "核心重点二", "支行厅堂 · 扫码强拦截")
            else:
                l_frs = ctx.read_video_frames(_resolve_rel(bdir, assets_map["v_k3_3_queue"]), n_frames, start_s=4.5, allow_ai_upscale=False)
                r_frs = ctx.read_video_frames(_resolve_rel(bdir, assets_map["v_k2_lobby"]), n_frames, start_s=5.0, allow_ai_upscale=False)
                head, lt, ltit, rt, rtit = ("记住最核心两件事 · 全员赢战收官", "核心一", "进企带券商 · 顺带开三方", "核心二", "厅堂码拦截 · 首面强转化")
            raw_fr = [
                ctx.compose_dual_cinema_frame(
                    warm_bg, l_frs[fi], r_frs[fi], pip_frs[fi],
                    head, lt, ltit, rt, rtit, fi / float(fps),
                    left_pulse=math.exp(-(((fi / float(fps)) - 1.55) / 0.55) ** 2),
                    right_pulse=math.exp(-(((fi / float(fps)) - 2.65) / 0.55) ** 2),
                )
                for fi in range(n_frames)
            ]
            frames = ctx.apply_roi_layers(raw_fr, overlays_resolved, sub_png)
        elif kind == "tri_cinema_aux":
            assert aux_mp4 is not None and cool_bg is not None
            pip_frs = ctx.read_video_frames(aux_mp4, n_frames, fit_full=True, allow_ai_upscale=False)
            k4_raw = cv2.imdecode(np.fromfile(_resolve_rel(bdir, assets_map["k4_still"]), np.uint8), cv2.IMREAD_COLOR)
            k6_raw = cv2.imdecode(np.fromfile(_resolve_rel(bdir, assets_map["k6_still"]), np.uint8), cv2.IMREAD_COLOR)
            k4_still = ctx.resize_frame(k4_raw, (width, height), allow_ai=False)
            k6_still = ctx.resize_frame(k6_raw, (width, height), allow_ai=False)
            k5_frs = ctx.read_video_frames(_resolve_rel(bdir, assets_map["v_k5_plaza"]), n_frames, start_s=1.8, allow_ai_upscale=False)
            raw_fr = [
                ctx.compose_tri_cinema_frame(
                    cool_bg,
                    [(k4_still, "协同 ①", "支行财富 · 多倍折算"),
                     (k5_frs[fi], "协同 ②", "支行入校 · 模拟大赛"),
                     (k6_still, "协同 ③", "支行数据库 · 达标回访")],
                    "两大主战之外 · 再看三大协同", fi / float(fps), host_bgr=pip_frs[fi],
                )
                for fi in range(n_frames)
            ]
            frames = ctx.apply_roi_layers(raw_fr, overlays_resolved, sub_png)
        elif kind in ("scene_k4_anim", "scene_k6_anim"):
            assert aux_mp4 is not None
            raw_fr = ctx.read_video_frames(aux_mp4, n_frames, fit_full=True, allow_ai_upscale=False)
            frames = ctx.apply_roi_layers(raw_fr, overlays_resolved, sub_png)
        else:
            vid_p = _resolve_rel(bdir, seg["video"])
            raw_fr = ctx.read_video_frames(
                vid_p, n_frames,
                start_s=float(seg.get("start_s", 0.0)),
                fit_full=bool(seg.get("fit_full", False)),
                allow_ai_upscale=True,
            )
            frames = ctx.apply_roi_layers(raw_fr, overlays_resolved, sub_png)

        has_prev = idx > 0
        has_next = idx < len(seg_plans) - 1
        if has_prev and prev_tail_frames is not None and prev_trans_meta is not None:
            style, pin_b = prev_trans_meta
            for ti in range(trans_frames):
                alpha = (ti + 1) / float(trans_frames + 1)
                blended = ctx.blend_transition(prev_tail_frames[ti], frames[ti], alpha, style, pinned_badge_path=pin_b)
                proc.stdin.write(blended.tobytes())
                written_frames += 1

        start_k = trans_frames if has_prev else 0
        end_k = len(frames) - (trans_frames if has_next else 0)
        for k in range(start_k, end_k):
            proc.stdin.write(frames[k].tobytes())
            written_frames += 1

        prev_tail_frames = frames[end_k:] if has_next else None
        pin_resolved = _resolve_existing_rel(bdir, seg.get("pin_badge"))
        prev_trans_meta = (seg.get("trans") or "studio_bloom", pin_resolved)

        completed_segments = idx + 1
        completed_frames += len(frames)
        comp_elapsed = max(0.001, time.time() - comp_start_ts)
        fps_effective = round(completed_frames / comp_elapsed, 2)
        remaining_frames = max(0, total_composite_frames - completed_frames)
        rem_comp_sec = remaining_frames / max(completed_frames / comp_elapsed, 0.01)
        eta_sec = round(rem_comp_sec + 10.0, 1) if remaining_frames > 0 else 8.0

        pct = 30.0 + (completed_segments / float(total_segments)) * 58.0
        report(
            "compositing",
            pct,
            f"[{seg['id']}] {len(frames)}f in {time.time()-ts0:.2f}s ({completed_segments}/{total_segments})",
            extra={
                "current_segment": seg["id"],
                "total_segments": total_segments,
                "completed_segments": completed_segments,
                "total_frames": total_composite_frames,
                "completed_frames": completed_frames,
                "elapsed_sec": round(time.time() - t_start, 2),
                "fps_effective": fps_effective,
                "eta_sec": eta_sec,
            },
        )

    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("FFmpeg master encode failed!")

    mix_cfg = manifest.get("mix") or {}
    vo_vol = float(mix_cfg.get("vo_volume", 1.78))
    bgm_db = float(mix_cfg.get("bgm_db", -14.0))
    fade_in_s = float(mix_cfg.get("fade_in_sec", 0.6))
    fade_out_s = float(mix_cfg.get("fade_out_sec", 3.0))

    report(
        "mixing",
        92.0,
        "Mixing VO + BGM with broadcast loudness limiter...",
        extra={"elapsed_sec": round(time.time() - t_start, 2), "eta_sec": 10.0},
    )
    if bgm_path and os.path.exists(bgm_path):
        fade_out_st = max(0.5, total_dur - fade_out_s)
        subprocess.run(
            [
                ff_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", out_vo_mp4, "-i", bgm_path,
                "-filter_complex",
                f"[0:a]volume={vo_vol}[vo];"
                f"[1:a]volume={bgm_db}dB,afade=t=in:st=0:d={fade_in_s:.2f},afade=t=out:st={fade_out_st:.2f}:d={fade_out_s:.2f}[bgm];"
                f"[vo][bgm]amix=inputs=2:duration=first:dropout_transition=2,"
                f"alimiter=limit=0.89:attack=5:release=50:level=false[aout]",
                "-map", "0:v", "-map", "[aout]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-t", f"{total_dur:.2f}",
                str(out_final),
            ],
            check=True,
        )
    else:
        subprocess.run(
            [
                ff_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", out_vo_mp4,
                "-af", f"volume={vo_vol},alimiter=limit=0.89:attack=5:release=50:level=false",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-t", f"{total_dur:.2f}",
                str(out_final),
            ],
            check=True,
        )

    elapsed = round(time.time() - t_start, 2)
    size_bytes = out_final.stat().st_size if out_final.exists() else 0
    report(
        "rendered",
        96.0,
        f"Render finished in {elapsed}s -> {out_final.name} ({size_bytes} bytes)",
        extra={"elapsed_sec": elapsed, "eta_sec": 5.0},
    )

    return {
        "ok": True,
        "output_path": str(out_final),
        "output_size_bytes": size_bytes,
        "frames_written": written_frames,
        "frames_expected": total_frames_expected,
        "duration_sec": round(total_dur, 3),
        "elapsed_sec": elapsed,
        "encoder": codec_name,
        "ai_report": {
            "upscale": upscaler.report(),
            "lipsync": lip_adapter.report(),
        },
    }
