"""Run one VoxCPM2 synthesis job, then exit to release the GPU for HeyGem."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import random
import sys
import time
import traceback


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text-file", required=True, type=Path, help="UTF-8 text to speak")
    parser.add_argument("--output", required=True, type=Path, help="Destination WAV file")
    parser.add_argument("--prompt-audio", type=Path, help="Continuation voice prompt")
    parser.add_argument("--prompt-text", help="Exact transcript of --prompt-audio")
    parser.add_argument("--reference-audio", type=Path, help="Voice reference; no transcript required")
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--segmentation', choices=['auto', 'sentences'], default='sentences')
    parser.add_argument('--inference-timesteps', type=int, default=10)
    parser.add_argument(
        "--model-dir",
        type=Path,
        default=Path(os.environ.get("VOXCPM_MODEL_DIR", str(Path.home()/"DigitalHumanData/models/VoxCPM2"))),
        help="Local VoxCPM2 model directory",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.seed <= 4294967295:
        parser.error('Seed must be a uint32')
    if not 4 <= args.inference_timesteps <= 50:
        parser.error('Inference timesteps must be between 4 and 50')
    args.segmentation = 'sentences'
    return args


def generation_kwargs(args, segment):
    return dict(text=segment,
                prompt_wav_path=str(args.prompt_audio) if args.prompt_audio else None,
                prompt_text=args.prompt_text,
                reference_wav_path=str(args.reference_audio) if args.reference_audio else None,
                cfg_value=2.0, inference_timesteps=args.inference_timesteps,
                normalize=False, denoise=False, max_len=4096, retry_badcase=False, retry_badcase_max_times=1)


def file_sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1048576), b''):
            digest.update(block)
    return digest.hexdigest()


def configure_cache() -> None:
    # Set paths before importing model libraries, which read them at import time.
    data_root = Path(os.environ.get("DIGITAL_HUMAN_DATA_ROOT", str(Path.home()/"DigitalHumanData")))
    cache_root = data_root / "cache"
    defaults = {
        "HF_HOME": cache_root / "huggingface",
        "HF_HUB_CACHE": cache_root / "huggingface" / "hub",
        "HF_XET_CACHE": cache_root / "huggingface" / "xet",
        "MODELSCOPE_CACHE": cache_root / "modelscope",
        "TORCH_HOME": cache_root / "torch",
        "XDG_CACHE_HOME": cache_root,
        "NUMBA_CACHE_DIR": cache_root / "numba",
        "TMPDIR": data_root / "temp",
    }
    for name, path in defaults.items():
        os.environ.setdefault(name, str(path))
        Path(os.environ[name]).mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    os.environ.setdefault("MKL_NUM_THREADS", "4")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def synthesize(args: argparse.Namespace) -> dict:
    from semantic_tts import read_script, render_complete, policy_fingerprint, policy_manifest, RECIPE_VERSION

    if not args.text_file.is_file():
        raise FileNotFoundError(f"Text file does not exist: {args.text_file}")
    text = read_script(args.text_file)
    if not text:
        raise ValueError("Text file is empty")
    if args.output.suffix.lower() != ".wav":
        raise ValueError("--output must use a .wav extension")
    if (args.prompt_audio is None) != (args.prompt_text is None):
        raise ValueError("--prompt-audio and --prompt-text must be provided together")
    if args.prompt_text is not None and not args.prompt_text.strip():
        raise ValueError("--prompt-text must not be empty")
    for label, path in (("Prompt audio", args.prompt_audio), ("Reference audio", args.reference_audio)):
        if path is not None and not path.is_file():
            raise FileNotFoundError(f"{label} does not exist: {path}")
    if not (args.model_dir / "config.json").is_file():
        raise FileNotFoundError(f"Local VoxCPM2 model is missing: {args.model_dir}")

    configure_cache()
    import numpy as np
    import soundfile as sf
    import torch
    from voxcpm import VoxCPM

    torch.set_num_threads(4)
    torch.set_num_interop_threads(4)
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable; install a CUDA PyTorch build and check the NVIDIA driver")
    torch.cuda.reset_peak_memory_stats()
    started = time.monotonic()
    model = VoxCPM.from_pretrained(
        str(args.model_dir),
        local_files_only=True,
        device="cuda",
        optimize=False,
        load_denoiser=False,
    )
    # PyPI 2.0.3 has no generate(seed=...) parameter; seed its RNGs directly.
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    torch.cuda.manual_seed_all(args.seed)
    sample_rate = int(model.tts_model.sample_rate)
    actual_calls = 0
    current_segment = {}
    def generate_document(document):
        nonlocal actual_calls
        current_segment.update(index=actual_calls, text_sha256=hashlib.sha256(document.encode('utf8')).hexdigest(),
                               stop_offset=len(stop_decisions))
        actual_calls += 1
        random.seed(args.seed)
        np.random.seed(args.seed)
        torch.manual_seed(args.seed)
        torch.cuda.manual_seed_all(args.seed)
        for lm in (model.tts_model.base_lm, model.tts_model.residual_lm):
            lm.kv_cache.kv_cache.zero_()
            lm.kv_cache.current_length = 0
        with torch.inference_mode():
            return model.generate(**generation_kwargs(args, document))
    generation_checks = []
    original_inference = model.tts_model._inference
    stop_decisions = []
    def observe_stop(module, inputs, output):
        logits = output.detach().float()[0]
        stop_decisions.append({'stop_class':int(logits.argmax().item()),
                               'stop_probability':float(torch.softmax(logits,dim=-1)[1].item())})
    stop_hook = model.tts_model.stop_head.register_forward_hook(observe_stop)
    def observed_inference(*positional, **keywords):
        prefill = int(positional[0].shape[1])
        available = int(model.tts_model.config.max_length) - prefill - 4
        if available < 4:
            raise RuntimeError('Text/reference exceeds the installed model context')
        keywords['max_len'] = min(keywords.get('max_len', 2000), available)
        for result in original_inference(*positional, **keywords):
            count = int(result[1].shape[0])
            generation_checks.append({'segment_index':current_segment['index'], 'text_sha256':current_segment['text_sha256'],
                                      'prefill_tokens': prefill, 'generation_cap': keywords['max_len'],
                                      'context_capacity':int(model.tts_model.config.max_length),
                                      'generated_patches': count, 'hit_cap': count >= keywords['max_len'],
                                      'stop_head_calls':len(stop_decisions)-current_segment['stop_offset'],
                                      'final_stop':stop_decisions[-1] if stop_decisions else None,
                                      'termination':'length_cap' if count>=keywords['max_len'] else 'model_eos'})
            yield result
    model.tts_model._inference = observed_inference
    manifest = render_complete(text, args.output, sample_rate, generate_document)
    stop_hook.remove()
    recipe = {'version': RECIPE_VERSION, 'seed': args.seed,
              'generation_version':manifest['version'], 'generation_calls':actual_calls,
              'concat_performed':manifest['concat_performed'], 'segment_count':manifest['segment_count'],
              'segments':manifest['segments'], 'segment_max_chars':manifest['segment_max_chars'],
              'segmentation_plan_fingerprint':manifest['segmentation_plan_fingerprint'],
              'assembled_pcm_sha256':manifest['assembled_pcm_sha256'],
              'generation_fingerprint':policy_fingerprint(Path(__file__).parent,args.model_dir),
              'generation_implementation':policy_manifest(Path(__file__).parent,args.model_dir),
              'segmentation': args.segmentation, 'generation_checks': generation_checks,
              'termination_verified': len(generation_checks)==actual_calls and not any(c['hit_cap'] for c in generation_checks),
              'inference_timesteps': args.inference_timesteps, 'cfg_value': 2.0,
              'conditioning': ('reference_plus_continuation' if args.reference_audio and args.prompt_audio else
                               'reference_only' if args.reference_audio else
                               'continuation' if args.prompt_audio else 'unconditioned'),
              'text_sha256': hashlib.sha256(text.encode('utf8')).hexdigest(),
              'reference_sha256': file_sha(args.reference_audio) if args.reference_audio else None,
              'prompt_sha256': file_sha(args.prompt_audio) if args.prompt_audio else None,
              'prompt_text_sha256': hashlib.sha256(args.prompt_text.encode('utf8')).hexdigest() if args.prompt_text else None,
              'model_config_sha256': file_sha(args.model_dir/'config.json'),
              'worker_sha256': file_sha(Path(__file__)), 'output_sha256': file_sha(args.output),
              'sample_rate': sample_rate, 'samples': manifest['samples']}
    recipe_path = args.output.with_suffix('.tts-recipe.json')
    recipe_temp = recipe_path.with_suffix('.partial.json')
    recipe_temp.write_text(json.dumps(recipe, ensure_ascii=False, indent=2)+'\n', encoding='utf8')
    recipe_temp.replace(recipe_path)
    return {
        "success": True,
        'recipe': recipe,
        "output": str(args.output.resolve()),
        "sample_rate": sample_rate,
        "duration_seconds": round(manifest["samples"] / sample_rate, 3),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "peak_vram_mb": round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1),
    }


def main() -> int:
    args = parse_args()
    try:
        # Preserve stdout's last line as a machine-readable result for the UI.
        with contextlib.redirect_stdout(sys.stderr):
            result = synthesize(args)
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        print(json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
