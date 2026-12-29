"""Optional VoxCPM2 controls. Never pass decorated strings to script consumers."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path

from semantic_tts import digest, fingerprint, plan_segments

MAX_STYLE_CHARS = 120
VERSION = "voxcpm2-style-prefix-v1"
_LEADING_CONTROL = re.compile(r"^\s*[(（][^()（）\r\n]*[)）]")
_ONLY_CONTROLS = re.compile(r"(?:[(（][^()（）\r\n]*[)）]\s*)+")


def sha_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_style(raw: str) -> str:
    if not raw.strip():
        return ""
    if len(raw) > MAX_STYLE_CHARS:
        raise ValueError(f"口播风格最多 {MAX_STYLE_CHARS} 个字符。")
    # Check compatibility forms too, including full-width and small parentheses.
    for char in unicodedata.normalize("NFKC", raw):
        if unicodedata.category(char) in {"Ps", "Pe", "Cc", "Cf", "Cs", "Zl", "Zp"} or char in "<>|":
            raise ValueError("口播风格只接受单行自然语言，请去掉括号、换行及控制符。")
    style = " ".join(raw.split())
    if not any(c.isalnum() for c in style):
        raise ValueError("请用文字描述口播风格。")
    return style


def model_input(style: str, segment: str) -> str:
    if not style:
        return segment
    if not any(c.isalnum() for c in segment):
        raise ValueError("请在正文里填写实际要朗读的内容，不能只提供口播风格。")
    if _LEADING_CONTROL.match(segment):
        raise ValueError("请把开头的括号指令移到口播风格栏，正文仅填写要朗读的内容。")
    return f"({style}){segment}"


def check_script(style, text, plan):
    if _ONLY_CONTROLS.fullmatch(text):
        raise ValueError("不能只提交括号中的提示词，请填写需要朗读的正文。")
    if style:
        for part in plan:
            model_input(style, part["text"])


def resolve_conditioning(style, requested, has_reference, transcript):
    if not style:
        return requested
    if requested == "reference_plus_continuation":
        raise ValueError("口播风格与高保真续读不兼容，请选择自动或仅参考声音。")
    if transcript:
        raise ValueError("口播风格不使用临时录音的逐字稿，请清空参考转写或移除口播风格。")
    if requested == "reference_only" and not has_reference:
        raise ValueError("仅参考声音模式需要选择已保存的声音或上传参考录音。")
    return "reference_only" if has_reference else "unconditioned"


def implementation():
    root = Path(__file__).resolve().parent
    return {"version": VERSION, "sources": {name: digest(root / name)
            for name in ("tts_style.py", "tts_style_worker.py")}}


def capabilities():
    return {"supported": True, "field": "style_prompt", "version": VERSION,
            "max_chars": MAX_STYLE_CHARS, "modes": ["tts", "pipeline"],
            "auto_with_reference": "reference_only", "auto_without_reference": "voice_design",
            "incompatible_with": ["reference_plus_continuation", "prompt_text",
                                  "source_audio_job_id", "source_video_job_id"],
            "policy_fingerprint": fingerprint(implementation()),
            "normalization": "single_line_strip_collapse_spaces",
            "cache_key": "tts_recipe.synthesis_fingerprint"}


def binding(style, recipe, script_sha, reference_sha):
    """Keep the original recipe and cache namespace byte-for-byte for plain jobs."""
    if not style:
        return {}
    if recipe["conditioning"] != ("reference_only" if reference_sha else "unconditioned"):
        raise ValueError("口播风格与实际声音参考模式不一致。")
    info = {"style_prompt_sha256": sha_text(style), "style_prompt_chars": len(style),
            "style_mode": "controllable_clone" if reference_sha else "voice_design",
            "style_policy_fingerprint": fingerprint(implementation())}
    inputs = {key: recipe[key] for key in ("generation_fingerprint", "conditioning", "seed",
                                          "inference_timesteps", "cfg_value", "segmentation_plan_fingerprint")}
    info["synthesis_fingerprint"] = fingerprint({**inputs, **info, "text_sha256": script_sha,
                                                 "reference_sha256": reference_sha})
    return info


def verify(style, requested, actual, text, reference_sha):
    """Verify the accepted intent, actual model arguments and every raw segment independently."""
    if not style:
        if any(k in actual for k in ("style_prompt_sha256", "style_policy_fingerprint", "style_mode")):
            raise ValueError("未指定口播风格，收到了含风格的推理回执。")
        return
    expected = binding(style, requested, sha_text(text), reference_sha)
    if (actual.get("conditioning") != requested["conditioning"] or
            actual.get("reference_sha256") != reference_sha or
            actual.get("prompt_sha256") is not None or actual.get("prompt_text_sha256") is not None or
            actual.get("style_implementation") != implementation() or
            any(requested.get(k) != v or actual.get(k) != v for k, v in expected.items()) or
            binding(style, actual, sha_text(text), reference_sha) != expected):
        raise ValueError("口播风格、声音参考或生成参数与受理回执不一致。")
    checks = actual.get("generation_checks", [])
    plan = plan_segments(text)
    if len(checks) != len(plan) or any(
            check.get("model_input_sha256") != sha_text(model_input(style, part["text"]))
            for part, check in zip(plan, checks)):
        raise ValueError("分段口播风格指令与实际推理输入不一致。")
