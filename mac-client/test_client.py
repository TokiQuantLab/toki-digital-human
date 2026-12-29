"""CPU-only checks for credential parsing, transport boundaries and workflow."""
import argparse
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import client


class ClientChecks(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.ca = self.directory / "test-ca.crt"
        self.ca.write_text("unit-test fixture only", encoding="utf-8")
        self.settings = {"DIGITAL_HUMAN_URL": "https://192.0.2.10:8443",
                         "DIGITAL_HUMAN_TOKEN": "unit-test-placeholder-token",
                         "DIGITAL_HUMAN_CA": str(self.ca)}

    def tearDown(self):
        self.temporary.cleanup()

    def test_env_is_literal_and_private_file_precedes_example(self):
        (self.directory / "credentials.env").write_text(
            'DIGITAL_HUMAN_TOKEN="$(do-not-execute)"\nDIGITAL_HUMAN_CA=test-ca.crt\n', encoding="utf-8")
        (self.directory / ".env").write_text("DIGITAL_HUMAN_TOKEN=stale\n", encoding="utf-8")
        with patch.dict(client.os.environ, {}, clear=True):
            settings = client.load_settings(self.directory)
        self.assertEqual(settings["DIGITAL_HUMAN_TOKEN"], "$(do-not-execute)")
        self.assertEqual(settings["DIGITAL_HUMAN_CA"], str(self.ca.resolve()))
        with patch.dict(client.os.environ, {"DIGITAL_HUMAN_TOKEN": "env-overrides"}, clear=True):
            self.assertEqual(client.load_settings(self.directory)["DIGITAL_HUMAN_TOKEN"], "env-overrides")

    def test_unsafe_urls_and_paths_rejected(self):
        for base in ("http://192.0.2.10:8443", "https://user:pass@host", "https://host/path"):
            with self.subTest(base=base), self.assertRaises(client.ClientError):
                client.DigitalHumanClient({**self.settings, "DIGITAL_HUMAN_URL": base})
        for path in ("https://foreign.example/api/health", "//foreign/api", "/api/../secret",
                     "/api/%252e%252e/secret", "/api/\\foreign", "/api/health#fragment"):
            with self.subTest(path=path), self.assertRaises(client.ClientError):
                client.checked_api_path(path)
        self.assertEqual(client.checked_api_path("/api/voices?include_deleted=true"), "/api/voices?include_deleted=true")

    def test_tls_and_no_redirects_are_enforced(self):
        api = client.DigitalHumanClient(self.settings)
        response = MagicMock(status_code=200, ok=True)
        with patch.object(api.session, "request", return_value=response) as request:
            api.request("GET", "/api/health")
        self.assertFalse(api.session.trust_env)
        kwargs = request.call_args.kwargs
        self.assertEqual(kwargs["verify"], str(self.ca))
        self.assertFalse(kwargs["allow_redirects"])
        redirect = MagicMock(status_code=302, ok=True)
        with patch.object(api.session, "request", return_value=redirect), self.assertRaises(client.ClientError):
            api.request("GET", "/api/health")
        redirect.close.assert_called_once()

    def test_streaming_encoder_and_no_upload_replay(self):
        api = client.DigitalHumanClient(self.settings)
        media = self.directory / "recording.wav"
        media.write_bytes(b"fixture")
        seen = []
        def capture(method, path, **kwargs):
            encoder = kwargs["data"]
            self.assertIsInstance(encoder, client.MultipartEncoder)
            seen.append(encoder.read(256))
            return {"id": "a" * 32}
        with patch.object(api, "json", side_effect=capture):
            api.upload("/api/voices", {"name": "声音"}, {"audio": media})
        self.assertIn(b"recording.wav", seen[0])

    def test_download_constructs_own_route_and_is_atomic(self):
        api = client.DigitalHumanClient(self.settings)
        job_id = "a" * 32
        with patch.object(api, "json", return_value={"artifacts": {"video": "https://foreign.example/steal"}}), \
                patch.object(api, "save", return_value=self.directory / "ok.mp4") as save:
            api.download_job(job_id, self.directory, "video")
        self.assertEqual(save.call_args.args[0], f"/api/jobs/{job_id}/files/video?download=true")
        response = MagicMock()
        response.__enter__.return_value = response
        response.iter_content.side_effect = OSError("download interrupted")
        target = self.directory / "broken.mp4"
        with patch.object(api, "request", return_value=response), self.assertRaises(OSError):
            api.save("/api/jobs/" + job_id + "/files/video", target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.directory.glob("*.part")), [])

    def test_generate_with_saved_ids_submits_no_media(self):
        arguments = client.parser().parse_args(["generate", "--text", "你好", "--voice", "a" * 32,
                                                 "--avatar", "b" * 32])
        api = MagicMock()
        api.json.side_effect = [{"max_text_chars":20000},{"id": "c" * 32, "status": "queued"}]
        result = client.dispatch(api, arguments)
        self.assertEqual(result["id"], "c" * 32)
        api.json.assert_any_call("POST", "/api/jobs", data={"mode": "pipeline", "text": "你好",
                                                                      "voice_id": "a" * 32, "avatar_id": "b" * 32})
        api.upload.assert_not_called()

    def test_style_is_separate_for_new_tts_and_pipeline_only(self):
        options = {"max_text_chars": 20000, "tts_generation": {"style_prompt":
                   {"supported": True, "modes": ["tts", "pipeline"], "max_chars": 120}}}
        for command, extra in (("generate", ["--avatar", "b"*32]), ("tts", ["--voice", "a"*32])):
            for raw in ("  calm and  clear ", "   "):
                with self.subTest(command=command, raw=raw):
                    api = MagicMock()
                    api.json.side_effect = [options, {"id": "c"*32}]
                    args = client.parser().parse_args([command, "--text", "Hello.", "--style-prompt", raw] + extra)
                    client.dispatch(api, args)
                    sent = api.json.call_args.kwargs["data"]
                    self.assertEqual(sent["text"], "Hello.")
                    self.assertNotIn("prompt_text", sent)
                    if raw.strip():
                        self.assertEqual(sent["style_prompt"], "calm and clear")
                    else:
                        self.assertNotIn("style_prompt", sent)
        for raw in ("（慢）", "calm\nfast", "a"*121, "!!!", "old-server"):
            api = MagicMock()
            api.json.return_value = options if raw != "old-server" else {"max_text_chars": 20000}
            args = client.parser().parse_args(["tts", "--text", "Hi.", "--style-prompt", raw])
            with self.subTest(raw=raw), self.assertRaises(client.ClientError):
                client.dispatch(api, args)
            api.json.assert_called_once_with("GET", "/api/config")
            api.upload.assert_not_called()

    def test_controlled_ab_keeps_voice_mode_and_script_identical(self):
        config = {"max_text_chars": 20000, "tts_generation": {
            "conditioning_choices": ["auto", "reference_only", "reference_plus_continuation"],
            "style_prompt": {"supported": True, "modes": ["tts", "pipeline"], "max_chars": 120}}}
        for command, extra in (("tts", []), ("generate", ["--avatar", "b"*32])):
            base = [command, "--voice", "a"*32, "--text", "Welcome."] + extra
            submitted = []
            for style in ([], ["--style-prompt", "cheerful"]):
                api = MagicMock()
                api.json.side_effect = [config, {"id": "c"*32}]
                args = client.parser().parse_args(base + ["--tts-conditioning", "reference_only"] + style)
                client.dispatch(api, args)
                submitted.append(api.json.call_args.kwargs["data"])
            self.assertEqual(submitted[0]["tts_conditioning"], "reference_only")
            self.assertEqual(submitted[1], {**submitted[0], "style_prompt": "cheerful"})
            api = MagicMock()
            api.json.return_value = config
            args = client.parser().parse_args(base + ["--tts-conditioning", "reference_plus_continuation",
                                                       "--style-prompt", "calm"])
            with self.assertRaises(client.ClientError):
                client.dispatch(api, args)
            api.json.assert_called_once_with("GET", "/api/config")

    def test_pending_watch_stops_without_automatic_approval(self):
        api=client.DigitalHumanClient(self.settings)
        pending={'status':'audio_review_required','audio_gate':{'status':'review_required'}}
        with patch.object(api,'json',return_value=pending) as request,patch.object(client.time,'sleep') as sleep:
            self.assertEqual(api.watch('a'*32),pending);sleep.assert_not_called()
        request.assert_called_once_with('GET','/api/jobs/'+'a'*32)

    def test_review_binds_explicit_identity_and_does_not_submit_stale(self):
        arguments=client.parser().parse_args(['audio-review','a'*32,'approve','--audio-sha256','b'*64,'--receipt-fingerprint','c'*64])
        api=MagicMock();pending={'status':'audio_review_required','audio_gate':{'audio_sha256':'b'*64,'receipt_fingerprint':'c'*64}}
        api.json.side_effect=[pending,{'status':'completed'}]
        self.assertEqual(client.dispatch(api,arguments)['status'],'completed')
        api.json.assert_any_call('POST','/api/jobs/'+'a'*32+'/audio-review',json={'action':'approve','audio_sha256':'b'*64,'receipt_fingerprint':'c'*64})
        api.reset_mock();api.json.side_effect=None;api.json.return_value={**pending,'audio_gate':{'audio_sha256':'d'*64}}
        with self.assertRaises(client.ClientError):client.dispatch(api,arguments)
        self.assertEqual(api.json.call_count,1)

    def test_gate_evidence_download_is_json_on_constructed_local_route(self):
        api=client.DigitalHumanClient(self.settings)
        with patch.object(api,'json',return_value={'artifacts':{'audio_gate':'https://foreign.example/steal'}}),patch.object(api,'save',return_value=self.directory/'gate.json') as save:
            result=api.download_job('a'*32,self.directory)
        self.assertEqual(set(result),{'audio_gate'});self.assertTrue(str(save.call_args.args[1]).endswith('_audio_gate.json'))
        self.assertEqual(save.call_args.args[0],'/api/jobs/'+'a'*32+'/files/audio_gate?download=true')
    def test_diagnostics_map_download_retains_constructed_authenticated_route(self):
        api=client.DigitalHumanClient(self.settings)
        with patch.object(api,'json',return_value={'artifacts':{},'diagnostics':{'audio_gate':'https://foreign.example/steal'}}),patch.object(api,'save',return_value=self.directory/'gate.json') as save:
            result=api.download_job('a'*32,self.directory)
        self.assertEqual(set(result),{'audio_gate'})
        self.assertEqual(save.call_args.args[0],'/api/jobs/'+'a'*32+'/files/audio_gate?download=true')
    def test_resume_uses_automatic_reassessment_without_human_approval(self):
        api=MagicMock();api.json.return_value={'id':'a'*32,'status':'queued'}
        args=client.parser().parse_args(['resume','a'*32])
        result=client.dispatch(api,args)
        self.assertEqual(result['status'],'queued')
        api.json.assert_called_once_with('POST','/api/jobs/'+'a'*32+'/resume')

    def test_failure_and_busy_response_are_actionable_and_redacted(self):
        api = client.DigitalHumanClient(self.settings)
        response = MagicMock(status_code=409, ok=False)
        response.json.return_value = {"detail": "busy " + self.settings["DIGITAL_HUMAN_TOKEN"]}
        with patch.object(api.session, "request", return_value=response):
            with self.assertRaises(client.ClientError) as error:
                api.request("POST", "/api/jobs")
        self.assertNotIn(self.settings["DIGITAL_HUMAN_TOKEN"], str(error.exception))
        self.assertIn("不会自动重试", str(error.exception))
        with patch.object(api, "json", return_value={"status": "failed", "error": "fixture failure"}):
            with self.assertRaises(client.ClientError):
                api.watch("a" * 32)


if __name__ == "__main__":
    unittest.main()
