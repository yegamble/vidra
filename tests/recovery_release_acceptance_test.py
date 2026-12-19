import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import release_acceptance as runtime
import recovery_release_acceptance as recovery
import recovery_release_export as export

ROOT = Path(__file__).resolve().parents[1]
# The committed manifest of a real release: validate_candidate checks every
# repository revision, image digest and A01 check, so a hand-written stub is not
# a candidate and a mutated copy is not this one (the lesson of #200).
CANDIDATE = json.loads((ROOT / 'docs/evidence/release-v0.6.5-verification/manifest.json').read_text())
CANDIDATE_V075 = json.loads((ROOT / 'docs/evidence/release-v0.7.5-verification/manifest.json').read_text())


class FakeRun:
    """A `Recorder` stand-in that records every query and answers the probe.

    Shared with the migration-drill tests: both harnesses call the same
    `fingerprint`, and it is the WIRING into it that no pure-helper test covers.
    """

    LEDGERS = {'schema_migrations': 146, 'vidra_search_migrations': 18}

    def __init__(self, present=None, ledgers=None, unsealed='0'):
        self.present = list(present) if present is not None else None
        self.ledgers = dict(self.LEDGERS if ledgers is None else ledgers)
        self.unsealed = unsealed
        self.queries = []

    def relations(self, core_version):
        """Everything a candidate at this schema requires — nothing missing."""
        return [f'public.{table}' for table in recovery.catalogue_for(core_version)] + ['search.documents']

    def sql(self, query):
        self.queries.append(query)
        if 'pg_attribute' in query:                      # the schema-shape key
            return '812|' + 'c' * 32
        if 'pg_class' in query:                          # the presence probe
            found = self.relations(recovery.CATALOGUE_AUDITED_THROUGH) if self.present is None else self.present
            # Real psql output carries compose's own stderr lines; so does this.
            return '[compose] docker compose exec -T postgres psql\n' + '\n'.join(found) + '\n'
        if "NOT LIKE 'enc:" in query:                   # the sealed-credential check
            answer = self.unsealed
            if isinstance(answer, dict):
                answer = next((n for table, n in answer.items() if f'FROM {table} ' in query), '0')
            return '[compose] docker compose exec -T postgres psql\n' + answer
        for table, version in self.ledgers.items():
            if f'FROM {table}' in query:
                return f'{version}|f'
        return '0|d41d8cd98f00b204e9800998ecf8427e'


def baseline_with(candidate):
    baseline = Path(tempfile.mkdtemp())
    (baseline / 'candidate.json').write_text(json.dumps(candidate))
    return baseline


def config_archive(members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class BackupReportTest(unittest.TestCase):
    def test_one_matched_pair_is_the_backup(self):
        log = '[backup] done — database vidra-20260913T030813Z.dump.gz, config vidra-config-20260913T030813Z.tar.gz\n'
        self.assertEqual(recovery.parse_backup_done(log),
                         ('vidra-20260913T030813Z.dump.gz', 'vidra-config-20260913T030813Z.tar.gz'))

    def test_no_success_line_is_not_a_backup(self):
        with self.assertRaises(ValueError):
            recovery.parse_backup_done('[backup] ERROR pg_dump exited 1\n')

    def test_a_dump_and_config_from_different_runs_are_not_one_data_point(self):
        log = 'done — database vidra-20260913T030813Z.dump.gz, config vidra-config-20260912T030813Z.tar.gz'
        with self.assertRaises(ValueError):
            recovery.parse_backup_done(log)


class ConfigArchiveTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / 'env').mkdir()
        (self.root / 'deploy').mkdir()
        (self.root / 'env/production.env').write_bytes(b'MFA_KEY_KEK=x\n')
        (self.root / 'deploy/Caddyfile.local').write_bytes(b'secure.video.test {}\n')
        self.archive = self.root / 'config.tar.gz'

    def test_archive_matching_the_live_files_passes(self):
        self.archive.write_bytes(config_archive({'env/production.env': b'MFA_KEY_KEK=x\n',
                                                 'deploy/Caddyfile.local': b'secure.video.test {}\n'}))
        self.assertEqual(set(recovery.check_config_archive(self.archive, self.root)), recovery.CONFIG_MEMBERS)

    def test_an_archive_missing_the_caddyfile_cannot_restore(self):
        self.archive.write_bytes(config_archive({'env/production.env': b'MFA_KEY_KEK=x\n'}))
        with self.assertRaises(ValueError):
            recovery.check_config_archive(self.archive, self.root)

    def test_a_stale_env_file_is_refused(self):
        self.archive.write_bytes(config_archive({'env/production.env': b'MFA_KEY_KEK=rotated\n',
                                                 'deploy/Caddyfile.local': b'secure.video.test {}\n'}))
        with self.assertRaises(ValueError):
            recovery.check_config_archive(self.archive, self.root)


class FailedBackupTest(unittest.TestCase):
    before = {'last_success': 'a', 'vidra-20260913T040024Z.dump.gz': 'b'}

    def test_a_private_partial_is_the_documented_residue(self):
        after = dict(self.before, **{'vidra-20260913T040037Z.dump.gz.part': 'c'})
        self.assertEqual(recovery.check_failed_backup(self.before, after, 'pg_dump: error'),
                         ['vidra-20260913T040037Z.dump.gz.part'])

    def test_advancing_the_success_marker_is_advertising_success(self):
        with self.assertRaises(ValueError):
            recovery.check_failed_backup(self.before, dict(self.before, last_success='z'), 'pg_dump: error')

    def test_publishing_a_dump_is_advertising_success(self):
        after = dict(self.before, **{'vidra-20260913T040037Z.dump.gz': 'c'})
        with self.assertRaises(ValueError):
            recovery.check_failed_backup(self.before, after, 'pg_dump: error')

    def test_a_success_line_is_advertising_success(self):
        with self.assertRaises(ValueError):
            recovery.check_failed_backup(self.before, dict(self.before), '[backup] done — database x')


class FingerprintTest(unittest.TestCase):
    def test_sealed_secret_tables_are_part_of_the_data_point(self):
        self.assertIn('user_mfa', recovery.CATALOGUE)
        self.assertIn('mfa_recovery_codes', recovery.CATALOGUE)

    # The catalogue was written for core schema 146. Migrations 0147-0150 added
    # five tables it had never heard of, so a restore that lost every one of
    # them reproduced 15/15 fingerprints and PASSED the recovery objective.
    def test_the_tables_0147_to_0150_added_are_part_of_the_data_point(self):
        for table in ('authored_remote_comments', 'ipfs_control_config', 'ipfs_control_operations',
                      'ipfs_capacity', 'ipfs_copy_cleanup'):
            with self.subTest(table=table):
                self.assertIn(table, recovery.CATALOGUE)

    def test_table_names_are_never_interpolated_unchecked(self):
        with self.assertRaises(ValueError):
            recovery.fingerprint_sql('users; DROP TABLE users')

    def test_differences_are_reported_by_name(self):
        self.assertEqual(recovery.differing({'users': '1|a', 'videos': '2|b'}, {'users': '1|a', 'videos': '3|c'}), ['videos'])
        self.assertEqual(recovery.differing({'users': '1|a'}, {}), ['users'])

    # A table with nothing volatile keeps the SQL the v0.6.x drills recorded, so
    # this change cannot move a fingerprint for a reason nobody asked for.
    def test_a_table_with_nothing_excluded_is_fingerprinted_exactly_as_before(self):
        self.assertEqual(recovery.fingerprint_sql('users'),
                         "SELECT count(*)||'|'||md5(COALESCE(string_agg(r::text,E'\\n' ORDER BY r::text),'')) "
                         "FROM (SELECT to_jsonb(t) AS r FROM users t) s")

    # A background worker rewriting a column between the backup and the restore
    # comparison would fail the drill for a reason that predicts nothing, so the
    # volatile columns are deleted from the row's jsonb. Everything NOT named
    # stays in the fingerprint, so a future migration's new column is asserted
    # the day it lands and a lost one changes the hash.
    def test_volatile_columns_are_deleted_from_the_row_before_hashing(self):
        sql = recovery.fingerprint_sql('ipfs_capacity', ('reserved_bytes', 'measure_after'))
        self.assertIn("to_jsonb(t) - ARRAY['reserved_bytes','measure_after']::text[] AS r", sql)
        self.assertIn('FROM ipfs_capacity t', sql)

    def test_column_names_are_never_interpolated_unchecked(self):
        with self.assertRaises(ValueError):
            recovery.fingerprint_sql('ipfs_capacity', ("x'; DROP TABLE users; --",))

    # The presence probe is the one place a relation name goes into SQL as a
    # literal rather than as an identifier, so the guard sits there too.
    def test_probe_names_are_never_interpolated_unchecked(self):
        for bad in ("public.users'); DROP TABLE users; --", 'public', 'Public.users', 'public.'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                recovery.split_qualified(bad)
        self.assertEqual(recovery.split_qualified('search.documents'), ('search', 'documents'))

    # "exists and empty" is a PASS (the table survived and the fixture never
    # populated it); "missing" is the loss the whole catalogue exists to catch.
    # psql's own `relation does not exist` reaches the operator as `exit 1; see
    # 0NN-compose-exec.log`, so the table is named here or nowhere.
    def test_a_missing_table_is_named_and_an_empty_one_is_not(self):
        self.assertEqual(recovery.missing_tables(('public.users', 'public.ipfs_capacity'), ('public.users',)),
                         ['public.ipfs_capacity'])
        self.assertEqual(recovery.missing_tables(('public.users',), ('public.users', 'search.documents')), [])

    # `Recorder.run` redirects stderr ONTO stdout and returns the whole log, and
    # `deploy/compose.sh` prints `[compose] …` there on every call, so the probe's
    # answer arrives mixed with lines psql never wrote. Splitting the raw text
    # would turn a NOTICE into a table name and a real absence into a match.
    def test_the_presence_probe_reads_only_lines_shaped_like_a_table_name(self):
        polluted = ('[compose] docker compose exec -T postgres psql\n'
                    'NOTICE:  relation "users" already exists, skipping\n'
                    'public.users\n'
                    ' Container vidra-postgres-1  Running\n'
                    'search.documents\n'
                    'public.ipfs_capacity\n')
        self.assertEqual(recovery.present_tables(polluted),
                         ['public.users', 'search.documents', 'public.ipfs_capacity'])
        self.assertEqual(recovery.present_tables('[compose] nothing matched\n'), [])


class SchemaShapeTest(unittest.TestCase):
    """One key that notices a table or column lost ANYWHERE in `public`.

    The audit floor is 147, so a restore that lost `instance_settings`, `audit_log`, `reports`,
    `user_blocks`, `watched_words`, `sessions`, `notifications` or
    `remote_videos` would still report every catalogued fingerprint intact. This
    key carries no row data — it is the column inventory of `public` — so it
    classifies nothing and needs no per-table decision, and it compares a
    database only with ITSELF across a backup/restore or a reboot, never across
    releases, so it is schema-version-agnostic by construction.
    """

    def test_the_shape_key_cannot_collide_with_a_catalogued_table(self):
        # Table names cannot contain dots, so this key cannot collide with one.
        self.assertNotIn(recovery.SCHEMA_SHAPE, recovery.CATALOGUE)
        self.assertIn('.', recovery.SCHEMA_SHAPE)

    # Partition children would multiply the parent's columns and, with monthly
    # partitions, change between the two fingerprints of one drill. vidra-core
    # and vidra-search create none today (verified at v0.7.5 / v0.7.3: no DDL
    # outside migrations, no PARTITION OF, no partman), and the query excludes
    # them anyway so introducing one cannot start a flap.
    def test_partition_children_and_other_schemas_are_excluded(self):
        self.assertIn('NOT c.relispartition', recovery.SCHEMA_SHAPE_SQL)
        self.assertIn("n.nspname = 'public'", recovery.SCHEMA_SHAPE_SQL)
        # Dropped and system columns are not shape; temp tables live in pg_temp.
        self.assertIn('a.attnum > 0', recovery.SCHEMA_SHAPE_SQL)
        self.assertIn('NOT a.attisdropped', recovery.SCHEMA_SHAPE_SQL)

    # A key present on one side only IS a difference, deliberately: a catalogue
    # key that vanishes between the backup data point and the restored database
    # is exactly the loss being hunted. Both sides of every comparison in both
    # harnesses come from one drill on one harness version, so this cannot fire
    # for a new key alone — and mixing an archived pre-#238 record with a
    # post-#238 one is already refused in the docstring's terms (re-run the
    # source actions on this harness), and would be reported by NAME here.
    def test_a_key_on_one_side_only_is_reported_not_ignored(self):
        self.assertEqual(recovery.differing({'users': '1|a'}, {'users': '1|a', recovery.SCHEMA_SHAPE: '9|b'}),
                         [recovery.SCHEMA_SHAPE])


class CatalogueSchemaTest(unittest.TestCase):
    """The catalogue is a function of the CANDIDATE's schema, not of the host.

    The same two harness files drill candidates at different schema versions. A
    v0.6.x stage has none of the 0147-0150 tables, so demanding them would fail
    a correct drill; fingerprinting "whatever tables happen to exist" would pass
    a restore that lost them. The expected ledgers the stage already carries —
    computed from the frozen source migrations, never typed by hand — are what
    says which schema this candidate is.
    """

    def ledgers(self, core=150, search=18):
        return {'schema_migrations': {'version': core}, 'vidra_search_migrations': {'version': search}}

    def test_the_schema_version_comes_from_the_frozen_expected_ledgers(self):
        self.assertEqual(recovery.core_schema_version(self.ledgers(core=146)), 146)

    def test_a_stage_that_names_no_core_ledger_cannot_choose_a_catalogue(self):
        with self.assertRaises(ValueError):
            recovery.core_schema_version({'vidra_search_migrations': {'version': 18}})

    def test_the_expected_ledgers_are_read_from_the_baseline_the_drill_was_pointed_at(self):
        baseline = Path(tempfile.mkdtemp())
        (baseline / 'expected-ledgers.json').write_text(json.dumps(self.ledgers(core=150)))
        self.assertEqual(recovery.core_schema_version(recovery.expected_ledgers(baseline)), 150)

    def test_a_v066_candidate_is_not_asked_for_tables_its_schema_never_had(self):
        catalogue = recovery.catalogue_for(146)
        self.assertIn('user_mfa', catalogue)
        for table in ('authored_remote_comments', 'ipfs_control_config', 'ipfs_capacity', 'ipfs_copy_cleanup'):
            self.assertNotIn(table, catalogue)

    def test_a_v075_candidate_is_asked_for_every_table_its_schema_requires(self):
        catalogue = recovery.catalogue_for(150)
        for table in ('authored_remote_comments', 'ipfs_control_config', 'ipfs_control_operations',
                      'ipfs_capacity', 'ipfs_copy_cleanup'):
            self.assertIn(table, catalogue)

    def test_each_table_appears_at_the_migration_that_created_it(self):
        self.assertNotIn('ipfs_copy_cleanup', recovery.catalogue_for(149))
        self.assertIn('ipfs_capacity', recovery.catalogue_for(149))
        self.assertNotIn('ipfs_capacity', recovery.catalogue_for(148))

    # Fail-closed: drilling a candidate whose schema is newer than the catalogue
    # was audited against must REFUSE, naming the migrations to read. Certifying
    # "the restored database is the same database" while silently ignoring every
    # table a newer migration added is the failure this whole change closes.
    def test_a_candidate_newer_than_the_audit_refuses_the_drill(self):
        with self.assertRaises(ValueError) as raised:
            recovery.catalogue_for(recovery.CATALOGUE_AUDITED_THROUGH + 1)
        self.assertIn(str(recovery.CATALOGUE_AUDITED_THROUGH + 1), str(raised.exception))
        self.assertIn(f'{recovery.CATALOGUE_AUDITED_THROUGH + 1:04d}', str(raised.exception))


class FingerprintWiringTest(unittest.TestCase):
    """The two fail-closed guards must be WIRED IN, not merely implemented.

    `catalogue_for` and `missing_tables` are covered as pure functions above,
    and that is exactly the hole: with both helpers correct, deleting the two
    lines in `fingerprint` that CALL them leaves every other test green. Live,
    that costs a paid host-day each way — the by-name refusal degrades to an
    anonymous `exit 1`, and a v0.6.x re-drill demands five tables its schema
    never had and fails for a reason that predicts nothing.
    """

    def keys(self, rows):
        return set(rows) - {'search.documents', recovery.SCHEMA_SHAPE}

    def test_fingerprint_asks_only_for_the_candidates_tables(self):
        # Everything the newest schema has is present, so nothing can be missing:
        # this test is only about WHICH tables are asked for.
        run = FakeRun(present=FakeRun().relations(recovery.CATALOGUE_AUDITED_THROUGH))
        rows = recovery.fingerprint(run, 146, 18)
        self.assertEqual(self.keys(rows), set(recovery.catalogue_for(146)))
        self.assertNotIn('ipfs_copy_cleanup', ' '.join(run.queries))
        self.assertNotIn('authored_remote_comments', ' '.join(run.queries))

    def test_fingerprint_proves_existence_by_name_before_hashing_anything(self):
        lost = ('public.authored_remote_comments', 'public.ipfs_control_config')
        run = FakeRun(present=[r for r in FakeRun().relations(150) if r not in lost])
        with self.assertRaises(ValueError) as raised:
            recovery.fingerprint(run, 150, 18)
        for name in lost:
            self.assertIn(name, str(raised.exception))
        self.assertEqual(len(run.queries), 1, 'the probe must refuse before a single row is hashed')

    def test_search_documents_absence_is_named_like_any_other_relation(self):
        run = FakeRun(present=[r for r in FakeRun().relations(150) if r != 'search.documents'])
        with self.assertRaises(ValueError) as raised:
            recovery.fingerprint(run, 150, 18)
        self.assertIn('search.documents', str(raised.exception))

    def test_the_whole_public_schema_shape_is_part_of_every_fingerprint(self):
        rows = recovery.fingerprint(FakeRun(), 150, 18)
        self.assertIn(recovery.SCHEMA_SHAPE, rows)
        self.assertEqual(rows[recovery.SCHEMA_SHAPE], '812|' + 'c' * 32)



class MailConfigCatalogueTest(unittest.TestCase):
    """0151 mail_config: catalogued from 151, its credential proven sealed and never read.

    The row is operator intent (transport, from_address, settings, ...) and is
    compared whole. Its `secret` is the instance's relay password or provider
    API key, sealed under the MFA KEK chain: a drill asserts it is still
    `enc:`-sealed after a restore and must not read, hash or log the value.
    """

    def test_a_151_candidate_is_drilled_against_mail_config(self):
        self.assertIn('mail_config', recovery.catalogue_for(151))
        self.assertNotIn('mail_config', recovery.catalogue_for(150))
        rows = recovery.fingerprint(FakeRun(), 151, 18)
        self.assertIn('mail_config', rows)
        self.assertIn('public.mail_config', ' '.join(FakeRun().relations(151)))

    def test_publication_time_keeps_the_whole_video_in_the_catalogue(self):
        for version in (192, 193):
            self.assertEqual((), recovery.catalogue_for(version)['videos'])

    def test_an_unaudited_candidate_is_refused_naming_the_migration_to_read(self):
        next_version = recovery.CATALOGUE_AUDITED_THROUGH + 1
        with self.assertRaises(ValueError) as raised:
            recovery.catalogue_for(next_version)
        self.assertIn(f'{next_version:04d}', str(raised.exception))

    def test_site_pages_are_fingerprinted_whole_from_0191(self):
        self.assertNotIn('site_pages', recovery.catalogue_for(190))
        self.assertEqual((), recovery.catalogue_for(191)['site_pages'])
        self.assertEqual([], recovery.unclassified_tables())

    def test_outbox_crawls_appear_exactly_from_0190_without_worker_columns(self):
        self.assertIn('federation_outbox_crawls', recovery.catalogue_for(190))
        self.assertNotIn('federation_outbox_crawls', recovery.catalogue_for(189))
        # The drain rewrites these on every claim and settle; hashing them would
        # fail a drill for a reason that predicts nothing. queued_at stays hashed.
        self.assertEqual(
            {'state', 'attempts', 'next_attempt_at', 'last_error', 'updated_at'},
            set(recovery.catalogue_for(190)['federation_outbox_crawls']))
        self.assertEqual([], recovery.unclassified_tables())

    def test_user_consents_appear_exactly_from_0189(self):
        self.assertIn('user_consents', recovery.catalogue_for(189))
        self.assertNotIn('user_consents', recovery.catalogue_for(188))

    def test_a_150_candidate_runs_no_sealed_check(self):
        run = FakeRun()
        recovery.fingerprint(run, 150, 18)
        self.assertNotIn('mail_config', ' '.join(run.queries))

    def test_the_credential_is_replaced_by_its_class_before_hashing(self):
        sql = recovery.fingerprint_sql('mail_config', (), recovery.SEALED['mail_config'])
        self.assertIn("(to_jsonb(t) - ARRAY['secret']::text[])", sql)
        case = ("CASE WHEN t.secret = '' THEN 'none' WHEN t.secret LIKE 'enc:%' THEN 'sealed' "
                "ELSE 'UNSEALED' END")
        self.assertIn(f"jsonb_build_object('secret', {case})", sql)
        # Remove the deletion and the classification: nothing else may touch the column.
        rest = sql.replace("ARRAY['secret']", '').replace(f"'secret', {case}", '')
        self.assertNotIn('secret', rest, 'the credential column is read somewhere other than its class')
        # transport, from_address and settings stay in the hashed row: nothing deletes them.
        for column in ('transport', 'from_address', 'settings'):
            self.assertNotIn(f"'{column}'", sql)

    def test_the_sealed_check_selects_a_count_and_never_the_value(self):
        sql = recovery.unsealed_sql('mail_config', 'secret')
        self.assertTrue(sql.startswith('SELECT count(*) FROM mail_config WHERE'), sql)
        self.assertEqual(sql.count('SELECT'), 1)
        with self.assertRaises(ValueError):
            recovery.unsealed_sql('mail_config', "secret' OR '1'='1")

    def test_an_unsealed_credential_refuses_by_name_and_shows_no_value(self):
        planted = 'enc:NOT-A-REAL-CIPHERTEXT-' + 'z' * 16
        run = FakeRun(unsealed={'mail_config': '1\n'})
        with self.assertRaises(ValueError) as raised:
            recovery.fingerprint(run, 151, 18)
        message = str(raised.exception)
        self.assertIn('mail_config.secret', message)
        self.assertNotIn(planted, message)
        self.assertNotIn('enc:NOT', message)

    def test_a_check_that_returns_no_count_is_a_refusal_not_a_pass(self):
        with self.assertRaises(ValueError):
            recovery.fingerprint(FakeRun(unsealed={'mail_config': 'ERROR: no count\n'}), 151, 18)

    def test_the_fingerprint_output_carries_no_secret_text(self):
        rows = recovery.fingerprint(FakeRun(), 151, 18)
        dumped = json.dumps(rows)
        self.assertNotIn('enc:', dumped)
        self.assertRegex(rows['mail_config'], r'^[0-9]+\|[0-9a-f]{32}$')


class ActorKeyCatalogueTest(unittest.TestCase):
    tables = ('account_actor_keys', 'channel_actor_keys')

    def test_existing_actor_keys_are_required_on_the_oldest_candidate(self):
        for table in self.tables:
            with self.subTest(table=table):
                self.assertEqual(recovery.CATALOGUE.get(table), (recovery.PRE_EXISTING, ()))
                run = FakeRun(present=[name for name in FakeRun().relations(146)
                                       if name != 'public.' + table])
                with self.assertRaisesRegex(ValueError, table):
                    recovery.fingerprint(run, 146, 18)
                self.assertEqual(len(run.queries), 1)

    def test_public_identity_and_row_loss_are_compared_without_private_bytes(self):
        for table in self.tables:
            with self.subTest(table=table):
                query = recovery.fingerprint_sql(table, (), recovery.SEALED.get(table, ()))
                self.assertIn("to_jsonb(t) - ARRAY['private_key_pem']::text[]", query)
                # The only removed field is the private PEM: public PEM, actor
                # FK, creation time and future fields remain in the whole row.
                self.assertNotIn("'public_key_pem']", query)
                run = FakeRun()
                base_sql = run.sql
                with mock.patch.object(run, 'sql', side_effect=lambda sql:
                                       '1|' + 'a' * 32 if sql == query else base_sql(sql)):
                    before = recovery.fingerprint(run, 146, 18)
                for changed in ('0|' + 'b' * 32, '1|' + 'c' * 32):
                    with mock.patch.object(run, 'sql', side_effect=lambda sql:
                                           changed if sql == query else base_sql(sql)):
                        after = recovery.fingerprint(run, 146, 18)
                    self.assertEqual(recovery.differing(before, after), [table])
                self.assertNotIn('enc:', json.dumps(before))

    def test_actor_private_keys_cannot_be_plaintext_empty_or_a_bare_prefix(self):
        for table in self.tables:
            with self.subTest(table=table):
                query = recovery.unsealed_sql(table, 'private_key_pem')
                self.assertIn("WHERE private_key_pem NOT LIKE 'enc:_%'", query)
                self.assertNotIn("<> ''", query)
                self.assertTrue(query.startswith('SELECT count(*) FROM '))
                with self.assertRaisesRegex(ValueError, table + '.private_key_pem'):
                    recovery.fingerprint(FakeRun(unsealed={table: '1'}), 146, 18)

    def test_optional_mail_and_oidc_empty_credentials_keep_their_policy(self):
        for table, column in (('mail_config', 'secret'), ('oidc_providers', 'client_secret')):
            self.assertIn(f"WHERE {column} <> '' AND {column} NOT LIKE 'enc:%'",
                          recovery.unsealed_sql(table, column))
        recovery.fingerprint(FakeRun(), 183, 18)


class RecentCatalogueTest(unittest.TestCase):
    def test_missing_history_recovery_table_is_named_before_hashing(self):
        for table in ('e2ee_recovery', 'e2ee_recovery_items'):
            with self.subTest(table=table):
                missing = 'public.' + table
                run = FakeRun(present=[name for name in FakeRun().relations(208) if name != missing])
                with self.assertRaises(ValueError) as error:
                    recovery.fingerprint(run, 208, 18)
                self.assertTrue(str(error.exception).endswith('does not have: ' + missing))
                self.assertEqual(len(run.queries), 1)

    def test_recovery_identifiers_allow_digits_only_after_the_first_character(self):
        for invalid in ('2ee', 'e2ee.items', 'e2ee;', 'e2ee items'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    recovery.fingerprint_sql(invalid)
                self.assertEqual(recovery.present_tables('public.' + invalid), [])

    def test_producer_authority_and_frozen_payloads_follow_the_candidate_schema(self):
        authority = {'search_catalog_epochs', 'search_catalog_state', 'search_catalog_dirty'}
        payloads = {'search_catalog_snapshots', 'search_catalog_pages'}
        self.assertTrue(authority.isdisjoint(recovery.catalogue_for(183)))
        self.assertTrue(authority <= set(recovery.catalogue_for(184)))
        self.assertTrue(payloads.isdisjoint(recovery.catalogue_for(185)))
        self.assertTrue(authority | payloads <= set(recovery.catalogue_for(186)))

    def test_missing_producer_payload_is_named_before_hashing(self):
        run = FakeRun(present=[name for name in FakeRun().relations(186)
                               if name != 'public.search_catalog_pages'])
        with self.assertRaisesRegex(ValueError, 'public.search_catalog_pages'):
            recovery.fingerprint(run, 186, 18)
        self.assertEqual(len(run.queries), 1)

    def test_frozen_bytea_rows_are_hashed_before_the_catalogue_aggregate(self):
        run = FakeRun()
        rows = recovery.fingerprint(run, 186, 18)
        for table in ('search_catalog_snapshots', 'search_catalog_pages'):
            self.assertIn(table, rows)
            query = next(query for query in run.queries if 'FROM ' + table + ' t' in query)
            self.assertIn('to_jsonb(t) AS r', query)
            self.assertIn("string_agg(md5(r::text),E'\\n' ORDER BY md5(r::text))", query)

    def test_search_schema_must_come_from_the_frozen_candidate(self):
        self.assertEqual(recovery.search_schema_version({'vidra_search_migrations': {'version': 21}}), 21)
        with self.assertRaisesRegex(ValueError, 'vidra_search_migrations'):
            recovery.search_schema_version({'schema_migrations': {'version': 183}})

    def test_receiver_relation_names_are_validated_before_interpolation(self):
        self.assertIn('FROM search.catalog_epochs t', recovery.fingerprint_sql('catalog_epochs', schema='search'))
        for schema in ('search; DROP TABLE users', 'search.public'):
            with self.assertRaises(ValueError):
                recovery.fingerprint_sql('catalog_epochs', schema=schema)

    def test_newer_search_authority_is_refused_before_querying(self):
        run = FakeRun()
        with self.assertRaisesRegex(ValueError, 'search schema 22'):
            recovery.fingerprint(run, 183, 22)
        self.assertEqual(run.queries, [])

    def test_search_authority_and_pending_full_payloads_are_fingerprinted(self):
        run = FakeRun()
        tables = ('catalog_epochs', 'catalog_scopes', 'catalog_snapshots', 'catalog_snapshot_pages')
        present = run.relations(183) + ['search.' + table for table in tables]
        run.present = present
        rows = recovery.fingerprint(run, 183, 21)
        for table in tables:
            self.assertIn('search.' + table, rows)
            self.assertIn('FROM search.' + table + ' t', ' '.join(run.queries))
        self.assertIn('search.schema_shape', rows)
        self.assertTrue(any("n.nspname = 'search'" in query for query in run.queries))
        self.assertIn(recovery.fingerprint_sql('documents', schema='search'), run.queries)
        self.assertNotIn(recovery.SEARCH_SQL, run.queries)
        self.assertIn(recovery.fingerprint_sql('catalog_snapshot_pages', schema='search', digest_rows=True),
                      run.queries)

    def test_missing_receiver_fence_is_named_before_hashing(self):
        run = FakeRun(present=FakeRun().relations(183))
        with self.assertRaisesRegex(ValueError, 'search.catalog_scopes'):
            recovery.fingerprint(run, 183, 21)
        self.assertEqual(len(run.queries), 1)

    def test_search_18_does_not_require_later_catalog_state(self):
        run = FakeRun()
        rows = recovery.fingerprint(run, 183, 18)
        self.assertNotIn('search.catalog_epochs', rows)
        self.assertNotIn('search.schema_shape', rows)
        self.assertIn(recovery.SEARCH_SQL, run.queries)

    def test_schema_183_fingerprints_existing_relations(self):
        # 0183 creates a helper function and repairs cached inbox values, with
        # no new tables. A candidate at 183 must still prove every 182 relation.
        run = FakeRun(present=FakeRun().relations(182))
        rows = recovery.fingerprint(run, 183, 18)
        self.assertEqual(rows, recovery.fingerprint(FakeRun(), 182, 18))
        self.assertIn('oidc_providers', rows)
        self.assertIn(recovery.SCHEMA_SHAPE, rows)

    def test_schema_182_requires_new_content_and_operator_configuration(self):
        lost = ('public.report_messages', 'public.blocklist_allowlist', 'public.oidc_providers')
        run = FakeRun(present=[r for r in FakeRun().relations(182) if r not in lost])
        with self.assertRaises(ValueError) as raised:
            recovery.fingerprint(run, 182, 18)
        for table in lost:
            self.assertIn(table, str(raised.exception))
        self.assertEqual(len(run.queries), 1, 'missing tables must refuse before hashing')

    def test_new_secret_checks_start_only_when_the_candidate_has_the_table(self):
        for table, column, since in (('instance_actor_keys', 'private_key_pem', 166),
                                     ('oidc_providers', 'client_secret', 182)):
            with self.subTest(table=table):
                before = FakeRun()
                recovery.fingerprint(before, since - 1, 18)
                self.assertNotIn(table, ' '.join(before.queries))
                after = FakeRun(unsealed={table: '1'})
                with self.assertRaisesRegex(ValueError, f'{table}.{column}'):
                    recovery.fingerprint(after, since, 18)
                # A count-only predicate may inspect the envelope class; the
                # secret value must never be selected into a command log.
                self.assertIn(recovery.unsealed_sql(table, column), after.queries)

    def test_new_secret_values_are_replaced_by_their_class_before_hashing(self):
        for table, column in (('instance_actor_keys', 'private_key_pem'),
                              ('oidc_providers', 'client_secret')):
            with self.subTest(table=table):
                query = recovery.fingerprint_sql(table, (), recovery.SEALED[table])
                self.assertIn(f"to_jsonb(t) - ARRAY['{column}']::text[]", query)
                self.assertIn(f"'{column}', CASE WHEN t.{column} = '' THEN 'none'", query)
                rows = recovery.fingerprint(FakeRun(), 182, 18)
                self.assertNotIn('enc:', json.dumps(rows))


class CatalogueRotTest(unittest.TestCase):
    """The catalogue cannot silently fall behind vidra-core's migrations again.

    A migration reaches a drill only through a RELEASE, and every release this
    repo has published is recorded in `releases/<tag>.json` with the core schema
    version it embeds. So the audit is pinned to that record: landing a release
    whose schema is newer than the audit fails here until someone reads the new
    migrations. `TABLES_ADDED` is what "read them" means — one line per schema
    version from the floor up, listing the tables its migration CREATEs (empty
    when it creates none) — and the audit ceiling is derived from it, so the
    ceiling cannot be advanced by editing a number alone.
    """

    def records(self):
        found = [json.loads(p.read_text()) for p in sorted((ROOT / 'releases').glob('v*.json'))]
        self.assertTrue(found, 'no release records found at all; this guard has drifted')
        return found

    def test_the_audit_covers_every_release_this_repo_records(self):
        newest = max(self.records(), key=lambda record: record['core_schema_version'])
        self.assertLessEqual(
            newest['core_schema_version'], recovery.CATALOGUE_AUDITED_THROUGH,
            f"release {newest['release']} embeds core schema {newest['core_schema_version']} but the "
            f'drill catalogue is audited only through {recovery.CATALOGUE_AUDITED_THROUGH}: read the new '
            'vidra-core migrations and add a TABLES_ADDED line for each schema version they introduce')

    def test_search_audit_covers_every_recorded_release_without_gaps(self):
        for record in self.records():
            with self.subTest(release=record['release']):
                self.assertLessEqual(record['search_schema_version'], recovery.SEARCH_AUDITED_THROUGH)
        self.assertEqual(sorted(recovery.SEARCH_TABLES_ADDED),
                         list(range(18, recovery.SEARCH_AUDITED_THROUGH + 1)))

    def test_the_audit_leaves_no_migration_between_the_floor_and_the_ceiling_unread(self):
        expected = list(range(recovery.CATALOGUE_AUDIT_FLOOR, recovery.CATALOGUE_AUDITED_THROUGH + 1))
        self.assertEqual(
            sorted(recovery.TABLES_ADDED), expected,
            'TABLES_ADDED must carry one line per core schema version from '
            f'{recovery.CATALOGUE_AUDIT_FLOOR} to {recovery.CATALOGUE_AUDITED_THROUGH} — an empty tuple '
            'when that migration creates no table. Missing: '
            f'{sorted(set(expected) - set(recovery.TABLES_ADDED))}; unexpected: '
            f'{sorted(set(recovery.TABLES_ADDED) - set(expected))}')

    def test_a_table_a_migration_creates_that_nobody_classified_is_named(self):
        self.assertEqual(recovery.unclassified_tables({151: ('ipfs_swarm_peers', 'ipfs_capacity')}),
                         ['ipfs_swarm_peers'])

    def test_every_table_the_audit_read_is_catalogued_or_excluded_with_a_reason(self):
        self.assertEqual(recovery.unclassified_tables(), [],
                         'a vidra-core migration CREATEs these tables and the drill catalogue knows '
                         'neither to fingerprint them nor why it should not: add each to CATALOGUE '
                         'with the columns a worker rewrites, or to EXCLUDED_TABLES with the reason')
        for table, (since, reason) in recovery.EXCLUDED_TABLES.items():
            with self.subTest(table=table):
                self.assertNotIn(table, recovery.CATALOGUE)
                self.assertIn(table, recovery.TABLES_ADDED[since])
                self.assertTrue(reason.strip(), f'{table} is excluded with no written reason')

    def test_the_catalogue_and_the_audit_agree_on_when_a_table_appeared(self):
        for version, tables in recovery.TABLES_ADDED.items():
            for table in tables:
                if table in recovery.CATALOGUE:
                    with self.subTest(table=table):
                        self.assertEqual(recovery.CATALOGUE[table][0], version)


# The drill was written for v0.6.4 and read its candidate, expected ledgers,
# installer, frozen deployment hashes and pinned prod overlay from one hard-coded
# directory, so it could not be pointed at the v0.6.5 stage being prepared now.
# The baseline is an argument whose default keeps every v0.6.4 record valid.
class BaselineTest(unittest.TestCase):
    def test_candidate_is_read_from_the_chosen_baseline(self):
        self.assertEqual(recovery.load_candidate(baseline_with(CANDIDATE))['tag'], 'v0.6.5')

    # The recovery drill inherits A01 validation, so a core-only release was
    # unrunnable here too: v0.7.5 pins vidra-user and vidra-search at v0.7.3.
    def test_a_core_only_candidate_is_read_like_any_other(self):
        self.assertEqual(recovery.load_candidate(baseline_with(CANDIDATE_V075))['tag'], 'v0.7.5')

    def test_a_baseline_without_a_candidate_manifest_is_refused(self):
        with self.assertRaises(FileNotFoundError):
            recovery.load_candidate(Path(tempfile.mkdtemp()))

    def test_a_candidate_without_a_release_tag_is_refused(self):
        with self.assertRaises(ValueError):
            recovery.load_candidate(baseline_with({k: v for k, v in CANDIDATE.items() if k != 'tag'}))

    # The drill installs from, and asserts against, whatever this manifest says.
    # Shape-checking the tag alone would accept a manifest of a release whose own
    # verification did not pass, so the shared A01 validation is what runs here.
    def test_a_manifest_whose_verification_did_not_pass_is_refused(self):
        with self.assertRaises(ValueError):
            recovery.load_candidate(baseline_with(dict(CANDIDATE, status='FAIL')))

    def test_the_refusal_names_the_offending_file(self):
        baseline = baseline_with(dict(CANDIDATE, status='FAIL'))
        with self.assertRaises(ValueError) as raised:
            recovery.load_candidate(baseline)
        self.assertIn(str(baseline / 'candidate.json'), str(raised.exception))

    def test_the_default_baseline_keeps_the_v064_drill_unchanged(self):
        args = recovery.build_parser().parse_args(['snapshot', '--stage', '/tmp/attempt'])
        self.assertEqual(args.baseline, recovery.DEFAULT_BASELINE)
        self.assertEqual(str(recovery.DEFAULT_BASELINE), '/root/vidra-v064-runtime')

    def test_baseline_flag_selects_another_candidates_stage(self):
        args = recovery.build_parser().parse_args(
            ['restore', '--stage', '/tmp/attempt', '--baseline', '/root/vidra-v065-runtime'])
        self.assertEqual(args.baseline, Path('/root/vidra-v065-runtime'))


# A dump, or an outage clock, recorded on one release and restored onto another
# rebuilds the wrong images and then passes every downstream comparison, because
# both sides of that comparison came from the same wrong evidence.
class RecordedTagTest(unittest.TestCase):
    def test_evidence_from_the_candidate_being_restored_is_accepted(self):
        recovery.check_recorded_tag('source-loss', {'candidate_tag': 'v0.6.5'}, {'tag': 'v0.6.5'})

    def test_a_dump_from_another_release_cannot_be_restored(self):
        with self.assertRaises(ValueError):
            recovery.check_recorded_tag('backup', {'candidate_tag': 'v0.6.4'}, {'tag': 'v0.6.5'})

    def test_a_record_without_a_tag_is_refused_not_assumed_to_match(self):
        with self.assertRaises(ValueError):
            recovery.check_recorded_tag('source-loss', {'status': 'PASS'}, {'tag': 'v0.6.4'})

    # The archived v0.6.4 source results predate the stamping, so a restore run
    # against them refuses. That is deliberate; the message has to say so, or the
    # operator reads a real refusal as a harness bug.
    def test_the_refusal_names_the_cause_and_the_remedy(self):
        with self.assertRaises(ValueError) as raised:
            recovery.check_recorded_tag('source backup', {'status': 'PASS'}, {'tag': 'v0.6.4'})
        self.assertIn('re-run the source actions', str(raised.exception))


class HarnessRevisionTest(unittest.TestCase):
    """Evidence must come from the harness revision that reads it.

    `release_acceptance prepare` stages six harness files and NOT this one, so
    the source host and the replacement host each run whatever copy the
    operator put there. A backup data point taken with an older revision can
    carry a different CATALOGUE — a key this revision adds, or a table it did
    not have — and `differing()` then names those keys and the run dies as
    "restored catalogue differs from the backup data point". That reads as DATA
    LOSS, at the end of a paid host-day, when it is only a harness mismatch.
    """

    def test_evidence_from_this_harness_revision_is_accepted(self):
        recovery.check_recorded_harness('source backup', 'a' * 64, 'a' * 64)

    def test_a_record_from_another_revision_names_both_revisions(self):
        with self.assertRaises(ValueError) as raised:
            recovery.check_recorded_harness('source backup', 'a' * 64, 'b' * 64)
        message = str(raised.exception)
        self.assertIn('a' * 12, message)
        self.assertIn('b' * 12, message)
        self.assertIn('source backup', message)
        # It must not read as data loss, and it must say what to do.
        self.assertIn('re-run the source actions', message)

    def test_a_record_with_no_stamp_says_it_predates_stamping(self):
        for absent in (None, ''):
            with self.subTest(absent=absent), self.assertRaises(ValueError) as raised:
                recovery.check_recorded_harness('source backup', absent, 'b' * 64)
            self.assertIn('no harness stamp', str(raised.exception))
            self.assertIn('b' * 12, str(raised.exception))

    def test_the_revision_is_this_files_own_hash(self):
        self.assertEqual(recovery.harness_revision(),
                         recovery.sha(Path(recovery.__file__)))


class HarnessRevisionWiringTest(unittest.TestCase):
    """The stamp and the guard must be wired into the actions, not just exist."""

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))

    def test_every_result_stamps_the_harness_that_wrote_it(self):
        stage = Path(tempfile.mkdtemp()) / 'attempt'
        with self.assertRaises(Exception):
            recovery.main(['snapshot', '--stage', str(stage), '--baseline', str(baseline_with(CANDIDATE))])
        result = json.loads((stage / 'result.json').read_text())
        self.assertEqual(result['tool_sha256'], recovery.harness_revision())

    def restore_with(self, backup_stamp):
        handoff = Path(tempfile.mkdtemp()) / 'handoff'
        handoff.mkdir()
        (handoff / 'vidra-20260913T030813Z.dump.gz').write_bytes(b'dump')
        (handoff / 'vidra-config-20260913T030813Z.tar.gz').write_bytes(b'config')
        record = {'status': 'PASS', 'candidate_tag': 'v0.6.5'}
        if backup_stamp is not None:
            record['tool_sha256'] = backup_stamp
        (handoff.parent / 'backup-result.json').write_text(json.dumps(record))
        run = mock.Mock(**{'run.return_value': ''})
        source_loss = {'status': 'PASS', 'candidate_tag': 'v0.6.5',
                       'tool_sha256': recovery.harness_revision()}
        with mock.patch.object(runtime, 'host_facts', return_value={}), \
                mock.patch.object(runtime, 'check_host'):
            with self.assertRaises(ValueError) as raised:
                recovery.restore(run, CANDIDATE, Path('/nonexistent'), Path(tempfile.mkdtemp()), handoff,
                                 source_loss, {})
        # Nothing may have been installed: the refusal must land before the
        # host is touched, let alone before a fingerprint is compared.
        self.assertNotIn('install', [call.args[1] for call in run.run.call_args_list if len(call.args) > 1])
        return str(raised.exception)

    def test_restore_refuses_a_foreign_harness_before_touching_the_host(self):
        message = self.restore_with('c' * 64)
        self.assertIn('source backup', message)
        self.assertIn('c' * 12, message)
        self.assertIn(recovery.harness_revision()[:12], message)

    def test_restore_refuses_an_unstamped_backup_record(self):
        self.assertIn('no harness stamp', self.restore_with(None))

    def test_restore_also_checks_the_source_loss_record(self):
        # Both records cross hosts and both are consumed by this action; a
        # half-re-staged drill must not contribute a timeline from one revision
        # and a catalogue from another.
        run = mock.Mock(**{'run.return_value': ''})
        with self.assertRaises(ValueError) as raised:
            recovery.restore(run, CANDIDATE, Path('/nonexistent'), None, None,
                             {'status': 'PASS', 'candidate_tag': 'v0.6.5', 'tool_sha256': 'd' * 64}, {})
        self.assertIn('source-loss', str(raised.exception))
        self.assertIn('d' * 12, str(raised.exception))


class WiringTest(unittest.TestCase):
    """The guards above are pure functions; these pin them to the real call sites."""

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))  # main() sets the umask process-wide

    def test_every_action_stamps_the_release_it_ran_on(self):
        # The action itself cannot run without a stack; main() records the
        # release and the baseline before that, and saves result.json in its
        # `finally` regardless — which is exactly what restore later reads.
        stage = Path(tempfile.mkdtemp()) / 'attempt'
        baseline = baseline_with(CANDIDATE)
        with self.assertRaises(Exception):
            recovery.main(['snapshot', '--stage', str(stage), '--baseline', str(baseline)])
        result = json.loads((stage / 'result.json').read_text())
        self.assertEqual(result['candidate_tag'], 'v0.6.5')
        self.assertEqual(result['baseline'], str(baseline.resolve()))
        self.assertEqual(result['status'], 'FAIL')

    def test_restore_checks_the_source_loss_record_before_touching_the_host(self):
        # The first statement of restore(), so a foreign record costs nothing:
        # no host facts, no install, no container.
        with self.assertRaises(ValueError) as raised:
            recovery.restore(None, CANDIDATE, Path('/nonexistent'), None, None,
                             {'status': 'PASS', 'candidate_tag': 'v0.6.4'}, {})
        self.assertIn('source-loss', str(raised.exception))

    def test_restore_checks_the_backup_that_produced_the_dump(self):
        # Reached with a matching source-loss record and a real handoff layout,
        # with the host probes faked out: the refusal still lands before the
        # installer runs, on the backup result that produced the dump.
        handoff = Path(tempfile.mkdtemp()) / 'handoff'
        handoff.mkdir()
        (handoff / 'vidra-20260913T030813Z.dump.gz').write_bytes(b'dump')
        (handoff / 'vidra-config-20260913T030813Z.tar.gz').write_bytes(b'config')
        (handoff.parent / 'backup-result.json').write_text(json.dumps({'status': 'PASS', 'candidate_tag': 'v0.6.4'}))
        run = mock.Mock(**{'run.return_value': ''})
        # The source-loss record has to satisfy BOTH of its own guards, or the
        # refusal this test is about never gets reached.
        source_loss = {'status': 'PASS', 'candidate_tag': 'v0.6.5', 'tool_sha256': recovery.harness_revision()}
        with mock.patch.object(runtime, 'host_facts', return_value={}), \
                mock.patch.object(runtime, 'check_host'):
            with self.assertRaises(ValueError) as raised:
                recovery.restore(run, CANDIDATE, Path('/nonexistent'), Path(tempfile.mkdtemp()), handoff,
                                 source_loss, {})
        self.assertIn('source backup', str(raised.exception))


class ExportTest(unittest.TestCase):
    def test_health_probe_output_is_hashed_not_exported(self):
        value = export.hash_health_output({'Health': {'Log': [{'Output': 'token=abc'}]}})
        self.assertNotIn('Output', value['Health']['Log'][0])
        self.assertEqual(len(value['Health']['Log'][0]['output_sha256']), 64)

    def test_any_host_secret_in_any_file_refuses_the_export(self):
        files = {'a/result.json': b'{"ok": true}', 'b/commands.json': b'["--password", "hunter2-long-secret"]'}
        self.assertEqual(export.leaks(files, {'hunter2-long-secret'}), ['b/commands.json'])
        self.assertEqual(export.leaks({'a/result.json': b'{}'}, {'hunter2-long-secret'}), [])

    # The v0.6.4 drill exports were scanned by a revision that loaded secrets
    # only from files that happened to exist and recorded nothing about what it
    # loaded, so "no secret found" could not be told from "no secret looked
    # for". The scan set must be recorded, key-id values count, and an export
    # with an empty env scan set is refused rather than certified.
    def test_key_id_values_count_as_secrets(self):
        self.assertTrue(export.SECRET_KEY.search('B2_KEY_ID'))
        self.assertTrue(export.SECRET_KEY.search('AWS_ACCESS_KEY_ID'))
        self.assertFalse(export.SECRET_KEY.search('HTTP_PORT'))

    def test_host_secrets_records_what_it_loaded(self):
        root = Path(tempfile.mkdtemp())
        env = root / 'production.env'
        env.write_text('JWT_SECRET=abcdefgh1234\nB2_KEY_ID=0012345678abcdef\nSHORT_SECRET=abc\n'
                       '# PASSWORD=commented-out-1\nHTTP_PORT=8080\n')
        secrets, loaded = export.host_secrets(root, env_file=env, bucket_key_file=root / 'absent.json',
                                              owner_file=root / 'absent-owner.json')
        self.assertEqual(secrets, {'abcdefgh1234', '0012345678abcdef'})
        self.assertEqual(loaded, {'env': 2, 'bucket_key': False, 'mfa': False, 'owner': False})

    def test_export_with_no_env_secret_loaded_is_refused(self):
        drill = Path(tempfile.mkdtemp())
        (drill / 'stage').mkdir()
        (drill / 'stage/result.json').write_text('{"ok": true}\n')
        with self.assertRaises(SystemExit):
            export.export(drill, drill / 'out', ['stage'], env_file=drill / 'absent.env',
                          bucket_key_file=drill / 'absent.json', owner_file=drill / 'absent-owner.json')
        self.assertFalse((drill / 'out').exists())

    def test_export_manifest_records_the_scan_set(self):
        drill = Path(tempfile.mkdtemp())
        (drill / 'stage').mkdir()
        (drill / 'stage/result.json').write_text('{"ok": true}\n')
        (drill / 'private').mkdir()
        (drill / 'private/mfa.json').write_text('{"secret": "JBSWY3DPEHPK3PXP"}\n')
        env = drill / 'production.env'
        env.write_text('JWT_SECRET=abcdefgh1234\n')
        manifest = export.export(drill, drill / 'out', ['stage'], env_file=env,
                                 bucket_key_file=drill / 'absent.json', owner_file=drill / 'absent-owner.json')
        written = json.loads((drill / 'out/artifact-hashes.json').read_text())
        self.assertEqual(written['secrets_loaded'], {'env': 1, 'bucket_key': False, 'mfa': True, 'owner': False})
        self.assertEqual(written['files'], manifest)
        self.assertEqual(list(manifest), ['stage/result.json'])

    # A v0.6.5 host keeps its bucket key and owner fixture under v065 paths. The
    # v0.6.4 exporter read every source "if it exists", so run there it scanned
    # neither the B2 credential nor the owner password and still certified the
    # export clean. A source the exporter NAMES must be present, or refused.
    def test_a_named_secret_source_that_is_missing_refuses_the_export(self):
        drill = Path(tempfile.mkdtemp())
        (drill / 'stage').mkdir()
        (drill / 'stage/result.json').write_text('{"ok": true}\n')
        env = drill / 'production.env'
        env.write_text('JWT_SECRET=abcdefgh1234\n')
        with self.assertRaises(SystemExit):
            export.export(drill, drill / 'out', ['stage'], required=export.REQUIRED_SOURCES,
                          env_file=env, bucket_key_file=drill / 'absent.json',
                          owner_file=drill / 'absent-owner.json')
        self.assertFalse((drill / 'out').exists())

    def test_every_named_source_present_is_scanned_and_recorded(self):
        drill = Path(tempfile.mkdtemp())
        (drill / 'stage').mkdir()
        (drill / 'stage/result.json').write_text('{"ok": true}\n')
        env = drill / 'production.env'
        env.write_text('JWT_SECRET=abcdefgh1234\n')
        key = drill / 'b2-key.json'
        key.write_text(json.dumps({'access_key': '0012345678abcdef', 'secret_key': 'K005longsecretvalue'}))
        owner = drill / 'owner.json'
        owner.write_text(json.dumps({'password': 'owner-password-long'}))
        export.export(drill, drill / 'out', ['stage'], required=export.REQUIRED_SOURCES,
                      env_file=env, bucket_key_file=key, owner_file=owner)
        written = json.loads((drill / 'out/artifact-hashes.json').read_text())
        self.assertEqual(written['secrets_loaded'], {'env': 1, 'bucket_key': True, 'mfa': False, 'owner': True})

    def test_a_required_source_cannot_be_declared_absent(self):
        # DECLARED_ABSENT is a truthy string, so a truthiness test reads a
        # declared-absent source as scanned. Declaring a source absent is what
        # takes it OUT of the required set; a caller that keeps bucket_key in
        # `required` while passing bucket_key_file=None would otherwise certify
        # "bucket_key scanned" having scanned nothing.
        drill = Path(tempfile.mkdtemp())
        (drill / 'stage').mkdir()
        (drill / 'stage/result.json').write_text('{"ok": true}\n')
        env = drill / 'production.env'
        env.write_text('JWT_SECRET=abcdefgh1234\n')
        owner = drill / 'owner.json'
        owner.write_text(json.dumps({'password': 'owner-password-long'}))
        with self.assertRaises(SystemExit):
            export.export(drill, drill / 'out', ['stage'], required=export.REQUIRED_SOURCES,
                          env_file=env, bucket_key_file=None, owner_file=owner)
        self.assertFalse((drill / 'out').exists())

    def test_the_owner_fixture_is_derived_from_the_baseline(self):
        self.assertEqual(export.owner_path(Path('/root/vidra-v065-runtime')),
                         Path('/root/vidra-v065-runtime/private/owner.json'))

    def test_a_foreign_baseline_with_the_default_bucket_key_is_refused(self):
        # Forgetting --b2-key on a v0.6.5 host must not quietly scan a leftover
        # v0.6.4 key file and report a covered scan.
        with self.assertRaises(SystemExit):
            export.main(['drill', 'out', 'stage', '--baseline', '/root/vidra-v065-runtime'])

    def test_the_default_guard_compares_resolved_paths(self):
        # /root/./vidra-v064-runtime is the default stage; it must not read as a
        # foreign baseline and refuse an otherwise correct v0.6.4 export.
        self.assertEqual(export.resolve_baseline('/root/./vidra-v064-runtime'), export.DEFAULT_BASELINE)

    # The B2 key file exists only on the SOURCE host: the replacement host is
    # rebuilt blank from the released bundle and never holds one, so requiring it
    # there would refuse every replacement-half export. `--b2-key none` is the
    # operator declaring that on the record, not the scan quietly shrinking.
    def test_a_declared_absent_bucket_key_drops_out_of_the_required_set(self):
        self.assertEqual(export.required_sources(None), ('env', 'owner'))
        self.assertEqual(export.required_sources(Path('/root/vidra-v065-b2-key.json')), export.REQUIRED_SOURCES)

    def test_none_is_the_declaration_and_any_other_value_is_a_path(self):
        self.assertIsNone(export.bucket_key_argument('none'))
        self.assertEqual(export.bucket_key_argument('/root/k.json'), Path('/root/k.json'))

    def test_a_declared_absent_bucket_key_is_written_into_the_record(self):
        drill = Path(tempfile.mkdtemp())
        (drill / 'stage').mkdir()
        (drill / 'stage/result.json').write_text('{"ok": true}\n')
        env = drill / 'production.env'
        env.write_text('JWT_SECRET=abcdefgh1234\nSTORAGE_S3_SECRET_KEY=replacement-host-s3-secret\n')
        owner = drill / 'owner.json'
        owner.write_text(json.dumps({'password': 'owner-password-long'}))
        export.export(drill, drill / 'out', ['stage'], required=export.required_sources(None),
                      env_file=env, bucket_key_file=None, owner_file=owner)
        written = json.loads((drill / 'out/artifact-hashes.json').read_text())
        self.assertEqual(written['secrets_loaded']['bucket_key'], export.DECLARED_ABSENT)
        self.assertEqual(written['secrets_loaded']['owner'], True)


class CatalogProgramRecoveryTest(unittest.TestCase):
    @staticmethod
    def objects():
        result = {'function:public.search_catalog_mark_dirty()': ('-', 'a' * 32)}
        for table in ('videos', 'channels', 'users', 'video_metadata', 'video_tags', 'video_blocks'):
            for operation in ('insert', 'update', 'delete', 'truncate'):
                result[f'trigger:public.{table}.search_catalog_dirty_{operation}'] = ('O', 'b' * 32)
        return result

    def run_with(self, objects):
        class ProgramRun(FakeRun):
            def sql(self, query):
                if 'pg_trigger' in query:
                    self.queries.append(query)
                    return '[compose] psql\n' + '\n'.join(f'{key}|{mode}|{digest}'
                                                         for key, (mode, digest) in objects.items())
                return super().sql(query)
        return ProgramRun()

    def test_older_candidate_keeps_its_archived_fingerprint(self):
        run = self.run_with({})
        rows = recovery.fingerprint(run, 186, 18)
        self.assertNotIn('public.search_catalog_program', rows)
        self.assertFalse(any('pg_trigger' in query for query in run.queries))

    def test_every_required_function_and_trigger_is_present_before_certification(self):
        for missing in self.objects():
            with self.subTest(missing=missing):
                objects = self.objects()
                del objects[missing]
                with self.assertRaisesRegex(ValueError, missing.replace('(', r'\(').replace(')', r'\)')):
                    recovery.fingerprint(self.run_with(objects), 187, 18)

    def test_disabled_or_replica_only_trigger_cannot_be_a_recovery_baseline(self):
        for mode in ('D', 'R'):
            objects = self.objects()
            key = 'trigger:public.users.search_catalog_dirty_update'
            objects[key] = (mode, 'b' * 32)
            with self.assertRaisesRegex(ValueError, 'enabled.*' + key):
                recovery.fingerprint(self.run_with(objects), 187, 18)

    def test_changed_function_or_trigger_definition_changes_recovery_evidence(self):
        before = recovery.fingerprint(self.run_with(self.objects()), 187, 18)
        for key in ('function:public.search_catalog_mark_dirty()',
                    'trigger:public.video_tags.search_catalog_dirty_insert'):
            objects = self.objects()
            objects[key] = (objects[key][0], 'c' * 32)
            after = recovery.fingerprint(self.run_with(objects), 187, 18)
            self.assertEqual(recovery.differing(before, after), ['public.search_catalog_program'])

    def test_program_query_binds_triggers_to_the_required_function_and_definitions(self):
        run = self.run_with(self.objects())
        recovery.fingerprint(run, 187, 18)
        query = next(query for query in run.queries if 'pg_trigger' in query)
        for fragment in ('pg_get_functiondef', 'pg_get_triggerdef', 't.tgenabled::text',
                         "to_regprocedure('public.search_catalog_mark_dirty()')", 't.tgfoid',
                         "n.nspname = 'public'", 'NOT t.tgisinternal'):
            self.assertIn(fragment, query)


class CatalogErrorEvidenceRecoveryTest(unittest.TestCase):
    run_with = CatalogProgramRecoveryTest.run_with

    @staticmethod
    def objects():
        objects = CatalogProgramRecoveryTest.objects()
        for name in ('pair', 'nonzero'):
            objects[f'constraint:public.search_catalog_state.search_catalog_error_evidence_{name}'] = ('T', 'd' * 32)
        return objects

    def test_188_requires_both_validated_error_guards_before_a_baseline(self):
        for name in ('pair', 'nonzero'):
            key = f'constraint:public.search_catalog_state.search_catalog_error_evidence_{name}'
            missing = self.objects()
            del missing[key]
            with self.assertRaisesRegex(ValueError, key):
                recovery.fingerprint(self.run_with(missing), 188, 18)
            invalid = self.objects()
            invalid[key] = ('F', 'd' * 32)
            with self.assertRaisesRegex(ValueError, key):
                recovery.fingerprint(self.run_with(invalid), 188, 18)

    def test_changed_error_constraint_definition_is_detected_after_restore(self):
        before = recovery.fingerprint(self.run_with(self.objects()), 188, 18)
        objects = self.objects()
        objects['constraint:public.search_catalog_state.search_catalog_error_evidence_pair'] = ('T', 'e' * 32)
        after = recovery.fingerprint(self.run_with(objects), 188, 18)
        self.assertEqual(recovery.differing(before, after), ['public.search_catalog_program'])
        self.assertTrue(before['public.search_catalog_program'].startswith('27|'))

    def test_188_audits_the_complete_state_and_validated_constraint_definitions(self):
        run = self.run_with(self.objects())
        recovery.fingerprint(run, 188, 18)
        self.assertIn(recovery.fingerprint_sql('search_catalog_state'), run.queries)
        query = next(q for q in run.queries if 'pg_trigger' in q)
        for fragment in ('pg_get_constraintdef', 'convalidated', "'public.search_catalog_state'::regclass"):
            self.assertIn(fragment, query)


class ReferenceViewRecoveryTest(unittest.TestCase):
    def snapshot(self, version, reply):
        run = CatalogProgramRecoveryTest.run_with(self, CatalogErrorEvidenceRecoveryTest.objects())
        sql = run.sql
        with mock.patch.object(run, 'sql', side_effect=lambda q: reply if q == recovery.REFERENCE_VIEW_SQL else sql(q)):
            return recovery.fingerprint(run, version, 18)

    def test_the_view_enters_the_fingerprint_in_194(self):
        self.assertNotIn(recovery.REFERENCE_VIEW, self.snapshot(193, ''))
        before = self.snapshot(194, '[compose] psql\n' + 'a' * 32)
        after = self.snapshot(194, 'b' * 32)
        self.assertEqual(recovery.differing(before, after), [recovery.REFERENCE_VIEW])

    def test_a_view_that_fails_the_catalogue_query_cannot_be_a_baseline(self):
        for reply in ('[compose] psql\n', '\n'.join(['a' * 32, 'b' * 32])):
            with self.subTest(reply=reply), self.assertRaisesRegex(ValueError, 'ipfs_public_reference_videos'):
                self.snapshot(194, reply)

    def test_retained_upload_table_and_eligibility_views_survive_restore(self):
        views = ('public.retained_scan_sources', 'public.current_retained_scan_recoveries')
        table = 'retained_upload_recoveries'

        def snapshot(version, replies):
            run = CatalogProgramRecoveryTest.run_with(self, CatalogErrorEvidenceRecoveryTest.objects())
            sql = run.sql

            def respond(query):
                if query == recovery.REFERENCE_VIEW_SQL:
                    return 'a' * 32
                for name, value in replies.items():
                    if f"to_regclass('{name}')" in query and 'pg_get_viewdef' in query:
                        return value
                return sql(query)

            with mock.patch.object(run, 'sql', side_effect=respond):
                result = recovery.fingerprint(run, version, 18)
            if version == 195:
                self.assertIn(recovery.fingerprint_sql(table), run.queries)
            return result

        replies = dict.fromkeys(views, 'b' * 32)
        old = snapshot(194, replies)
        self.assertTrue({*views, table}.isdisjoint(old))
        current = snapshot(195, replies)
        self.assertIn(table, current)
        for name in views:
            with self.subTest(view=name):
                self.assertEqual(current[name], 'b' * 32)
                changed = snapshot(195, {**replies, name: 'c' * 32})
                self.assertEqual(recovery.differing(current, changed), [name])
                with self.assertRaisesRegex(ValueError, name):
                    snapshot(195, {**replies, name: ''})


class RecentSchemaSnapshotTest(unittest.TestCase):
    def snapshot(self, version=196, changed=None, value=''):
        run = CatalogProgramRecoveryTest.run_with(self, CatalogErrorEvidenceRecoveryTest.objects())
        sql = run.sql

        def respond(query):
            if changed and changed in query:
                return value
            if 'pg_get_viewdef' in query or query.startswith('WITH upload_') or 'FROM pg_constraint\n' in query:
                return 'a' * 32 if not query.startswith('WITH') else '1|' + 'b' * 32
            return sql(query)

        with mock.patch.object(run, 'sql', side_effect=respond):
            return recovery.fingerprint(run, version, 18)

    def test_history_recovery_compares_whole_encrypted_rows_from_207(self):
        older, enrolled, current = (self.snapshot(version) for version in (206, 207, 208))
        for table in ('e2ee_recovery', 'e2ee_recovery_items'):
            with self.subTest(table=table):
                self.assertNotIn(table, older)
                self.assertIn(table, enrolled)
                query = recovery.fingerprint_sql(table, digest_rows=True)
                changed = self.snapshot(208, changed=query, value='1|' + 'a' * 32)
                self.assertEqual(recovery.differing(current, changed), [table])

    def test_each_guard_must_exist_and_keep_its_validated_definition(self):
        before = self.snapshot()
        for name in recovery.PROCESSED_UPLOAD_CHECKS:
            with self.subTest(name=name):
                after = self.snapshot(changed=name, value='c' * 32)
                self.assertEqual(recovery.differing(before, after), [f'public.upload_sessions.{name}'])
                with self.assertRaisesRegex(ValueError, name):
                    self.snapshot(changed=name)
        self.assertIn('AND convalidated', recovery.UPLOAD_CHECK_SQL)

    def test_each_protected_row_set_is_compared_from_196(self):
        baseline = self.snapshot()
        older = self.snapshot(195)
        for table in ('upload_sessions', 'upload_chunks', 'upload_finalize_jobs'):
            key = f'public.{table}.processed'
            self.assertNotIn(key, older)
            after = self.snapshot(changed=f'WITH {table} AS', value='0|' + 'd' * 32)
            self.assertEqual(recovery.differing(baseline, after), [key])


if __name__ == '__main__':
    unittest.main()
