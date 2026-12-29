"""Tests for the manual release layout, allowlist, and portable tarball."""

import importlib.util
import io
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
BINARIES = ('deltarelay', 'deltarelay-python', 'deltarelay-engine')
PLUGIN_RELEASE_DIR = Path('plugin/opencode-deltarelay')
PLUGIN_FILES = ('package.json', 'index.mjs')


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
        plugin_dir = version / PLUGIN_RELEASE_DIR
        plugin_dir.mkdir(parents=True)
        for name in PLUGIN_FILES:
            (plugin_dir / name).write_text(name)
        return version

    def test_installed_version_requires_binaries_and_packaged_plugin(self):
        version = self.version_dir()
        release.verify_installed_version(version)

        (version / 'bin/deltarelay-python').unlink()
        with self.assertRaisesRegex(release.ReleaseError, 'must contain only'):
            release.verify_installed_version(version)
        (version / 'bin/deltarelay-python').write_bytes(b'deltarelay-python')
        (version / PLUGIN_RELEASE_DIR / 'package.json').unlink()
        with self.assertRaisesRegex(release.ReleaseError, 'must contain only'):
            release.verify_installed_version(version)

    def test_installed_version_rejects_extra_files(self):
        version = self.version_dir()
        (version / 'extra.txt').write_text('not a binary')
        with self.assertRaisesRegex(release.ReleaseError, 'must contain only'):
            release.verify_installed_version(version)

    def test_install_version_publishes_binaries_and_packaged_plugin(self):
        staging = self.root / 'staging'
        staging_bin = staging / 'bin'
        staging_bin.mkdir(parents=True)
        for name in BINARIES:
            (staging_bin / name).write_bytes(b'new ' + name.encode())
        staging_plugin = staging / PLUGIN_RELEASE_DIR
        staging_plugin.mkdir(parents=True)
        for name in PLUGIN_FILES:
            (staging_plugin / name).write_bytes(b'new ' + name.encode())
        version = release.install_version(staging, self.root / 'out',
                                          'test-version', keep=1)
        self.assertEqual(
            sorted(path.name for path in (version / 'bin').iterdir()), sorted(BINARIES))
        self.assertEqual(
            sorted(path.name for path in (version / PLUGIN_RELEASE_DIR).iterdir()),
            sorted(PLUGIN_FILES))
        self.assertEqual((self.root / 'out/current').resolve(), version.resolve())
        self.assertEqual((version / 'bin/deltarelay-python').read_bytes(),
                         b'new deltarelay-python')
        self.assertEqual((version / PLUGIN_RELEASE_DIR / 'index.mjs').read_bytes(),
                         b'new index.mjs')

    def test_build_plugin_copies_required_release_files(self):
        staging = self.root / 'staging'
        release.build_plugin(staging)
        for name in PLUGIN_FILES:
            target = staging / PLUGIN_RELEASE_DIR / name
            self.assertEqual(target.read_bytes(), (REPO_ROOT / 'integration/opencode' / name).read_bytes())
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_build_plugin_rejects_missing_source_file(self):
        source = self.root / 'plugin-source'
        source.mkdir()
        (source / 'package.json').write_text('{}')
        with patch.object(release, 'PLUGIN_SOURCE', source):
            with self.assertRaisesRegex(release.ReleaseError, 'missing OpenCode plugin file'):
                release.build_plugin(self.root / 'staging')

    def test_portable_tarball_contains_binaries_plugin_and_engine(self):
        version = self.version_dir()
        tarball = release.write_dist(version, self.root / 'dist', 'test-version', 1700000000)
        self.assertEqual(tarball.name, f'deltarelay-test-version-linux-{release.host_dist_arch()}.tar.gz')
        with tarfile.open(tarball, 'r:gz') as archive:
            members = archive.getmembers()
            names = sorted(member.name for member in members)
            self.assertEqual(names, sorted([
                'deltarelay/README.txt',
                'deltarelay/bin/deltarelay',
                'deltarelay/bin/deltarelay-engine',
                'deltarelay/bin/deltarelay-python',
                'deltarelay/plugin/opencode-deltarelay/index.mjs',
                'deltarelay/plugin/opencode-deltarelay/package.json',
            ]))
            for name in names:
                member = archive.getmember(name)
                self.assertTrue(member.isfile())
                self.assertEqual((member.uid, member.gid), (0, 0))
                self.assertEqual(member.mtime, 1700000000)
                if name == 'deltarelay/README.txt':
                    self.assertEqual(member.mode, 0o644)
                elif name.startswith('deltarelay/plugin/'):
                    self.assertEqual(member.mode, 0o644)
                else:
                    self.assertEqual(member.mode, 0o755)
            readme = archive.extractfile('deltarelay/README.txt').read().decode()
        self.assertIn('bin/deltarelay start', readme)
        self.assertIn('bin/deltarelay-python', readme)
        self.assertIn('plugin/opencode-deltarelay', readme)
        self.assertNotIn('~/.local/bin/deltarelay', readme)

    def test_parse_args_requires_explicit_output_paths(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            release.parse_args([])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            release.parse_args(['--out', str(self.root / 'release')])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            release.parse_args(['--out', ''])
        args = release.parse_args(['--out', str(self.root / 'release'), '--dist',
                                   str(self.root / 'dist')])
        self.assertEqual(args.out, (self.root / 'release').resolve())
        self.assertEqual(args.dist, (self.root / 'dist').resolve())
        local = release.parse_args(['--out', str(self.root / 'release'), '--skip-dist'])
        self.assertIsNone(local.dist)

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
