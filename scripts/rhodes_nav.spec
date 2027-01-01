# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec for RHODES NAV (Windows x64)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all

ROOT_DIR = Path(SPECPATH).resolve().parent
SRC_DIR = ROOT_DIR / "src"
import sys
sys.path.insert(0, str(SRC_DIR))
from ets2_greenlight.update_release import TAG

ma_datas, ma_binaries, ma_hidden = collect_all("miniaudio")
cffi_datas, cffi_binaries, cffi_hidden = collect_all("cffi")

hiddenimports = sorted(
    set(
        ma_hidden
        + cffi_hidden
        + [
            "miniaudio",
            "_miniaudio",
            "cffi",
            "_cffi_backend",
            "pycparser",
            "sqlite3",
            "tkinter",
            "tkinter.ttk",
            "tkinter.filedialog",
            "tkinter.messagebox",
            "tkinter.simpledialog",
        ]
    )
)

excludes = [
    "pytest",
    "unittest",
    "numpy",
    "scipy",
    "matplotlib",
    "PIL",
    "pandas",
    "IPython",
    "jupyter",
    "notebook",
    "setuptools",
    "pip",
    "wheel",
    "distutils",
    "pydoc",
    "doctest",
    "lib2to3",
    "xmlrpc",
]

a = Analysis(
    [str(ROOT_DIR / "scripts" / "rhodes_nav_entry.py")],
    pathex=[str(SRC_DIR)],
    binaries=ma_binaries + cffi_binaries,
    datas=ma_datas + cffi_datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="RHODES_NAV",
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
    name=f"RHODES_NAV_{TAG}_win64",
)
