import contextlib
import io
import json
import tempfile
import unittest
from unittest.mock import patch

from cloud_backup.archive import Repository, digest, pack, safe_path, unpack
from cloud_backup.files import bytes_source, destination, install_files
from cloud_backup.state import State, next_run
from cloud_backup.control import save_config, profile, configuration, page_data
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


class MemoryRemote:
    def __init__(self): self.objects = {}; self.puts = []
    def prepare(self): pass
    def exists(self, name): return name in self.objects
    def put(self, name, value): self.objects[name] = value; self.puts.append(name)
    def get(self, name, limit=10**10):
        if name not in self.objects: raise FileNotFoundError(name)
        if len(self.objects[name]) > limit: raise ValueError('limit')
        return self.objects[name]
    def rename(self, source, target): self.objects[target]=self.objects.pop(source)
    def delete(self, name): self.objects.pop(name, None)
    def list(self, directory): return [p.split('/',1)[1] for p in self.objects if p.startswith(directory+'/')]


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.remote = MemoryRemote()
        self.repo = Repository(self.remote, 'test', 'a'*32, 'Секрет 42')
        self.entries = [('index.json', bytes_source(b'{"version":1}')), ('files/work.txt', bytes_source('Робота учня'.encode()))]

    def test_incremental_roundtrip_reuses_unchanged_and_transfers_change(self):
        first = self.repo.backup(self.entries)
        self.assertEqual(dict(self.repo.read(first['snapshot'])), {'index.json':b'{"version":1}', 'files/work.txt':'Робота учня'.encode()})
        self.remote.puts = []
        repeated = self.repo.backup(self.entries)
        self.assertEqual(repeated['reused_bytes'], first['original_bytes'])
        self.assertFalse(any(p.startswith('blocks/') for p in self.remote.puts))
        self.remote.puts = []
        self.repo.backup([self.entries[0], ('files/work.txt', bytes_source(b'changed'))])
        self.assertEqual(sum(p.startswith('blocks/') for p in self.remote.puts), 1)

    def test_zip_with_and_without_password(self):
        for password in ('', 'пароль'):
            repo = Repository(MemoryRemote(), 'test', 'b'*32, password)
            run = repo.backup(self.entries, archive_format='zip')
            self.assertIn('files/work.txt', dict(repo.read(run['snapshot'])))
            raw = repo.remote.get('snapshots/'+run['snapshot'])
            self.assertIn('index.json', unpack(raw, password))

    def test_plain_repository_cannot_silently_mix_password_protected_blocks(self):
        remote=MemoryRemote();plain=Repository(remote,'test','c'*32)
        plain.backup(self.entries)
        before=remote.objects.copy()
        with self.assertRaises(ValueError):Repository(remote,'test','c'*32,'new-password').backup(self.entries)
        self.assertEqual(before,remote.objects)

    def test_wrong_password_does_not_publish_or_mutate(self):
        self.repo.backup(self.entries)
        before = self.remote.objects.copy()
        with self.assertRaises(Exception):
            Repository(self.remote,'test','a'*32,'wrong').backup(self.entries)
        self.assertEqual(before, self.remote.objects)

    def test_corrupt_block_rejected_before_new_snapshot(self):
        run = self.repo.backup(self.entries)
        block = next(p for p in self.remote.objects if p.startswith('blocks/'))
        self.remote.objects[block] = pack([('data', b'bad')], self.repo.password)
        with self.assertRaises(ValueError): self.repo.backup(self.entries)
        with self.assertRaises(ValueError): dict(self.repo.read(run['snapshot']))
        self.assertEqual(len(self.repo.snapshots()), 1)

    def test_interrupted_upload_preserves_previous_snapshot(self):
        old = self.repo.backup(self.entries)
        original_put = self.remote.put
        def fail(name, data):
            if name.startswith('blocks/'): raise OSError('offline')
            original_put(name,data)
        self.remote.put = fail
        with self.assertRaises(OSError): self.repo.backup([('changed', bytes_source(b'new'))])
        self.assertIn('index.json', dict(self.repo.read(old['snapshot'])))
        self.assertEqual(len(self.repo.snapshots()), 1)

    def test_snapshot_is_not_published_when_final_readback_is_corrupt(self):
        self.repo.backup(self.entries)
        previous=self.repo.snapshots()
        get=self.remote.get
        def corrupt(name,limit=10**10):
            return b'corrupt readback' if name.startswith('snapshots/') and name.endswith('.partial') else get(name,limit)
        self.remote.get=corrupt
        with self.assertRaises(ValueError):self.repo.backup(self.entries)
        self.assertEqual(self.repo.snapshots(),previous)

    def test_repository_header_is_verified_before_publishing_any_snapshot(self):
        put=self.remote.put
        def corrupt(name,value):
            put(name,b'broken' if name=='repository.zip' else value)
        self.remote.put=corrupt
        with self.assertRaises(Exception):self.repo.backup(self.entries)
        self.assertFalse(self.repo.snapshots())

    def test_missing_block_rejected(self):
        run = self.repo.backup(self.entries)
        self.remote.objects.pop(next(p for p in self.remote.objects if p.startswith('blocks/')))
        with self.assertRaises(FileNotFoundError): dict(self.repo.read(run['snapshot']))

    def test_other_app_and_scope_rejected(self):
        self.repo.backup(self.entries)
        with self.assertRaises(ValueError): Repository(self.remote,'other','a'*32,self.repo.password).open()
        with self.assertRaises(ValueError): self.repo.open(scope='server')

    def test_traversal_and_bomb_limits(self):
        for name in ('../x','/x','a/../x','a\\x','a//x','a/./x','C:/x'):
            with self.assertRaises(ValueError): safe_path(name)
        with self.assertRaises(ValueError): unpack(pack([('data', b'x'*1000)]), limit=999)

    def test_pruning_keeps_newest_and_shared_blocks(self):
        with patch('cloud_backup.archive.time.time', return_value=1000000000):
            first = self.repo.backup(self.entries)
        latest = self.repo.backup(self.entries)
        self.repo.prune()
        self.assertNotIn(first['snapshot'], self.repo.snapshots())
        self.assertEqual(self.repo.snapshots(), [latest['snapshot']])
        self.assertIn('index.json', dict(self.repo.read(latest['snapshot'])))

    def test_pruning_by_keep_count_retains_at_least_five_successful_backups(self):
        created = []
        for idx in range(7):
            with patch('cloud_backup.archive.time.time', return_value=1700000000 + idx * 10):
                created.append(self.repo.backup(self.entries)['snapshot'])
        self.repo.prune(keep_count=6)
        self.assertEqual(self.repo.snapshots(), list(reversed(created[1:])))
        # Even if a smaller limit is passed directly, at least 5 newest stay intact.
        self.repo.prune(keep_count=2)
        self.assertEqual(self.repo.snapshots(), list(reversed(created[2:])))
        self.assertEqual(len(self.repo.snapshots()), 5)
        for snap in self.repo.snapshots():
            self.assertIn('index.json', dict(self.repo.read(snap)))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = State(self.temp.name, 'server secret')
    def tearDown(self): self.temp.cleanup()

    def test_secrets_encrypted_and_never_in_page(self):
        c = save_config(self.state, 1, 'personal', {'provider':'nextcloud', 'password':'private-pass','app_password':'private-app','materials':'on','students':'on'})
        self.assertNotIn(b'private-pass', (Path(self.temp.name)/'control.sqlite3').read_bytes())
        self.assertEqual(configuration(self.state,1,'personal')['password'],'private-pass')
        page = page_data(self.state,1,'personal')
        self.assertNotIn('private-pass', json.dumps(page))
        self.assertNotIn('private-app', json.dumps(page))
        self.assertEqual(len(c['repository']),32)

    def test_password_rotation_changes_repository(self):
        c = save_config(self.state,1,'personal', {'password':'first'})
        d = save_config(self.state,1,'personal', {'password':'second'})
        self.assertNotEqual(c['repository'],d['repository'])

    def test_personal_and_server_configs_independent(self):
        save_config(self.state,1,'personal', {'password':'one'})
        save_config(self.state,1,'server', {'password':'two'})
        self.assertEqual(configuration(self.state,1,'personal')['password'],'one')
        self.assertEqual(configuration(self.state,1,'server')['password'],'two')

    def test_keep_count_validation_and_minimum_five_floor(self):
        default_cfg = configuration(self.state, 1, 'personal')
        self.assertEqual(default_cfg['keep_count'], 30)
        saved = save_config(self.state, 1, 'personal', {'provider': 'nextcloud', 'keep_count': '7',
                                                       'confirm_keep_reduction': 'on'})
        self.assertEqual(saved['keep_count'], 7)
        with self.assertRaises(ValueError):
            save_config(self.state, 1, 'personal', {'provider': 'nextcloud', 'keep_count': '6'})
        self.assertEqual(page_data(self.state, 1, 'personal')['backup']['keep_count'], 7)
        for bad in ('4', '0', '-3', '', 'abc', '5.5', '366'):
            with self.assertRaises(ValueError):
                save_config(self.state, 1, 'personal', {'provider': 'nextcloud', 'keep_count': bad})
        self.assertEqual(configuration(self.state, 1, 'personal')['keep_count'], 7)
        # Stored values below 5 are safely clamped up to 5 when read.
        self.state.save(profile(1, 'personal'), {**saved, 'keep_count': 2})
        self.assertEqual(configuration(self.state, 1, 'personal')['keep_count'], 5)
        # String/legacy keep_count in saved config does not crash save_config comparison.
        self.state.save(profile(1, 'personal'), {**saved, 'keep_count': '12'})
        updated = save_config(self.state, 1, 'personal', {'provider': 'nextcloud', 'keep_count': '10',
                                                          'confirm_keep_reduction': 'on'})
        self.assertEqual(updated['keep_count'], 10)

    def test_unsupported_provider_cannot_be_saved_or_constructed(self):
        from cloud_backup.remote import transport
        for provider in ('google', 'unknown'):
            with self.assertRaises(ValueError):
                save_config(self.state, 1, 'personal', {'provider':provider})
            with patch('cloud_backup.remote.request') as http:
                with self.assertRaises(ValueError):
                    transport({'provider':provider}, 'schoolwork', 'a'*32)
                http.assert_not_called()
        self.assertEqual(self.state.config(profile(1,'personal')), {})

    def test_legacy_google_schedule_is_disabled_without_network_access(self):
        config = {'provider':'google','scope':'personal','repository':'a'*32,
                  'automatic':True,'hour':2,'frequency':'daily'}
        self.state.save(profile(1,'personal'), config)
        with self.state.db() as db:
            db.execute('UPDATE configs SET due=0')
        with patch('cloud_backup.remote.request') as http:
            self.state.tick(object())
            http.assert_not_called()
        self.assertFalse(self.state.config(profile(1,'personal'))['automatic'])
        self.assertEqual(self.state.history(1), [])
        with self.state.db() as db:
            self.assertIsNone(db.execute('SELECT due FROM configs').fetchone()[0])

    def test_queued_google_job_fails_without_network_access(self):
        job = self.state.enqueue(1,'backup',{'config':{'provider':'google','scope':'personal','repository':'a'*32}})
        class Adapter:
            app = 'schoolwork'
            def authorize(self, *args): pass
            def notify(self, *args): pass
        with patch('cloud_backup.remote.request') as http:
            self.state.tick(Adapter())
            http.assert_not_called()
        self.assertEqual(self.state.history(1)[0]['status'], 'failed')

    def test_queue_is_durable_and_refuses_overlapping_jobs(self):
        job = self.state.enqueue(1,'backup',{'config':{'password':'secret'}})
        with self.assertRaises(ValueError): self.state.enqueue(1,'backup',{})
        self.assertEqual(State(self.temp.name,'server secret').history(1)[0]['id'],job)
        self.assertNotIn(b'"password": "secret"', (Path(self.temp.name)/'control.sqlite3').read_bytes())

    def test_kyiv_schedule_and_monday_weekly(self):
        now = datetime(2026,11,1,3,0,tzinfo=ZoneInfo('Europe/Kyiv'))
        weekly = datetime.fromtimestamp(next_run(2,'weekly',now), ZoneInfo('Europe/Kyiv'))
        self.assertEqual((weekly.day,weekly.hour,weekly.weekday()), (2,2,0))
        daily = datetime.fromtimestamp(next_run(2,'daily',now),ZoneInfo('Europe/Kyiv'))
        self.assertEqual(daily.day,2)

    def test_expired_exports_and_abandoned_work_are_cleaned_while_queue_is_idle(self):
        import os,time
        root=Path(self.temp.name)
        exported=root/('a'*32+'.zip');exported.write_bytes(b'derived archive')
        abandoned=root/'cloud-archive-abandoned';abandoned.mkdir();(abandoned/'temporary').write_bytes(b'partial')
        kept=root/'kept-data';kept.mkdir();(kept/'work').write_bytes(b'original')
        for path in (exported,abandoned,kept):os.utime(path,(time.time()-90000,time.time()-90000))
        self.state.tick(object())
        self.assertFalse(exported.exists());self.assertFalse(abandoned.exists())
        self.assertEqual((kept/'work').read_bytes(),b'original')

    def test_file_install_rolls_back_and_refuses_overwrite(self):
        root = Path(self.temp.name)
        src = root/'source'; src.write_bytes(b'work')
        target = root/'out'/'work'
        with self.assertRaises(RuntimeError):
            with install_files([(src,target)]): raise RuntimeError('DB failure')
        self.assertFalse(target.exists())
        target.write_bytes(b'old')
        with self.assertRaises(FileExistsError):
            with install_files([(src,target)]): pass
        self.assertEqual(target.read_bytes(),b'old')

    def test_clear_history_keeps_active_and_other_scope_and_removes_download_zip(self):
        done_id = self.state.enqueue(1, 'download', {'config': {'scope': 'personal', 'repository': 'a'*32}})
        zip_path = Path(self.temp.name) / (done_id + '.zip')
        zip_path.write_bytes(b'zip')
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (done_id,))
        failed_id = self.state.enqueue(1, 'backup', {'config': {'scope': 'personal', 'repository': 'a'*32}})
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='failed' WHERE id=?", (failed_id,))
        other_scope_id = self.state.enqueue(1, 'backup', {'config': {'scope': 'server', 'repository': 'b'*32}})
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (other_scope_id,))
        queued_id = self.state.enqueue(1, 'backup', {'config': {'scope': 'personal', 'repository': 'a'*32}})
        removed = self.state.clear_history(1, scope='personal')
        self.assertEqual(removed, 2)
        self.assertFalse(zip_path.exists())
        remaining = {r['id']: r['status'] for r in self.state.history(1)}
        self.assertEqual(remaining, {queued_id: 'queued', other_scope_id: 'completed'})

    def test_notices_stats_mark_seen_and_clear_notices(self):
        self.state.notice(1, 'Резервну копію створено', 'Успішно')
        self.state.notice(1, 'Помилка резервного копіювання / відновлення', 'Збій')
        data = page_data(self.state, 1, 'personal')
        self.assertEqual(data['notices_stats'], {'total': 2, 'unread': 2, 'read': 0, 'unread_errors': 1})
        self.state.mark_seen(1, 'personal')
        after_read = page_data(self.state, 1, 'personal')
        self.assertEqual(after_read['notices_stats'], {'total': 2, 'unread': 0, 'read': 2, 'unread_errors': 0})
        self.assertEqual(self.state.clear_notices(1, 'personal'), 2)
        self.assertEqual(page_data(self.state, 1, 'personal')['notices_stats'], {'total': 0, 'unread': 0, 'read': 0, 'unread_errors': 0})

    def test_notices_are_scope_specific(self):
        self.state.notice(1, 'Резервну копію створено', 'personal', scope='personal')
        self.state.notice(1, 'Помилка резервного копіювання / відновлення', 'server', scope='server')
        self.assertEqual(len(page_data(self.state, 1, 'personal')['backup_notices']), 1)
        self.assertEqual(len(page_data(self.state, 1, 'server')['backup_notices']), 1)
        self.assertEqual(self.state.clear_notices(1, 'personal'), 1)
        self.assertEqual(len(page_data(self.state, 1, 'personal')['backup_notices']), 0)
        self.assertEqual(len(page_data(self.state, 1, 'server')['backup_notices']), 1)

    def test_history_is_filtered_by_scope_before_limit(self):
        personal = self.state.enqueue(1, 'backup', {'config': {'scope': 'personal', 'repository': 'a' * 32}})
        with self.state.db() as db:
            db.execute("UPDATE jobs SET status='completed' WHERE id=?", (personal,))
        for _ in range(31):
            job = self.state.enqueue(1, 'backup', {'config': {'scope': 'server', 'repository': 'b' * 32}})
            with self.state.db() as db:
                db.execute("UPDATE jobs SET status='completed' WHERE id=?", (job,))
        personal_data = page_data(self.state, 1, 'personal')
        server_data = page_data(self.state, 1, 'server')
        self.assertEqual(len(personal_data['jobs']), 1)
        self.assertEqual(personal_data['jobs_stats']['total'], 1)
        self.assertEqual(len(server_data['jobs']), 30)
        self.assertEqual(server_data['jobs_stats']['total'], 30)

    def test_snapshot_cache_survives_history_clear_and_is_scope_specific(self):
        snapshot = '1700000000000-' + 'a' * 32 + '.zip'
        self.state.cache_snapshots(1, 'personal', 'a' * 32, [snapshot])
        self.assertEqual(self.state.cached_snapshots(1, 'personal', 'a' * 32), [snapshot])
        self.assertEqual(self.state.cached_snapshots(1, 'server', 'a' * 32), [])
        self.state.clear_history(1, 'personal')
        self.assertEqual(self.state.cached_snapshots(1, 'personal', 'a' * 32), [snapshot])
        self.state.save(profile(1, 'personal'), {
            'provider': 'nextcloud', 'repository': 'a' * 32, 'scope': 'personal',
            'format': 'incremental', 'materials': True, 'students': True,
            'student_files': True, 'automatic': False, 'hour': 2, 'frequency': 'daily',
            'keep_count': 30})
        self.assertEqual(page_data(self.state, 1, 'personal')['snapshots'], [snapshot])


class QueueExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.state=State(self.temp.name,'server-secret')
        self.remote=MemoryRemote()
        self.config={'provider':'nextcloud','scope':'personal','repository':'f'*32,'format':'incremental','password':'p','hour':2,'frequency':'daily','automatic':True}
        self.notified=[]
        outer=self
        class Adapter:
            app='test'
            def authorize(self,owner,scope): pass
            @contextlib.contextmanager
            def snapshot(self,owner,config): yield [('index.json',bytes_source(b'{}'))]
            def notify(self,owner,title,body): outer.notified.append(title)
        self.adapter=Adapter()
        self.patch=patch('cloud_backup.remote.transport',return_value=self.remote);self.patch.start();self.addCleanup(self.patch.stop)

    def test_manual_and_due_schedule_finish_with_notifications(self):
        self.state.enqueue(1,'backup',{'config':self.config})
        self.state.tick(self.adapter)
        self.assertEqual(self.state.history(1)[0]['status'],'completed')
        self.state.save('1/personal',self.config)
        with self.state.db() as db: db.execute('UPDATE configs SET due=0')
        self.state.tick(self.adapter)
        self.assertEqual(len(self.notified),2)
        self.assertEqual(len(self.state.notices(1)),2)
        with self.state.db() as db: self.assertGreater(db.execute('SELECT due FROM configs').fetchone()[0],0)

    def test_failed_and_interrupted_runs_are_durable_failures(self):
        self.state.enqueue(1,'backup',{'config':self.config})
        with patch.object(self.remote,'put',side_effect=OSError('network failed')):
            self.state.tick(self.adapter)
        self.assertEqual(self.state.history(1)[0]['status'],'failed')
        self.assertEqual(len(self.state.notices(1)),1)
        job=self.state.enqueue(1,'backup',{'config':self.config})
        with self.state.db() as db: db.execute("UPDATE jobs SET status='running' WHERE id=?",(job,))
        self.state.tick(self.adapter)
        self.assertEqual(self.state.history(1)[0]['status'],'failed')
        self.assertEqual(len(self.state.notices(1)),2)

    def test_provider_error_does_not_leak_secrets(self):
        self.state.enqueue(1,'backup',{'config':self.config})
        with patch.object(self.remote,'put',side_effect=RuntimeError('token=private-password')):
            self.state.tick(self.adapter)
        self.assertNotIn('private-password',self.state.history(1)[0]['error'])

    def test_queue_backup_prunes_to_keep_count_and_failed_run_never_prunes(self):
        from cloud_backup.archive import Repository
        cfg = {**self.config, 'format': 'zip', 'keep_count': 5}
        for idx in range(7):
            with patch('cloud_backup.archive.time.time', return_value=1700000000 + idx * 10):
                self.state.enqueue(1, 'backup', {'config': cfg})
                self.state.tick(self.adapter)
                self.assertEqual(self.state.history(1)[0]['status'], 'completed')
        repo = Repository(self.remote, 'test', 'f'*32, 'p')
        kept_after_success = repo.snapshots()
        self.assertEqual(len(kept_after_success), 5)
        # A failed backup run must never delete any of the 5 retained successful backups.
        self.state.enqueue(1, 'backup', {'config': cfg})
        with patch.object(self.remote, 'put', side_effect=OSError('disk full')):
            self.state.tick(self.adapter)
        self.assertEqual(self.state.history(1)[0]['status'], 'failed')
        self.assertEqual(repo.snapshots(), kept_after_success)

    def test_prune_failure_keeps_backup_completed_with_warning(self):
        cfg = {**self.config, 'format': 'incremental', 'keep_count': 5}
        for idx in range(6):
            with patch('cloud_backup.archive.time.time', return_value=1700000000 + idx * 10):
                self.state.enqueue(1, 'backup', {'config': cfg})
                self.state.tick(self.adapter)
                self.assertEqual(self.state.history(1)[0]['status'], 'completed')
        with patch.object(self.remote, 'delete', side_effect=OSError('cloud delete failed')):
            with patch('cloud_backup.archive.time.time', return_value=1700000100):
                self.state.enqueue(1, 'backup', {'config': cfg})
                self.state.tick(self.adapter)
        record = self.state.history(1)[0]
        self.assertEqual(record['status'], 'completed')
        result = json.loads(record['result'])
        self.assertIn('prune_error', result)
        self.assertEqual(len([p for p in self.remote.objects if p.startswith('snapshots/')]), 6)
        self.assertTrue(any('Старі знімки не очищено' in n['body'] for n in self.state.notices(1)))

if __name__ == '__main__': unittest.main()
