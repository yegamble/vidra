"""restore.sh and dumps that grant privileges to roles the target cluster lacks.

Roles are cluster-wide and pg_dump does not carry them, but it does carry the
GRANTs made to them — e.g. to vidra_native_reference_reader, which
deploy/ipfs-reference/runtime/native/init-reader.py creates. Restored onto a
fresh volume (a new host, the major-upgrade runbook), each such GRANT fails,
pg_restore exits 1 after loading everything else, and `set -e` used to end
restore.sh right there: database dropped and reloaded, migrators never run,
apps left stopped, no line saying why. Measured on PostgreSQL 16:

    pg_restore: error: could not execute query: ERROR:  role
      "vidra_native_reference_reader" does not exist
    pg_restore: warning: errors ignored on restore: 2      (exit 1)

docker is a stub that answers like the real pg_restore / psql would, so these
tests fail if restore.sh goes back to a single restore whose exit status
cannot tell a missing grantee from a broken restore.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ROLE = 'vidra_native_reference_reader'
TOC = ('3800; 1259 16390 TABLE public videos vidra\n'
       '3831; 0 0 ACL - SCHEMA public pg_database_owner\n'
       '3832; 0 0 ACL public TABLE ipfs_public_reference_videos vidra\n')
ORIGIN = 'vidra_ipfs_reference_origin'
ORIGIN_ACL_SQL = (f'GRANT USAGE ON SCHEMA public TO {ORIGIN};\n'
                  f'GRANT SELECT ON TABLE public.ipfs_public_reference_videos TO {ORIGIN};\n'
                  f'GRANT SELECT ON TABLE public.ipfs_public_reference_videos TO {ROLE};\n')
ACL_SQL = (f'GRANT USAGE ON SCHEMA public TO {ROLE};\n'
           f'GRANT SELECT ON TABLE public.ipfs_public_reference_videos TO {ROLE};\n'
           'GRANT SELECT ON TABLE public.ipfs_public_reference_videos TO other_reader;\n')


class RestoreAbsentRolesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for directory in ('deploy', 'env', 'bin'):
            (self.root / directory).mkdir()
        for name in ('restore.sh', 'lib.sh'):
            shutil.copy2(ROOT / 'deploy' / name, self.root / 'deploy' / name)
        (self.root / 'env/production.env').write_text(
            'POSTGRES_DB=vidra\nPOSTGRES_USER=vidra\nVIDRA_CORE_TAG=v0.7.8\nVIDRA_SEARCH_TAG=v0.7.8\n')
        (self.root / 'deploy/Caddyfile.local').write_text('localhost {}\n')
        (self.root / 'synthetic.dump').write_bytes(b'synthetic archive; no database is contacted')
        self.calls = self.root / 'calls.jsonl'
        docker = self.root / 'bin/docker'
        docker.write_text('''#!/usr/bin/env python3
import json,os,sys
a=sys.argv[1:]
E=os.environ
with open(E['CALLS'],'a') as f: f.write(json.dumps(a)+'\\n')
created=set(open(E['CREATED']).read().split()) if os.path.exists(E['CREATED']) else set()
missing=set(E.get('MISSING_ROLES','').split())-created
if a[:2]==['compose','version']: print('2.24.0')
elif a[-3:]==['ps','-q','postgres']: print('synthetic-postgres')
elif a[-2:]==['migrate','embedded-max']: print('188')
elif '--data-only' in a:
 t=a[a.index('-t')+1]; print('COPY public.'+t+' (version, dirty) FROM stdin;\\n183\\tf\\n\\\\.')
elif a[0]=='exec' and 'pg_restore' in a and '-l' in a: sys.stdout.write(E['TOC'])
elif a[0]=='exec' and 'pg_restore' in a and '-L' in a: sys.stdin.read(); sys.stdout.write(E['ACL_SQL'])
elif a[0]=='exec' and 'pg_restore' in a and '-d' in a:
 if '--no-acl' in a: sys.exit(int(E.get('MAIN_EXIT','0')))
 # The real pg_restore applies every grant itself and exits 1 on a missing grantee.
 if missing: sys.stderr.write('pg_restore: error: could not execute query: ERROR:  role "%s" does not exist\\n' % sorted(missing)[0]); sys.exit(1)
elif a[0]=='exec' and 'psql' in a and '-c' in a:
 # The role-creating DO block: the role exists afterwards unless creation is refused.
 if E.get('CREATE_ROLE_EXIT'): sys.stderr.write('ERROR:  permission denied to create role\\n'); sys.exit(int(E['CREATE_ROLE_EXIT']))
 sql=a[a.index('-c')+1]
 if 'CREATE ROLE ' in sql:
  with open(E['CREATED'],'a') as f: f.write(sql.split('CREATE ROLE ')[1].split()[0]+'\\n')
elif a[0]=='exec' and 'psql' in a:
 for n,line in enumerate(sys.stdin.read().splitlines(),1):
  role=line.rstrip(';').split(' TO ')[-1]
  if line.startswith('GRANT') and role in missing: sys.stderr.write('psql:<stdin>:%d: ERROR:  role "%s" does not exist\\n' % (n,role))
 if E.get('PSQL_ERROR'): sys.stderr.write('psql:<stdin>:9: ERROR:  '+E['PSQL_ERROR']+'\\n')
 if E.get('PSQL_RAW'): sys.stderr.write(E['PSQL_RAW']+'\\n')
 sys.exit(int(E.get('PSQL_EXIT','0')))
elif a[0] in ('cp','exec'): sys.stdin.read() if 'sh' in a else None
elif a[0]=='compose' and ('stop' in a or 'up' in a or a[-1] in ('migrate','search-migrate') or 'verify-blobs' in a): pass
else: raise SystemExit('unexpected docker invocation: '+repr(a))
''')
        docker.chmod(0o755)
        curl = self.root / 'bin/curl'
        curl.write_text('#!/bin/sh\nexit 0\n')
        curl.chmod(0o755)
        self.env = {**os.environ, 'PATH': str(self.root / 'bin') + ':' + os.environ['PATH'],
                    'CALLS': str(self.calls), 'ENV_FILE': 'env/production.env',
                    'VIDRA_EXTERNAL_POSTGRES': 'false', 'VIDRA_EXTERNAL_REDIS': 'false',
                    'TOC': TOC, 'ACL_SQL': ACL_SQL, 'CREATED': str(self.root / 'created-roles')}

    def restore(self, **env):
        return subprocess.run(['bash', 'deploy/restore.sh', '--yes', 'synthetic.dump'],
                              cwd=self.root, env={**self.env, **env},
                              capture_output=True, text=True, timeout=15)

    def calls_matching(self, *words):
        """Indexes of recorded docker calls. 'GRANTS' is the privileges psql
        (the major guard also runs psql, with -c); 'CREATE_ROLE' is the
        origin group role's DO block; 'MIGRATE' is the post-reload
        migrator run (the preflight's `migrate embedded-max` is not)."""
        calls = [json.loads(s) for s in self.calls.read_text().splitlines()]
        special = {'GRANTS': lambda a: 'psql' in a and '-c' not in a,
                   'CREATE_ROLE': lambda a: 'psql' in a and '-c' in a and 'CREATE ROLE' in a[-1],
                   'MIGRATE': lambda a: a[-1] == 'migrate'}
        return [i for i, a in enumerate(calls)
                if all(special[w](a) if w in special else w in a for w in words)]

    def test_grant_to_absent_role_warns_and_the_restore_completes(self):
        run = self.restore(MISSING_ROLES=ROLE)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('WARNING', run.stderr)
        self.assertIn(ROLE, run.stderr)
        self.assertIn('init-reader.py', run.stderr)
        self.assertIn('restore complete', run.stdout)
        [main] = self.calls_matching('pg_restore', '--no-acl')
        [grants] = self.calls_matching('GRANTS')
        [migrate] = self.calls_matching('MIGRATE')
        self.assertLess(main, grants)
        self.assertLess(grants, migrate)
        self.assertTrue(self.calls_matching('up'))

    def test_the_migration_owned_origin_group_role_is_created_before_its_grants(self):
        # vidra-core 0203 creates this role; a dump at 203+ carries its grants
        # and the migrators no-op, so on a new cluster nothing else restores them.
        run = self.restore(MISSING_ROLES=f'{ORIGIN} {ROLE}', ACL_SQL=ORIGIN_ACL_SQL)
        self.assertEqual(run.returncode, 0, run.stderr)
        [create] = self.calls_matching('CREATE_ROLE')
        [grants] = self.calls_matching('GRANTS')
        self.assertLess(create, grants)
        sql = json.loads(self.calls.read_text().splitlines()[create])[-1]
        self.assertIn(f'CREATE ROLE {ORIGIN} NOLOGIN NOINHERIT', sql)
        self.assertIn('IF NOT EXISTS', sql)
        # Only the operator-provisioned reader is still reported missing.
        [warning] = [line for line in run.stderr.splitlines() if 'do not exist on this cluster' in line]
        self.assertIn(f'cluster: {ROLE} \u2014', warning)

    def test_no_role_is_created_for_a_dump_that_does_not_grant_to_the_origin(self):
        run = self.restore(MISSING_ROLES=ROLE)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(self.calls_matching('CREATE_ROLE'))

    def test_a_refused_role_creation_warns_and_the_restore_still_completes(self):
        run = self.restore(MISSING_ROLES=ORIGIN, ACL_SQL=ORIGIN_ACL_SQL, CREATE_ROLE_EXIT='3')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(f'could not create the group role {ORIGIN}', run.stderr)
        self.assertIn(f'cluster: {ORIGIN} \u2014', run.stderr)
        self.assertIn('restore complete', run.stdout)

    def test_grants_run_statement_by_statement_not_as_one_transaction(self):
        # A pg_restore ACL entry is ONE query: its first failing GRANT discards
        # the grants after it, including ones to roles that do exist (measured).
        self.restore()
        [grants] = self.calls_matching('GRANTS')
        call = json.loads(self.calls.read_text().splitlines()[grants])
        self.assertIn('ON_ERROR_STOP=0', call)
        # The tolerated line is matched in English, so the server must speak it.
        self.assertIn('PGOPTIONS=-c lc_messages=C', call)
        # Only `-f -` makes psql prefix messages with psql:<stdin>:LINE:.
        self.assertEqual(call[-2:], ['-f', '-'])
        self.assertNotIn('--single-transaction', call)
        self.assertNotIn('-1', call)

    def test_every_other_privilege_error_stops_before_migrations_and_apps(self):
        for env in ({'PSQL_ERROR': 'relation "public.videos" does not exist'},
                    {'PSQL_ERROR': 'permission denied for schema public', 'MISSING_ROLES': ROLE},
                    {'PSQL_EXIT': '2'},
                    # lc_messages=de_DE: no English "ERROR:" for a grep to find.
                    {'PSQL_RAW': 'psql:<stdin>:9: FEHLER:  Relation \u00bbpublic.videos\u00ab existiert nicht'},
                    {'PSQL_RAW': 'psql:<stdin>:9: WARNING:  no privileges were granted for "videos"'}):
            with self.subTest(env=env):
                self.calls.unlink(missing_ok=True)
                run = self.restore(**env)
                self.assertNotEqual(run.returncode, 0, run.stdout)
                self.assertIn('privileges', run.stderr)
                self.assertFalse(self.calls_matching('MIGRATE'))
                self.assertFalse(self.calls_matching('up'))

    def test_a_failed_main_restore_still_stops_before_privileges(self):
        run = self.restore(MAIN_EXIT='1')
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse(self.calls_matching('GRANTS'))
        self.assertFalse(self.calls_matching('MIGRATE'))

    def test_a_dump_without_grants_skips_the_second_pass(self):
        run = self.restore(TOC='3800; 1259 16390 TABLE public videos vidra\n')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(self.calls_matching('GRANTS'))
        self.assertIn('restore complete', run.stdout)


if __name__ == '__main__':
    unittest.main()
