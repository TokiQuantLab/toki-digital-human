"""Style-only process adapter. The original worker and its policy digest stay unchanged."""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
import traceback

import tts_worker as base
from semantic_tts import plan_segments, read_script
from tts_style import binding, implementation, model_input, normalize_style, sha_text


def parse_args(argv=None):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--style-prompt", required=True)
    opts, remaining = parser.parse_known_args(argv)
    args = base.parse_args(remaining)
    args.style_prompt = normalize_style(opts.style_prompt)
    if not args.style_prompt or args.prompt_audio is not None or args.prompt_text is not None:
        raise ValueError("风格配音必须有风格描述，且不能使用续读音频或转写。")
    return args


def synthesize(args):
    style = args.style_prompt
    plan = plan_segments(read_script(args.text_file))
    for part in plan:
        model_input(style, part["text"])
    hashes = []
    plain_kwargs = base.generation_kwargs

    def styled_kwargs(options, segment):
        params = plain_kwargs(options, segment)
        if params["prompt_wav_path"] is not None or params["prompt_text"] is not None:
            raise ValueError("风格配音不能使用续读。")
        params["text"] = model_input(style, segment)
        hashes.append(sha_text(params["text"]))
        return params

    # This runs only in a dedicated, single-job subprocess, never in the API.
    # Adapt only the last call boundary, keeping seed/KV resets, EOS and PCM checks.
    base.generation_kwargs = styled_kwargs
    try:
        result = base.synthesize(args)
    finally:
        base.generation_kwargs = plain_kwargs
    recipe = result["recipe"]
    checks = recipe["generation_checks"]
    if len(hashes) != len(plan) or len(checks) != len(plan):
        raise ValueError("风格配音的实际推理次数与分段计划不符。")
    for check, value in zip(checks, hashes):
        check["model_input_sha256"] = value
    recipe.update(binding(style, recipe, recipe["text_sha256"], recipe["reference_sha256"]),
                  style_implementation=implementation())
    path = args.output.with_suffix(".tts-recipe.json")
    tmp = path.with_suffix(".partial.json")
    tmp.write_text(json.dumps(recipe, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(path)
    return result


if __name__ == "__main__":
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = synthesize(parse_args())
    except Exception:
        traceback.print_exc(file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps({"success": True, "duration_seconds": result["duration_seconds"]}), flush=True)
