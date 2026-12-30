"""rollback.sh warns, and never refuses, when the target core predates timed
suspensions (vidra-core 0218_account_sanctions) and accounts are suspended or closed. Same
stubbing approach as tests/rollback_group_conversations_test.py.
"""
import json
import unittest

import rollback_group_conversations_test as groups

MIGRATION = groups.rollback_constant('ACCOUNT_SANCTIONS_MIGRATION')
ASK = 'FROM account_sanctions'
STUB = groups.DOCKER_STUB.replace('  exec*"SELECT EXISTS"*)', '''  exec*"FROM account_sanctions"*)
    case "$SUSPENSION_ANSWER" in
      err) echo 'psql: error: connection to server failed' >&2; exit 2 ;;
      notable) echo 'ERROR:  relation "account_sanctions" does not exist' >&2; exit 1 ;;
    esac
    echo "$SUSPENSION_ANSWER" ;;
  exec*"SELECT EXISTS"*)''')


class RollbackSuspensionsWarningTests(unittest.TestCase):
    setUpTree = groups.RollbackGroupConversationsGateTests.setUp
    calls = groups.RollbackGroupConversationsGateTests.calls
    ran = groups.RollbackGroupConversationsGateTests.ran
    run_rollback = groups.RollbackGroupConversationsGateTests.rollback

    def setUp(self):
        self.setUpTree()
        self.assertIn('FROM account_sanctions', STUB)

    def rollback(self, *args, suspensions):
        (self.bin / 'docker').write_text(STUB.replace('$SUSPENSION_ANSWER', suspensions))
        code, out = self.run_rollback(*args)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.ran(' up -d'), out)
        return out

    def test_open_suspensions_are_counted_and_do_not_stop_the_rollback(self):
        out = self.rollback('v0.7.7', suspensions='2 13')
        self.assertIn('WARNING: core v0.7.7 is not known to support suspensions', out)
        self.assertIn('2 suspended account(s) can sign in again, and public videos of 13 closed account(s)', out)

    def test_closed_accounts_alone_are_worth_a_warning(self):
        self.assertIn('public videos of 4 closed account(s)', self.rollback('v0.7.7', suspensions='0 4'))

    def test_nothing_is_said_when_no_account_is_affected(self):
        for answer in ('0 0', 'notable'):
            with self.subTest(answer=answer):
                self.assertNotIn('suspended', self.rollback('v0.7.7', suspensions=answer))

    def test_a_count_that_fails_or_makes_no_sense_is_said_and_proceeds(self):
        for answer in ('err', '', 'maybe', '3', '1 2 3', '1 x'):
            with self.subTest(answer=answer):
                self.assertIn('WARNING: suspended and closed accounts could not be counted',
                              self.rollback('v0.7.7', suspensions=answer))

    def test_a_target_that_supports_them_or_a_web_only_rollback_is_not_asked(self):
        data = json.loads((groups.ROOT / 'releases' / 'v0.7.7.json').read_text())
        data['release'] = data['components']['core']['tag'] = 'v0.8.0'
        data['core_schema_version'] = 218
        data['core_migrations'] = ['0001_init.up.sql', groups.MIGRATION, MIGRATION]
        (self.tree / 'releases' / 'v0.8.0.json').write_text(json.dumps(data))
        for args in (('v0.8.0',), ('--user', 'v0.7.7')):
            with self.subTest(args=args):
                self.rollback(*args, suspensions='5 5')
                self.assertFalse(self.ran(ASK))

    def test_the_query_is_read_only_and_bounded(self):
        self.rollback('v0.7.7', suspensions='1 0')
        asks = [line for line in self.calls() if ASK in line]
        self.assertEqual(len(asks), 1)
        self.assertIn('default_transaction_read_only=on', asks[0])
        self.assertIn('statement_timeout=15s', asks[0])


if __name__ == '__main__':
    unittest.main()
