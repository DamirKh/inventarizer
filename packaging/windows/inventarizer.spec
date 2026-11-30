# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Windows GUI bundle."""

import os

try:
    _spec_dir = SPECPATH  # noqa: F821 - supplied by PyInstaller
except NameError:
    _spec_dir = os.path.dirname(os.path.abspath(__file__))

_root = os.path.abspath(os.path.join(_spec_dir, "..", ".."))

a = Analysis(
    [os.path.join(_spec_dir, "inventarizer.py")],
    pathex=[os.path.join(_root, "src")],
    binaries=[],
    datas=[
        (os.path.join(_root, "src", "irt", "db", "schema.sql"), "irt/db"),
    ],
    hiddenimports=[
        "irt.scan.cip",
        "irt.scan.probe",
        "irt.scan.tree",
        "pycomm3",
    ],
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
    name="Inventarizer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Inventarizer",
)
