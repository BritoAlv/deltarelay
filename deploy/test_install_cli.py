import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import install_cli
from remote_provider import ProviderError


PROJECT = Path(__file__).resolve().parents[1]


class InstallCliTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def install(self, **kwargs):
        kwargs.setdefault('python', sys.executable)
        return install_cli.install(PROJECT, bin_dir=self.root, **kwargs)

    def test_installs_managed_executable_launcher_that_runs_outside_checkout(self):
        target = self.install()
        self.assertEqual(target, self.root / 'deltarelay')
        contents = target.read_text()
        self.assertIn(install_cli.MARKER, contents)
        self.assertIn(str(PROJECT / 'deltarelay'), contents)
        self.assertIn(str(install_cli.resolve_python(sys.executable)), contents)
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        result = subprocess.run([str(target), '--help'], cwd=self.root, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('install-cli', result.stdout)

    def test_reinstall_updates_only_a_managed_launcher(self):
        target = self.install()
        first = target.read_text()
        self.install()
        self.assertEqual(target.read_text(), first)
        target.write_text('#!/bin/sh\necho user file\n')
        with self.assertRaisesRegex(ProviderError, '^cli_target_exists$'):
            self.install()
        self.assertEqual(target.read_text(), '#!/bin/sh\necho user file\n')
        self.install(force=True)
        self.assertIn(install_cli.MARKER, target.read_text())

    def test_custom_name_and_directory_with_spaces(self):
        directory = self.root / 'bin with spaces'
        target = install_cli.install(PROJECT, bin_dir=directory, name='deltarelay-cli', python=sys.executable)
        self.assertEqual(target, directory / 'deltarelay-cli')
        result = subprocess.run([str(target), '--help'], cwd=self.root, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('install-cli', result.stdout)

    def test_wrapper_quotes_a_checkout_with_spaces_and_preserves_arguments(self):
        project = self.root / 'checkout with spaces'
        project.mkdir()
        launcher = project / 'deltarelay'
        launcher.write_text('import sys\nprint("\\n".join(sys.argv[1:]))\n')
        launcher.chmod(0o755)
        target = install_cli.install(project, bin_dir=self.root / 'bin', python=sys.executable)
        result = subprocess.run([str(target), 'two words', '*'], cwd=self.root, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'two words\n*\n')

    def test_rejects_invalid_names_directories_and_interpreters(self):
        for name in ('', '.', '..', 'a/b', '-leading', 'x' * 65):
            with self.subTest(name=name), self.assertRaisesRegex(ProviderError, '^cli_name_invalid$'):
                self.install(name=name)
        file = self.root / 'not-a-directory'
        file.write_text('occupied')
        with self.assertRaisesRegex(ProviderError, '^cli_bin_dir_invalid$'):
            install_cli.install(PROJECT, bin_dir=file, python=sys.executable)
        with self.assertRaisesRegex(ProviderError, '^cli_python_invalid$'):
            self.install(python=self.root / 'missing-python')

    def test_frozen_install_points_at_the_stable_release_launcher(self):
        release = self.root / 'release'
        version_bin = release / 'versions/v1/bin'
        version_bin.mkdir(parents=True)
        launcher = version_bin / 'deltarelay'
        launcher.write_text('launcher')
        launcher.chmod(0o755)
        python_bundle = version_bin / 'deltarelay-python'
        python_bundle.write_text('bundle')
        python_bundle.chmod(0o755)
        (version_bin / 'deltarelay-engine').write_text('engine')
        (release / 'current').symlink_to(Path('versions/v1'))
        bin_dir = self.root / 'bin'
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(python_bundle)):
            target = install_cli.install(PROJECT, bin_dir=bin_dir)
            self.assertEqual(target, bin_dir / 'deltarelay')
            self.assertEqual(os.readlink(target), str(release / 'current/bin/deltarelay'))
            self.assertEqual(install_cli.uninstall(bin_dir=bin_dir), target)
            self.assertFalse(target.exists() or target.is_symlink())

    def test_uninstall_removes_only_the_managed_launcher(self):
        target = self.install()
        self.assertEqual(install_cli.uninstall(bin_dir=self.root), target)
        self.assertFalse(target.exists())
        self.assertIsNone(install_cli.uninstall(bin_dir=self.root))
        target.write_text('#!/bin/sh\necho user file\n')
        with self.assertRaisesRegex(ProviderError, '^cli_target_not_managed$'):
            install_cli.uninstall(bin_dir=self.root)
        self.assertTrue(target.exists())

    def test_symlinked_or_user_owned_entries_are_never_silently_replaced(self):
        user = self.root / 'user-file'
        user.write_text('#!/bin/sh\n')
        link = self.root / 'deltarelay'
        os.symlink(user, link)
        with self.assertRaisesRegex(ProviderError, '^cli_target_exists$'):
            self.install()
        self.assertTrue(link.is_symlink())
        self.assertEqual(user.read_text(), '#!/bin/sh\n')
        self.install(force=True)
        self.assertFalse(link.is_symlink())
        self.assertIn(install_cli.MARKER, link.read_text())

    def test_special_files_are_never_opened_or_replaced(self):
        target = self.root / 'deltarelay'
        os.mkfifo(target)
        for force in (False, True):
            with self.subTest(force=force), self.assertRaisesRegex(ProviderError, '^cli_target_exists$'):
                install_cli.install(PROJECT, bin_dir=self.root, python=sys.executable, force=force)
        self.assertTrue(stat.S_ISFIFO(target.lstat().st_mode))
