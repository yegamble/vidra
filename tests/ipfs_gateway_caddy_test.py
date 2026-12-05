"""The same-origin /ipfs/* gateway ships closed and, when opened, stays trustless.

Static checks only: CI's `caddy validate` mounts deploy/Caddyfile alone, so the
snippets are never adapted there. These assertions pin the 2026-12-05 gateway
ruling (spec section 0.4) to the text an operator actually mounts.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
CADDYFILE = (ROOT / 'deploy/Caddyfile').read_text()
OFF = (ROOT / 'deploy/Caddyfile.ipfs-gateway.off').read_text()
ON = (ROOT / 'deploy/Caddyfile.ipfs-gateway.on').read_text()
PROD = (ROOT / 'docker-compose.prod.yml').read_text()


def code(text):
    """Directive lines only: comments cannot satisfy or break an assertion."""
    return '\n'.join(l.split('#', 1)[0].rstrip() for l in text.splitlines()
                     if l.split('#', 1)[0].strip())


class GatewayDefaultClosed(unittest.TestCase):
    def test_off_snippet_answers_404_and_proxies_nothing(self):
        body = code(OFF)
        self.assertRegex(body, r'handle /ipfs/\* \{\s*respond 404\s*\}')
        self.assertNotIn('reverse_proxy', body)

    def test_compose_always_mounts_the_off_snippet_read_only(self):
        self.assertIn('- ./deploy/Caddyfile.ipfs-gateway.off:/etc/caddy/ipfs-reference.caddy:ro',
                      code(PROD))

    def test_site_imports_snippet_before_any_route_and_falls_back_to_404(self):
        body = code(CADDYFILE)
        site = body.split('example.com {', 1)[1]
        # A glob import: a literal path that is not mounted (CI's validate, an
        # older render) fails to adapt; a glob that matches nothing is a warning.
        imp = site.index('import /etc/caddy/ipfs-reference*.caddy')
        self.assertLess(imp, site.index('handle /metrics'))
        fallback = site.index('handle /ipfs/* {\n\t\trespond 404')
        self.assertLess(imp, fallback)

    def test_ipns_and_routing_are_denied_in_the_site_itself(self):
        body = code(CADDYFILE)
        self.assertRegex(body, r'@ipfs_never path /ipns/\* /routing/v1/\*')
        self.assertRegex(body, r'handle @ipfs_never \{\s*respond 404\s*\}')
        # Kubo's own RPC (/api/v0) cannot be reached through /api/*: that path
        # belongs to vidra-core, and only /ipfs/* is ever proxied to Kubo.
        self.assertEqual(re.findall(r'reverse_proxy (ipfs\S*)', body), [])


class GatewayWhenOn(unittest.TestCase):
    body = code(ON)

    def test_only_get_and_head(self):
        self.assertIn('@ipfs_method not method GET HEAD', self.body)
        self.assertRegex(self.body, r'handle @ipfs_method \{[^}]*respond 405')

    def test_only_raw_or_car(self):
        for needle in ('header Accept *application/vnd.ipld.raw*',
                       'header Accept *application/vnd.ipld.car*',
                       'not query format=raw format=car'):
            self.assertIn(needle, self.body)
        self.assertRegex(self.body, r'handle @ipfs_unverifiable \{\s*respond 406')
        self.assertRegex(self.body, r'handle @ipfs_other_format \{\s*respond 406')

    def test_response_headers_are_overwritten_not_defaulted(self):
        hdr = re.search(r'header \{([^}]*)\}', self.body).group(1)
        # `defer` applies them as the response is written, AFTER reverse_proxy
        # copied Kubo's `public, max-age=29030400, immutable` — without it the
        # upstream value would be added alongside ours.
        self.assertIn('defer', hdr)
        self.assertIn('Cache-Control "private, no-store"', hdr)
        self.assertIn('X-Content-Type-Options nosniff', hdr)
        self.assertIn('-Set-Cookie', hdr)

    def test_repeated_format_is_collapsed_before_it_is_checked(self):
        # The query matcher passes if ANY value matches; Kubo reads one. The
        # rewrite to ONE value must come before the raw/CAR checks.
        rewrite = self.body.index('uri @ipfs_has_format query format {query.format}')
        self.assertIn('@ipfs_has_format query format=*', self.body)
        self.assertLess(rewrite, self.body.index('handle @ipfs_other_format'))
        self.assertLess(rewrite, self.body.index('handle @ipfs_unverifiable'))

    def test_site_credentials_never_reach_the_node(self):
        proxy = re.search(r'reverse_proxy \S+ \{([^}]*)\}', self.body).group(1)
        self.assertIn('header_up -Cookie', proxy)
        self.assertIn('header_up -Authorization', proxy)

    def test_proxies_only_the_reference_gateway_and_never_compresses(self):
        self.assertEqual(re.findall(r'reverse_proxy (\S+)', self.body), ['ipfs-reference-kubo:8080'])
        self.assertNotIn('encode', self.body)
        self.assertRegex(self.body, r'^handle /ipfs/\* \{', 'everything lives under /ipfs/*')


if __name__ == '__main__':
    unittest.main()
