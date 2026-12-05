"""Replacing a bind-mounted Caddyfile must refresh the mount before reload."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class CaddyReloadTests(unittest.TestCase):
    def run_reload(self, stale, recreate_fails=False, snippet_stale=False, model='off'):
        source = (Path(__file__).resolve().parents[1] / 'deploy/deploy.sh').read_text()
        function = 'reload_caddy() {' + source.split('reload_caddy() {', 1)[1].split('\n}', 1)[0] + '\n}'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'deploy').mkdir()
            (root / 'deploy/Caddyfile.local').write_text('new site\n')
            (root / 'mounted').write_text('old site\n' if stale else 'new site\n')
            (root / 'deploy/Caddyfile.ipfs-gateway.off').write_text('closed snippet\n')
            (root / 'deploy/Caddyfile.ipfs-gateway.on').write_text('open snippet\n')
            src = root / f'deploy/Caddyfile.ipfs-gateway.{model}'
            (root / 'mounted-snippet').write_text('old snippet\n' if snippet_stale else src.read_text())
            script = '''set -euo pipefail
REPO_ROOT="$1"
SNIPPET_SRC="$2"
cd "$REPO_ROOT"
COMPOSE=(compose)
log() { :; }
sleep() { :; }
compose() {
  printf '%s\\n' "$*" >> calls
  if [ "$1" = up ]; then
    [ "$2 $3 $4 $5 $6 $7" = '-d --no-build --no-deps --force-recreate caddy ' ] || return 90
    RECREATE_RESULT
    cp deploy/Caddyfile.local mounted
    cp "$SNIPPET_SRC" mounted-snippet
  elif [ "$1 $2 $3 $4" = 'config --format json caddy' ]; then
    printf '{"services":{"caddy":{"volumes":[{"target":"/etc/caddy/Caddyfile","source":"x"},{"target":"/etc/caddy/ipfs-reference.caddy","source":"%s"}]}}}' "$SNIPPET_SRC"
  elif [ "$4 ${5-}" = 'cat /etc/caddy/ipfs-reference.caddy' ]; then
    cat mounted-snippet
  elif [ "$4" = cat ]; then
    cat mounted
  elif [ "$4" = caddy ]; then
    cmp -s mounted deploy/Caddyfile.local && cmp -s mounted-snippet "$SNIPPET_SRC"
  else return 91
  fi
}
'''.replace('    RECREATE_RESULT', '    return 7' if recreate_fails else '    :')
            script = script.replace('$6 $7', '${6-} ${7-}')
            p = subprocess.run(['bash', '-c', script + function + '\nreload_caddy', 'test', tmp, str(src)],
                               capture_output=True)
            return p.returncode, (root / 'calls').read_text()

    def test_replaced_file_recreates_only_caddy_before_reload(self):
        code, calls = self.run_reload(True)
        self.assertEqual(code, 0)
        self.assertIn('up -d --no-build --no-deps --force-recreate caddy', calls)

    def test_unchanged_file_only_reloads(self):
        code, calls = self.run_reload(False)
        self.assertEqual(code, 0)
        self.assertNotIn('up ', calls)

    def test_recreate_failure_is_fatal(self):
        code, calls = self.run_reload(True, True)
        self.assertNotEqual(code, 0)
        self.assertNotIn('caddy reload', calls)

    def test_replaced_gateway_snippet_recreates_caddy_before_reload(self):
        code, calls = self.run_reload(False, snippet_stale=True)
        self.assertEqual(code, 0)
        self.assertIn('up -d --no-build --no-deps --force-recreate caddy', calls)

    def test_open_snippet_named_by_the_model_is_not_stale(self):
        # Once a profile mounts the open form, comparing against the closed
        # file would recreate Caddy on every single deploy.
        code, calls = self.run_reload(False, model='on')
        self.assertEqual(code, 0)
        self.assertNotIn('up ', calls)


class IpfsImportWarningTests(unittest.TestCase):
    """A Caddyfile.local rendered before the gateway snippet existed still
    deploys (it routes /ipfs/* exactly as before), but the operator is told."""

    def run_check(self, body):
        source = (Path(__file__).resolve().parents[1] / 'deploy/deploy.sh').read_text()
        function = 'warn_missing_ipfs_import() {' + source.split('warn_missing_ipfs_import() {', 1)[1].split('\n}', 1)[0] + '\n}'
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'deploy').mkdir()
            (Path(tmp) / 'deploy/Caddyfile.local').write_text(body)
            script = 'set -euo pipefail\nREPO_ROOT="$1"\n' + function + '\nwarn_missing_ipfs_import'
            return subprocess.run(['bash', '-c', script, 'test', tmp], capture_output=True, text=True)

    def test_missing_import_warns_and_names_the_rerender(self):
        p = self.run_check('site.test {\n\thandle /metrics {\n\t\trespond 404\n\t}\n}\n')
        self.assertEqual(p.returncode, 0)
        self.assertIn('WARNING', p.stderr)
        self.assertIn('vidra setup --template env/production.env.example --yes', p.stderr)

    def test_commented_import_still_warns(self):
        p = self.run_check('site.test {\n\t# import /etc/caddy/ipfs-reference*.caddy\n}\n')
        self.assertEqual(p.returncode, 0)
        self.assertIn('WARNING', p.stderr)

    def test_present_import_is_silent(self):
        p = self.run_check('site.test {\n\timport /etc/caddy/ipfs-reference*.caddy\n}\n')
        self.assertEqual((p.returncode, p.stderr), (0, ''))
