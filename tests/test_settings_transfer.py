"""Portable preferences backend integration and transfer progress regression."""
from pathlib import Path
import tempfile
import unittest

from shiye.config import Settings
from shiye.store import Store
from shiye.sync import Sync
from tests.test_config_sync import FakeGitHub, REPO, configuration
from tests.test_chunked import MemoryGitHub
from shiye.chunked import ChunkedRepository, CHUNK_SIZE

ROOT = Path(__file__).resolve().parents[1]


class SettingsTransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.root = Path(self.temp.name)
        self.store = Store(self.root/'one')
        self.settings = Settings(self.store.root)
        self.settings.update(repo=REPO)
        self.settings.set_secret('github_token','fake-only')
        self.remote = FakeGitHub()
        self.sync = Sync(self.store,self.settings,lambda token:self.remote)
    def tearDown(self): self.temp.cleanup()
    def test_no_ai_preferences_upload_and_new_device_restores(self):
        self.settings.update(sync_minutes=17)
        result = self.sync.sync_config()
        self.assertEqual(result['config_status'],'uploaded')
        config = self.remote.read_config()
        self.assertEqual(config['format_version'],2)
        self.assertEqual(config['preferences']['sync_minutes'],17)
        self.assertEqual(config['api_key'],'')
        peer = Store(self.root/'two')
        prefs = Settings(peer.root)
        prefs.update(repo=REPO,github_proxy='http://127.0.0.1:9000')
        prefs.set_secret('github_token','device-two-pat')
        result = Sync(peer,prefs,lambda token:self.remote).sync_config()
        self.assertEqual(result['config_status'],'restored')
        self.assertEqual(prefs.get('sync_minutes'),17)
        self.assertEqual(prefs.get('github_proxy'),'http://127.0.0.1:9000')
        self.assertEqual(prefs.secret('github_token'),'device-two-pat')
    def test_legacy_v1_config_is_upgraded_without_false_conflict(self):
        legacy = {k:v for k,v in configuration().items() if k!='preferences'}
        legacy['format_version']=1
        self.remote.put_config(legacy)
        self.settings.import_ai_config(legacy,REPO)
        self.settings.update(ai_config_sha=self.remote.contents(REPO)['ai-config.json'])
        self.assertEqual(self.sync.sync_config()['config_status'],'uploaded')
        self.assertEqual(self.remote.read_config()['format_version'],2)
    def test_remote_v1_model_edit_restores_without_false_preferences_conflict(self):
        legacy = {k:v for k,v in configuration().items() if k!='preferences'}
        legacy['format_version']=1
        self.remote.put_config(legacy)
        self.settings.import_ai_config(legacy,REPO)
        self.settings.update(ai_config_sha=self.remote.contents(REPO)['ai-config.json'])
        self.remote.put_config({**legacy,'model':'remote-v1-edit'})
        self.assertEqual(self.sync.sync_config()['config_status'],'restored')
        self.assertEqual(self.settings.get('model'),'remote-v1-edit')

    def test_chunk_progress_is_completed_bytes_and_commit_is_a_separate_stage(self):
        memory = MemoryGitHub()
        events = []
        memory._progress = lambda stage,completed,total: events.append((stage,completed,total))
        repo = ChunkedRepository(memory,self.root/'cache',workers=1)
        data = b'A'*CHUNK_SIZE + b'B'*CHUNK_SIZE + b'C'*100
        repo.upload(REPO,data,None)
        uploads = [v for v in events if v[0]=='上传变化块']
        self.assertEqual(uploads[0][1],0)
        self.assertEqual(uploads[-1][1],len(data))
        self.assertTrue(all(v[2]==len(data) for v in uploads))
        self.assertTrue(any(v[0]=='提交远端版本' and v[2]==0 for v in events))
        events.clear()
        download=ChunkedRepository(memory,self.root/'peer-cache',workers=1)
        meta=download.metadata(REPO)
        self.assertEqual(download.download(REPO,meta),data)
        received=[v for v in events if v[0]=='接收数据块']
        self.assertEqual(received[-1][1:],(len(data),len(data)))


if __name__=='__main__': unittest.main()
