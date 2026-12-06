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

    def run_extract(self, script, archive_bytes, fail_mv=None):
        """fail_mv: a substring of `mv`'s arguments that makes a PATH stub of
        mv fail for that one entry, as a full or read-only volume would."""
        import os, subprocess
        env = dict(os.environ)
        if fail_mv:
            stub = self.root / 'mvstub'
            stub.mkdir(exist_ok=True)
            (stub / 'mv').write_text('#!/bin/sh\n'
                                     'case "$*" in *"$FAIL_MV"*) echo "mv: synthetic failure" >&2; exit 1 ;; esac\n'
                                     'exec /bin/mv "$@"\n')
            (stub / 'mv').chmod(0o755)
            env.update(PATH=f'{stub}:{env["PATH"]}', FAIL_MV=fail_mv)
        return subprocess.run(['sh', '-c', script], input=archive_bytes, env=env,
                              capture_output=True, timeout=restore_media_test.RUN_TIMEOUT)

    OLD = {'config': 'old identity', 'datastore/old.log': 'old'}
    NEW = {'config': '', 'datastore/new.log': ''}

    @staticmethod
    def tree(directory):
        """Files under directory (relative path -> text), skipping the .vidra-* work dirs."""
        return {str(p.relative_to(directory)): p.read_text() for p in directory.rglob('*')
                if p.is_file() and not str(p.relative_to(directory)).startswith('.vidra-')}

    def swap_fixture(self):
        """Runs a restore to capture the extract script, then lays an OLD repo
        into a scratch volume. Returns (script, volume, archive bytes)."""
        archive = self.write_node_archive(members=('ipfs/config', 'ipfs/datastore/new.log'))
        run = self.restore()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        script, volume = self.extract_script()
        (volume / 'datastore').mkdir(parents=True)
        for name, text in self.OLD.items():
            (volume / name).write_text(text)
        return script, volume, archive.read_bytes()

    def readme_blocks(self):
        """Fenced blocks of the README's hand-repair section, in order."""
        import re
        text = (restore_media_test.ROOT / 'deploy/README.md').read_text()
        section = text.split('### Restoring the reference IPFS node', 1)[1].split('\n### ', 1)[0]
        return re.findall(r'```sh\n(.*?)```', section, re.S)

    def readme_recovery(self, case):
        """The README's recovery commands for one leftover-dir case, rebased."""
        block = next(b for b in self.readme_blocks() if b.startswith(f'# {case}\n'))
        return block.replace('/data', str(self.root / 'data'))

    def test_a_failed_move_into_place_is_a_failure_and_the_old_repo_survives(self):
        """find's `-exec … ";"` ignores mv's status: a failed move used to be
        reported as success, the trap deleted the unmoved entries, and a node
        that lost its config came up with a fresh identity."""
        script, volume, archive = self.swap_fixture()
        run = self.run_extract(script, archive, fail_mv='/.vidra-new/ipfs/datastore ')
        self.assertNotEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.tree(volume / '.vidra-old'), self.OLD)
        # Finishing by hand, as the README says, lands the archive's repo.
        fix = self.run_extract(self.readme_recovery('.vidra-new and .vidra-old'), b'')
        self.assertEqual(fix.returncode, 0, fix.stderr)
        self.assertEqual(self.tree(volume), self.NEW)
        self.assertEqual([p.name for p in volume.iterdir() if p.name.startswith('.vidra-')], [])

    def test_a_failed_move_aside_is_a_failure_and_the_new_repo_survives(self):
        script, volume, archive = self.swap_fixture()
        run = self.run_extract(script, archive, fail_mv='/data/ipfs/datastore ')
        self.assertNotEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.tree(volume / '.vidra-restore/ipfs'), self.NEW)
        # Putting the old repo back by hand, as the README says.
        fix = self.run_extract(self.readme_recovery('.vidra-restore and .vidra-old'), b'')
        self.assertEqual(fix.returncode, 0, fix.stderr)
        self.assertEqual(self.tree(volume), self.OLD)
        self.assertEqual([p.name for p in volume.iterdir() if p.name.startswith('.vidra-')], [])

    def test_a_leftover_old_copy_is_refused_and_nothing_is_touched(self):
        """An interrupted swap's .vidra-old may hold the only complete repo:
        the next restore must not delete it, nor anything else."""
        script, volume, archive = self.swap_fixture()
        for leftover in ('.vidra-old', '.vidra-new'):
            with self.subTest(leftover=leftover):
                (volume / leftover / 'datastore').mkdir(parents=True)
                (volume / leftover / 'datastore/keep.log').write_text('keep')
                run = self.run_extract(script, archive)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(leftover, run.stderr.decode())
                self.assertIn('README', run.stderr.decode())
                self.assertEqual(self.tree(volume), self.OLD)
                self.assertEqual((volume / leftover / 'datastore/keep.log').read_text(), 'keep')
                import shutil
                shutil.rmtree(volume / leftover)

    def test_an_old_copy_left_after_a_completed_swap_is_cleared_by_hand(self):
        script, volume, archive = self.swap_fixture()
        (volume / '.vidra-old').mkdir()
        (volume / '.vidra-old/config').write_text('older')
        fix = self.run_extract(self.readme_recovery('.vidra-old alone'), b'')
        self.assertEqual(fix.returncode, 0, fix.stderr)
        self.assertEqual(self.tree(volume), self.OLD)
        self.assertFalse((volume / '.vidra-old').exists())

    def test_the_readme_hand_repair_is_the_script_restore_sh_runs(self):
        import re
        literal = re.search(r"^KUBO_EXTRACT='(.*?)'$",
                            (restore_media_test.ROOT / 'deploy/restore.sh').read_text(), re.S | re.M).group(1)
        hand = self.readme_blocks()[0]
        body = re.search(r"-c '(.*?)' < <archive>\n$", hand, re.S).group(1)
        self.assertEqual(body, literal)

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
