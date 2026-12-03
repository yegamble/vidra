"""restore.sh and the bundled-Postgres major guard.

restore.sh reloads the database and ends in `up -d`, which recreates postgres
from the model on disk. If that model names a different major than the data
directory already running, the recreate crash-loops. deploy.sh and rollback.sh
gate on that (tests/postgres_major_guard_test.py); this file pins the same for
restore.sh, and the one thing that must keep working: the major-upgrade
runbook restores into an EMPTY volume already running the new major.

The functions are lifted out of the real scripts and docker / compose are
shell stubs, as in postgres_major_guard_test.py, so these tests fail if the
script changes and the guard does not come with it.
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from postgres_major_guard_test import HARNESS, config_json, extract, lib_functions, run  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RESTORE = (ROOT / 'deploy' / 'restore.sh').read_text()


class RestoreMajorGateTests(unittest.TestCase):
    def gate(self, **env):
        script = (HARNESS + lib_functions() + extract('restore.sh', 'require_postgres_major')
                  + 'require_postgres_major\necho REACHED-DESTRUCTIVE-STEPS\n')
        env.setdefault('PS_Q', 'cid123')
        env.setdefault('PG_VERSION_FILE', '18')
        env.setdefault('CONFIG_JSON', config_json('postgres:18-alpine'))
        return run(script, **env)

    def test_mismatch_refuses_before_any_destructive_step(self):
        code, out = self.gate(CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertNotEqual(code, 0, out)
        self.assertNotIn('REACHED-DESTRUCTIVE-STEPS', out)
        self.assertIn('REFUSING TO RESTORE', out)
        self.assertIn('Nothing was stopped, dropped or restored', out)
        self.assertIn("PostgreSQL major upgrades", out)

    def test_unknown_warns_and_proceeds(self):
        """Restore is the recovery tool: an unreadable version predicts nothing."""
        for env in (dict(CONFIG_JSON=config_json('postgres:latest')),
                    dict(PS_Q='', PS_AQ='cid123'),
                    dict(PS_Q='', PS_AQ='', EXISTING_VOLUMES='vidra_postgres_data',
                         CONFIG_JSON=config_json('postgres:19-alpine', 'vidra_postgres_data')),
                    dict(PG_VERSION_FILE='', SERVER_VERSION_NUM=''),
                    dict(CONFIG_FAIL='1')):
            code, out = self.gate(**env)
            self.assertEqual(code, 0, out)
            self.assertIn('WARNING', out)
            self.assertIn('REACHED-DESTRUCTIVE-STEPS', out)

    def test_same_major_proceeds(self):
        code, out = self.gate()
        self.assertEqual(code, 0, out)
        self.assertIn('Postgres major OK', out)
        self.assertNotIn('WARNING', out)
        self.assertIn('REACHED-DESTRUCTIVE-STEPS', out)

    def test_the_runbook_case_empty_volume_on_the_new_major_proceeds(self):
        """Runbook step 6-7: a fresh EMPTY volume is initialised by the new
        major (19), the tree names 19, and the dump is from 18. The running
        server equals the image, so this must not be refused."""
        code, out = self.gate(PG_VERSION_FILE='19', CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertEqual(code, 0, out)
        self.assertIn('REACHED-DESTRUCTIVE-STEPS', out)

    def test_external_postgres_is_skipped(self):
        code, out = self.gate(EXTERNAL_POSTGRES='1', PS_Q='',
                              CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertEqual(code, 0, out)
        self.assertIn('VIDRA_EXTERNAL_POSTGRES', out)
        self.assertIn('REACHED-DESTRUCTIVE-STEPS', out)

    def test_the_gate_runs_before_the_prompt_the_drop_and_the_container_lookup(self):
        gate = RESTORE.index('\nrequire_postgres_major\n')
        for later in ('# --- CONFIRMATION', 'require_postgres_running\n',
                      'dropdb', '"${COMPOSE[@]}" up -d --no-build api search frontend'):
            self.assertLess(gate, RESTORE.index(later, gate), later)


class NotRunningMessageTests(unittest.TestCase):
    def not_running(self, **env):
        script = (HARNESS + extract('restore.sh', 'require_postgres_running')
                  + 'require_postgres_running\necho "CID=$PG_CID"\n')
        return run(script, **env)

    def test_it_no_longer_unconditionally_says_up_d_postgres(self):
        code, out = self.not_running()
        self.assertNotEqual(code, 0, out)
        self.assertIn('not running', out)
        self.assertIn('compose start postgres', out)
        self.assertIn('only if this tree still matches', out)
        self.assertIn('new and empty', out)
        self.assertIn('PostgreSQL major upgrades', out)
        self.assertNotIn('start it first: compose up -d postgres', out)
        # every mention of up -d postgres sits inside the conditional sentence
        self.assertNotIn('not running — start it first', out)

    def test_a_running_container_is_returned(self):
        code, out = self.not_running(PS_Q='cid123')
        self.assertEqual(code, 0, out)
        self.assertIn('CID=cid123', out)


class DumpNewerThanServerTests(unittest.TestCase):
    def check(self, listing, server='18'):
        script = (HARNESS + 'pg_running_major() { printf "%s" "$SERVER"; }\n'
                  + 'PG_CID=cid\nARCHIVE_LIST="$LISTING"\n'
                  + extract('restore.sh', 'require_dump_not_newer_than_server')
                  + 'require_dump_not_newer_than_server\necho OK-TO-DROP\n')
        return run(script, LISTING=listing, SERVER=server)

    @staticmethod
    def header(v):
        return f';\n; Archive created at 2026-12-01\n; Dumped from database version: {v}.1\n; Dumped by pg_dump version: {v}.1\n;\n'

    def test_an_older_dump_into_a_newer_server_is_fine(self):
        code, out = self.check(self.header(18), server='19')
        self.assertEqual(code, 0, out)
        self.assertIn('OK-TO-DROP', out)

    def test_the_same_major_is_fine(self):
        code, out = self.check(self.header(19), server='19')
        self.assertEqual(code, 0, out)

    def test_a_newer_dump_is_refused_before_the_drop(self):
        code, out = self.check(self.header(19), server='18')
        self.assertNotEqual(code, 0, out)
        self.assertNotIn('OK-TO-DROP', out)
        self.assertIn('pg_dump 19', out)
        self.assertIn('Nothing was dropped', out)

    def test_an_unreadable_header_claims_nothing(self):
        for listing, server in (('', '18'), ('; no version line here\n', '18'),
                                (self.header(19), '')):
            code, out = self.check(listing, server=server)
            self.assertEqual(code, 0, out)
            self.assertIn('OK-TO-DROP', out)


if __name__ == '__main__':
    unittest.main()
