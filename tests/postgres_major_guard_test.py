"""The bundled-Postgres major guard, and the step-3 message that has to look.

The measured failure: a component release moved the bundled postgres image from
major 18 to 19 inside the core compose file the meta compose `include`s. On an
existing install deploy.sh passed pre-flight, took the dump, pulled, and then
step 3's `run --rm migrate` RECREATED postgres (its definition changed) on the
new major. A 19 server refuses an 18 data directory and crash-loops; deploy.sh
then died saying "the previous release is still serving" while /readyz answered
503 until an operator re-created postgres from the old compose file.

The functions are lifted out of the real scripts (the tests/rollback_floor_test.py
trick), and docker / compose are shell-function stubs, so these tests fail if
the scripts change and the guards do not come with them.
"""
from pathlib import Path
import json
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy'


def extract(script, name):
    """The shell function `name` as written in deploy/<script>."""
    source = (DEPLOY / script).read_text()
    marker = name + '() {'
    if marker not in source:
        raise AssertionError(f'{script} no longer defines {name}() — the guard it '
                             f'implements was removed or renamed')
    body = source.split(marker, 1)[1].split('\n}', 1)[0]
    return marker + body + '\n}\n'


HARNESS = '''set -euo pipefail
ENV_FILE=/dev/null
EXTERNAL_POSTGRES="${EXTERNAL_POSTGRES:-0}"
COMPOSE=(compose)

log() { printf '[deploy] %s\\n' "$*"; }
die() { printf '[deploy] ERROR: %s\\n' "$*" >&2; exit 1; }
env_get() {
  local v
  v="$(printenv "$1" 2>/dev/null || true)"
  printf '%s' "${v:-${2-}}"
}

# `compose ps -q postgres` / `ps -aq postgres` / `config --format json`.
compose() {
  case "$*" in
    "ps -q postgres")  printf '%s' "${PS_Q:-}"; [ -z "${PS_Q:-}" ] || printf '\\n' ;;
    "ps -aq postgres") printf '%s' "${PS_AQ:-}"; [ -z "${PS_AQ:-}" ] || printf '\\n' ;;
    "config --format json")
      [ "${CONFIG_FAIL:-0}" = 0 ] || { echo 'service "x" refers to undefined volume' >&2; return 1; }
      printf '%s\\n' "$CONFIG_JSON" ;;
    *) echo "unexpected compose call: $*" >&2; return 99 ;;
  esac
}

# `docker exec CID sh -c 'cat "$PGDATA/PG_VERSION"'`, `docker exec CID psql ...`,
# `docker image inspect --format ... IMAGE`, `docker inspect -f ... CID`.
docker() {
  case "$1" in
    exec)
      case "$3" in
        sh)   [ -n "${PG_VERSION_FILE:-}" ] || return 1; printf '%s\\n' "$PG_VERSION_FILE" ;;
        psql) [ -n "${SERVER_VERSION_NUM:-}" ] || return 2; printf ' %s\\n' "$SERVER_VERSION_NUM" ;;
        *) echo "unexpected docker exec: $*" >&2; return 99 ;;
      esac ;;
    image)
      local img="${*: -1}"
      case " ${LOCAL_IMAGES:-} " in
        *" $img "*) printf 'PATH=/usr/bin\\n%s\\nLANG=C\\n' "${LOCAL_ENV:-PG_MAJOR=19}" ;;
        *) echo "Error: No such image: $img" >&2; return 1 ;;
      esac ;;
    inspect) printf '%s\\n' "${PG_STATE:-}" ;;
    *) echo "unexpected docker call: $*" >&2; return 99 ;;
  esac
}
'''


def config_json(image):
    services = {'api': {'image': 'ghcr.io/example/vidra-core:v1.0.0'}}
    if image is not None:
        services['postgres'] = {'image': image}
    return json.dumps({'name': 'vidra', 'services': services})


def lib_functions():
    return ''.join(extract('lib.sh', n) for n in (
        'pg_running_major', 'pg_image_major', 'pg_target_image', 'postgres_major_check'))


def run(script, **env):
    base = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'}
    base.update({k: v for k, v in env.items() if v is not None})
    p = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=base)
    return p.returncode, p.stdout + p.stderr


class PostgresMajorCheckTests(unittest.TestCase):
    """postgres_major_check: 0 = same major or nothing to check, 1 = mismatch,
    2 = cannot tell. The finding is left in PG_MAJOR_FINDING for the caller."""

    def check(self, **env):
        script = (HARNESS + lib_functions()
                  + 'rc=0; postgres_major_check || rc=$?\n'
                  + 'printf "rc=%s\\nfinding=%s\\n" "$rc" "${PG_MAJOR_FINDING:-}"\n')
        env.setdefault('PS_Q', 'cid123')
        env.setdefault('PG_VERSION_FILE', '18')
        env.setdefault('CONFIG_JSON', config_json('postgres:18-alpine'))
        code, out = run(script, **env)
        self.assertEqual(code, 0, out)
        rc = int(re.search(r'rc=(\d+)', out).group(1))
        return rc, out

    def test_the_measured_18_to_19_bump_is_a_mismatch(self):
        rc, out = self.check(CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertEqual(rc, 1, out)
        self.assertIn('initialised by PostgreSQL 18', out)
        self.assertIn('postgres:19-alpine (PostgreSQL 19)', out)
        self.assertIn('DOWN', out)
        self.assertIn("PostgreSQL major upgrades", out)

    def test_a_downgrade_is_a_mismatch_too(self):
        """A rollback on a git checkout re-checks-out the OLDER core compose file."""
        rc, out = self.check(PG_VERSION_FILE='19', CONFIG_JSON=config_json('postgres:18-alpine'))
        self.assertEqual(rc, 1, out)

    def test_same_major_passes_and_says_so(self):
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn('Postgres major OK', out)

    def test_a_minor_bump_within_the_major_passes(self):
        rc, out = self.check(CONFIG_JSON=config_json('postgres:18.3-alpine'))
        self.assertEqual(rc, 0, out)

    def test_a_digest_pinned_official_tag_is_read_from_its_tag(self):
        rc, out = self.check(CONFIG_JSON=config_json(
            'docker.io/library/postgres:19-alpine@sha256:' + 'a' * 64))
        self.assertEqual(rc, 1, out)

    def test_a_local_image_PG_MAJOR_wins_over_the_tag(self):
        """A custom image built FROM postgres inherits PG_MAJOR; its own tag is
        not a PostgreSQL version."""
        img = 'registry.example.com/ops/pg-custom:2.4'
        rc, out = self.check(CONFIG_JSON=config_json(img), LOCAL_IMAGES=img,
                             LOCAL_ENV='PG_MAJOR=18')
        self.assertEqual(rc, 0, out)
        rc, out = self.check(CONFIG_JSON=config_json(img), LOCAL_IMAGES=img,
                             LOCAL_ENV='PG_MAJOR=19')
        self.assertEqual(rc, 1, out)

    def test_an_unknown_target_major_is_reported_as_unknown_not_as_ok(self):
        img = 'registry.example.com/ops/pg-custom:2.4'
        rc, out = self.check(CONFIG_JSON=config_json(img))
        self.assertEqual(rc, 2, out)
        self.assertIn('docker pull ' + img, out)
        for floating in ('postgres:latest', 'postgres:alpine', 'postgres@sha256:' + 'b' * 64):
            rc, out = self.check(CONFIG_JSON=config_json(floating))
            self.assertEqual(rc, 2, floating + '\n' + out)

    def test_the_running_major_falls_back_to_server_version_num(self):
        rc, out = self.check(PG_VERSION_FILE='', SERVER_VERSION_NUM='180001',
                             CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertEqual(rc, 1, out)
        self.assertIn('initialised by PostgreSQL 18', out)

    def test_an_unreadable_running_major_is_unknown(self):
        rc, out = self.check(PG_VERSION_FILE='', SERVER_VERSION_NUM='')
        self.assertEqual(rc, 2, out)

    def test_a_model_that_will_not_render_is_unknown(self):
        rc, out = self.check(CONFIG_FAIL='1')
        self.assertEqual(rc, 2, out)

    def test_first_deploy_is_skipped_and_logged(self):
        rc, out = self.check(PS_Q='', PS_AQ='')
        self.assertEqual(rc, 0, out)
        self.assertIn('no postgres container yet', out)

    def test_a_stopped_container_cannot_be_read(self):
        rc, out = self.check(PS_Q='', PS_AQ='cid123')
        self.assertEqual(rc, 2, out)
        self.assertIn('not running', out)

    def test_external_postgres_is_skipped_and_logged(self):
        rc, out = self.check(EXTERNAL_POSTGRES='1', PS_Q='',
                             CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertEqual(rc, 0, out)
        self.assertIn('VIDRA_EXTERNAL_POSTGRES', out)

    def test_a_model_without_a_postgres_service_is_skipped(self):
        rc, out = self.check(CONFIG_JSON=config_json(None))
        self.assertEqual(rc, 0, out)
        self.assertIn('no postgres service', out)


class DeployCallerTests(unittest.TestCase):
    """deploy.sh: a mismatch always dies; an unknown dies unless
    VIDRA_POSTGRES_MAJOR_CHECK=warn (a deploy is the moment to fix the host)."""

    def require(self, **env):
        script = (HARNESS + lib_functions() + extract('deploy.sh', 'require_postgres_major')
                  + 'require_postgres_major\necho REACHED-PULL\n')
        env.setdefault('PS_Q', 'cid123')
        env.setdefault('PG_VERSION_FILE', '18')
        return run(script, **env)

    def test_mismatch_dies_before_anything_changes(self):
        code, out = self.require(CONFIG_JSON=config_json('postgres:19-alpine'))
        self.assertNotEqual(code, 0, out)
        self.assertNotIn('REACHED-PULL', out)
        self.assertIn('Nothing was dumped, pulled, recreated or restarted', out)

    def test_the_override_does_not_reach_a_mismatch(self):
        code, out = self.require(CONFIG_JSON=config_json('postgres:19-alpine'),
                                 VIDRA_POSTGRES_MAJOR_CHECK='warn')
        self.assertNotEqual(code, 0, out)

    def test_unknown_dies_by_default(self):
        code, out = self.require(CONFIG_JSON=config_json('postgres:latest'))
        self.assertNotEqual(code, 0, out)
        self.assertIn('VIDRA_POSTGRES_MAJOR_CHECK=warn', out)

    def test_unknown_warns_under_the_override(self):
        code, out = self.require(CONFIG_JSON=config_json('postgres:latest'),
                                 VIDRA_POSTGRES_MAJOR_CHECK='warn')
        self.assertEqual(code, 0, out)
        self.assertIn('WARNING', out)
        self.assertIn('REACHED-PULL', out)

    def test_same_major_continues(self):
        code, out = self.require(CONFIG_JSON=config_json('postgres:18-alpine'))
        self.assertEqual(code, 0, out)
        self.assertIn('REACHED-PULL', out)


class RollbackCallerTests(unittest.TestCase):
    """rollback.sh: a mismatch restores the env file and dies; an unknown only
    warns, because a lint must never decide how long an outage lasts."""

    def gate(self, **env):
        script = (HARNESS + lib_functions()
                  + 'restore_env_and_die() { echo RESTORED-ENV; die "$*"; }\n'
                  + extract('rollback.sh', 'rollback_postgres_major_gate')
                  + 'rollback_postgres_major_gate\necho REACHED-PULL\n')
        env.setdefault('PS_Q', 'cid123')
        env.setdefault('PG_VERSION_FILE', '19')
        return run(script, **env)

    def test_mismatch_restores_the_env_and_dies(self):
        code, out = self.gate(CONFIG_JSON=config_json('postgres:18-alpine'))
        self.assertNotEqual(code, 0, out)
        self.assertIn('RESTORED-ENV', out)
        self.assertNotIn('REACHED-PULL', out)

    def test_unknown_only_warns(self):
        code, out = self.gate(CONFIG_JSON=config_json('postgres:latest'))
        self.assertEqual(code, 0, out)
        self.assertIn('WARNING', out)
        self.assertIn('REACHED-PULL', out)


class MigrationFailureStatusTests(unittest.TestCase):
    """Step 3 must not claim the previous release is serving without looking."""

    def status(self, **env):
        script = (HARNESS + extract('deploy.sh', 'migration_failure_status')
                  + 'migration_failure_status\n')
        env.setdefault('PS_AQ', 'cid123')
        code, out = run(script, **env)
        self.assertEqual(code, 0, out)
        return out

    def test_a_crash_looping_postgres_is_reported_as_the_database_down(self):
        for state in ('restarting ', 'running starting', 'running unhealthy', 'exited '):
            out = self.status(PG_STATE=state)
            self.assertIn('DATABASE IS DOWN', out, state)
            self.assertIn('logs --tail=100 postgres', out, state)
            self.assertNotIn('still serving', out, state)

    def test_a_missing_postgres_container_is_the_database_down(self):
        out = self.status(PS_AQ='')
        self.assertIn('DATABASE IS DOWN', out)

    def test_a_healthy_postgres_keeps_the_old_sentence(self):
        out = self.status(PG_STATE='running healthy')
        self.assertIn('previous release is still serving', out)

    def test_external_postgres_does_not_inspect_a_container(self):
        out = self.status(EXTERNAL_POSTGRES='1', PS_AQ='')
        self.assertNotIn('DATABASE IS DOWN', out)


class WiringTests(unittest.TestCase):
    """The guard is only worth anything if it runs before the first change."""

    def test_deploy_runs_the_guard_after_the_render_and_before_the_dump(self):
        src = (DEPLOY / 'deploy.sh').read_text()
        call = src.index('\nrequire_postgres_major\n')
        self.assertLess(src.index('"${COMPOSE[@]}" config -q ||'), call)
        self.assertLess(call, src.index('step "1/6 pre-deploy database dump"'))
        self.assertLess(call, src.index('"${COMPOSE[@]}" pull'))

    def test_both_migration_failures_use_the_looked_up_status(self):
        src = (DEPLOY / 'deploy.sh').read_text()
        for label in ('CORE MIGRATION FAILED', 'SEARCH MIGRATION FAILED'):
            line = next(l for l in src.splitlines() if label in l)
            self.assertIn('$(migration_failure_status)', line)
            self.assertNotIn('previous release is still serving', line)

    def test_rollback_runs_the_gate_after_the_render_and_before_the_pull(self):
        src = (DEPLOY / 'rollback.sh').read_text()
        call = src.index('\nrollback_postgres_major_gate\n')
        self.assertLess(src.index('"${COMPOSE[@]}" config -q \\'), call)
        self.assertLess(call, src.index('"${COMPOSE[@]}" pull \\'))

    def test_the_runbook_section_the_messages_point_at_exists(self):
        self.assertIn('### PostgreSQL major upgrades', (DEPLOY / 'README.md').read_text())


if __name__ == '__main__':
    unittest.main()
