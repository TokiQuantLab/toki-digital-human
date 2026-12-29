import errno,importlib.util,json,os,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import render_storage as storage
from job_persistence import save

class StorageTests(unittest.TestCase):
    def test_picture_repack_capacity_blocks_without_gpu_or_media_execution(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);a=p/'audio.wav';v=p/'picture.mp4';a.write_bytes(b'a'*1024**2);v.write_bytes(b'v'*3*1024**2)
            with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=70*1024**2)), \
                 patch.object(storage.subprocess,'run') as execute:
                with self.assertRaises(storage.RenderStorageError):storage.plan_repack(a,v,p)
                execute.assert_not_called()
            with patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=200*1024**2)):
                receipt=storage.plan_repack(a,v,p)
                self.assertFalse(receipt['gpu_render']);self.assertEqual(receipt['scratch_required_bytes'],0)
                self.assertEqual(receipt['status'],'ready')

    def test_capacity_scales_with_duration_and_blocks_before_gpu(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);audio=p/'audio.wav';video=p/'video.mp4'
            sf.write(audio,np.zeros(16000),16000,subtype='PCM_16');video.write_bytes(b'fixture')
            metadata=json.dumps({'streams':[{'codec_type':'video','avg_frame_rate':'30','width':960,'height':1280}]})
            with patch.object(storage.subprocess,'check_output',return_value=metadata), \
                 patch.object(storage.shutil,'disk_usage',return_value=SimpleNamespace(free=2*1024**3)):
                short=storage.plan(audio,video,p/'scratch',p/'delivery')
                self.assertEqual(short['status'],'ready')
                with patch.object(storage.sf,'info',return_value=SimpleNamespace(frames=48000*273,samplerate=48000)):
                    with self.assertRaises(storage.RenderStorageError) as error:storage.plan(audio,video,p/'scratch',p/'delivery')
                self.assertGreater(error.exception.receipt['scratch_required_bytes'],short['scratch_required_bytes']*10)

    def test_staged_inputs_are_identical_and_cannot_overwrite_conflicting_content(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);a=p/'a.wav';v=p/'v.mp4';a.write_bytes(b'original audio');v.write_bytes(b'original video')
            rows=storage.stage_inputs(a,v,p/'scratch')
            self.assertEqual(rows[0]['sha256'],storage.sha(a))
            (p/'scratch/a.wav').write_bytes(b'different')
            with self.assertRaises(ValueError):storage.stage_inputs(a,v,p/'scratch')
            self.assertEqual(a.read_bytes(),b'original audio')

    def test_primary_io_error_retains_receipt_in_recovery_and_later_migrates(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);primary=p/'primary.json';recovery=p/'recovery';job={'id':'a'*32,'updated_at':2,'status':'failed'}
            original=Path.write_text
            def fail_primary(path,*args,**kwargs):
                if path==primary.with_suffix('.json.tmp'):raise OSError(errno.EIO,'simulated primary I/O')
                return original(path,*args,**kwargs)
            with patch.object(Path,'write_text',new=fail_primary):self.assertFalse(save(job,primary,recovery))
            self.assertEqual(json.loads((recovery/'primary.json').read_text())['persistence']['active'],'recovery')
            self.assertTrue(save(job,primary,recovery))
            self.assertEqual(json.loads(primary.read_text())['persistence']['active'],'primary')
            self.assertFalse((recovery/'primary.json').exists())

    def test_cleanup_removes_only_verified_duplicates_and_preserves_unique_or_outside_files(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);scratch=p/'scratch';scratch.mkdir();id='c'*32
            source=scratch/f'{id}_audio.wav';source.write_bytes(b'unchanged')
            canonical=p/'canonical.wav';canonical.write_bytes(b'unchanged')
            row={'source':source,'canonical':canonical,'sha256':storage.sha(source)}
            receipt=storage.cleanup_staged([row],scratch,id)
            self.assertEqual(receipt['released_bytes'],9);self.assertFalse(source.exists())
            self.assertEqual(canonical.read_bytes(),b'unchanged')
            source.write_bytes(b'unique')
            receipt=storage.cleanup_staged([row],scratch,id)
            self.assertTrue(source.exists());self.assertEqual(receipt['status'],'partial')
            with self.assertRaises(ValueError):storage.cleanup_staged([dict(row,source=p/'outside')],scratch,id)

    def test_restoration_prefers_newer_recovery_receipt_and_safe_sdk_roots(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ,{'DIGITAL_HUMAN_HOME':d,'DIGITAL_HUMAN_JOB_RECOVERY':d+'/recovery'}):
                spec=importlib.util.spec_from_file_location('isolated_storage_app',ROOT/'app.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
            id='b'*32;recovery=Path(d)/'recovery';recovery.mkdir(exist_ok=True)
            old={'id':id,'updated_at':1,'status':'failed','files':{},'error':'stale'}
            new=dict(old,updated_at=2,error='correct failure')
            (m.JOB_DIR/f'{id}.json').write_text(json.dumps(old));(recovery/f'{id}.json').write_text(json.dumps(new))
            m._restore_jobs();self.assertEqual(m.jobs[id]['error'],'correct failure')
            self.assertFalse((recovery/f'{id}.json').exists())
            m.RENDER_TEMP_DIR=Path(d)/'scratch';m.RENDER_TEMP_DIR.mkdir()
            sdk=m.RENDER_TEMP_DIR/f'{id}-r.mp4';sdk.write_bytes(b'fixture')
            self.assertEqual(m._resolve_output('/code/data/temp/'+sdk.name),sdk)
            with self.assertRaises(RuntimeError):m._resolve_output('../secret')
            m.jobs[id]={'id':id,'status':'running','files':{}}
            a=Path(d)/'audio.wav';v=Path(d)/'video.mp4';a.write_bytes(b'a');v.write_bytes(b'v')
            failure=storage.RenderStorageError({'status':'insufficient_space'})
            with patch.object(m,'plan_render_storage',side_effect=failure),patch.object(m,'_compose') as compose:
                with self.assertRaises(storage.RenderStorageError):m._render_video(id,a,v)
                compose.assert_not_called()
            self.assertEqual(m.jobs[id]['render_storage']['status'],'insufficient_space')
            original=Path.open;primary=m.LOG_DIR/f'{id}.log'
            def log_failure(path,*args,**kwargs):
                if path==primary:raise OSError(errno.EIO,'simulated log disk I/O')
                return original(path,*args,**kwargs)
            with patch.object(Path,'open',new=log_failure):m._log(id,'failure receipt must still be reachable')
            self.assertIn('failure receipt', (m.JOB_RECOVERY_DIR/f'{id}.log').read_text())

if __name__=='__main__':unittest.main()
