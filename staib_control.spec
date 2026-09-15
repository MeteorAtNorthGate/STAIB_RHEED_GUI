# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['staib_control.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('lib/x64/USB3000.dll', 'lib/x64'),
        ('config.ini', '.'),
        ('staib_controller.ico', '.'),
    ],
    hiddenimports=['PySide6'],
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
    [],
    exclude_binaries=True,
    name='staib_control',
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
    icon=['staib_controller.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='staib_control',
)
