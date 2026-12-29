"""Exercise both worker paths with fake inference, real planning, PCM and receipt checks."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import single_fixtures
import tts_style as style
import tts_style_worker as styled
import tts_worker as plain
from semantic_tts import plan_segments, policy_fingerprint, read_script

VOICE, AVATAR = "a" * 32, "b" * 32
TRANSCRIPT = "An exact reference transcript."


class StyleTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        with patch.dict(os.environ, {"DIGITAL_HUMAN_HOME": d.name,
                                     "DIGITAL_HUMAN_JOB_RECOVERY": str(Path(d.name) / "recovery")}):
            spec = importlib.util.spec_from_file_location("isolated_style_app", ROOT / "app.py")
            self.m = m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
        m.MODEL_DIR.mkdir(parents=True)
        (m.MODEL_DIR / "config.json").write_text("{}", encoding="utf8")
        single_fixtures.configure(m)
        self.client = TestClient(m.app, base_url="http://127.0.0.1:7860", client=("127.0.0.1", 1234))
        self.addCleanup(self.client.close)
        m._model_ready = lambda: True
        m._launch_job = Mock()
        m.profiles.get = Mock(return_value=({"name": "Test", "default_voice_id": VOICE}, Path(d.name)))

        def snapshot(kind, ident, path):
            if kind == "voices":
                sf.write(path, np.zeros(32000), 16000)
            else:
                path.write_bytes(b"mock input only")
            return {"name": "Test", "transcript": TRANSCRIPT}

        m.profiles.snapshot = snapshot
        m._prepare_video = lambda job, path: path
        m._render_video = Mock(side_effect=AssertionError("video generation forbidden"))
        m._compose = Mock()
        m._probe = Mock(return_value={"format": {"duration": "0.1"}})
        self.calls = []
        self.commands = []
        self.tamper = None
        self.hit_cap = False
        m._run = self.worker
        m._check_speech_content = Mock(wraps=m._check_speech_content)

        def clean(source, destination):
            shutil.copyfile(source, destination)
            return {"output_sha256": m._sha256_file(destination)}

        m.clean_complete_audio = clean

    def tearDown(self):
        self.m._render_video.assert_not_called()

    def worker(self, job_id, command, timeout):
        self.commands.append(command)
        worker = {"tts_style_worker.py": styled, "tts_worker.py": plain}[Path(command[1]).name]
        args = worker.parse_args(command[2:])
        model = MagicMock()
        inner = model.tts_model
        inner.sample_rate = 48000
        inner.config.max_length = 8192
        inner._inference = lambda x, **kw: iter([(None, np.zeros((kw["max_len"] if self.hit_cap else 8, 1)))])

        def generate(**kw):
            self.calls.append(kw)
            list(inner._inference(np.zeros((1, 18)), max_len=kw["max_len"]))
            return np.sin(np.arange(4800) * 0.02) * 0.08

        model.generate.side_effect = generate
        fake = SimpleNamespace(__spec__=importlib.util.find_spec("voxcpm"),
                               VoxCPM=SimpleNamespace(from_pretrained=lambda *a, **kw: model))
        previous = plain.generation_kwargs
        with patch.dict(sys.modules, {"voxcpm": fake, "torch": MagicMock()}), \
                patch.object(plain, "configure_cache"), patch("numpy.random.seed"), patch("random.seed"):
            worker.synthesize(args)
        self.assertIs(plain.generation_kwargs, previous)
        if self.tamper:
            path = args.output.with_suffix(".tts-recipe.json")
            recipe = json.loads(path.read_text(encoding="utf8"))
            self.tamper(recipe)
            path.write_text(json.dumps(recipe), encoding="utf8")

    def submit(self, files=None, expected=202, **fields):
        response = self.client.post("/api/jobs", data={"mode": "tts", "text": "Hello.",
                                    "audio_processing": "off", **fields}, files=files)
        self.assertEqual(response.status_code, expected, response.text[:320])
        return response.json()

    def run_tts(self, **fields):
        accepted = self.submit(**fields)
        self.m._work(accepted["id"])
        job = self.m.jobs[accepted["id"]]
        self.assertEqual(job["status"], "completed", job.get("error"))
        return job

    def test_schema_and_plain_cache_contract(self):
        cfg = self.client.get("/api/config").json()["tts_generation"]
        capability = cfg["style_prompt"]
        self.assertTrue(capability["supported"])
        self.assertEqual(cfg["policy_fingerprint"], policy_fingerprint(ROOT, self.m.MODEL_DIR))
        defs = self.client.get("/openapi.json").json()["components"]["schemas"]
        body = next(v for v in defs.values() if "style_prompt" in v.get("properties", {}))
        self.assertEqual(body["properties"]["style_prompt"]["maxLength"], capability["max_chars"])
        self.assertNotIn("style_prompt", body.get("required", []))
        jobs = [self.run_tts(voice_id=VOICE, **extra) for extra in ({}, {"style_prompt": " \t "})]
        self.assertEqual(jobs[0]["tts_recipe"], jobs[1]["tts_recipe"])
        for job, cmd, call in zip(jobs, self.commands, self.calls):
            self.assertEqual(job["tts_recipe"]["generation_fingerprint"], cfg["policy_fingerprint"])
            self.assertEqual(job["tts_recipe"]["conditioning"], "reference_plus_continuation")
            self.assertNotIn("style_prompt_sha256", job["tts_recipe"])
            self.assertEqual(Path(cmd[1]).name, "tts_worker.py")
            self.assertEqual(call["prompt_text"], TRANSCRIPT)
            self.assertEqual(call["prompt_wav_path"], call["reference_wav_path"])
            self.assertEqual(call["text"], "Hello.")

    def test_multisegment_model_only_prefix_and_clean_asr(self):
        script = "甲" * 499 + "。\nHello, this is plain English! " + "乙" * 460 + "。还有最后一句。" * 5
        plan = plan_segments(script)
        self.assertGreater(len(plan), 2)
        raw = " \ufeff" + script.replace("\n", "\r\n") + " "
        job = self.run_tts(text=raw, voice_id=VOICE, style_prompt="  calm  and clear  ")
        r = job["tts_recipe"]
        self.assertEqual(job["text_raw_sha256"], style.sha_text(raw))
        self.assertEqual(job["text_sha256"], style.sha_text(script))
        self.assertEqual(job["audio_gate"]["script_sha256"], job["text_sha256"])
        self.assertEqual(job["text_preview"], script[:80])
        self.assertEqual(read_script(self.m.TEMP_DIR / (job["id"] + "_text.txt")), script)
        self.assertEqual(self.m._check_speech_content.call_args.args[1], script)
        self.assertEqual(r["conditioning"], "reference_only")
        self.assertEqual(r["style_prompt_sha256"], style.sha_text("calm and clear"))
        self.assertEqual(len(self.calls), len(plan))
        self.assertNotIn("--prompt-text", self.commands[0])
        for call, part, actual, check in zip(self.calls, plan, r["segments"], r["generation_checks"]):
            self.assertEqual(call["text"], "(calm and clear)" + part["text"])
            self.assertEqual(actual["text"], part["text"])
            self.assertEqual(check["text_sha256"], part["text_sha256"])
            self.assertEqual(check["model_input_sha256"], style.sha_text(call["text"]))
            self.assertEqual(call["reference_wav_path"], job["reference_audio"])
            self.assertIsNone(call["prompt_text"])
            self.assertIsNone(call["prompt_wav_path"])
        self.assertNotIn("calm and clear", self.client.get("/api/jobs/" + job["id"]).text)

    def test_style_hashes_freeze_effective_mode_and_settings(self):
        cases = ({"voice_id": VOICE}, {"voice_id": VOICE, "tts_conditioning": "reference_only"},
                 {}, {"voice_id": VOICE, "tts_seed": 91}, {"voice_id": VOICE, "text": "Another."})
        records = [self.run_tts(style_prompt="平静", **fields)["tts_recipe"] for fields in cases]
        records.append(self.run_tts(voice_id=VOICE, style_prompt="轻快")["tts_recipe"])
        self.assertEqual(records[0]["synthesis_fingerprint"], records[1]["synthesis_fingerprint"])
        self.assertEqual(len({r["synthesis_fingerprint"] for r in records}), 5)
        self.assertEqual(records[2]["style_mode"], "voice_design")
        self.assertIsNone(self.calls[2]["reference_wav_path"])
        self.assertEqual(self.calls[2]["text"], "(平静)Hello.")
        self.assertEqual(records[0]["text_sha256"], records[-1]["text_sha256"])

    def test_pipeline_bound_voice_only_audio_until_gate(self):
        item = self.submit(mode="pipeline", avatar_id=AVATAR, style_prompt="温和")
        self.assertEqual(item["voice_id"], VOICE)
        self.assertEqual(item["tts_recipe"]["conditioning"], "reference_only")
        with patch.object(self.m, "_audio_gate_for", side_effect=RuntimeError("stop after audio")):
            self.m._work(item["id"])
        job = self.m.jobs[item["id"]]
        self.assertEqual(job["error"], "stop after audio")
        self.assertTrue(job["audio_master"]["sealed"])
        self.assertEqual(self.calls[0]["text"], "(温和)Hello.")
        self.assertEqual(job["tts_recipe"]["synthesis_fingerprint"], item["tts_recipe"]["synthesis_fingerprint"])

    def test_temp_audio_and_maximum_allowed_style(self):
        uploaded = {"reference_audio": ("ref.wav", b"mock reference", "audio/wav")}
        job = self.submit(style_prompt="安" * 120, files=uploaded)
        self.m._work(job["id"])
        self.assertEqual(self.m.jobs[job["id"]]["status"], "completed")
        self.assertEqual(self.calls[0]["text"], "(" + "安" * 120 + ")Hello.")
        self.assertIsNone(self.calls[0]["prompt_wav_path"])

    def test_invalid_inputs_fail_before_admission(self):
        for raw in ("calm)", "轻（快", "﹙soft﹚", "x\nHello", "line\r", "\nfast", "a\u2028b",
                    "a\u2029b", "a\0b", "ok\u200b", "a⑴", "{HH}", "<|audio|>", "!!!"):
            with self.subTest(raw=raw):
                self.submit(style_prompt=raw, expected=400)
        self.submit(style_prompt="a" * 121, expected=422)
        self.submit(text="(gentle)", expected=400)
        self.submit(text="（平静） (slow)", expected=400)
        for extra in ({"text": "  "}, {"text": "(whisper)"}, {"text": "（低声）你好"}, {"text": "..."},
                      {"tts_conditioning": "reference_plus_continuation", "voice_id": VOICE},
                      {"tts_conditioning": "reference_only"}, {"mode": "video"}, {"source_audio_job_id": "d"*32},
                      {"source_video_job_id": "e"*32}, {"prompt_text": TRANSCRIPT,
                      "files": {"reference_audio": ("ref.wav", b"ref", "audio/wav")}}):
            with self.subTest(fields=list(extra)):
                self.submit(style_prompt="slow", expected=400, **extra)
        self.assertIsNone(self.m.active_job)
        self.assertEqual(self.m.jobs, {})
        self.m._launch_job.assert_not_called()

    def test_reuse_inherits_identity_and_does_not_resynthesize(self):
        for settings in ({}, {"style_prompt": "steady"}):
            old = self.run_tts(voice_id=VOICE, **settings)
            old["status"] = "failed"
            frozen = copy.deepcopy(old)
            count = len(self.calls)
            for diff in ({"text": "Different."}, {"style_prompt": "slow"}):
                self.submit(source_audio_job_id=old["id"], expected=400, **diff)
            copied = self.run_tts(source_audio_job_id=old["id"], text="")
            self.assertFalse(copied["tts_generation_context"]["generation_performed"])
            self.assertEqual(copied["tts_recipe"].get("synthesis_fingerprint"),
                             old["tts_recipe"].get("synthesis_fingerprint"))
            self.assertEqual(len(self.calls), count)
            self.assertEqual(frozen, old)
            (self.m.TEMP_DIR / (old["id"] + "_text.txt")).write_text("Different.", encoding="utf8")
            self.submit(source_audio_job_id=old["id"], text="", expected=409)

    def test_bad_receipt_and_stop_caps_block_before_asr(self):
        for change in (lambda r: r.update(conditioning="reference_plus_continuation"),
                       lambda r: r.update(style_prompt_sha256="a"*64),
                       lambda r: r.update(synthesis_fingerprint="b"*64),
                       lambda r: r["generation_checks"][0].update(model_input_sha256="d"*64), None):
            self.tamper, self.hit_cap = change, change is None
            job = self.submit(voice_id=VOICE, style_prompt="calm")
            self.m._work(job["id"])
            record = self.m.jobs[job["id"]]
            self.assertEqual(record["status"], "failed")
            self.assertIn("长度上限" if self.hit_cap else "风格", record["error"])
        self.m._check_speech_content.assert_not_called()

    def test_content_failure_is_still_blocking(self):
        self.m._check_speech_content = Mock(return_value={"status": "quality_failed", "failures": []})
        with patch.object(self.m, "failure_detail", return_value="fixture"):
            job = self.submit(voice_id=VOICE, style_prompt="calm")
            self.m._work(job["id"])
        record = self.m.jobs[job["id"]]
        self.assertEqual(record["status"], "failed")
        self.assertIn("文字核对未通过", record["error"])
        self.assertNotIn("final_audio", record["files"])


if __name__ == "__main__":
    unittest.main()
