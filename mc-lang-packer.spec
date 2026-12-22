# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = []
hiddenimports += collect_submodules('src')
# CLI has no gui imports (checked via AST import-chain inspection).  Exclude
# GUI runtimes explicitly so no accidental dependency can inflate the ~14MB CLI.
excludes = ['PySide6', 'PyQt5', 'PyQt6', 'PySide2', 'shiboken6', 'gui']


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[('config.example.json', '.')],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='mc-lang-packer',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
