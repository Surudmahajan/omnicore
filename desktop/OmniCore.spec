# -*- mode: python ; coding: utf-8 -*-
"""
OmniCore Desktop App — PyInstaller Spec
Packages the standalone Windows desktop app with custom icon while explicitly
excluding developer .env files, local databases, caches, and test suites.
"""
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).parent

datas = [
    (str(ROOT / "static"), "static"),
    (str(ROOT / "alembic.ini"), "."),
    (str(ROOT / "alembic"), "alembic"),
    (str(ROOT / "desktop" / "omnicore.ico"), "desktop"),
]
datas += collect_data_files("trafilatura")
datas += collect_data_files("htmldate")
datas += collect_data_files("courlan")
datas += collect_data_files("dateparser")

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.lifespan.on",
    "argon2",
    "bs4",
    "lxml",
    "lxml.etree",
    "lxml.html",
    "trafilatura",
    "htmldate",
    "courlan",
    "dateparser",
    "pyarrow.parquet",
    "pandas",
    "sqlite3",
    "connectors",
    "healthcare_connectors",
    "electronics_connectors",
    "economics_connectors",
    "sports_connectors",
    "phase3_connectors",
    "ai_router",
    "admin",
    "billing",
    "desktop_bridge",
    "firebase_auth",
    "url_extractor",
    "mcp_server",
    "storage",
]

a = Analysis(
    [str(ROOT / "desktop_app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tests"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OmniCore",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=str(ROOT / "desktop" / "omnicore.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="OmniCore",
)
