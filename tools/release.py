#!/usr/bin/env python3
"""Build a manual, portable DeltaRelay release.

The installed release root and tarball directory are explicit arguments; this
tool has no default output locations. The installed tree contains::

    <out>/versions/<id>/bin/deltarelay         # native launcher
    <out>/versions/<id>/bin/deltarelay-python  # PyInstaller bundle
    <out>/versions/<id>/bin/deltarelay-engine  # Go engine
    <out>/versions/<id>/plugin/opencode-deltarelay/package.json
    <out>/versions/<id>/plugin/opencode-deltarelay/index.mjs
    <out>/current -> versions/<id>

and, unless ``--skip-dist`` is given, a portable tarball under ``--dist``::

    <dist>/deltarelay-<id>-linux-amd64.tar.gz

The launcher sanitizes inherited PyInstaller state before executing its sibling
one-file bundle. All release artifacts are self-contained: the dashboard is
embedded in the Go engine, the PyInstaller bundle carries the supervisor,
providers, OpenChamber launcher, and cross-built remote helpers, and the
OpenCode plugin ships in the release tree. Never write ``bin/`` and never run
this against a production checkout; only the dashboard build touches
``web/dist`` in this worktree so the Go embed can pick it up.

The PyInstaller environment is separate and pinned::

    uv venv .venv-release --no-config
    uv pip install --python .venv-release/bin/python --no-config \
        -r tools/release-requirements.txt
"""

from __future__ import annotations

import argparse
import io
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SOURCE = REPO_ROOT / 'integration' / 'opencode'
PLUGIN_RELEASE_DIR = Path('plugin') / 'opencode-deltarelay'
PLUGIN_FILES = ('package.json', 'index.mjs')
PLUGIN_MODE = 0o644
DEFAULT_KEEP = 3

REQUIRED_PAGES = (
    'index.html',
    'controls/index.html',
    'measurement/index.html',
    'sessions/index.html',
    'system/index.html',
)
REMOTE_ARCHES = ('amd64', 'arm64')
REMOTE_TARGETS = (
    ('deltarelay', './cmd/deltarelay'),
    ('deltarelay-install', './cmd/deltarelay-install'),
    ('deltarelay-recover', './cmd/deltarelay-recover'),
)
VERSION_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
FORBIDDEN_TARBALL_PARTS = {'deploy', 'cmd', 'web', 'src', 'node_modules', '__pycache__'}

README = """DeltaRelay portable release
===========================

Extract this archive anywhere and start the supervisor from the extracted
folder:

    bin/deltarelay start

bin/deltarelay is a native launcher; it executes bin/deltarelay-python, the
packaged supervisor/runtime. Always use bin/deltarelay so inherited PyInstaller
temporary paths are cleared first.

The first run creates configuration and state under the extracted folder
(config/deltarelay/ and state/). Open the dashboard and use its setup flow to
install the remote component. The OpenCode plugin is packaged under
plugin/opencode-deltarelay next to bin/.

Nothing else is required on this machine: no Python, Go, Node.js, source
checkout, or package manager. The remote side needs Linux with SSH access
only; Python is not required on the remote.

To keep several installations side by side, switch between them with an
explicit configuration file:

    bin/deltarelay start --config /path/to/supervisor.toml
"""


class ReleaseError(RuntimeError):
    """A build step failed with a message meant for the operator."""


def log(message: str = '') -> None:
    print(message, flush=True)


def step(number: int, total: int, title: str) -> None:
    log()
    log(f'==> [{number}/{total}] {title}')


def run(command, cwd=REPO_ROOT, env=None) -> None:
    rendered = ' '.join(str(part) for part in command)
    log(f'+ {rendered}')
    subprocess.run([str(part) for part in command], cwd=str(cwd),
                   env=env, check=True)


def command_version(command) -> str:
    try:
        result = subprocess.run([str(part) for part in command],
                                cwd=str(REPO_ROOT), capture_output=True,
                                text=True, check=False)
    except OSError:
        return '?'
    output = (result.stdout or result.stderr).strip()
    return output.splitlines()[0] if output else '?'


def git_short_commit() -> str:
    result = subprocess.run(['git', '-C', str(REPO_ROOT), 'rev-parse', '--short', 'HEAD'],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        raise ReleaseError(f'cannot determine the git commit in {REPO_ROOT}: '
                           f'{result.stderr.strip() or "git rev-parse failed"}')
    return result.stdout.strip()


def host_dist_arch() -> str:
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        return 'amd64'
    if machine in ('aarch64', 'arm64'):
        return 'arm64'
    raise ReleaseError(f'unsupported build host architecture: {machine}')


def sanitize_pyinstaller_environment() -> None:
    """Do not let a parent one-file bundle leak its temporary runtime paths."""
    for key in list(os.environ):
        if key.startswith('_PYI_') or key in ('_MEIPASS', '_MEIPASS2', 'PYTHONHOME', 'PYTHONPATH'):
            os.environ.pop(key, None)
    value = os.environ.get('LD_LIBRARY_PATH')
    if value:
        parts = [part for part in value.split(os.pathsep) if '_MEI' not in part]
        if parts:
            os.environ['LD_LIBRARY_PATH'] = os.pathsep.join(parts)
        else:
            os.environ.pop('LD_LIBRARY_PATH', None)


def build_environment(**overrides) -> dict:
    env = os.environ.copy()
    env.update({key: str(value) for key, value in overrides.items()})
    return env


def go_environment(**overrides) -> dict:
    return build_environment(
        GOPROXY='off',
        GOSUMDB='off',
        GOTOOLCHAIN='local',
        CGO_ENABLED='0',
        **overrides,
    )


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ReleaseError(f'{name} is required but was not found on PATH')
    return path


def ensure_dashboard_dependencies() -> None:
    root_modules = REPO_ROOT / 'node_modules'
    web_modules = REPO_ROOT / 'web' / 'node_modules'
    if root_modules.is_dir() and web_modules.is_dir():
        log(f'    dependencies present: {root_modules}, {web_modules}')
        return
    pnpm = require_tool('pnpm')
    log('    installing pinned dashboard dependencies (offline store)')
    run([pnpm, 'install', '--offline', '--frozen-lockfile', '--trust-lockfile'],
        cwd=REPO_ROOT)
    if not web_modules.is_dir():
        raise ReleaseError('pnpm install succeeded but web/node_modules is missing')


def build_dashboard() -> None:
    node = require_tool('node')
    env = build_environment(ASTRO_TELEMETRY_DISABLED='1')
    run([node, 'node_modules/astro/astro.js', 'build'],
        cwd=REPO_ROOT / 'web', env=env)
    missing = [page for page in REQUIRED_PAGES
               if not (REPO_ROOT / 'web' / 'dist' / page).is_file()]
    if missing:
        raise ReleaseError('dashboard build is missing required pages: '
                           + ', '.join(missing))


def verify_existing_dashboard() -> None:
    missing = [page for page in REQUIRED_PAGES
               if not (REPO_ROOT / 'web' / 'dist' / page).is_file()]
    if missing:
        raise ReleaseError('--skip-web requires an existing web/dist with all '
                           'pages; missing: ' + ', '.join(missing))


def build_engine(staging: Path) -> None:
    go = require_tool('go')
    bin_dir = staging / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    run([go, 'build', '-tags', 'embedassets', '-trimpath',
         '-o', str(bin_dir / 'deltarelay-engine'), './cmd/deltarelay'],
        cwd=REPO_ROOT, env=go_environment())


def build_launcher(staging: Path) -> None:
    go = require_tool('go')
    bin_dir = staging / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    run([go, 'build', '-trimpath', '-o', str(bin_dir / 'deltarelay'),
         './cmd/deltarelay-launch'],
        cwd=REPO_ROOT, env=go_environment())


def build_remote_helpers(staging: Path) -> None:
    go = require_tool('go')
    remote_dir = staging / 'remote'
    remote_dir.mkdir(parents=True, exist_ok=True)
    for arch in REMOTE_ARCHES:
        env = go_environment(GOOS='linux', GOARCH=arch)
        for name, package in REMOTE_TARGETS:
            run([go, 'build', '-trimpath', '-o',
                 str(remote_dir / f'{name}-linux-{arch}'), package],
                cwd=REPO_ROOT, env=env)


def pyinstaller_environment() -> Path:
    pyinstaller = REPO_ROOT / '.venv-release' / 'bin' / 'pyinstaller'
    if pyinstaller.is_file():
        return pyinstaller
    raise ReleaseError(
        'PyInstaller is missing from the isolated build environment.\n'
        'Set it up with:\n'
        '  uv venv .venv-release --no-config\n'
        '  uv pip install --python .venv-release/bin/python --no-config '
        '-r tools/release-requirements.txt')


def build_bundle(staging: Path) -> None:
    pyinstaller = pyinstaller_environment()
    bundle_dir = staging / 'bundle'
    work_dir = staging / 'pyinstaller'
    env = build_environment(
        DELTARELAY_REMOTE_DIR=str(staging / 'remote'),
        PYINSTALLER_CONFIG_DIR=str(staging / 'pyinstaller-cache'),
    )
    run([pyinstaller, '--clean', '--noconfirm',
         '--distpath', str(bundle_dir), '--workpath', str(work_dir),
         str(REPO_ROOT / 'tools' / 'deltarelay.spec')],
        cwd=REPO_ROOT, env=env)
    built = bundle_dir / 'deltarelay-python'
    if not built.is_file():
        raise ReleaseError(f'PyInstaller did not produce {built}')
    target = staging / 'bin' / 'deltarelay-python'
    shutil.move(str(built), str(target))
    target.chmod(0o700)


def build_plugin(staging: Path) -> None:
    target = staging / PLUGIN_RELEASE_DIR
    target.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_FILES:
        source = PLUGIN_SOURCE / name
        if not source.is_file():
            raise ReleaseError(f'missing OpenCode plugin file: {source}')
        destination = target / name
        shutil.copy2(source, destination)
        destination.chmod(PLUGIN_MODE)


def verify_installed_version(version_dir: Path) -> None:
    actual = sorted(str(path.relative_to(version_dir))
                    for path in version_dir.rglob('*') if path.is_file())
    expected = sorted([
        'bin/deltarelay',
        'bin/deltarelay-engine',
        'bin/deltarelay-python',
        *(str(PLUGIN_RELEASE_DIR / name) for name in PLUGIN_FILES),
    ])
    if actual != expected:
        raise ReleaseError(f'{version_dir} must contain only {expected}, '
                           f'found {actual}')


def install_version(staging: Path, out: Path, version_id: str, keep: int) -> Path:
    versions_dir = out / 'versions'
    version_dir = versions_dir / version_id
    if version_dir.is_symlink() or version_dir.is_file():
        version_dir.unlink()
    elif version_dir.is_dir():
        shutil.rmtree(version_dir)
    version_bin = version_dir / 'bin'
    version_bin.mkdir(parents=True, exist_ok=True)
    for name in ('deltarelay', 'deltarelay-python', 'deltarelay-engine'):
        source = staging / 'bin' / name
        if not source.is_file():
            raise ReleaseError(f'missing staged binary: {source}')
        target = version_bin / name
        shutil.copy2(source, target)
        target.chmod(0o700)
    version_plugin = version_dir / PLUGIN_RELEASE_DIR
    version_plugin.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_FILES:
        source = staging / PLUGIN_RELEASE_DIR / name
        if not source.is_file():
            raise ReleaseError(f'missing staged plugin file: {source}')
        target = version_plugin / name
        shutil.copy2(source, target)
        target.chmod(PLUGIN_MODE)
    verify_installed_version(version_dir)

    current = out / 'current'
    if current.exists() and not current.is_symlink():
        raise ReleaseError(f'{current} exists and is not a symlink; refusing to replace it')
    temporary = out / f'.current.{os.getpid()}.tmp'
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    temporary.symlink_to(Path('versions') / version_id)
    try:
        os.replace(temporary, current)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise ReleaseError(f'cannot switch {current}: {exc}') from exc

    prune_versions(versions_dir, version_dir, keep)
    return version_dir


def prune_versions(versions_dir: Path, current_version: Path, keep: int) -> None:
    candidates = []
    for path in versions_dir.iterdir():
        if path.is_symlink() or not path.is_dir() or path == current_version:
            continue
        candidates.append(path)
    candidates.sort(key=lambda path: (path.stat().st_mtime, path.name),
                    reverse=True)
    for old in candidates[max(keep - 1, 0):]:
        log(f'    pruning old version: {old.name}')
        shutil.rmtree(old)


def tarball_members(version_dir: Path):
    members = [
        ('deltarelay/bin/deltarelay', version_dir / 'bin' / 'deltarelay', 0o755),
        ('deltarelay/bin/deltarelay-python', version_dir / 'bin' / 'deltarelay-python', 0o755),
        ('deltarelay/bin/deltarelay-engine', version_dir / 'bin' / 'deltarelay-engine', 0o755),
    ]
    members.extend(
        (f'deltarelay/{PLUGIN_RELEASE_DIR.as_posix()}/{name}',
         version_dir / PLUGIN_RELEASE_DIR / name, PLUGIN_MODE)
        for name in PLUGIN_FILES
    )
    return tuple(members)


def write_dist(version_dir: Path, dist_dir: Path, version_id: str,
               build_epoch: int) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    arch = host_dist_arch()
    tarball = dist_dir / f'deltarelay-{version_id}-linux-{arch}.tar.gz'
    temporary = dist_dir / f'.{tarball.name}.{os.getpid()}.tmp'
    expected = ['deltarelay/README.txt']
    with tarfile.open(temporary, 'w:gz', format=tarfile.PAX_FORMAT) as archive:
        for arcname, source, mode in tarball_members(version_dir):
            info = archive.gettarinfo(str(source), arcname=arcname)
            info.mode = mode
            info.uid = info.gid = 0
            info.uname = info.gname = 'root'
            info.mtime = build_epoch
            with source.open('rb') as handle:
                archive.addfile(info, handle)
            expected.append(arcname)
        data = README.encode('utf-8')
        info = tarfile.TarInfo('deltarelay/README.txt')
        info.size = len(data)
        info.mode = 0o644
        info.uid = info.gid = 0
        info.uname = info.gname = 'root'
        info.mtime = build_epoch
        archive.addfile(info, io.BytesIO(data))
    expected.sort()
    verify_tarball(temporary, expected)
    os.replace(temporary, tarball)
    return tarball


def verify_tarball(tarball: Path, expected) -> None:
    try:
        with tarfile.open(tarball, 'r:gz') as archive:
            members = archive.getmembers()
            names = sorted(member.name for member in members)
            if names != sorted(expected):
                raise ReleaseError(f'{tarball} contains unexpected entries: {names}')
            for member in members:
                if not member.isfile():
                    raise ReleaseError(f'{tarball} contains a non-file entry: {member.name}')
                if member.name.endswith(('.py', '.sh')):
                    raise ReleaseError(f'{tarball} contains source code: {member.name}')
                if FORBIDDEN_TARBALL_PARTS & set(Path(member.name).parts):
                    raise ReleaseError(f'{tarball} contains a source tree: {member.name}')
    except (ReleaseError, OSError, tarfile.TarError) as exc:
        tarball.unlink(missing_ok=True)
        if isinstance(exc, ReleaseError):
            raise
        raise ReleaseError(f'cannot verify {tarball}: {exc}') from exc


def output_path(value):
    if not value or not value.strip():
        raise argparse.ArgumentTypeError('path must not be empty')
    return Path(value).expanduser()


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description='Build a manual DeltaRelay release (never touches bin/ or production).')
    parser.add_argument('--out', type=output_path, required=True,
                        help='explicit installed release root')
    parser.add_argument('--dist', type=output_path,
                        help='explicit portable tarball directory (required unless --skip-dist)')
    parser.add_argument('--keep', type=int, default=DEFAULT_KEEP,
                        help=f'versions to retain under <out>/versions (default: {DEFAULT_KEEP})')
    parser.add_argument('--skip-dist', action='store_true',
                        help='install the version but do not write the portable tarball')
    parser.add_argument('--skip-web', action='store_true',
                        help='reuse an existing web/dist instead of rebuilding the dashboard')
    parser.add_argument('--version-id',
                        help='override the UTC-timestamp + commit version id')
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error('--keep must be at least 1')
    if not args.skip_dist and args.dist is None:
        parser.error('--dist is required unless --skip-dist is used')
    args.out = args.out.resolve()
    args.dist = args.dist.resolve() if args.dist is not None else None
    if args.version_id and not VERSION_ID_PATTERN.match(args.version_id):
        parser.error('--version-id must be a safe path segment '
                     '(letters, digits, dot, underscore, dash)')
    bin_dir = (REPO_ROOT / 'bin').resolve()
    if args.out == bin_dir or bin_dir in args.out.parents:
        parser.error('--out must not be <repo>/bin')
    return args


def main(argv=None) -> int:
    sanitize_pyinstaller_environment()
    args = parse_args(sys.argv[1:] if argv is None else argv)
    started = time.monotonic()
    timestamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    commit = git_short_commit()
    build_id = f'{timestamp}-{commit}'
    version_id = args.version_id or build_id
    staging = args.out / '.build' / build_id
    total = 8 if args.skip_dist else 9

    log(f'DeltaRelay manual release {version_id}')
    log(f'  repository: {REPO_ROOT}')
    log(f'  staging:    {staging}')
    log(f'  host:       linux/{host_dist_arch()}, go {command_version(["go", "version"])}, '
        f'node {command_version(["node", "--version"])}')

    number = 0
    try:
        if staging.is_symlink() or staging.is_file():
            staging.unlink()
        elif staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)

        number += 1
        step(number, total, 'dashboard dependencies')
        if args.skip_web:
            log('    skipped (--skip-web)')
        else:
            ensure_dashboard_dependencies()

        number += 1
        step(number, total, 'dashboard assets')
        if args.skip_web:
            verify_existing_dashboard()
            log('    reused existing web/dist')
        else:
            build_dashboard()

        number += 1
        step(number, total, 'embedded Go engine')
        build_engine(staging)

        number += 1
        step(number, total, 'native release launcher')
        build_launcher(staging)

        number += 1
        step(number, total, 'remote helpers (linux/amd64, linux/arm64)')
        build_remote_helpers(staging)

        number += 1
        step(number, total, 'PyInstaller supervisor bundle')
        build_bundle(staging)

        number += 1
        step(number, total, 'OpenCode plugin')
        build_plugin(staging)

        number += 1
        step(number, total, f'install version {version_id}')
        version_dir = install_version(staging, args.out, version_id, args.keep)
        log(f'    current -> versions/{version_id}')

        tarball = None
        if not args.skip_dist:
            number += 1
            step(number, total, 'portable tarball')
            tarball = write_dist(version_dir, args.dist, version_id,
                                 int(time.time()))
    except (ReleaseError, subprocess.CalledProcessError, OSError) as exc:
        log()
        log(f'release failed: {exc}')
        log(f'incomplete build kept at: {staging}')
        return 1

    shutil.rmtree(staging, ignore_errors=True)
    try:
        (args.out / '.build').rmdir()
    except OSError:
        pass
    elapsed = time.monotonic() - started
    current = args.out / 'current'
    launcher = version_dir / 'bin' / 'deltarelay'
    bundle = version_dir / 'bin' / 'deltarelay-python'
    engine = version_dir / 'bin' / 'deltarelay-engine'
    log()
    log('release complete')
    log(f'  version:  {version_id}')
    log(f'  current:  {current} -> {os.readlink(current)}')
    log(f'  launcher: {launcher} ({launcher.stat().st_size / (1 << 20):.1f} MiB)')
    log(f'  bundle:   {bundle} ({bundle.stat().st_size / (1 << 20):.1f} MiB)')
    log(f'  engine:   {engine} ({engine.stat().st_size / (1 << 20):.1f} MiB)')
    log(f'  plugin:   {version_dir / PLUGIN_RELEASE_DIR}')
    if tarball is not None:
        log(f'  dist:     {tarball} ({tarball.stat().st_size / (1 << 20):.1f} MiB)')
    else:
        log('  dist:     skipped (--skip-dist)')
    log(f'  elapsed:  {elapsed:.1f}s')
    return 0


if __name__ == '__main__':
    sys.exit(main())
