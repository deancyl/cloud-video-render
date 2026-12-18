"""Curated 3-card傻瓜渲染预设 (Foolproof Render Presets) for Cloud Video Render Studio."""

from __future__ import annotations

from typing import Any, Dict, List

RENDER_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "fast_free",
        "icon": "⚡",
        "title": "零成本快速出片",
        "subtitle": "日常合成 / 分镜冒烟首选",
        "recommended": True,
        "summary_hint": "Free T4 优先，限流自动切 Free CPU (libx264) 零费用保底",
        "badges": [
            {"text": "0 CCU 优先", "tone": "green"},
            {"text": "CPU 自动兜底", "tone": "blue"},
            {"text": "极速合成", "tone": "slate"},
        ],
        "params": {
            "gpu": "T4",
            "upscale": "none",
            "lipsync": "2d",
            "allow_cpu_fallback": True,
            "wait_for_gpu_sec": 0,
            "self_destruct": None,
            "encoder": "",
        },
    },
    {
        "id": "hq_realesrgan",
        "icon": "🎬",
        "title": "高清 AI 增强成片",
        "subtitle": "精修成片 / 动漫超分锐化",
        "recommended": False,
        "summary_hint": "Pro L4 优先 + Real-ESRGAN 动漫超分，完片自动云端自毁止费",
        "badges": [
            {"text": "Pro L4 优先", "tone": "amber"},
            {"text": "Real-ESRGAN 超分", "tone": "purple"},
            {"text": "完片云端自毁", "tone": "green"},
        ],
        "params": {
            "gpu": "L4",
            "upscale": "realesrgan",
            "lipsync": "2d",
            "allow_cpu_fallback": False,
            "wait_for_gpu_sec": 300,
            "self_destruct": True,
            "encoder": "",
        },
    },
    {
        "id": "avatar_wav2lip",
        "icon": "🗣️",
        "title": "数字人口型成片",
        "subtitle": "口播特写 / 神经口型驱动",
        "recommended": False,
        "summary_hint": "GPU 运行 Wav2Lip（卡通人脸 <60% 自动平滑回退 2D 锚点）+ 0-CCU 排卡",
        "badges": [
            {"text": "Wav2Lip 口型", "tone": "purple"},
            {"text": "人脸<60%平滑回退", "tone": "blue"},
            {"text": "0-CCU 排卡", "tone": "green"},
        ],
        "params": {
            "gpu": "T4",
            "upscale": "none",
            "lipsync": "wav2lip",
            "allow_cpu_fallback": False,
            "wait_for_gpu_sec": 300,
            "self_destruct": None,
            "encoder": "",
        },
    },
]


def get_preset_by_id(preset_id: str) -> Dict[str, Any]:
    for item in RENDER_PRESETS:
        if item["id"] == preset_id:
            return item
    return RENDER_PRESETS[0]
