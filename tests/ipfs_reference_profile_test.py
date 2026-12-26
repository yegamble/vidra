"""The `ipfs-reference` Compose profile: the node, its origin and its enroller.

Rulings of 2026-12-05 (spec 2026-09-20 section 0.4): the gateway is on a network
only Caddy joins, the RPC is never reachable from Caddy, api or worker, the
add-capable token never reaches api or worker, and the node serves verifiable
responses only (NoFetch, DeserializedResponses=false). With the flag off the
chain, and so the rendered model, is exactly what it was.

The render tests need the `docker compose` CLI (no daemon). A missing CLI
fails rather than skips: a skip must not read as a pass.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = 'docker-compose.ipfs-reference.yml'
INIT = ROOT / 'deploy/ipfs-reference/profile/001-reference-node.sh'
NETWORKS = ('ipfs-ref-gw', 'ipfs-ref-rpc', 'ipfs-ref-origin')
SNIPPET = '/etc/caddy/ipfs-reference.caddy'
TOKEN = 'A' * 48
ORIGIN_DSN = 'postgres://vidra_origin:pw@postgres:5432/vidra?sslmode=disable'
CORE = ('ipfs-reference-origin', 'ipfs-reference-enroll')
# vidra-core internal/config IPFSReferenceOriginKeys / IPFSReferenceEnrollKeys:
# each container gets what its loader reads and nothing else.
STORAGE_KEYS = {'LOG_LEVEL', 'LOG_FORMAT', 'STORAGE_BACKEND', 'STORAGE_LOCAL_ROOT', 'STORAGE_S3_ENDPOINT',
                'STORAGE_S3_READ_ENDPOINT', 'STORAGE_S3_BUCKET', 'STORAGE_S3_ACCESS_KEY',
                'STORAGE_S3_SECRET_KEY', 'STORAGE_S3_REGION', 'STORAGE_S3_USE_SSL',
                'STORAGE_S3_FORCE_PATH_STYLE', 'DATABASE_URL'}
LOADER_KEYS = {
    'ipfs-reference-origin': STORAGE_KEYS | {'IPFS_REFERENCE_ORIGIN_ADDR'},
    'ipfs-reference-enroll': STORAGE_KEYS | {
        'IPFS_REFERENCE_RPC_URL', 'IPFS_REFERENCE_RPC_TOKEN_FILE', 'IPFS_REFERENCE_ENROLL_INTERVAL',
        'IPFS_REFERENCE_ENROLL_RETRY_FAILED_AFTER', 'IPFS_REFERENCE_ENROLL_RETRY_PERMANENT_AFTER',
        'IPFS_REFERENCE_ENROLL_PASS_TIMEOUT'},
}
# Exactly what vidra-core internal/ipfsreference/kubo calls.
ENROLLER_PATHS = ['/api/v0/add', '/api/v0/pin/add', '/api/v0/pin/ls', '/api/v0/pin/rm',
                  '/api/v0/block/get', '/api/v0/block/rm', '/api/v0/filestore/ls']


def overlay():
    return yaml.safe_load((ROOT / OVERLAY).read_text())


def prod_caddy_volumes():
    # docker-compose.prod.yml carries !reset/!override tags; compose the node
    # graph instead of constructing it, and read caddy's (plain) volume strings.
    def field(node, key):
        return next(value for name, value in node.value if name.value == key)
    services = field(yaml.compose((ROOT / 'docker-compose.prod.yml').read_text()), 'services')
    return [item.value for item in field(field(services, 'caddy'), 'volumes').value]


def compose_cli():
    if shutil.which('docker') is None:
        raise AssertionError('the docker compose CLI is required to render the profile')
    return ['docker', 'compose']


class OverlayShape(unittest.TestCase):
    def test_networks_are_internal_with_fixed_subnets(self):
        networks = overlay()['networks']
        self.assertEqual(set(networks), set(NETWORKS))
        for name, spec in networks.items():
            self.assertIs(spec.get('internal'), True, name)
            self.assertEqual(len(spec['ipam']['config']), 1, name)
            self.assertIn('subnet', spec['ipam']['config'][0], name)

    def test_the_profile_adds_three_services_and_touches_only_caddy(self):
        self.assertEqual(set(overlay()['services']), {'ipfs-reference-kubo', 'caddy', *CORE})
        for name in CORE:
            svc = overlay()['services'][name]
            self.assertEqual(svc['profiles'], ['ipfs-reference'], name)
            self.assertEqual(svc['cap_drop'], ['ALL'], name)
            self.assertIs(svc['read_only'], True, name)
            self.assertNotIn('ports', svc, name)
            self.assertEqual(svc['command'], [name], name)

    def test_kubo_is_pinned_profiled_and_off_the_default_network(self):
        kubo = overlay()['services']['ipfs-reference-kubo']
        self.assertRegex(kubo['image'], r'^ipfs/kubo:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$')
        self.assertEqual(kubo['profiles'], ['ipfs-reference'])
        self.assertEqual(set(kubo['networks']), set(NETWORKS))
        self.assertNotIn('ports', kubo)
        self.assertEqual(kubo['cap_drop'], ['ALL'])

    def test_caddy_joins_only_the_gateway_network_and_mounts_the_open_snippet(self):
        caddy = overlay()['services']['caddy']
        self.assertEqual(set(caddy['networks']), {'default', 'ipfs-ref-gw'})
        self.assertEqual(caddy['volumes'], [f'./deploy/Caddyfile.ipfs-gateway.on:{SNIPPET}:ro'])
        self.assertNotIn('secrets', caddy)

    def test_token_secret_is_mounted_only_on_the_node_and_the_enroller(self):
        services = overlay()['services']
        holders = {name for name, svc in services.items() if svc.get('secrets')}
        self.assertEqual(holders, {'ipfs-reference-kubo', 'ipfs-reference-enroll'})
        self.assertIn('ipfs_reference_rpc_token', overlay()['secrets'])


class RenderedProfile(unittest.TestCase):
    """Merge the overlay onto a stub of the real caddy service and api/worker."""

    def render(self, extra_env=None, extra_files=()):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / 'token'
            token.write_text(TOKEN)
            base = Path(tmp) / 'base.yml'
            base.write_text(yaml.safe_dump({'services': {
                'api': {'image': 'scratch'}, 'worker': {'image': 'scratch'},
                'caddy': {'image': 'scratch', 'profiles': ['edge'], 'volumes': prod_caddy_volumes()},
            }, 'volumes': {'caddy_data': {}, 'caddy_config': {}, 'media_data': {}}}))
            env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'DOCKER_CONFIG')}
            env.update({'IPFS_REFERENCE_RPC_TOKEN_FILE': str(token), 'VIDRA_CORE_TAG': 'v9.9.9',
                        'IPFS_REFERENCE_ORIGIN_DATABASE_URL': ORIGIN_DSN}, **(extra_env or {}))
            out = subprocess.run(
                compose_cli() + ['-p', 'ipfs-reference-test', '--project-directory', str(ROOT),
                                 '-f', str(base), '-f', str(ROOT / OVERLAY),
                                 *[a for f in extra_files for a in ('-f', str(f))],
                                 '--profile', 'edge', '--profile', 'ipfs-reference',
                                 'config', '--format', 'json'],
                cwd=ROOT, env=env, text=True, capture_output=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            return json.loads(out.stdout)

    def test_network_membership(self):
        model = self.render()
        services = model['services']
        for name in ('api', 'worker'):
            self.assertFalse(set(services[name].get('networks', {})) & set(NETWORKS), name)
            self.assertNotIn('secrets', services[name])
        self.assertEqual(set(services['caddy']['networks']), {'default', 'ipfs-ref-gw'})
        kubo = services['ipfs-reference-kubo']
        self.assertEqual(set(kubo['networks']), set(NETWORKS))
        self.assertEqual([s['source'] for s in kubo['secrets']], ['ipfs_reference_rpc_token'])

    def test_only_named_services_may_join_each_network(self):
        # Membership IS the control on these networks. Allowed by name: kubo
        # everywhere; caddy on gw; the enroller on rpc; the origin, under the
        # exact name every stored block reference uses, on origin.
        allowed = {
            'ipfs-ref-gw': {'ipfs-reference-kubo', 'caddy'},
            'ipfs-ref-rpc': {'ipfs-reference-kubo', 'ipfs-reference-enroll'},
            'ipfs-ref-origin': {'ipfs-reference-kubo', 'ipfs-reference-origin'},
        }
        services = self.render()['services']
        for net, names in allowed.items():
            members = {name for name, svc in services.items() if net in (svc.get('networks') or {})}
            self.assertEqual(members, names, net)
        # Nothing else in the repo may name these networks.
        for compose in ROOT.glob('docker-compose*.yml'):
            if compose.name != OVERLAY:
                with self.subTest(file=compose.name):
                    self.assertNotIn('ipfs-ref-', compose.read_text())

    def test_static_addresses_sit_in_the_subnet_outside_the_dynamic_range(self):
        model = self.render()
        kubo = model['services']['ipfs-reference-kubo']
        for net, var in (('ipfs-ref-gw', 'IPFS_REFERENCE_KUBO_GW_IP'),
                         ('ipfs-ref-rpc', 'IPFS_REFERENCE_KUBO_RPC_IP')):
            address = ipaddress.ip_address(kubo['networks'][net]['ipv4_address'])
            # The init script binds to what the environment says; it must be
            # the same address Compose assigns.
            self.assertEqual(str(address), kubo['environment'][var])
            ipam = model['networks'][net]['ipam']['config'][0]
            self.assertIn(address, ipaddress.ip_network(ipam['subnet']))
            self.assertNotIn(address, ipaddress.ip_network(ipam['ip_range']))
            self.assertTrue(ipaddress.ip_network(ipam['ip_range']).subnet_of(
                ipaddress.ip_network(ipam['subnet'])))
        self.assertNotEqual(kubo['networks']['ipfs-ref-gw']['ipv4_address'],
                            kubo['networks']['ipfs-ref-rpc']['ipv4_address'])
        # The origin listens on a static address too. Without a dynamic range
        # the node, which joins first, is handed that very address.
        origin = model['services']['ipfs-reference-origin']
        address = ipaddress.ip_address(origin['networks']['ipfs-ref-origin']['ipv4_address'])
        self.assertEqual(origin['environment']['IPFS_REFERENCE_ORIGIN_ADDR'], f'{address}:8785')
        ipam = model['networks']['ipfs-ref-origin']['ipam']['config'][0]
        self.assertIn(address, ipaddress.ip_network(ipam['subnet']))
        self.assertNotIn(address, ipaddress.ip_network(ipam['ip_range']))

    def test_origin_and_enroller_get_only_what_their_loaders_read(self):
        # Every stored block reference is http://ipfs-reference-origin:8785/...
        # (vidra-core params.go OriginBase), so the service name is frozen.
        services = self.render(extra_env={'DATABASE_URL': 'postgres://vidra:app@postgres:5432/vidra',
                                          'JWT_SECRET': 'x' * 40})['services']
        for name in CORE:
            with self.subTest(service=name):
                env = services[name]['environment']
                self.assertLessEqual(set(env), LOADER_KEYS[name])
                self.assertIn('vidra-core:v9.9.9', services[name]['image'])
                media = [v for v in services[name]['volumes'] if v['source'] == 'media_data']
                self.assertEqual([v.get('read_only') for v in media], [True])
        # The origin runs on its own login, never the application's.
        self.assertEqual(services['ipfs-reference-origin']['environment']['DATABASE_URL'], ORIGIN_DSN)
        self.assertNotIn('secrets', services['ipfs-reference-origin'])
        enroll = services['ipfs-reference-enroll']
        self.assertEqual(enroll['environment']['DATABASE_URL'], 'postgres://vidra:app@postgres:5432/vidra')
        self.assertEqual(enroll['environment']['IPFS_REFERENCE_RPC_URL'],
                         'http://' + services['ipfs-reference-kubo']['environment']['IPFS_REFERENCE_KUBO_RPC_IP'] + ':5001')
        # The token file is 0600 and owned by the node's uid; the group is the
        # image's, for a media volume the api wrote group-readable.
        self.assertEqual(enroll['user'], '1000:10001')
        self.assertEqual(enroll['environment']['IPFS_REFERENCE_RPC_TOKEN_FILE'],
                         '/run/secrets/' + enroll['secrets'][0]['source'])

    def test_source_build_runs_the_local_core_image(self):
        services = self.render(extra_files=[ROOT / 'docker-compose.ipfs-reference-source.yml'],
                               extra_env={'VIDRA_SOURCE_CORE_ID': 'abc123'})['services']
        for name in CORE:
            self.assertEqual(services[name]['image'], 'vidra-source.invalid/local/vidra-core:v9.9.9-abc123')
            self.assertEqual(services[name]['pull_policy'], 'never')

    def test_the_open_snippet_replaces_the_closed_one(self):
        mounts = [v for v in self.render()['services']['caddy']['volumes'] if v['target'] == SNIPPET]
        self.assertEqual(len(mounts), 1)
        self.assertEqual(Path(mounts[0]['source']), ROOT / 'deploy/Caddyfile.ipfs-gateway.on')
        self.assertTrue(mounts[0]['read_only'])

    def test_init_script_is_mounted_read_only(self):
        kubo = self.render()['services']['ipfs-reference-kubo']
        mounts = {v['target']: v for v in kubo['volumes']}
        init = mounts['/container-init.d/001-reference-node.sh']
        self.assertEqual(Path(init['source']), INIT)
        self.assertTrue(init['read_only'])
        self.assertEqual(mounts['/data/ipfs']['source'], 'ipfs_reference_repo')

    def test_missing_token_file_refuses_to_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'base.yml'
            base.write_text('services:\n  caddy:\n    image: scratch\n')
            env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'DOCKER_CONFIG')}
            # Every OTHER required key is set: Compose reports one missing
            # variable and which one it picks is not stable between versions.
            env.update(IPFS_REFERENCE_ORIGIN_DATABASE_URL=ORIGIN_DSN, VIDRA_CORE_TAG='v9.9.9')
            out = subprocess.run(
                compose_cli() + ['--project-directory', str(ROOT), '-f', str(base),
                                 '-f', str(ROOT / OVERLAY), 'config', '-q'],
                cwd=ROOT, env=env, text=True, capture_output=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('IPFS_REFERENCE_RPC_TOKEN_FILE', out.stderr)

    def test_missing_origin_login_refuses_to_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'base.yml'
            base.write_text('services:\n  caddy:\n    image: scratch\nvolumes:\n  media_data: {}\n')
            env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'DOCKER_CONFIG')}
            env.update(IPFS_REFERENCE_RPC_TOKEN_FILE='/dev/null', VIDRA_CORE_TAG='v9.9.9')
            out = subprocess.run(
                compose_cli() + ['--project-directory', str(ROOT), '-f', str(base),
                                 '-f', str(ROOT / OVERLAY), 'config', '-q'],
                cwd=ROOT, env=env, text=True, capture_output=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('IPFS_REFERENCE_ORIGIN_DATABASE_URL', out.stderr)


# A stand-in for `ipfs config`: logs its argv and applies the setting to
# $IPFS_PATH/config the way Kubo does (dotted key, JSON or string value).
FAKE_IPFS = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
open(os.environ["FAKE_IPFS_LOG"], "a").write(json.dumps(args) + "\\n")
assert args[0] == "config", args
is_json = args[1] == "--json"
key, raw = args[2:4] if is_json else args[1:3]
path = os.path.join(os.environ["IPFS_PATH"], "config")
config = json.load(open(path))
node = config
*parents, leaf = key.split(".")
for part in parents:
    node = node.setdefault(part, {})
node[leaf] = json.loads(raw) if is_json else raw
json.dump(config, open(path, "w"), indent=2)
"""


class InitScript(unittest.TestCase):
    """Run the init script against a fake `ipfs` that records every config call."""

    def run_init(self, token=TOKEN, **env_overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        log = Path(tmp) / 'calls.jsonl'
        fake = Path(tmp) / 'bin' / 'ipfs'
        fake.parent.mkdir()
        fake.write_text(FAKE_IPFS)
        fake.chmod(0o755)
        repo = Path(tmp) / 'repo'
        repo.mkdir()
        (repo / 'config').write_text('{}')
        self.repo_config = repo / 'config'
        token_file = Path(tmp) / 'token'
        if token is not None:
            token_file.write_text(token + '\n')
        env = {'PATH': f'{fake.parent}:/usr/bin:/bin', 'FAKE_IPFS_LOG': str(log),
               'IPFS_PATH': str(repo),
               'IPFS_REFERENCE_RPC_TOKEN_PATH': str(token_file),
               'IPFS_REFERENCE_KUBO_RPC_IP': '172.30.82.2',
               'IPFS_REFERENCE_KUBO_GW_IP': '172.30.81.2'}
        env.update(env_overrides)
        out = subprocess.run(['sh', str(INIT)], env=env, text=True, capture_output=True)
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.calls = calls
        config = {}
        for argv in calls:
            self.assertEqual(argv[0], 'config', argv)
            if argv[1] == '--json':
                config[argv[2]] = json.loads(argv[3])
            else:
                config[argv[1]] = argv[2]
        return out, config

    def test_verifiable_only_local_only_gateway(self):
        out, config = self.run_init()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIs(config['Gateway.DeserializedResponses'], False)
        self.assertIs(config['Gateway.NoFetch'], True)
        self.assertIs(config['Gateway.NoDNSLink'], True)
        self.assertIs(config['Gateway.ExposeRoutingAPI'], False)
        self.assertEqual(config['Gateway.MaxConcurrentRequests'], 256)
        self.assertIs(config['Experimental.UrlstoreEnabled'], True)
        self.assertIs(config['Experimental.FilestoreEnabled'], False)

    def test_dag_shape_is_pinned_to_the_golden_root_defaults(self):
        # Kubo's defaults (config/import.go, 0.43.0 == 0.43.2): core#701's
        # golden root was proven with them.
        _, config = self.run_init()
        imports = {k: v for k, v in config.items() if k.startswith('Import.')}
        self.assertEqual(imports, {
            'Import.HashFunction': 'sha2-256',
            'Import.UnixFSFileMaxLinks': 174,
            'Import.UnixFSDAGLayout': 'balanced',
            'Import.UnixFSDirectoryMaxLinks': 0,
            'Import.UnixFSHAMTDirectoryMaxFanout': 256,
            'Import.UnixFSHAMTDirectorySizeThreshold': '256KiB',
            'Import.UnixFSHAMTDirectorySizeEstimation': 'links',
        })

    def test_no_network(self):
        _, config = self.run_init()
        self.assertEqual(config['Addresses.Swarm'], [])
        self.assertEqual(config['Bootstrap'], [])
        self.assertEqual(config['Routing.Type'], 'none')
        self.assertIs(config['AutoConf.Enabled'], False)
        self.assertEqual(config['Routing.DelegatedRouters'], [])
        self.assertEqual(config['Ipns.DelegatedPublishers'], [])
        self.assertEqual(config['DNS.Resolvers'], {})

    def test_listeners_bind_the_per_network_addresses_only(self):
        _, config = self.run_init()
        self.assertEqual(config['Addresses.API'], '/ip4/172.30.82.2/tcp/5001')
        self.assertEqual(config['Addresses.Gateway'], '/ip4/172.30.81.2/tcp/8080')

    def test_token_reaches_the_enroller_paths_only(self):
        out, _ = self.run_init()
        self.assertEqual(out.returncode, 0, out.stderr)
        final = json.loads(self.repo_config.read_text())
        self.assertEqual(final['API']['Authorizations'], {'vidra-reference-enroller': {
            'AuthSecret': 'bearer:' + TOKEN, 'AllowedPaths': ENROLLER_PATHS}})
        self.assertEqual(self.repo_config.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('PLACEHOLDER', self.repo_config.read_text())

    def test_token_never_reaches_an_argv(self):
        out, _ = self.run_init()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.calls)
        for argv in self.calls:
            self.assertNotIn(TOKEN, ' '.join(argv))
        # And the script never holds the token in a variable it could expand
        # into a command: it reads the file only through awk and grep.
        text = INIT.read_text()
        self.assertNotRegex(text, r'\$\{?token\b')
        self.assertNotRegex(text, r'\$\(\s*cat\b')

    def test_multi_line_token_file_is_refused(self):
        out, config = self.run_init(token=TOKEN + '\n' + TOKEN)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(config, {})

    def test_no_peers_relays_or_http_retrieval(self):
        _, config = self.run_init()
        self.assertEqual(config['Peering.Peers'], [])
        self.assertIs(config['Swarm.RelayClient.Enabled'], False)
        self.assertIs(config['Swarm.RelayService.Enabled'], False)
        self.assertIs(config['HTTPRetrieval.Enabled'], False)

    def test_refusals_write_no_config(self):
        cases = {
            'no token': dict(token=None),
            'short token': dict(token='short'),
            'token with a quote': dict(token='A' * 40 + '"'),
            'wildcard rpc': dict(IPFS_REFERENCE_KUBO_RPC_IP='0.0.0.0'),
            'missing gateway ip': dict(IPFS_REFERENCE_KUBO_GW_IP=''),
            'same address': dict(IPFS_REFERENCE_KUBO_GW_IP='172.30.82.2'),
            'bad limit': dict(IPFS_REFERENCE_GATEWAY_MAX_CONCURRENT='0'),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                out, config = self.run_init(**kwargs)
                self.assertNotEqual(out.returncode, 0)
                self.assertEqual(config, {})

    def test_script_is_executable(self):
        # Kubo's container_init_run executes an executable script and SOURCES
        # anything else into its own shell.
        self.assertTrue(os.access(INIT, os.X_OK))


class ComposeChain(unittest.TestCase):
    """deploy/lib.sh adds the overlay and the profile together, or neither."""

    def chain(self, mode=None, **values):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / 'token'
            token.write_text(TOKEN)
            values.setdefault('IPFS_REFERENCE_RPC_TOKEN_FILE', str(token))
            values.setdefault('IPFS_REFERENCE_ORIGIN_DATABASE_URL', ORIGIN_DSN)
            env_file = Path(tmp) / 'test.env'
            env_file.write_text(''.join(f'{k}={v}\n' for k, v in values.items()), encoding='utf-8')
            env = {'PATH': os.environ['PATH'], 'HOME': os.environ.get('HOME', tmp),
                   'ENV_FILE': str(env_file), 'LC_ALL': 'C.UTF-8'}
            call = 'vidra_compose_chain' + (f' {mode}' if mode else '')
            out = subprocess.run(
                ['bash', '-ec', 'log() { echo "LOG: $*" >&2; }; die() { echo "DIE: $*" >&2; exit 9; }; '
                 f'. deploy/lib.sh; {call}; printf "%s\\n" "${{COMPOSE[@]}}"'],
                cwd=ROOT, env=env, text=True, capture_output=True)
            out.stdout = out.stdout.replace(str(env_file), '<env-file>')
            return out

    def assert_finding(self, needle, **values):
        """refuse (and the default) stops; warn reports and builds the same chain."""
        values = {'PUBLIC_BASE_URL': 'https://example.com', 'IPFS_REFERENCE_ENABLED': 'true', **values}
        for mode in (None, 'refuse'):
            with self.subTest(mode=mode or 'default'):
                out = self.chain(mode, **values)
                self.assertEqual(out.returncode, 9, out.stderr)
                self.assertIn(needle, out.stderr)
                self.assertNotIn(OVERLAY, out.stdout)
        with self.subTest(mode='warn'):
            out = self.chain('warn', **values)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn('LOG: WARNING:', out.stderr)
            self.assertIn(needle, out.stderr)
            argv = out.stdout.splitlines()
            self.assertIn(OVERLAY, argv)
            self.assertIn('ipfs-reference', argv)

    def test_flag_off_leaves_the_chain_unchanged(self):
        base = self.chain(PUBLIC_BASE_URL='https://example.com')
        for value in ('false', '', 'no'):
            for mode in (None, 'refuse', 'warn'):
                with self.subTest(value=value, mode=mode):
                    off = self.chain(mode, PUBLIC_BASE_URL='https://example.com',
                                     IPFS_REFERENCE_ENABLED=value)
                    self.assertEqual(off.returncode, 0, off.stderr)
                    self.assertEqual(off.stdout, base.stdout)
                    self.assertNotIn(OVERLAY, off.stdout.splitlines())
                    self.assertNotIn('ipfs-reference', off.stdout.splitlines())

    def test_flag_on_adds_overlay_and_profile(self):
        for mode in (None, 'refuse', 'warn'):
            with self.subTest(mode=mode):
                on = self.chain(mode, PUBLIC_BASE_URL='https://example.com', IPFS_REFERENCE_ENABLED='true',
                                IPFS_GATEWAY_URL='https://ipfs.example.com')
                self.assertEqual(on.returncode, 0, on.stderr)
                self.assertNotIn('WARNING', on.stderr)
                argv = on.stdout.splitlines()
                self.assertEqual(argv[argv.index(OVERLAY) - 1], '-f')
                self.assertEqual(argv[argv.index('ipfs-reference') - 1], '--profile')

    def test_a_gateway_on_the_public_host(self):
        for gateway in ('https://example.com', 'https://EXAMPLE.com/ipfs', 'http://example.com:8080',
                        'https://example.com.', 'not a url'):
            with self.subTest(gateway=gateway):
                self.assert_finding('IPFS_GATEWAY_URL', IPFS_GATEWAY_URL=gateway)

    def test_parser_ambiguous_urls_are_refused(self):
        # Where two URL parsers can disagree about the host: refuse, don't normalise.
        for bad in ('https://ex%61mple.com', 'https://ipfs.example.com\\@example.com',
                    'https://ipfs.ex\u00e4mple.com'):
            with self.subTest(gateway=bad):
                self.assert_finding('IPFS_GATEWAY_URL', IPFS_GATEWAY_URL=bad)
            with self.subTest(public=bad):
                self.assert_finding('PUBLIC_BASE_URL', PUBLIC_BASE_URL=bad,
                                    IPFS_GATEWAY_URL='https://ipfs.example.org')

    def test_unset_gateway_is_allowed(self):
        out = self.chain(PUBLIC_BASE_URL='https://example.com', IPFS_REFERENCE_ENABLED='true')
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_without_a_public_base_url(self):
        self.assert_finding('PUBLIC_BASE_URL', PUBLIC_BASE_URL='')

    def test_external_tls(self):
        self.assert_finding('VIDRA_TLS_MODE=external', VIDRA_TLS_MODE='external')

    def test_unset_token_file(self):
        self.assert_finding('IPFS_REFERENCE_RPC_TOKEN_FILE', IPFS_REFERENCE_RPC_TOKEN_FILE='')

    def test_unset_origin_login(self):
        self.assert_finding('IPFS_REFERENCE_ORIGIN_DATABASE_URL', IPFS_REFERENCE_ORIGIN_DATABASE_URL='')

    def test_source_build_adds_the_local_image_overlay_after_the_profile(self):
        source = 'docker-compose.ipfs-reference-source.yml'
        on = self.chain(PUBLIC_BASE_URL='https://example.com', IPFS_REFERENCE_ENABLED='true',
                        VIDRA_SOURCE_BUILD='true').stdout.splitlines()
        self.assertLess(on.index(OVERLAY), on.index(source))
        for values in ({'IPFS_REFERENCE_ENABLED': 'true'}, {'VIDRA_SOURCE_BUILD': 'true'}):
            off = self.chain(PUBLIC_BASE_URL='https://example.com', **values)
            self.assertNotIn(source, off.stdout.splitlines(), values)

    def test_token_file_not_visible_only_warns(self):
        # Not proof it is missing (the deploy user may not see a root-owned
        # directory), so never a refusal, in either mode.
        for mode in ('refuse', 'warn'):
            with self.subTest(mode=mode):
                out = self.chain(mode, PUBLIC_BASE_URL='https://example.com', IPFS_REFERENCE_ENABLED='true',
                                 IPFS_REFERENCE_RPC_TOKEN_FILE='/nonexistent/vidra/token')
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertIn('LOG: WARNING: IPFS_REFERENCE_RPC_TOKEN_FILE=/nonexistent/vidra/token', out.stderr)
                self.assertIn(OVERLAY, out.stdout.splitlines())

    def test_documented_stop_command_runs_despite_a_finding(self):
        # The env template's stop recipe goes through compose.sh. A finding
        # (here: the copy-mirror gateway on this host) must not block it.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            token = tmp / 'token'
            token.write_text(TOKEN)
            env_file = tmp / 'test.env'
            env_file.write_text(f'PUBLIC_BASE_URL=https://example.com\nIPFS_REFERENCE_ENABLED=true\n'
                                f'IPFS_GATEWAY_URL=https://example.com\nIPFS_REFERENCE_RPC_TOKEN_FILE={token}\n'
                                f'IPFS_REFERENCE_ORIGIN_DATABASE_URL={ORIGIN_DSN}\n')
            (tmp / 'bin').mkdir()
            docker = tmp / 'bin' / 'docker'
            docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$DOCKER_ARGV"\n')
            docker.chmod(0o755)
            argv_file = tmp / 'argv'
            env = {'PATH': f'{tmp / "bin"}:{os.environ["PATH"]}', 'HOME': str(tmp),
                   'ENV_FILE': str(env_file), 'DOCKER_ARGV': str(argv_file)}
            for command in (['stop', 'ipfs-reference-kubo'], ['rm', '-f', 'ipfs-reference-kubo']):
                with self.subTest(command=command):
                    out = subprocess.run(['bash', str(ROOT / 'deploy/compose.sh'), *command],
                                         cwd=ROOT, env=env, text=True, capture_output=True)
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertIn('WARNING', out.stderr)
                    argv = argv_file.read_text().splitlines()
                    self.assertIn(OVERLAY, argv)
                    self.assertEqual(argv[argv.index('ipfs-reference') - 1], '--profile')
                    self.assertEqual(argv[-len(command):], command)

    def test_unknown_mode_is_refused(self):
        out = self.chain('maybe', PUBLIC_BASE_URL='https://example.com')
        self.assertEqual(out.returncode, 9)

    def test_each_caller_states_its_mode(self):
        # A finding may only stop what it predicts: only deploy.sh, which rolls
        # the stack forward, refuses. compose.sh is the pass-through that
        # recovery tooling and the documented node-stop command run through.
        want = {'deploy.sh': 'refuse', 'compose.sh': 'warn', 'backup.sh': 'warn',
                'restore.sh': 'warn', 'rollback.sh': 'warn', 'peertube-source-sync.sh': 'warn'}
        callers = {}
        for script in (ROOT / 'deploy').glob('*.sh'):
            if script.name == 'lib.sh':
                continue
            for line in script.read_text().splitlines():
                if line.split()[:1] == ['vidra_compose_chain']:
                    callers[script.name] = line.split()[1] if len(line.split()) > 1 else None
        self.assertEqual(callers, want)


class Bundle(unittest.TestCase):
    """A bundle host runs the same chain, so every file it can name must ship."""

    def test_every_overlay_the_chain_can_add_is_bundled(self):
        bundle = (ROOT / 'deploy/make-bundle.sh').read_text()
        lib = (ROOT / 'deploy/lib.sh').read_text()
        overlays = set(re.findall(r'-f (docker-compose[\w.-]*\.yml)', lib))
        self.assertIn(OVERLAY, overlays)
        for name in sorted(overlays):
            with self.subTest(overlay=name):
                self.assertRegex(bundle, rf'(?m)^copy_in {re.escape(name)}$')

    def test_every_committed_file_a_compose_file_mounts_is_bundled(self):
        # Every compose file the chain can name: the base docker-compose.yml,
        # docker-compose.prod.yml and each conditional -f in deploy/lib.sh. A
        # bind source that is a COMMITTED file must ship: top-level deploy/
        # files by make-bundle's `find -maxdepth 1`, deploy/ipfs-reference/
        # files only if named in its explicit list, anything else by its own
        # `copy_in`. A source that does not ship is created by Docker as an
        # empty DIRECTORY on a bundle host, and the container crash-loops on
        # it (the base file's rtmps template went unshipped exactly so).
        # Untracked sources (deploy/Caddyfile.local, data/...) are per-host
        # and rightly absent. `${VAR:-./default}` is judged by its default.
        bundle = (ROOT / 'deploy/make-bundle.sh').read_text()
        loop = bundle[bundle.index('for rel in PREPARATION.md'):]
        loop = loop[:loop.index('copy_in "deploy/ipfs-reference/$rel"')]
        listed = {'deploy/ipfs-reference/' + word.rstrip(';') for word in loop.split()}
        tracked = set(subprocess.run(['git', 'ls-files'], cwd=ROOT, text=True,
                                     capture_output=True, check=True).stdout.split())
        lib = (ROOT / 'deploy/lib.sh').read_text()
        overlays = sorted(set(re.findall(r'-f (docker-compose[\w.-]*\.yml)', lib)))
        self.assertIn(OVERLAY, overlays)
        self.assertIn('docker-compose.prod.yml', overlays)
        self.assertIn('docker-compose.yml', overlays)

        def field(node, key):
            if isinstance(node, yaml.MappingNode):
                for name, value in node.value:
                    if name.value == key:
                        return value
            return None

        seen = []
        for name in overlays:
            # compose(), not load(): the merge tags (!reset/!override) stay inert.
            services = field(yaml.compose((ROOT / name).read_text()), 'services')
            for _, svc in (services.value if services is not None else []):
                volumes = field(svc, 'volumes')
                for vol in (volumes.value if isinstance(volumes, yaml.SequenceNode) else []):
                    if isinstance(vol, yaml.ScalarNode):
                        # The short form's `:` also splits `${VAR:-x}`; cut an
                        # interpolated source at its closing brace instead.
                        source = vol.value
                        source = (source[:source.index('}') + 1] if source.startswith('${')
                                  else source.split(':')[0])
                    else:
                        node = field(vol, 'source')
                        source = node.value if node is not None else ''
                    default = re.fullmatch(r'\$\{\w+:?-(.*)\}', source)
                    if default:
                        source = default.group(1)
                    if not source.startswith('./'):
                        continue
                    source = source[2:]
                    seen.append(source)
                    # `git ls-files` lists files only: a committed DIRECTORY
                    # source is every tracked file under it, and each must ship.
                    files = ([source] if source in tracked
                             else sorted(p for p in tracked if p.startswith(source + '/')))
                    for path in files:
                        with self.subTest(overlay=name, source=source, file=path):
                            if path.count('/') == 1 and path.startswith('deploy/'):
                                continue
                            # Anchored: a commented-out `# copy_in` ships nothing.
                            self.assertTrue(
                                path in listed
                                or re.search(rf'(?m)^copy_in {re.escape(path)}$', bundle),
                                path)
        self.assertIn('deploy/ipfs-reference/profile/001-reference-node.sh', seen)
        self.assertIn('deploy/rtmps/nginx.conf.template', seen)
        self.assertIn('deploy/rtmps-certs', seen)


if __name__ == '__main__':
    unittest.main()
