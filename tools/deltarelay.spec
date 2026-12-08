# -*- mode: python ; coding: utf-8 -*-
"""One-file DeltaRelay bundle: CLI, supervisor, providers, OpenChamber launcher.

Build from the repository root with an isolated environment:

    uv venv .venv-release
    uv pip install --python .venv-release/bin/python --no-config -r tools/release-requirements.txt
    .venv-release/bin/pyinstaller --clean --noconfirm \
        --distpath .runtime/release/dist --workpath .runtime/release/build \
        tools/deltarelay.spec

The resulting ``.runtime/release/dist/deltarelay`` executable needs no
checkout, Python interpreter, or web sources at runtime. The Go engine is
built separately (``go build -tags embedassets``).
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent
DEPLOY = ROOT / 'deploy'
sys.path.insert(0, str(DEPLOY))

hiddenimports = collect_submodules('supervision') + collect_submodules('providers')
hiddenimports = [name for name in hiddenimports
                 if '.test_' not in name and not name.startswith('test_')]

datas = [(str(DEPLOY / 'openchamber' / 'start-openchamber.sh'), 'openchamber')]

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
    name='deltarelay',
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
