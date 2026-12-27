"""rollback.sh refuses an app-only rollback that would run a core release
unaware of group conversations while the data holds one.

vidra-core migration 0215_group_conversations lets a conversation hold three or
more people. A core release without that migration FILE reads every
conversation as a pair: it lists one group as a separate chat with each other
member, and a reply typed into the row named after one person reaches the whole
group. A group + an older target refuses (unless --allow-groups-shown-as-pairs);
no group proceeds. Same stubbing approach as
tests/rollback_oidc_providers_test.py: the REAL rollback.sh, lib.sh and
release-mapping.py, with docker/git/curl stubbed and every call logged.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ASK = "FROM conversations WHERE kind = 'group'"


def rollback_constant(name):
    for line in (ROOT / 'deploy' / 'rollback.sh').read_text().splitlines():
        if line.startswith(name + '='):
            return line.split('=', 1)[1].strip().strip('"')
    raise AssertionError(f'deploy/rollback.sh no longer assigns {name}')


MIGRATION = rollback_constant('GROUP_CONVERSATIONS_MIGRATION')

# GROUP_ANSWER scripts the answer to the group question: t, f, err, timeout,
# nocol (the kind column does not exist yet) or anything else, echoed as it is.
# Every other gate's question answers "nothing to protect".
DOCKER_STUB = r'''#!/bin/sh
printf 'docker %s\n' "$*" >> "$STUB_LOG"
case "$*" in
  "compose version --short") echo v2.30.0 ;;
  *" ps -q postgres") echo pgcid ;;
  exec*"FROM watched_word_lists"*) echo f ;;
  exec*"FROM comments WHERE held_for_review"*) printf 'f\nf\n' ;;
  exec*"FROM oidc_providers"*) echo f ;;
  exec*"FROM conversations WHERE kind"*)
    case "$GROUP_ANSWER" in
      err) echo 'psql: error: connection to server failed' >&2; exit 2 ;;
      timeout) echo 'ERROR:  canceling statement due to statement timeout' >&2; exit 1 ;;
      nocol) echo 'ERROR:  column "kind" does not exist' >&2; exit 1 ;;
    esac
    echo "$GROUP_ANSWER" ;;
  exec*"SELECT EXISTS"*) echo f ;;
esac
exit 0
'''


class RollbackGroupConversationsGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.tree = base / 'tree'
        (self.tree / 'deploy').mkdir(parents=True)
        (self.tree / 'env').mkdir()
        for name in ('rollback.sh', 'lib.sh', 'checkout-hygiene.py', 'backup-env.sh',
                     'release-mapping.py'):
            shutil.copyfile(ROOT / 'deploy' / name, self.tree / 'deploy' / name)
        # Keep the synthetic rollback history independent of new real releases.
        (self.tree / 'releases').mkdir()
        shutil.copyfile(ROOT / 'releases' / 'v0.7.7.json',
                        self.tree / 'releases' / 'v0.7.7.json')
        (self.tree / 'vidra-bundle.manifest').write_text('tag=v0.8.1\ncore_schema_version=0215\n')
        self.env_file = self.tree / 'env/production.env'
        self.env_file.write_text('VIDRA_TLS_MODE=external\nPOSTGRES_USER=vidra\nPOSTGRES_DB=vidra\n'
                                 'VIDRA_CORE_TAG=v0.8.1\nVIDRA_USER_TAG=v0.8.1\nVIDRA_SEARCH_TAG=v0.7.3\n')
        (base / 'home').mkdir()
        self.bin = base / 'bin'
        self.bin.mkdir()
        self.log = base / 'stub.log'
        for name, body in (('docker', DOCKER_STUB), ('git', '#!/bin/sh\nexit 0\n'),
                           ('curl', '#!/bin/sh\nexit 0\n')):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)

    def carrying_record(self):
        """A synthetic v0.8.0 record whose core lists the migration file."""
        data = json.loads((ROOT / 'releases' / 'v0.7.7.json').read_text())
        data['release'] = 'v0.8.0'
        data['components']['core']['tag'] = 'v0.8.0'
        data['core_schema_version'] = 215
        data['core_migrations'] = sorted(['0001_init.up.sql', MIGRATION])
        (self.tree / 'releases' / 'v0.8.0.json').write_text(json.dumps(data, indent=2))

    def rollback(self, *args, answer='f'):
        self.log.unlink(missing_ok=True)
        result = subprocess.run(
            ['bash', str(self.tree / 'deploy/rollback.sh'), *args],
            env={**os.environ, 'PATH': f'{self.bin}:{os.environ["PATH"]}',
                 'HOME': str(self.temp.name) + '/home', 'STUB_LOG': str(self.log),
                 'READY_TIMEOUT': '1', 'VIDRA_RECORD_FETCH': '0', 'GROUP_ANSWER': answer},
            capture_output=True, text=True, cwd=str(self.tree))
        return result.returncode, result.stdout + result.stderr

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def ran(self, needle):
        return any(needle in line for line in self.calls())

    def assert_untouched(self, before, out):
        self.assertEqual(self.env_file.read_bytes(), before, 'the env file was rewritten')
        for mutation in (' pull', ' up -d', 'UPDATE ', 'DELETE '):
            self.assertFalse(self.ran(mutation), f'{mutation!r} ran before the refusal:\n{out}')
        self.assertNotIn('env snapshot:', out)

    def test_the_migration_is_identified_by_file_name(self):
        self.assertEqual(MIGRATION, '0215_group_conversations.up.sql')

    def test_a_group_and_an_older_target_are_refused(self):
        before = self.env_file.read_bytes()
        code, out = self.rollback('v0.7.7', answer='t')
        self.assertNotEqual(code, 0, out)
        self.assertIn(f'does not carry migration {MIGRATION}', out)
        self.assertIn('a separate chat with each other member', out)
        self.assertIn('--allow-groups-shown-as-pairs', out)
        self.assertIn('Nothing was changed', out)
        self.assert_untouched(before, out)

    def test_no_group_proceeds(self):
        code, out = self.rollback('v0.7.7', answer='f')
        self.assertEqual(code, 0, out)
        self.assertIn('no group conversation exists', out)
        self.assertTrue(self.ran(' up -d'))

    def test_a_database_below_the_migration_has_nothing_to_protect(self):
        code, out = self.rollback('v0.7.7', answer='nocol')
        self.assertEqual(code, 0, out)
        self.assertIn('no group conversation exists', out)
        self.assertTrue(self.ran(' up -d'))

    def test_a_target_carrying_the_migration_passes_without_asking(self):
        self.carrying_record()
        code, out = self.rollback('v0.8.0', answer='t')
        self.assertEqual(code, 0, out)
        self.assertIn(f'carries migration {MIGRATION}', out)
        self.assertFalse(self.ran(ASK), out)

    def test_the_override_flag_proceeds_with_a_warning(self):
        code, out = self.rollback('v0.7.7', '--allow-groups-shown-as-pairs', answer='t')
        self.assertEqual(code, 0, out)
        self.assertIn('WARNING: group-conversations check', out)
        self.assertIn('--allow-groups-shown-as-pairs was given', out)
        self.assertTrue(self.ran(' up -d'))

    def test_unchecked_override_does_not_accept_a_definite_finding(self):
        before = self.env_file.read_bytes()
        code, out = self.rollback('v0.7.7', '--allow-unchecked-group-conversations', answer='t')
        self.assertNotEqual(code, 0, out)
        self.assertIn('--allow-groups-shown-as-pairs', out)
        self.assert_untouched(before, out)

    def test_an_unknown_target_with_a_group_needs_an_override(self):
        before = self.env_file.read_bytes()
        code, out = self.rollback('--core', 'v0.7.9', answer='t')
        self.assertNotEqual(code, 0, out)
        self.assertIn('could not be placed', out)
        self.assert_untouched(before, out)
        code, out = self.rollback('--core', 'v0.7.9', '--allow-unchecked-group-conversations', answer='t')
        self.assertEqual(code, 0, out)
        self.assertIn('--allow-unchecked-group-conversations was given', out)

    def test_a_rollback_that_leaves_core_alone_is_not_checked(self):
        code, out = self.rollback('--user', 'v0.7.7', answer='t')
        self.assertEqual(code, 0, out)
        self.assertIn('group-conversations check: core is not being rolled back', out)
        self.assertFalse(self.ran(ASK), out)

    def test_every_query_is_read_only_and_bounded(self):
        self.rollback('v0.7.7', answer='f')
        asks = [line for line in self.calls() if ASK in line]
        self.assertTrue(asks, 'the database was never asked')
        for line in asks:
            self.assertIn('default_transaction_read_only=on', line)
            self.assertIn('statement_timeout=15s', line)
            self.assertIn('lock_timeout=5s', line)
            self.assertIn('PGCONNECT_TIMEOUT=', line)

    def test_a_check_that_cannot_run_refuses_unless_overridden(self):
        for label, answer, says in (('psql error', 'err', 'connection to server failed'),
                                    ('statement timeout', 'timeout', 'TIMED OUT'),
                                    ('no answer', '', 'neither t nor f'),
                                    ('a malformed answer', 'maybe', 'neither t nor f')):
            with self.subTest(case=label):
                before = self.env_file.read_bytes()
                code, out = self.rollback('v0.7.7', answer=answer)
                self.assertNotEqual(code, 0, out)
                self.assertIn('group-conversations check could not be made', out)
                self.assertIn(says, out)
                self.assertIn('--allow-unchecked-group-conversations', out)
                self.assert_untouched(before, out)

                for flag in ('--allow-unchecked-group-conversations', '--allow-groups-shown-as-pairs'):
                    code, out = self.rollback('v0.7.7', flag, answer=answer)
                    self.assertEqual(code, 0, out)
                    self.assertIn(f'{flag} was given', out)


if __name__ == '__main__':
    unittest.main()
