"""Audio resampling, viseme envelope analysis, and 2.5D mouth compositing helpers."""

from __future__ import annotations

import os
import subprocess
import wave
from pathlib import Path
from typing import Dict, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

SR = 48000
DEFAULT_FPS = 25

COL_OUTLINE = (70, 46, 38, 240)
COL_CAVITY = (122, 56, 54, 245)
COL_TONGUE = (226, 130, 126, 245)
COL_TEETH = (252, 248, 244, 245)
COL_CHIN_SHADE = (220, 174, 148, 95)


def load_audio_stereo_f32(ffmpeg_bin: str, src_path: str, work_dir: str, cache: Dict[str, np.ndarray]) -> np.ndarray:
    if src_path in cache:
        return cache[src_path]
    wav48 = os.path.join(work_dir, f"{Path(src_path).stem}_{abs(hash(src_path)) & 0xFFFF:04x}_48k.wav")
    if not os.path.exists(wav48):
        subprocess.run(
            [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", src_path, "-ar", str(SR), "-ac", "2", wav48],
            check=True,
            timeout=300,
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
