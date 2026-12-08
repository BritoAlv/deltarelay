"""Tests for the manual release layout, allowlist, and portable tarball."""

import importlib.util
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
BINARIES = ('deltarelay', 'deltarelay-python', 'deltarelay-engine')


def load_release_tool():
    spec = importlib.util.spec_from_file_location(
        'deltarelay_release_tool', REPO_ROOT / 'tools/release.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release = load_release_tool()


class ReleaseToolTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def version_dir(self):
        version = self.root / 'release/versions/test-version'
        binary_dir = version / 'bin'
        binary_dir.mkdir(parents=True)
        for name in BINARIES:
            path = binary_dir / name
            path.write_bytes(name.encode())
            path.chmod(0o700)
        return version

    def test_installed_version_requires_launcher_python_bundle_and_engine(self):
        version = self.version_dir()
        release.verify_installed_version(version)

        (version / 'bin/deltarelay-python').unlink()
        with self.assertRaisesRegex(release.ReleaseError, 'must contain only'):
            release.verify_installed_version(version)

    def test_installed_version_rejects_extra_files(self):
        version = self.version_dir()
        (version / 'extra.txt').write_text('not a binary')
        with self.assertRaisesRegex(release.ReleaseError, 'must contain only'):
            release.verify_installed_version(version)

    def test_install_version_publishes_the_three_binary_layout(self):
        staging_bin = self.root / 'staging/bin'
        staging_bin.mkdir(parents=True)
        for name in BINARIES:
            (staging_bin / name).write_bytes(b'new ' + name.encode())
        version = release.install_version(self.root / 'staging', self.root / 'out',
                                          'test-version', keep=1)
        self.assertEqual(
            sorted(path.name for path in (version / 'bin').iterdir()), sorted(BINARIES))
        self.assertEqual((self.root / 'out/current').resolve(), version.resolve())
        self.assertEqual((version / 'bin/deltarelay-python').read_bytes(),
                         b'new deltarelay-python')

    def test_portable_tarball_contains_launcher_python_bundle_and_engine(self):
        version = self.version_dir()
        tarball = release.write_dist(version, self.root / 'dist', 'test-version', 1700000000)
        self.assertEqual(tarball.name, f'deltarelay-test-version-linux-{release.host_dist_arch()}.tar.gz')
        with tarfile.open(tarball, 'r:gz') as archive:
            members = archive.getmembers()
            names = sorted(member.name for member in members)
            self.assertEqual(names, [
                'deltarelay/README.txt',
                'deltarelay/bin/deltarelay',
                'deltarelay/bin/deltarelay-engine',
                'deltarelay/bin/deltarelay-python',
            ])
            for name in names:
                member = archive.getmember(name)
                self.assertTrue(member.isfile())
                self.assertEqual((member.uid, member.gid), (0, 0))
                self.assertEqual(member.mtime, 1700000000)
                if name != 'deltarelay/README.txt':
                    self.assertEqual(member.mode, 0o755)
            readme = archive.extractfile('deltarelay/README.txt').read().decode()
        self.assertIn('bin/deltarelay start', readme)
        self.assertIn('bin/deltarelay-python', readme)
        self.assertNotIn('~/.local/bin/deltarelay', readme)

    def test_tarball_verifier_rejects_unexpected_source_entries(self):
        tarball = self.root / 'bad.tar.gz'
        with tarfile.open(tarball, 'w:gz') as archive:
            data = b'print("unsafe")\n'
            info = tarfile.TarInfo('deltarelay/deploy/bundle.py')
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        with self.assertRaisesRegex(release.ReleaseError, 'contains source code'):
            release.verify_tarball(tarball, ['deltarelay/deploy/bundle.py'])
        self.assertFalse(tarball.exists())


if __name__ == '__main__':
    unittest.main()
