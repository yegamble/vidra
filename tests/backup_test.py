"""Backup artifact confidentiality and failed-dump publication regressions."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        os.environ.pop('BACKUP_OFFSITE_PLAINTEXT', None)
        os.environ.pop('INVOCATION_ID', None)
        for directory in ('deploy', 'env', 'bin'):
            (self.root / directory).mkdir()
        for name in ('backup.sh', 'lib.sh'):
            shutil.copy2(ROOT / 'deploy' / name, self.root / 'deploy' / name)
        (self.root / 'env/production.env').write_text('POSTGRES_DB=vidra\nPOSTGRES_USER=vidra\n')
        (self.root / 'deploy/Caddyfile.local').write_text('localhost {}\n')
        docker = self.root / 'bin/docker'
        docker.write_text('''#!/usr/bin/env python3
import json,os,pathlib,sys
args=sys.argv[1:]
if args[0]=='compose' and args[-3:]==['ps','-q','postgres']:
 print('test-postgres')
elif 'pg_dump' in args:
 if os.environ.get('DUMP_HANG'):
  pathlib.Path(os.environ['DUMP_HANG']).write_text('dumping'); import time; time.sleep(30)
 sys.stdout.buffer.write(b'synthetic archive')
 sys.exit(int(os.environ.get('DUMP_EXIT','0')))
elif 'pg_restore' in args:
 sys.stdin.buffer.read()
 root=pathlib.Path(os.environ['BACKUP_DIR'])
 pathlib.Path(os.environ['PROBE']).write_text(json.dumps({p.name:p.stat().st_mode & 0o777 for p in root.iterdir()}))
elif args[0] in ('pause','unpause','inspect','run') or args[-3:]==['ps','-q','ipfs-reference-kubo']:
 with open(os.environ['KUBO_LOG'],'a') as out: out.write(json.dumps(args)+'\\n')
 # The node's pause state persists across calls, like the real daemon's:
 # pausing a paused container fails, and so does unpausing a running one.
 state=pathlib.Path(os.environ['KUBO_STUB_STATE'])
 paused=state.exists() and state.read_text()=='paused'
 if args[0]=='inspect': print('sha256:kubo-image', 'true' if paused else 'false')
 elif args[0]=='ps' or args[0]=='compose': print(os.environ.get('KUBO_CID','test-kubo'))
 elif args[0]=='pause':
  if paused: sys.exit('Error response from daemon: container is already paused')
  state.write_text('paused')
 elif args[0]=='unpause':
  if not paused: sys.exit('Error response from daemon: container is not paused')
  state.write_text('running')
 elif args[0]=='run':
  if os.environ.get('KUBO_TAR_HANG'):
   pathlib.Path(os.environ['KUBO_TAR_HANG']).write_text('paused'); import time; time.sleep(30)
  if os.environ.get('KUBO_TAR_EXIT'): sys.exit(int(os.environ['KUBO_TAR_EXIT']))
  import io,tarfile
  with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as t:
   for name,data in (('ipfs/config',b'{"Identity":{"PrivKey":"synthetic"}}'),('ipfs/datastore/000001.log',b'x')):
    i=tarfile.TarInfo(name); i.size=len(data); t.addfile(i, io.BytesIO(data))
else:
 raise SystemExit('unexpected docker invocation')
''')
        docker.chmod(0o755)
        self.backups = self.root / 'backups'
        self.env = {**os.environ, 'PATH': str(self.root / 'bin') + ':' + os.environ['PATH'],
                    'BACKUP_DIR': str(self.backups), 'PROBE': str(self.root / 'probe.json'),
                    'ENV_FILE': 'env/production.env', 'HEALTHCHECKS_URL': '',
                    'BACKUP_RCLONE_REMOTE': '', 'BACKUP_S3_URI': '',
                    'CRYPT_REMOTES': '', 'KUBO_LOG': str(self.root / 'kubo.jsonl'),
                    'KUBO_STUB_STATE': str(self.root / 'kubo.state'),
                    # Never let a developer's real /etc/vidra/backup.env leak in.
                    'BACKUP_HOST_ENV_FILE': str(self.root / 'absent-host.env'),
                    'VIDRA_EXTERNAL_POSTGRES': 'false', 'VIDRA_EXTERNAL_REDIS': 'false'}

    def run_backup(self, **env):
        return subprocess.run(['bash', '-c', 'umask 022; exec bash deploy/backup.sh'],
                              cwd=self.root, env={**self.env, **env}, capture_output=True, text=True)

    def configure_offsite(self, settings):
        with (self.root / 'env/production.env').open('a') as out:
            out.write(settings)
        for key in ('BACKUP_RCLONE_REMOTE', 'BACKUP_S3_URI', 'BACKUP_S3_ENDPOINT',
                    'HEALTHCHECKS_URL'):
            self.env.pop(key, None)
        self.env['CALLS'] = str(self.root / 'calls.jsonl')
        for name in ('rclone', 'aws', 'curl'):
            tool = self.root / 'bin' / name
            # `rclone config show <name>` is recorded as 'rclone-config' so the
            # upload counts below stay uploads, and answers `type = crypt` only
            # for the remote names listed in CRYPT_REMOTES.
            tool.write_text('''#!/usr/bin/env python3
import json,os,pathlib,sys
name=pathlib.Path(sys.argv[0]).name
args=sys.argv[1:]
if name=='rclone' and args[:2]==['config','show']:
 name='rclone-config'
 kind='crypt' if args[2] in os.environ.get('CRYPT_REMOTES','').split() else 's3'
 print('[' + args[2] + ']\\ntype = ' + kind + '\\nremote = r2:crypt-bucket')
with open(os.environ['CALLS'], 'a') as out:
 out.write(json.dumps([name, *args]) + '\\n')
''')
            tool.chmod(0o755)

    def offsite_calls(self, tool):
        path = self.root / 'calls.jsonl'
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call[1:] for call in calls if call[0] == tool]

    def test_env_file_enables_encrypted_pair_and_backup_monitor(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE="offsite:backup folder"\n'
                               'HEALTHCHECKS_URL=https://monitor.invalid/backup\n')
        run = self.run_backup(CRYPT_REMOTES='offsite')
        self.assertEqual(run.returncode, 0, run.stderr)
        uploads = self.offsite_calls('rclone')
        self.assertEqual(len(uploads), 2, run.stdout)
        self.assertTrue(any('.dump.gz' in call[1] for call in uploads))
        self.assertTrue(any('.tar.gz' in call[1] for call in uploads))
        for call in uploads:
            self.assertEqual(call, ['copyto', call[1], 'offsite:backup folder/' + Path(call[1]).name])
        self.assertEqual([call[-1] for call in self.offsite_calls('curl')],
                         ['https://monitor.invalid/backup/start', 'https://monitor.invalid/backup'])

    def test_env_file_s3_endpoint_is_one_argument(self):
        self.configure_offsite('BACKUP_S3_URI=s3://candidate-backups/migration\n'
                               'BACKUP_S3_ENDPOINT=https://s3.us-east-005.backblazeb2.com\n'
                               'BACKUP_OFFSITE_PLAINTEXT=true\n')
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        uploads = self.offsite_calls('aws')
        self.assertEqual(len(uploads), 2, run.stdout)
        for call in uploads:
            self.assertEqual(call[:4], ['--endpoint-url', 'https://s3.us-east-005.backblazeb2.com', 's3', 'cp'])
            self.assertEqual(call[5], 's3://candidate-backups/migration/' + Path(call[4]).name)

    def test_process_overrides_file_and_explicit_empty_disables_offsite(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=file-target:\n'
                               'HEALTHCHECKS_URL=https://monitor.invalid/backup\n')
        run = self.run_backup(BACKUP_RCLONE_REMOTE='override:', HEALTHCHECKS_URL='',
                              CRYPT_REMOTES='override')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(self.offsite_calls('rclone')), 2)
        self.assertTrue(all(call[-1].startswith('override:/') for call in self.offsite_calls('rclone')))
        self.assertEqual(self.offsite_calls('curl'), [])
        (self.root / 'calls.jsonl').unlink()
        run = self.run_backup(BACKUP_RCLONE_REMOTE='', HEALTHCHECKS_URL='')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('LOCAL COPY ONLY', run.stdout)
        self.assertEqual(self.offsite_calls('rclone'), [])
        self.assertEqual(self.offsite_calls('curl'), [])

    def host_env(self, text):
        path = self.root / 'host-backup.env'
        path.write_text(text)
        self.env['BACKUP_HOST_ENV_FILE'] = str(path)
        return path

    def unreadable_host_env(self):
        # A DIRECTORY in place of the file: present, but not a readable regular
        # file. Used instead of chmod 000 because root reads through chmod 000,
        # which would make the test pass vacuously when CI runs as root.
        path = self.root / 'host-backup.env'
        path.mkdir()
        self.env['BACKUP_HOST_ENV_FILE'] = str(path)
        return path

    def hand_run(self, **env):
        """A hand run: no INVOCATION_ID, and the shell exports no backup knobs."""
        for key in ('BACKUP_RCLONE_REMOTE', 'BACKUP_S3_URI', 'HEALTHCHECKS_URL', 'INVOCATION_ID'):
            self.env.pop(key, None)
        return self.run_backup(**env)

    def assert_local_pair_kept_and_not_successful(self, run):
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertTrue(list(self.backups.glob('vidra-*.dump.gz')))
        self.assertTrue(list(self.backups.glob('vidra-config-*.tar.gz')))
        self.assertFalse((self.backups / 'last_success').exists())
        self.assertEqual(self.offsite_calls('rclone'), [])

    SECRETS = ('s3cr3t-remote', 'topsecretvalue', 's3cr3t-uuid')

    def test_hand_run_on_host_configured_for_offsite_fails_after_local_pair(self):
        self.configure_offsite('')
        self.host_env('BACKUP_RCLONE_REMOTE=s3cr3t-remote:\n'
                      'HEALTHCHECKS_URL=https://hc-ping.invalid/s3cr3t-uuid\n'
                      'AWS_SECRET_ACCESS_KEY=topsecretvalue\n')
        run = self.hand_run()
        self.assert_local_pair_kept_and_not_successful(run)
        self.assertIn('systemctl cat vidra-backup.service', run.stderr)
        self.assertIn('journalctl -u vidra-backup.service', run.stderr)
        self.assertIn('in env/production.env', run.stderr)
        self.assertNotIn('sudo ./deploy/backup.sh', run.stderr)
        for secret in self.SECRETS:
            self.assertNotIn(secret, run.stdout + run.stderr)
        # the host file's HEALTHCHECKS_URL is never loaded either
        self.assertEqual(self.offsite_calls('curl'), [])

    def test_hand_run_with_unreadable_host_file_fails_after_local_pair(self):
        self.configure_offsite('')
        self.unreadable_host_env()
        run = self.hand_run()
        self.assert_local_pair_kept_and_not_successful(run)
        self.assertIn('vidra-backup.service', run.stderr)

    def test_hand_run_with_untraversable_host_dir_is_treated_as_unknown(self):
        # A directory the caller cannot search makes [ -e file ] false for a file
        # that exists. Root searches every directory, so chmod cannot simulate
        # that for root; there root reads the file, which names a target, so the
        # outcome is the same refusal (same assertion either way, never a skip).
        d = self.root / 'locked'
        d.mkdir()
        (d / 'backup.env').write_text('BACKUP_RCLONE_REMOTE=x:\n')
        d.chmod(0)
        self.env['BACKUP_HOST_ENV_FILE'] = str(d / 'backup.env')
        try:
            run = self.hand_run()
        finally:
            d.chmod(0o700)
        self.assert_local_pair_kept_and_not_successful(run)

    def seed_old_pairs(self, n=40):
        """n old daily pairs (one per day, well in the past) so retention has work."""
        import datetime
        self.backups.mkdir(exist_ok=True)
        base = datetime.date(2026, 1, 1)
        for i in range(n):
            stamp = (base + datetime.timedelta(days=i)).strftime('%Y%m%dT030000Z')
            (self.backups / f'vidra-{stamp}.dump.gz').write_text('old')
            (self.backups / f'vidra-config-{stamp}.tar.gz').write_text('old')

    def assert_pruned_new_pair_kept_and_failed(self, run):
        self.assertNotEqual(run.returncode, 0, run.stdout)
        dumps = sorted(self.backups.glob('vidra-2*.dump.gz'))
        # 40 seeded + 1 new would be 41 if pruning were skipped; policy keeps far fewer.
        self.assertLess(len(dumps), 25, [d.name for d in dumps])
        self.assertIn('pruning', run.stdout)
        newest = dumps[-1].name
        self.assertGreater(newest, 'vidra-20260301')  # today's pair, not a seeded one
        self.assertTrue((self.backups / newest.replace('vidra-', 'vidra-config-').replace('.dump.gz', '.tar.gz')).exists())
        self.assertFalse((self.backups / 'last_success').exists())

    def test_require_offsite_failure_still_prunes_and_keeps_new_pair(self):
        self.seed_old_pairs()
        run = self.hand_run(BACKUP_REQUIRE_OFFSITE='1')
        self.assert_pruned_new_pair_kept_and_failed(run)

    def test_hand_run_guard_failure_still_prunes_and_keeps_new_pair(self):
        self.seed_old_pairs()
        self.host_env('BACKUP_RCLONE_REMOTE=s3cr3t-remote:\n')
        run = self.hand_run()
        self.assert_pruned_new_pair_kept_and_failed(run)

    def test_empty_s3_target_alone_is_also_the_local_only_escape(self):
        self.host_env('BACKUP_RCLONE_REMOTE=s3cr3t-remote:\n')
        self.env.pop('INVOCATION_ID', None)
        run = self.run_backup(BACKUP_S3_URI='', BACKUP_RCLONE_REMOTE='')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.env.pop('BACKUP_RCLONE_REMOTE', None)
        run = self.run_backup(BACKUP_S3_URI='')
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_empty_invocation_id_is_still_a_hand_run(self):
        self.host_env('BACKUP_RCLONE_REMOTE=s3cr3t-remote:\n')
        run = self.hand_run(INVOCATION_ID='')
        self.assertNotEqual(run.returncode, 0)

    def test_systemd_run_never_consults_the_host_file(self):
        self.unreadable_host_env()
        for key in ('BACKUP_RCLONE_REMOTE', 'BACKUP_S3_URI'):
            self.env.pop(key, None)
        run = self.run_backup(INVOCATION_ID='abc123')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('LOCAL COPY ONLY', run.stdout)
        self.assertTrue((self.backups / 'last_success').exists())

    def test_hand_run_with_host_file_naming_no_target_is_unchanged(self):
        self.host_env('HEALTHCHECKS_URL=https://hc-ping.invalid/s3cr3t-uuid\nBACKUP_RCLONE_REMOTE=\n')
        run = self.hand_run()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('LOCAL COPY ONLY', run.stdout)
        self.assertTrue((self.backups / 'last_success').exists())

    def test_hand_run_with_no_host_file_is_unchanged(self):
        run = self.hand_run()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('LOCAL COPY ONLY', run.stdout)
        self.assertTrue((self.backups / 'last_success').exists())

    def test_explicit_empty_target_is_the_local_only_escape(self):
        self.host_env('BACKUP_RCLONE_REMOTE=s3cr3t-remote:\n')
        for key in ('INVOCATION_ID', 'HEALTHCHECKS_URL'):
            self.env.pop(key, None)
        run = self.run_backup(BACKUP_RCLONE_REMOTE='')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('LOCAL COPY ONLY', run.stdout)
        self.assertTrue((self.backups / 'last_success').exists())

    def test_dev_null_and_empty_host_file_mean_no_host_file(self):
        for value in ('/dev/null', ''):
            self.env['BACKUP_HOST_ENV_FILE'] = value
            run = self.hand_run()
            self.assertEqual(run.returncode, 0, (value, run.stderr))
            self.assertIn('LOCAL COPY ONLY', run.stdout)

    def test_target_in_env_file_uploads_and_host_file_is_not_consulted(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\n')
        self.unreadable_host_env()
        run = self.hand_run(CRYPT_REMOTES='offsite')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(self.offsite_calls('rclone')), 2)

    def test_require_offsite_turns_local_copy_only_into_failure(self):
        run = self.hand_run(BACKUP_REQUIRE_OFFSITE='1')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('BACKUP_REQUIRE_OFFSITE', run.stderr)
        self.assertFalse((self.backups / 'last_success').exists())
        self.assertTrue(list(self.backups.glob('vidra-*.dump.gz')))

    def test_require_offsite_from_env_file_fails_under_systemd_too(self):
        with (self.root / 'env/production.env').open('a') as out:
            out.write('BACKUP_REQUIRE_OFFSITE=yes\n')
        run = self.run_backup(INVOCATION_ID='abc123')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('BACKUP_REQUIRE_OFFSITE', run.stderr)

    def test_require_offsite_passes_when_a_target_is_configured(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\n')
        run = self.hand_run(CRYPT_REMOTES='offsite', BACKUP_REQUIRE_OFFSITE='true')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(self.offsite_calls('rclone')), 2)

    def install_age(self, exit_code=0):
        """A recording `age` stub: writes a recognisable ciphertext to its -o path."""
        tool = self.root / 'bin' / 'age'
        tool.write_text(f'''#!/usr/bin/env python3
import json,os,sys
with open(os.environ['CALLS'], 'a') as out:
 out.write(json.dumps(['age', *sys.argv[1:]]) + '\\n')
if {exit_code}:
 sys.exit({exit_code})
open(sys.argv[sys.argv.index('-o') + 1], 'wb').write(b'AGE-CIPHERTEXT')
''')
        tool.chmod(0o755)

    def hide_real_age(self):
        """PATH without any real `age`: symlink every other tool from the dirs that hold it."""
        farm = self.root / 'noage'
        farm.mkdir()
        kept = []
        for d in os.environ['PATH'].split(':'):
            if not os.path.isdir(d) or not os.path.exists(os.path.join(d, 'age')):
                kept.append(d)
                continue
            for name in os.listdir(d):
                if name != 'age' and not (farm / name).exists():
                    os.symlink(os.path.join(d, name), farm / name)
        self.env['PATH'] = ':'.join([str(self.root / 'bin'), str(farm), *kept])

    def test_age_recipients_encrypt_every_offsite_file_and_upload_only_age_names(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE="offsite:backup folder"\n'
                               'BACKUP_AGE_RECIPIENTS="age1aaa, age1bbb"\n')
        self.install_age()
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        encrypts = self.offsite_calls('age')
        self.assertEqual(len(encrypts), 2, run.stdout)
        for call in encrypts:
            self.assertEqual(call[:4], ['-r', 'age1aaa', '-r', 'age1bbb'])
        uploads = self.offsite_calls('rclone')
        self.assertEqual(len(uploads), 2, run.stdout)
        for call in uploads:
            self.assertTrue(call[1].endswith('.age'), call)
            self.assertEqual(call[2], 'offsite:backup folder/' + Path(call[1]).name)
            self.assertFalse(Path(call[1]).exists(), 'ciphertext temp file must be removed')
        self.assertEqual(sorted(Path(c[1]).name[:-4] for c in uploads),
                         sorted(p.name for p in (*self.backups.glob('*.dump.gz'), *self.backups.glob('*.tar.gz'))))
        self.assertNotIn('WARNING: off-site', run.stdout)
        # Local copies stay plaintext so deploy/restore.sh is unchanged.
        self.assertEqual(len(list(self.backups.glob('*.dump.gz'))), 1)
        self.assertEqual(list(self.backups.glob('*.age')), [])

    def test_age_recipients_apply_to_s3_target_too(self):
        self.configure_offsite('BACKUP_S3_URI=s3://bucket/vidra\nBACKUP_AGE_RECIPIENTS=age1aaa\n')
        self.install_age()
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        uploads = self.offsite_calls('aws')
        self.assertEqual(len(uploads), 2, run.stdout)
        for call in uploads:
            self.assertTrue(call[2].endswith('.age') and call[3].endswith('.age'), call)

    def test_age_missing_aborts_before_any_upload(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\nBACKUP_AGE_RECIPIENTS=age1aaa\n')
        self.hide_real_age()
        run = self.run_backup()
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('age is not installed', run.stderr)
        self.assertEqual(self.offsite_calls('rclone'), [])

    def test_age_failure_never_falls_back_to_plaintext(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\nBACKUP_AGE_RECIPIENTS=age1aaa\n')
        self.install_age(exit_code=1)
        run = self.run_backup()
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.offsite_calls('rclone'), [])
        self.assertEqual(list(self.backups.glob('.offsite-age.*')), [])

    def test_malformed_recipient_is_refused(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\nBACKUP_AGE_RECIPIENTS="age1aaa -o"\n')
        self.install_age()
        run = self.run_backup()
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.offsite_calls('age') + self.offsite_calls('rclone'), [])

    def assert_refused(self, run, tool):
        """The P0-1 contract: dump off-site, config archive NOT, run red."""
        self.assertNotEqual(run.returncode, 0, run.stdout)
        uploads = self.offsite_calls(tool)
        self.assertEqual(len(uploads), 1, run.stdout)
        self.assertTrue(any(arg.endswith('.dump.gz') for arg in uploads[0]), uploads)
        self.assertFalse(any('vidra-config-' in arg for call in uploads for arg in call), uploads)
        refusal = run.stdout + run.stderr
        for way_out in ('BACKUP_AGE_RECIPIENTS', 'crypt', 'BACKUP_OFFSITE_PLAINTEXT=true'):
            self.assertIn(way_out, refusal)
        # Both local files are still written: only the off-site copy is refused.
        self.assertEqual(len(list(self.backups.glob('vidra-config-*.tar.gz'))), 1)
        self.assertEqual(len(list(self.backups.glob('vidra-*.dump.gz'))), 1)
        # A refused run is not a full success: doctor's marker does not advance
        # and the dead-man's switch hears /fail, never the success ping.
        self.assertFalse((self.backups / 'last_success').exists())
        self.assertEqual([call[-1] for call in self.offsite_calls('curl')],
                         ['https://monitor.invalid/backup/start', 'https://monitor.invalid/backup/fail'])

    def test_plaintext_rclone_remote_refuses_config_archive_but_uploads_dump(self):
        # An explicit `false` is not an acknowledgement.
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\n'
                               'HEALTHCHECKS_URL=https://monitor.invalid/backup\n'
                               'BACKUP_OFFSITE_PLAINTEXT=false\n')
        run = self.run_backup()
        self.assert_refused(run, 'rclone')
        self.assertEqual(self.offsite_calls('rclone-config'), [['config', 'show', 'offsite']])

    def test_s3_without_age_is_plaintext_and_refuses_config_archive(self):
        self.configure_offsite('BACKUP_S3_URI=s3://bucket/vidra\n'
                               'HEALTHCHECKS_URL=https://monitor.invalid/backup\n')
        run = self.run_backup()
        self.assert_refused(run, 'aws')

    def test_crypt_remote_uploads_both_without_age_or_plaintext_warning(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE="vault:nightly"\n')
        run = self.run_backup(CRYPT_REMOTES='vault')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(self.offsite_calls('rclone')), 2, run.stdout)
        self.assertEqual(self.offsite_calls('rclone-config'), [['config', 'show', 'vault']])
        self.assertNotIn('PLAINTEXT', run.stdout)
        self.assertTrue((self.backups / 'last_success').exists())

    def test_age_path_never_asks_rclone_about_crypt(self):
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\nBACKUP_AGE_RECIPIENTS=age1aaa\n')
        self.install_age()
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(len(self.offsite_calls('rclone')), 2)
        self.assertEqual(self.offsite_calls('rclone-config'), [])

    def test_acknowledged_plaintext_uploads_both_and_warns(self):
        # Negative control for the refusal: the same non-crypt remote, with the
        # explicit acknowledgement, from the env file and from the process env.
        for setting, extra in (('BACKUP_OFFSITE_PLAINTEXT=true\n', {}),
                               ('', {'BACKUP_OFFSITE_PLAINTEXT': 'yes'})):
            with self.subTest(setting=setting, extra=extra):
                (self.root / 'env/production.env').write_text('POSTGRES_DB=vidra\nPOSTGRES_USER=vidra\n')
                shutil.rmtree(self.backups, ignore_errors=True)
                self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\n' + setting)
                (self.root / 'calls.jsonl').unlink(missing_ok=True)
                run = self.run_backup(**extra)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                uploads = self.offsite_calls('rclone')
                self.assertEqual(len(uploads), 2, run.stdout)
                self.assertTrue(any('vidra-config-' in call[1] for call in uploads))
                warning = [l for l in run.stdout.splitlines() if 'WARNING' in l and 'BACKUP_AGE_RECIPIENTS' in l]
                self.assertEqual(len(warning), 1, run.stdout)
                self.assertIn('PLAINTEXT', warning[0])
                self.assertTrue((self.backups / 'last_success').exists())

    def test_local_only_run_does_not_warn_about_offsite_plaintext(self):
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn('BACKUP_AGE_RECIPIENTS', run.stdout)

    def test_archives_and_plaintext_verification_are_private_from_creation(self):
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        probe = json.loads((self.root / 'probe.json').read_text())
        self.assertTrue(any(name.endswith('.verify') for name in probe))
        for name, mode in probe.items():
            self.assertEqual(mode & 0o077, 0, name)
        for path in self.backups.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, path.name)
        self.assertEqual(stat.S_IMODE(self.backups.stat().st_mode), 0o700)

    def test_failed_dump_never_publishes_or_advances_success(self):
        self.backups.mkdir()
        marker = self.backups / 'last_success'
        marker.write_text('previous successful backup\n')
        run = self.run_backup(DUMP_EXIT='9')
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(marker.read_text(), 'previous successful backup\n')
        self.assertEqual(list(self.backups.glob('*.dump.gz')), [])
        self.assertEqual(list(self.backups.glob('*.tar.gz')), [])
        partials = list(self.backups.glob('*.part'))
        self.assertEqual(len(partials), 1)
        self.assertEqual(stat.S_IMODE(partials[0].stat().st_mode) & 0o077, 0)


    def test_success_marker_is_replaced_not_rewritten_in_place(self):
        # A manual `sudo ./deploy/backup.sh` leaves a root-owned 0600 marker; the
        # 03:15 timer runs as the service user, which owns backups/ but not that
        # file, so writing through it fails AFTER the dump. A rename only needs
        # the directory, so the marker must arrive as a new file. (Asserted by
        # inode: the suite may run as root, which ignores the file's mode.)
        self.backups.mkdir(mode=0o700)
        marker = self.backups / 'last_success'
        marker.write_text('previous successful backup\n')
        marker.chmod(0o400)
        before = marker.stat().st_ino
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotEqual(marker.stat().st_ino, before)
        self.assertRegex(marker.read_text(), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \S+\.dump\.gz\n$')
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode) & 0o077, 0)
        self.assertEqual(list(self.backups.glob('last_success.*')), [])

    # --- the reference IPFS node's repo (IPFS_REFERENCE_ENABLED) ---------------

    def enable_reference_node(self):
        token = self.root / 'rpc.token'
        token.write_text('t' * 40)
        with (self.root / 'env/production.env').open('a') as out:
            out.write(f'IPFS_REFERENCE_ENABLED=true\nIPFS_REFERENCE_RPC_TOKEN_FILE={token}\n'
                      'PUBLIC_BASE_URL=https://example.com\n')

    def kubo_calls(self):
        path = self.root / 'kubo.jsonl'
        return [json.loads(l)[0] if json.loads(l)[0] != 'compose' else 'ps'
                for l in path.read_text().splitlines()] if path.exists() else []

    def node_archives(self):
        return list(self.backups.glob('vidra-ipfs-reference-*'))

    def test_reference_node_is_not_touched_with_the_flag_off(self):
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.kubo_calls(), [])
        self.assertEqual(self.node_archives(), [])

    def test_flag_on_archives_the_repo_while_paused_and_unpauses(self):
        self.enable_reference_node()
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.kubo_calls(), ['ps', 'inspect', 'pause', 'run', 'unpause'])
        [archive] = self.node_archives()
        self.assertRegex(archive.name, r'^vidra-ipfs-reference-\d{8}T\d{6}Z\.tar\.gz$')
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode) & 0o077, 0)
        import tarfile
        with tarfile.open(archive) as t:
            self.assertIn('ipfs/config', t.getnames())
        self.assertTrue((self.backups / 'last_success').exists())

    def test_a_failed_archive_still_unpauses_keeps_the_dump_and_fails_the_run(self):
        self.enable_reference_node()
        run = self.run_backup(KUBO_TAR_EXIT='1')
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertEqual(self.kubo_calls()[-1], 'unpause')
        self.assertIn('ipfs-reference', run.stderr)
        self.assertEqual(self.node_archives(), [])
        self.assertTrue(list(self.backups.glob('vidra-2*.dump.gz')))
        self.assertFalse((self.backups / 'last_success').exists())

    def test_a_part_archive_left_by_a_killed_run_is_removed(self):
        """A SIGKILLed run (no trap runs) leaves its .part behind. It holds the
        node's private key and matches no prune pattern, so without this it
        stayed in backups/ forever, flag on or off."""
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                if enabled:
                    self.enable_reference_node()
                self.backups.mkdir(exist_ok=True)
                stale = self.backups / 'vidra-ipfs-reference-20260101T000000Z.tar.gz.part'
                stale.write_bytes(b'{"Identity":{"PrivKey":"synthetic"}}')
                run = self.run_backup()
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertFalse(stale.exists())
                self.assertEqual(list(self.backups.glob('*.part')), [])

    def test_a_failed_rename_of_the_node_archive_is_a_node_failure(self):
        """The final mv ran bare: under errexit its failure ended the run before
        the database dump's off-site copy. It must be reported like every other
        node failure, after the dump went off-site."""
        self.enable_reference_node()
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\n')
        mv = self.root / 'bin/mv'
        mv.write_text('#!/bin/sh\n'
                      'case "$*" in *vidra-ipfs-reference-*) echo "mv: synthetic failure" >&2; exit 1 ;; esac\n'
                      'exec /bin/mv "$@"\n')
        mv.chmod(0o755)
        run = self.run_backup(CRYPT_REMOTES='offsite')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('ipfs-reference', run.stderr)
        self.assertIn('could not be renamed', run.stderr)
        uploads = [Path(c[1]).name for c in self.offsite_calls('rclone')]
        self.assertTrue(any(name.endswith('.dump.gz') for name in uploads), uploads)
        self.assertFalse(any('ipfs-reference' in name for name in uploads), uploads)
        self.assertEqual(self.node_archives(), [])
        self.assertFalse((self.backups / 'last_success').exists())

    def test_a_node_that_is_not_running_fails_the_run_after_the_dump(self):
        self.enable_reference_node()
        run = self.run_backup(KUBO_CID='')
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertNotIn('pause', self.kubo_calls())
        self.assertTrue(list(self.backups.glob('vidra-2*.dump.gz')))
        self.assertFalse((self.backups / 'last_success').exists())

    def test_a_signal_while_paused_still_unpauses(self):
        import signal, time
        self.enable_reference_node()
        marker = self.root / 'paused'
        proc = subprocess.Popen(['bash', 'deploy/backup.sh'], cwd=self.root, start_new_session=True,
                                env={**self.env, 'KUBO_TAR_HANG': str(marker)},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), 'the archive step never started')
        os.killpg(proc.pid, signal.SIGTERM)
        _, err = proc.communicate(timeout=20)
        # 143, not a stale 0: the EXIT trap must see the signal as a failure.
        self.assertEqual(proc.returncode, 143, err)
        self.assertEqual(self.kubo_calls()[-1], 'unpause', err)
        self.assertEqual((self.root / 'kubo.state').read_text(), 'running')
        self.assertEqual(self.node_archives(), [])

    def test_a_signal_with_the_flag_off_still_reports_failure(self):
        """Without the signal traps bash runs the EXIT trap with a stale status
        of 0, so a killed run pinged nothing and exited as if it succeeded."""
        import signal, time
        marker = self.root / 'dumping'
        proc = subprocess.Popen(['bash', 'deploy/backup.sh'], cwd=self.root, start_new_session=True,
                                env={**self.env, 'DUMP_HANG': str(marker)},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), 'the dump never started')
        os.killpg(proc.pid, signal.SIGTERM)
        _, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 143, err)
        self.assertEqual(self.kubo_calls(), [])
        self.assertFalse((self.backups / 'last_success').exists())

    def test_a_node_left_paused_by_an_earlier_run_is_unpaused_first(self):
        """A run killed by SIGKILL while the node was paused leaves it paused;
        `docker pause` on it then fails, so without this every later run failed
        the same way and /ipfs/* stayed frozen."""
        self.enable_reference_node()
        (self.root / 'kubo.state').write_text('paused')
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.kubo_calls(), ['ps', 'inspect', 'unpause', 'pause', 'run', 'unpause'])
        self.assertIn('left paused by an earlier run', run.stdout)
        self.assertEqual((self.root / 'kubo.state').read_text(), 'running')
        self.assertEqual(len(self.node_archives()), 1)
        self.assertTrue((self.backups / 'last_success').exists())

    def test_an_archive_that_outlives_its_timeout_unpauses_and_fails_the_run(self):
        self.enable_reference_node()
        marker = self.root / 'paused'
        run = self.run_backup(KUBO_TAR_HANG=str(marker), BACKUP_IPFS_REFERENCE_TIMEOUT='1')
        self.assertTrue(marker.exists(), 'the archive step never started')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('timed out after 1s', run.stderr)
        self.assertEqual(self.kubo_calls()[-1], 'unpause')
        self.assertEqual((self.root / 'kubo.state').read_text(), 'running')
        self.assertEqual(self.node_archives(), [])
        self.assertEqual(list(self.backups.glob('*.part')), [])
        self.assertTrue(list(self.backups.glob('vidra-2*.dump.gz')))
        self.assertFalse((self.backups / 'last_success').exists())

    def test_a_malformed_timeout_fails_the_run_without_pausing(self):
        self.enable_reference_node()
        run = self.run_backup(BACKUP_IPFS_REFERENCE_TIMEOUT='10m')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('BACKUP_IPFS_REFERENCE_TIMEOUT', run.stderr)
        self.assertNotIn('pause', self.kubo_calls())
        self.assertTrue(list(self.backups.glob('vidra-2*.dump.gz')))

    def test_the_node_archive_goes_off_site_encrypted(self):
        self.enable_reference_node()
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\nBACKUP_AGE_RECIPIENTS=age1aaa\n')
        self.install_age()
        run = self.run_backup()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        uploads = [Path(c[1]).name for c in self.offsite_calls('rclone')]
        self.assertEqual(len(uploads), 3, run.stdout)
        self.assertTrue(all(name.endswith('.age') for name in uploads), uploads)
        self.assertTrue(any(name.startswith('vidra-ipfs-reference-') for name in uploads), uploads)

    def test_the_node_archive_never_goes_off_site_in_plaintext(self):
        """BACKUP_OFFSITE_PLAINTEXT accepts plaintext for the config archive; it
        does not extend to the node's private identity key."""
        self.enable_reference_node()
        self.configure_offsite('BACKUP_RCLONE_REMOTE=offsite:\nBACKUP_OFFSITE_PLAINTEXT=true\n')
        run = self.run_backup()
        self.assertNotEqual(run.returncode, 0, run.stdout)
        uploads = [Path(c[1]).name for c in self.offsite_calls('rclone')]
        self.assertEqual(len(uploads), 2, uploads)
        self.assertFalse(any('ipfs-reference' in name for name in uploads), uploads)
        self.assertIn('BACKUP_AGE_RECIPIENTS', run.stderr)
        self.assertEqual(len(self.node_archives()), 1)
        self.assertFalse((self.backups / 'last_success').exists())

if __name__ == '__main__':
    unittest.main()
