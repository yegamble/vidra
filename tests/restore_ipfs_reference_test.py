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
                              capture_output=True, text=True, timeout=15)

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
