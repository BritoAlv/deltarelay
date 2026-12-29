# -*- mode: python ; coding: utf-8 -*-
"""One-file DeltaRelay bundle: CLI, supervisor, providers, OpenChamber launcher.

Build through ``tools/release.py``, which cross-builds the remote helpers and
points ``DELTARELAY_REMOTE_DIR`` at them::

    make release-deps
    python3 tools/release.py --out /path/to/.release --dist /path/to/dist

Manual build from the repository root with an isolated environment:

    uv venv .venv-release
    uv pip install --python .venv-release/bin/python --no-config -r tools/release-requirements.txt
    .venv-release/bin/pyinstaller --clean --noconfirm \
        --distpath .runtime/release/dist --workpath .runtime/release/build \
        tools/deltarelay.spec

The spec embeds ``configs/upstreams.json`` and the six cross-built remote
binaries under ``release_data/``. The resulting ``deltarelay-python`` executable
needs no checkout, Python interpreter, or web sources at runtime. The native
``deltarelay`` launcher and Go engine are built separately; always invoke the
launcher so inherited PyInstaller state is cleared first.
"""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent
DEPLOY = ROOT / 'deploy'
sys.path.insert(0, str(DEPLOY))

REMOTE_BINARIES = (
    'deltarelay-linux-amd64',
    'deltarelay-linux-arm64',
    'deltarelay-install-linux-amd64',
    'deltarelay-install-linux-arm64',
    'deltarelay-recover-linux-amd64',
    'deltarelay-recover-linux-arm64',
)
remote_dir = os.environ.get('DELTARELAY_REMOTE_DIR')
if not remote_dir or not Path(remote_dir).is_dir():
    raise SystemExit(
        'DELTARELAY_REMOTE_DIR must point at the directory holding the '
        'cross-built remote binaries (tools/release.py sets it)')
REMOTE = Path(remote_dir).resolve()
missing_remote = [name for name in REMOTE_BINARIES if not (REMOTE / name).is_file()]
if missing_remote:
    raise SystemExit(
        'DELTARELAY_REMOTE_DIR is missing: ' + ', '.join(missing_remote))

upstreams = ROOT / 'configs/upstreams.json'
if not upstreams.is_file():
    raise SystemExit(f'missing upstream configuration: {upstreams}')

hiddenimports = collect_submodules('supervision') + collect_submodules('providers')
hiddenimports = [name for name in hiddenimports
                 if '.test_' not in name and not name.startswith('test_')]

datas = [
    (str(DEPLOY / 'openchamber' / 'start-openchamber.sh'), 'openchamber'),
    (str(DEPLOY / 'openchamber' / 'register_bridge.py'), 'openchamber'),
    (str(upstreams), 'release_data/configs'),
]
datas += [(str(REMOTE / name), 'release_data/remote') for name in REMOTE_BINARIES]

a = Analysis(
    [str(DEPLOY / 'bundle.py')],
    pathex=[str(DEPLOY), str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['test', 'tests', 'pytest'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='deltarelay-python',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
