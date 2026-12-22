# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules
import os

hiddenimports = []
hiddenimports += collect_submodules('src')
hiddenimports += collect_submodules('gui')
hiddenimports += [
    'charset_normalizer',
    'httpx',
    'httpcore',
    'anyio',
    'certifi',
    'idna',
    'h11',
]

if not os.path.isfile(os.path.join('dist', 'mc-lang-packer.exe')):
    raise SystemExit(
        'dist/mc-lang-packer.exe is missing: build the one-file CLI before the '
        'single-file GUI (py -m PyInstaller --noconfirm --clean mc-lang-packer.spec).'
    )


a = Analysis(
    ['main_gui.py'],
    pathex=[],
    binaries=[],
    # --add-data equivalents: read-only config template + the one-file CLI EXE
    # copied verbatim into _MEIPASS (not --add-binary; no PE dependency scan),
    # plus the application icon used by QApplication/QMainWindow at runtime.
    datas=[
        ('config.example.json', '.'),
        ('dist/mc-lang-packer.exe', '.'),
        ('assets/app.ico', 'assets'),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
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
    name='Taffy Minecraft Lang',
    icon=r"assets/app.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
