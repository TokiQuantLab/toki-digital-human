"""Offline installation regression tests. Uses no host engine, real credentials or media."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"installer"))
import bootstrap
import doctor
import lan
import models
import packages
import paths
import serve


class ShutdownTests(unittest.TestCase):
    def test_ctrl_c_after_shutdown(self):
        server = Mock(started=True, should_exit=True)
        server.run.side_effect = KeyboardInterrupt()
        serve.run_server(server, serve.threading.Event())
        server.run.assert_called_once_with()

    def test_interrupted_start_and_failed_health_remain_errors(self):
        server = Mock(started=False, should_exit=True)
        server.run.side_effect = KeyboardInterrupt()
        failed = serve.threading.Event()
        with self.assertRaises(SystemExit) as caught:
            serve.run_server(server, failed)
        self.assertEqual(caught.exception.code, 130)
        server.started = True
        failed.set()
        with self.assertRaises(SystemExit) as caught:
            serve.run_server(server, failed)
        self.assertEqual(caught.exception.code, 2)


class Response(io.BytesIO):
    def __init__(self,data,status=200,headers=None):
        super().__init__(data)
        self.status=status
        self.headers=headers or {}


class HubTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.row={"relative":"models/test/data.bin","repo":"owner/name","revision":"a"*40,
                  "file":"data.bin","sha256":hashlib.sha256(b"abcdefgh").hexdigest(),"bytes":8}
        self.dest=self.root/self.row["relative"]
        self.dest.parent.mkdir(parents=True)
        self.part=self.dest.with_name(self.dest.name+"."+self.row["sha256"][:12]+".part")

    def test_inventory(self):
        rows=models.inventory()
        self.assertEqual((len(rows),sum(r["bytes"] for r in rows)),(40,11415143306))
        self.assertEqual(len({r["repo"] for r in rows}),7)
        self.assertEqual(len(models.provenance(rows)),10)
        for row in rows:
            self.assertRegex(row["revision"],r"^[0-9a-f]{40}$")
        for group in (*packages.GROUPS, "pip"):
            req=(packages.LOCKS/(group+".txt")).read_text().replace("\\\n"," ").splitlines()
            self.assertTrue(req)
            self.assertTrue(all("--hash=sha256:" in line for line in req))

    def test_resume_and_reuse(self):
        self.part.write_bytes(b"abc")
        def get(url, offset):
            self.assertEqual(offset,3)
            self.assertIn(self.row["revision"],url)
            return Response(b"defgh",206,{"Content-Range":"bytes 3-7/8","Content-Length":"5"})
        self.assertEqual(models.fetch_one(self.root,self.row,get),"downloaded")
        self.assertFalse(self.part.exists())
        self.assertEqual(models.fetch_one(self.root,self.row,lambda *_:self.fail("network")),"reused")
        self.assertEqual(self.dest.read_bytes(),b"abcdefgh")

    def test_restart_when_range_ignored(self):
        self.part.write_bytes(b"abc")
        models.fetch_one(self.root,self.row,lambda *_:Response(b"abcdefgh"))
        self.assertEqual(self.dest.read_bytes(),b"abcdefgh")

    def test_wrong_range_never_appends(self):
        self.part.write_bytes(b"abc")
        with self.assertRaises(ValueError):
            models.fetch_one(self.root,self.row,lambda *_:Response(b"efgh",206,{"Content-Range":"bytes 4-7/8"}))
        self.assertEqual(self.part.read_bytes(),b"abc")
        self.assertFalse(self.dest.exists())

    def test_redirect_limits(self):
        handler=models.HubRedirect()
        for url in ("http://huggingface.co/model","https://assets.invalid/model",
                    "https://huggingface.co:8080/a","https://hf.co.invalid/data"):
            with self.assertRaises(ValueError):
                handler.redirect_request(None,None,302,"",{},url)

    def test_filename_does_not_follow_links(self):
        other=self.root/"other"
        other.write_bytes(b"keep")
        try:
            self.part.symlink_to(other)
        except OSError:
            self.skipTest("filesystem has no symlinks")
        with self.assertRaises(ValueError):
            models.fetch_one(self.root,self.row,lambda *_:self.fail("network"))
        self.assertEqual(other.read_bytes(),b"keep")

    def test_inventory_provenance_and_corruption(self):
        entry=dict(self.row,repo="funasr/demo",relative="models/speech-analysis/demo/model.pt",file="model.pt")
        dest=self.root/entry["relative"]
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"abcdefgh")
        models.process(self.root,[entry])
        models.process(self.root,[entry],verify=True)
        record=self.root/"models/speech-analysis/provenance.json"
        self.assertEqual(json.loads(record.read_text()),models.provenance([entry]))
        record.write_text("[]")
        with self.assertRaises(ValueError):
            models.process(self.root,[entry],verify=True)
        models.process(self.root,[entry])
        dest.write_bytes(b"badbytes")
        with self.assertRaises(ValueError):
            models.process(self.root,[entry],verify=True)
        with self.assertRaises(ValueError):
            models.process(self.root,[entry])
        self.assertEqual(dest.read_bytes(),b"badbytes")

    def test_incomplete_then_resume(self):
        with self.assertRaises(RuntimeError):
            models.fetch_one(self.root,self.row,lambda *_:Response(b"abcd"),attempts=1)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.part.read_bytes(),b"abcd")
        models.fetch_one(self.root,self.row,lambda *_:Response(b"efgh",206,{"Content-Range":"bytes 4-7/8"}))
        self.assertEqual(self.dest.read_bytes(),b"abcdefgh")

    def test_wrong_hash_or_existing_unowned_file(self):
        with self.assertRaises(ValueError):
            models.fetch_one(self.root,self.row,lambda *_:Response(b"12345678"))
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.part.exists())
        self.dest.write_bytes(b"old")
        with self.assertRaises(ValueError):
            models.fetch_one(self.root,self.row,lambda *_:self.fail("must not overwrite"))
        self.assertEqual(self.dest.read_bytes(),b"old")

    def test_reject_bad_locations(self):
        for url in ("http://huggingface.co/file","https://huggingface.co.invalid/file",
                    "https://example.com@huggingface.co/x","https://hf.co.invalid/","https://127.0.0.1/"):
            self.assertFalse(models.allowed(url))
        self.assertTrue(models.allowed("https://cas-bridge.xethub.hf.co/file"))
        for unsafe in ("../x","models/../../x","/etc/passwd"):
            with self.assertRaises(ValueError):
                models.checked_path(self.root,unsafe)
        self.dest.write_bytes(b"foreign")
        try:
            os.link(self.dest,self.part)
        except OSError:
            self.skipTest("filesystem has no hard links")
        with self.assertRaises(ValueError):
            models.checked_path(self.root,self.row["relative"])

    def test_bad_manifest(self):
        p=self.root/"registry.json"
        data=json.loads(models.LOCK.read_text())
        for new in ("../outside","x/test","https://example.org/large"):
            data["sources"][0]["files"][0]["file"]=new
            p.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                models.inventory(p)


class InstallTests(unittest.TestCase):
    def test_pip_isolated_cache_only_after_success(self):
        with tempfile.TemporaryDirectory() as folder:
            rt=Path(folder).resolve()
            cache=rt/"setup-downloads"
            with patch("venv.EnvBuilder.create"), patch.object(packages.subprocess,"run") as run:
                run.side_effect=[None,ConnectionError("offline")]
                with self.assertRaises(ConnectionError):
                    packages.install(rt,{})
                self.assertTrue(paths.owned(cache))
                self.assertFalse((rt/"main/.installed").exists())
                self.assertNotIn("purge",str(run.call_args_list))
                run.reset_mock(side_effect=True)
                packages.install(rt,{})
                calls=[row.args[0] for row in run.call_args_list]
                installs=[args for args in calls if "install" in args]
                self.assertEqual(sum("--resume-retries" in cmd for cmd in installs),4)
                self.assertEqual(sum("--only-binary=:all:" in cmd for cmd in installs),2)
                for cmd in installs:
                    self.assertIn("--require-hashes",cmd)
                    self.assertIn("--isolated",cmd)
                    self.assertEqual(cmd[cmd.index("--cache-dir")+1],str(cache))
                self.assertEqual(calls[-1][-3:],[str(cache),"cache","purge"])

    def test_existing_user_cache_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            rt=Path(directory).resolve()
            cache=rt/"setup-downloads"
            cache.mkdir()
            other=cache/"unrelated"
            other.write_bytes(b"original")
            with patch.object(packages.subprocess,"run") as run:
                with self.assertRaises(ValueError):
                    packages.install(rt,{})
                run.assert_not_called()
                self.assertEqual(other.read_bytes(),b"original")

    @unittest.skipUnless(sys.platform=="linux","Linux process locks")
    def test_exclusive_setup_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            rt=Path(directory).resolve()
            with bootstrap.exclusive(rt):
                with self.assertRaises(RuntimeError):
                    with bootstrap.exclusive(rt):
                        self.fail("two installers may not share a runtime")
            with bootstrap.exclusive(rt):
                self.assertTrue((rt/"setup.lock").is_file())

    @unittest.skipUnless(sys.platform=="linux","Ubuntu launcher")
    def test_new_install_no_start_and_repeat(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            home,rt,config=root/"data space",root/"runtime",root/"settings.json"
            opts=bootstrap.argparse.Namespace(action="install",home=str(home),no_start=True)
            entry={"relative":"models/speech-analysis/demo/model.pt","repo":"funasr/demo",
                   "revision":"a"*40,"file":"model.pt","bytes":1,"sha256":hashlib.sha256(b"x").hexdigest()}
            fetch=models.fetch_one
            requests=[]
            def offline(url,offset):
                requests.append(url)
                return Response(b"x")
            with (patch.object(bootstrap,"CONFIG",config),
                  patch.object(paths,"runtime",return_value=rt),patch.object(bootstrap,"runtime",return_value=rt),
                  patch.object(bootstrap,"space"),patch.object(doctor,"host_checks",return_value=[]),
                  patch.object(doctor,"guard_ports"),patch.object(doctor,"guard_container"),
                  patch.object(doctor,"probe",return_value="checked-image"),
                  patch.object(packages,"install"),patch.object(packages,"smoke"),
                  patch.object(models,"inventory",return_value=[entry]),
                  patch.object(models,"fetch_one",side_effect=lambda p,r:fetch(p,r,offline)),
                  patch.object(bootstrap.subprocess,"run") as run,patch.object(os,"execve") as execute):
                self.assertEqual(bootstrap.run(opts),0)
                self.assertTrue(paths.owned(rt) and paths.owned(home))
                self.assertEqual(json.loads(config.read_text()),{"home":str(home)})
                self.assertEqual(len(list((home/"remote-access").glob("*.zip"))),2)
                (home/"profiles/user").write_bytes(b"keep")
                self.assertEqual(bootstrap.run(opts),0)
                self.assertEqual((home/"profiles/user").read_bytes(),b"keep")
                self.assertEqual(len(requests),1)
                run.assert_not_called()
                execute.assert_not_called()

    def test_remote_docker_context_blocked(self):
        with patch.object(doctor.shutil,"which",return_value="/usr/bin/docker"), \
                patch.object(doctor,"probe") as probe:
            self.assertIn("本机",doctor.docker_problem({"DOCKER_HOST":"ssh://invalid.example"}))
            probe.assert_not_called()

    def test_docker_access_diagnostics(self):
        with patch.object(doctor.shutil,"which",return_value="/usr/bin/docker"), \
                patch.object(Path,"is_socket",return_value=True), \
                patch.object(doctor.os,"access",return_value=False):
            self.assertIn("没有访问权限",doctor.docker_problem({"DOCKER_HOST":"unix:///var/run/docker.sock"}))

    def test_incomplete_and_resumed_volumes(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory).resolve()
            row={"relative":"models/x/test.bin","sha256":"a"*64,"bytes":64}
            p=base/"models/x/test.bin.aaaaaaaaaaaa.part"
            p.parent.mkdir(parents=True)
            p.write_bytes(bytes(44))
            unit=bootstrap.GIB
            with patch.object(bootstrap,"wsl_volume",return_value=None), \
                    patch.object(bootstrap.shutil,"disk_usage",return_value=bootstrap.argparse.Namespace(free=2*unit+20)):
                bootstrap.space(base,base,[row],{},False)
                p.write_bytes(bytes(43))
                with self.assertRaises(RuntimeError):
                    bootstrap.space(base,base,[row],{},False)

    def test_wsl_space_includes_runtime_and_docker_on_same_partition(self):
        import types
        with tempfile.TemporaryDirectory() as directory:
            volume=Path(directory).resolve()
            rt=Path("/")
            saved=Path.stat
            def fake_stat(p,*args,**kwargs):
                if p==volume:
                    return types.SimpleNamespace(st_dev=314159,st_mode=0o040700)
                return saved(p,*args,**kwargs)
            def usage(p):
                return types.SimpleNamespace(free=(43 if p==volume else 900)*bootstrap.GIB)
            with patch.object(bootstrap,"wsl_volume",return_value=volume), \
                    patch.object(doctor,"probe",side_effect=[None,str(rt)]), \
                    patch.object(Path,"stat",fake_stat), \
                    patch.object(packages,"ready",return_value=False), \
                    patch.object(bootstrap.shutil,"disk_usage",side_effect=usage):
                with self.assertRaises(RuntimeError):
                    bootstrap.space(volume,rt,[],{},True)

    def test_separate_home_and_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve()
            project=root/"code"
            project.mkdir()
            home=root/"用户 data"
            paths.validate_location(home,project)
            paths.claim(home)
            paths.validate_location(home,project)
            self.assertTrue(paths.owned(home))
            foreign=root/"foreign"
            foreign.mkdir()
            (foreign/"record").write_text("untouched")
            for path in (project,project/"models",root,foreign):
                with self.assertRaises(ValueError):
                    paths.validate_location(path,project)
            self.assertEqual((foreign/"record").read_text(),"untouched")
            with patch.dict(os.environ,{"DIGITAL_HUMAN_PYTHON":"unsafe","COMPOSE_FILE":"foreign",
                                         "DIGITAL_HUMAN_REMOTE_AUTH":"foreign","HEYGEM_URL":"foreign"}):
                env=paths.environment(home)
            for k in ("DIGITAL_HUMAN_HOME","DIGITAL_HUMAN_DATA_ROOT","DIGITAL_HUMAN_ROOT"):
                self.assertEqual(env[k],str(home))
            self.assertNotIn("COMPOSE_FILE",env)
            self.assertNotEqual(env["DIGITAL_HUMAN_REMOTE_AUTH"],"foreign")
            self.assertTrue(Path(env["DIGITAL_HUMAN_RENDER_TEMP"]).is_relative_to(home))
            self.assertTrue(Path(env["DIGITAL_HUMAN_ALIGNER_MODEL"]).is_relative_to(home))
            self.assertTrue(Path(env["DIGITAL_HUMAN_JOB_RECOVERY"]).is_relative_to(home))

    def test_port_conflicts_stop_before_download_or_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder).resolve()/"new"
            args=bootstrap.argparse.Namespace(action="install",home=str(home))
            with patch.object(doctor,"busy",return_value=True), patch.object(bootstrap,"claim") as claim, \
                    patch.object(packages,"install") as install,patch.object(models,"process") as fetch, \
                    patch.object(sys,"platform","linux"):
                with self.assertRaises(RuntimeError):
                    bootstrap.run(args)
                self.assertFalse(home.exists())
                claim.assert_not_called()
                install.assert_not_called()
                fetch.assert_not_called()

    def test_other_container_never_reused(self):
        with patch.object(doctor,"probe",side_effect=[paths.CONTAINER,json.dumps({
            "Mounts":[],"State":{"Running":False},"Config":{"Image":paths.IMAGE,"Labels":{}}})]):
            with self.assertRaises(RuntimeError):
                doctor.guard_container({},Path("/example"))

    def test_gateway_and_kits(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve()
            host=".".join(["10","88","1","3"])
            for value in ("0.0.0.0","127.0.0.1","203.0.113.1","::1"):
                with self.assertRaises(ValueError):
                    lan.address(value)
            payload, credentials=lan.settings(root,host,False)
            self.assertNotIn(payload["gateway_token"],credentials)
            self.assertNotIn(payload["cookie_secret"],credentials)
            paths.write_atomic(root/"credentials.env",credentials)
            paths.write_atomic(root/"remote-auth.json",json.dumps(payload))
            self.assertEqual(lan.settings(root,host,False),(payload,credentials))
            self.assertNotEqual(lan.settings(root,host,True)[0]["access_token_sha256"],payload["access_token_sha256"])
            bootstrap.export_clients(root)
            files=list((root/"remote-access").glob("*.zip"))
            self.assertEqual(len(files),2)
            for archive in files:
                with zipfile.ZipFile(archive) as z:
                    for entry in z.namelist():
                        self.assertNotIn(Path(entry).suffix,(".env",".key",".crt",".json"))
                        self.assertNotIn(entry,("AGENTS.md","DEVELOPMENT.md","docs/DESIGN.md"))
                        self.assertNotIn(payload["gateway_token"].encode(),z.read(entry))


if __name__=="__main__":
    unittest.main()
