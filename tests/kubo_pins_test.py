"""Every Kubo version pin tracked in this repo must name the same release.

The opt-in IPFS manager (deploy/ipfs-manager.py, ipfs/kubo image) and the
reference node tooling (deploy/ipfs-reference/runtime, a kubo-vX.Y.Z binary
path plus a `version` assertion) each pin Kubo on their own. Nothing tied them
together, so bumping one left the others behind with every lane green.
scripts/ci/check-kubo-pins.sh fails when they disagree or when a pin it expects
has vanished. This suite runs it against the real tree (which is how the
required `validate` lane reaches it) and against throwaway copies to prove both
failure modes fire. bash missing fails the test: a skip must not read as a pass.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/ci/check-kubo-pins.sh'
PINNED = (
    'deploy/ipfs-manager.py',
    'deploy/IPFS-MANAGER.md',
    'docker-compose.ipfs-reference.yml',
    'deploy/ipfs-reference/runtime/README.md',
    'deploy/ipfs-reference/runtime/init-node.py',
    'deploy/ipfs-reference/runtime/network-mode.py',
    'deploy/ipfs-reference/runtime/vidra-reference-node.service',
)


def run(root):
    if shutil.which('bash') is None:
        raise AssertionError('bash is required to run check-kubo-pins.sh')
    return subprocess.run(['bash', str(SCRIPT), str(root)], capture_output=True, text=True, timeout=60)


class KuboPinTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in PINNED:
            dst = self.root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, dst)

    def edit(self, rel, old, new):
        path = self.root / rel
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1))

    def test_real_tree_pins_agree(self):
        p = run(ROOT)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r'OK: \d+ Kubo pins in \d+ files agree on \d+\.\d+\.\d+')

    def test_equal_pins_pass(self):
        p = run(self.root)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_differing_pin_fails_and_names_both_files(self):
        self.edit('deploy/ipfs-manager.py', "ipfs/kubo:v0.43.2", "ipfs/kubo:v0.43.3")
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('deploy/ipfs-manager.py', p.stderr)
        self.assertIn('0.43.3', p.stderr)
        self.assertIn('deploy/ipfs-reference/runtime/network-mode.py', p.stderr)
        self.assertIn('0.43.2', p.stderr)

    def test_one_of_several_occurrences_in_a_file_differing_fails(self):
        # init-node.py carries the binary path AND the `ipfs version` assertion;
        # bumping only the path must not pass on the strength of the other line.
        self.edit('deploy/ipfs-reference/runtime/init-node.py', 'kubo-v0.43.2', 'kubo-v0.44.0')
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('init-node.py', p.stderr)

    def test_missing_pin_fails(self):
        # Rewording the pin away (here, a floating tag) must not read as a pass.
        self.edit('deploy/ipfs-manager.py', "ipfs/kubo:v0.43.2", "ipfs/kubo:latest")
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('deploy/ipfs-manager.py', p.stderr)

    def test_reference_profile_image_without_digest_fails(self):
        # The Compose profile pins by digest; a tag-only image is a vanished pin.
        self.edit('docker-compose.ipfs-reference.yml', 'v0.43.2@sha256:', 'v0.43.2 # sha256:')
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('docker-compose.ipfs-reference.yml', p.stderr)

    def test_reference_profile_digest_not_recorded_for_its_version_fails(self):
        # A different image under the same tag: the digest must be the one
        # recorded for 0.43.2.
        self.edit('docker-compose.ipfs-reference.yml', '@sha256:31b9', '@sha256:0000')
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('tag and the digest name different images', p.stderr)

    def test_bumping_every_tag_but_not_the_digest_fails(self):
        # All versions agree on 0.43.3, but the overlay still carries the
        # 0.43.2 digest and no digest is recorded for 0.43.3.
        for rel in PINNED:
            path = self.root / rel
            path.write_text(path.read_text().replace('0.43.2', '0.43.3'))
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('no digest is recorded for that version', p.stderr)

    def test_missing_file_fails(self):
        (self.root / 'deploy/ipfs-reference/runtime/vidra-reference-node.service').unlink()
        p = run(self.root)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('vidra-reference-node.service', p.stderr)


if __name__ == '__main__':
    unittest.main()
