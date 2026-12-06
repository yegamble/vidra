"""restore.sh puts the reference IPFS node's repo back, and a missing archive
only warns: the database restore must never depend on the node."""
import gzip
import io
from pathlib import Path
import tarfile
import unittest

import restore_media_test


class RestoreIpfsReferenceTest(restore_media_test.RestoreMediaTest):
    def setUp(self):
        super().setUp()
        token = self.root / 'rpc.token'
        token.write_text('t' * 40)
        with (self.root / 'env/production.env').open('a') as out:
            out.write(f'IPFS_REFERENCE_ENABLED=true\nIPFS_REFERENCE_RPC_TOKEN_FILE={token}\n'
                      'PUBLIC_BASE_URL=https://example.com\n')
        (self.root / 'docker-compose.ipfs-reference.yml').write_text('services: {}\n')
        # The paired dump name restore.sh derives the node archive from.
        self.dump = self.root / 'backups/vidra-20261205T031500Z.dump.gz'
        self.dump.parent.mkdir()
        self.dump.write_bytes(gzip.compress((self.root / 'synthetic.dump').read_bytes()))
        stub = (self.root / 'bin/docker').read_text().replace(
            "elif a[0]=='compose' and ('stop' in a",
            "elif a[0]=='compose' and 'stop' in a and 'ipfs-reference-kubo' in a"
            " and os.environ.get('KUBO_STOP_EXIT'):\n"
            " sys.exit(int(os.environ['KUBO_STOP_EXIT']))\n"
            "elif a[0]=='compose' and ('stop' in a", 1).replace(
            "else: raise SystemExit",
            "elif a[0] in ('inspect','run') or 'ipfs-reference-kubo' in a:\n"
            " print('sha256:kubo-image' if a[0]=='inspect' else 'test-kubo')\n"
            " if a[0]=='run': sys.stdin.buffer.read()\n"
            "else: raise SystemExit")
        (self.root / 'bin/docker').write_text(stub)

    def write_node_archive(self, members=('ipfs/config',)):
        path = self.root / 'backups/vidra-ipfs-reference-20261205T031500Z.tar.gz'
        with tarfile.open(path, 'w:gz') as t:
            for name in members:
                info = tarfile.TarInfo(name)
                t.addfile(info, io.BytesIO(b''))
        return path

    def restore(self, *args, **env):
        import subprocess
        return subprocess.run(['bash', 'deploy/restore.sh', '--yes', *(args or (str(self.dump),))],
                              cwd=self.root, env={**self.env, 'VERIFY_EXIT': '0', **env},
                              capture_output=True, text=True, timeout=restore_media_test.RUN_TIMEOUT)

    def node_steps(self):
        steps = []
        for a in self.recorded():
            if a[0] == 'run':
                steps.append('extract')
            elif a[0] == 'compose' and 'ipfs-reference-kubo' in a:
                steps.append(next(x for x in ('stop', 'create', 'up', 'ps') if x in a))
            elif a[0] == 'compose' and 'up' in a:
                steps.append('apps-up')
        return steps

    def test_the_paired_archive_is_restored_with_the_node_stopped(self):
        self.write_node_archive()
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.node_steps(), ['stop', 'create', 'ps', 'extract', 'apps-up', 'up'])
        extract = next(a for a in self.recorded() if a[0] == 'run')
        self.assertIn('--network', extract)
        self.assertEqual(extract[extract.index('--volumes-from') + 1], 'test-kubo')

    def test_a_missing_archive_warns_and_the_restore_completes(self):
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('WARNING', run.stderr)
        self.assertIn('vidra-ipfs-reference-20261205T031500Z.tar.gz', run.stderr)
        self.assertIn('not shipped yet', run.stderr)
        self.assertEqual(self.node_steps(), ['apps-up'])
        self.assertIn('restore complete', run.stdout)

    def test_an_archive_without_the_node_config_is_not_extracted(self):
        self.write_node_archive(members=('ipfs/datastore/000001.log',))
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('ipfs/config', run.stderr)
        self.assertEqual(self.node_steps(), ['apps-up'])

    def test_a_failing_node_stop_warns_and_the_site_still_starts(self):
        """The stop runs AFTER the database was reloaded: under errexit a bare
        failing call would end the restore there, with the site never started."""
        self.write_node_archive()
        run = self.restore(KUBO_STOP_EXIT='1')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('could not stop ipfs-reference-kubo', run.stderr)
        self.assertEqual(self.node_steps(), ['stop', 'apps-up'])
        self.assertIn('restore complete', run.stdout)

    def test_the_archive_option_without_a_value_dies_with_a_message(self):
        for args in ((str(self.dump), '--ipfs-reference-archive'),
                     ('--ipfs-reference-archive', '--yes', str(self.dump))):
            run = self.restore(*args)
            self.assertEqual(run.returncode, 1, (args, run.stdout + run.stderr))
            self.assertIn('--ipfs-reference-archive needs', run.stderr, args)
            self.assertEqual(self.node_steps(), [], args)

    def extract_script(self):
        """The sh script restore.sh hands the throwaway container, with its
        literal /data rebased onto a scratch directory so it can run here."""
        extract = next(a for a in self.recorded() if a[0] == 'run')
        script = extract[extract.index('-c') + 1]
        data = self.root / 'data'
        return script.replace('/data', str(data)), data / 'ipfs'

    def run_extract(self, script, archive_bytes):
        import subprocess
        return subprocess.run(['sh', '-c', script], input=archive_bytes,
                              capture_output=True, timeout=restore_media_test.RUN_TIMEOUT)

    def test_the_volume_is_replaced_only_after_a_successful_extract(self):
        """The volume used to be wiped BEFORE extraction: a failed extract left
        it empty and the node started with a fresh identity, unannounced."""
        archive = self.write_node_archive(members=('ipfs/config', 'ipfs/datastore/new.log'))
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        script, volume = self.extract_script()

        # A truncated archive: the old repo stays, and no staging dir is left.
        volume.mkdir(parents=True)
        (volume / 'config').write_text('old identity')
        (volume / 'datastore').mkdir()
        (volume / 'datastore/old.log').write_text('old')
        failed = self.run_extract(script, archive.read_bytes()[:40])
        self.assertNotEqual(failed.returncode, 0, failed.stderr)
        self.assertEqual((volume / 'config').read_text(), 'old identity')
        self.assertTrue((volume / 'datastore/old.log').exists())
        self.assertEqual(sorted(p.name for p in volume.iterdir()), ['config', 'datastore'])

        # A good archive: the old repo is gone, the archive's is in place.
        ok = self.run_extract(script, archive.read_bytes())
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual((volume / 'config').read_text(), '')
        self.assertEqual(sorted(p.name for p in (volume / 'datastore').iterdir()), ['new.log'])
        self.assertEqual(sorted(p.name for p in volume.iterdir()), ['config', 'datastore'])

    def test_a_staging_dir_left_by_a_killed_restore_is_cleared(self):
        self.write_node_archive()
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        script, volume = self.extract_script()
        staging = [p for p in script.split() if '.vidra-restore' in p]
        self.assertTrue(staging, script)
        stale = volume / '.vidra-restore/ipfs/datastore'
        stale.mkdir(parents=True)
        (stale / 'stale.log').write_text('stale')
        ok = self.run_extract(script, (self.root / 'backups/vidra-ipfs-reference-20261205T031500Z.tar.gz').read_bytes())
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(sorted(p.name for p in volume.iterdir()), ['config'])

    def test_the_extract_script_names_no_variables(self):
        """Its rm -rf runs as the volume's owner over the node's identity: a
        variable that expanded empty or wrong would aim it elsewhere."""
        self.write_node_archive()
        self.restore()
        extract = next(a for a in self.recorded() if a[0] == 'run')
        self.assertNotIn('$', extract[extract.index('-c') + 1])

    def test_an_archive_option_with_the_flag_off_warns(self):
        archive = self.write_node_archive()
        env_file = self.root / 'env/production.env'
        env_file.write_text(env_file.read_text().replace('IPFS_REFERENCE_ENABLED=true', 'IPFS_REFERENCE_ENABLED=false'))
        run = self.restore('--ipfs-reference-archive', str(archive), str(self.dump))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('WARNING', run.stderr)
        self.assertIn('--ipfs-reference-archive', run.stderr)
        self.assertIn('IPFS_REFERENCE_ENABLED', run.stderr)
        self.assertEqual(self.node_steps(), ['apps-up'])

    def test_a_hand_named_archive_from_another_backup_warns_and_is_restored(self):
        other = self.write_node_archive().rename(
            self.root / 'backups/vidra-ipfs-reference-20261101T031500Z.tar.gz')
        run = self.restore('--ipfs-reference-archive', str(other), str(self.dump))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('20261101T031500Z', run.stderr)
        self.assertIn('20261205T031500Z', run.stderr)
        self.assertIn('ledger', run.stderr)
        self.assertEqual(self.node_steps(), ['stop', 'create', 'ps', 'extract', 'apps-up', 'up'])

    def test_a_hand_named_archive_with_an_unmatchable_name_warns(self):
        paired = self.write_node_archive()
        renamed_archive = self.root / 'node-repo.tar.gz'
        renamed_dump = self.root / 'backups/before-upgrade.dump.gz'
        renamed_dump.write_bytes(self.dump.read_bytes())
        renamed_archive.write_bytes(paired.read_bytes())
        for archive, dump in ((renamed_archive, self.dump), (paired, renamed_dump)):
            with self.subTest(archive=archive.name, dump=dump.name):
                self.calls.unlink(missing_ok=True)
                run = self.restore('--ipfs-reference-archive', str(archive), str(dump))
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn('cannot be matched', run.stderr)
                self.assertIn('ledger', run.stderr)
                self.assertIn('extract', self.node_steps())

    def test_a_hand_named_matching_archive_does_not_warn(self):
        archive = self.write_node_archive()
        run = self.restore('--ipfs-reference-archive', str(archive), str(self.dump))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn('ledger', run.stderr)
        self.assertNotIn('cannot be matched', run.stderr)

    def test_with_the_flag_off_the_node_is_not_touched(self):
        self.write_node_archive()
        env_file = self.root / 'env/production.env'
        env_file.write_text(env_file.read_text().replace('IPFS_REFERENCE_ENABLED=true', 'IPFS_REFERENCE_ENABLED=false'))
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.node_steps(), ['apps-up'])

    # The parent's media tests run against this subclass's setUp too; they still
    # hold with the profile on, which is a useful check in its own right.


if __name__ == '__main__':
    unittest.main()
