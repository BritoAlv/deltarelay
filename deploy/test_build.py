import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from supervision import build


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)

    @patch.object(build.subprocess, 'run')
    @patch.object(build.shutil, 'which', return_value='/local/tool')
    @patch('builtins.print')
    def test_missing_builds_use_offline_tools_and_atomic_binary(self, output, which, run):
        source = self.project / 'internal/example.go'
        source.parent.mkdir()
        source.write_text('package example')

        def compile(command, **kwargs):
            if command[0] == 'go':
                self.assertEqual(kwargs['env']['GOPROXY'], 'off')
                self.assertEqual(kwargs['env']['GOTOOLCHAIN'], 'local')
                Path(command[command.index('-o') + 1]).write_text('new binary')
            elif command == ['pnpm', 'build']:
                assets = self.project / 'web/dist'
                assets.mkdir(parents=True)
                (assets / 'index.html').write_text('<title>DeltaRelay</title>')
            else:
                self.assertEqual(command, ['pnpm', 'install', '--offline', '--frozen-lockfile', '--trust-lockfile'])

        run.side_effect = compile
        binary, assets = build.prepare_build(self.project)
        self.assertEqual(binary.read_text(), 'new binary')
        self.assertTrue(os.access(binary, os.X_OK))
        self.assertTrue((assets / 'index.html').is_file())
        self.assertEqual(run.call_count, 3)
        build.prepare_build(self.project)
        self.assertEqual(run.call_count, 3, 'current build was unnecessarily rebuilt')
        os.utime(source, ns=(binary.stat().st_mtime_ns + 1, binary.stat().st_mtime_ns + 1))
        build.prepare_build(self.project)
        self.assertEqual(run.call_count, 4, 'changed Go source did not rebuild the binary')

    @patch.object(build.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['go', 'build']))
    @patch.object(build.shutil, 'which', return_value='/local/tool')
    @patch('builtins.print')
    def test_failed_build_preserves_existing_binary(self, output, which, run):
        binary = self.project / 'bin/deltarelay'
        binary.parent.mkdir()
        binary.write_text('original binary')
        binary.chmod(0o700)
        source = self.project / 'go.mod'
        source.write_text('module example')
        os.utime(source, ns=(binary.stat().st_mtime_ns + 1, binary.stat().st_mtime_ns + 1))
        with self.assertRaises(subprocess.CalledProcessError):
            build.prepare_build(self.project)
        self.assertEqual(binary.read_text(), 'original binary')
        self.assertEqual(list(binary.parent.glob('.dashboard-build-*')), [])

    @patch.object(build.subprocess, 'run')
    @patch.object(build.shutil, 'which', return_value=None)
    def test_headless_start_needs_no_web_assets_or_pnpm(self, which, run):
        binary = self.project / 'bin/deltarelay'
        binary.parent.mkdir()
        binary.write_text('current binary')
        binary.chmod(0o700)
        self.assertEqual(build.prepare_build(self.project, dashboard=False)[0], binary)
        which.assert_not_called()
        run.assert_not_called()
        self.assertFalse((self.project / 'web/dist').exists())

    def test_symlinked_binary_is_never_replaced(self):
        target = self.project / 'target'
        target.write_text('keep')
        (self.project / 'bin').mkdir()
        (self.project / 'bin/deltarelay').symlink_to(target)
        with self.assertRaises(build.RecoveryError):
            build.prepare_build(self.project)
        self.assertEqual(target.read_text(), 'keep')

    @patch.object(build.subprocess, 'run')
    @patch.object(build.shutil, 'which', return_value='/local/tool')
    @patch('builtins.print')
    def test_dashboard_source_and_public_asset_changes_rebuild_stale_bundle(self, output, which, run):
        binary = self.project / 'bin/deltarelay'
        binary.parent.mkdir()
        binary.write_text('current binary')
        binary.chmod(0o700)
        index = self.project / 'web/dist/index.html'
        index.parent.mkdir(parents=True)
        index.write_text('<title>Current bundle</title>')

        def compile(command, **kwargs):
            self.assertEqual(kwargs['cwd'], self.project)
            if command == ['pnpm', 'build']:
                index.write_text('<title>Rebuilt bundle</title>')
            else:
                self.assertEqual(command, ['pnpm', 'install', '--offline', '--frozen-lockfile', '--trust-lockfile'])

        run.side_effect = compile
        build.prepare_build(self.project)
        run.assert_not_called()
        for name in ('src/lib/system.ts', 'src/pages/controls.astro', 'src/styles/global.css', 'public/icon.svg'):
            with self.subTest(source=name):
                source = self.project / 'web' / name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text('changed dashboard source')
                # Explicit timestamps avoid depending on filesystem clock resolution.
                before = index.stat().st_mtime_ns - 1
                for path in (self.project / 'web').rglob('*'):
                    if path.is_file() and path != index:
                        os.utime(path, ns=(before, before))
                changed = index.stat().st_mtime_ns + 1
                os.utime(source, ns=(changed, changed))
                run.reset_mock()
                build.prepare_build(self.project)
                self.assertEqual(run.call_count, 2, 'changed dashboard source did not rebuild the bundle')
                self.assertEqual(index.read_text(), '<title>Rebuilt bundle</title>')
