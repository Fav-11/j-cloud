# -*- mode: python ; coding: utf-8 -*-
#
# JCloudServer.spec — PyInstaller spec for the J-Cloud laptop server.
#
# This spec is checked in so the frozen build is reproducible without the
# scratch directory used during Phase A validation.
#
# Build with:
#     pyinstaller JCloudServer.spec
#
# The resulting JCloudServer.exe will be in dist/JCloudServer/.
#
# The spec assumes it is run from the project root directory (where this
# spec file lives). It bundles:
#   - server.py (entry point)
#   - relay_client.py (required by server.py)
#   - cloudflared.exe (bundled binary for Quick Tunnel, resolved at runtime
#     via APP_DIR so the frozen app finds it without PATH)

import os
import sys

# The spec is executed with the project root as CWD when run via
# `pyinstaller JCloudServer.spec` from the project root.
PROJECT_ROOT = os.getcwd()

# Entry point and its direct dependency
ENTRY_SCRIPT = os.path.join(PROJECT_ROOT, "server.py")
RELAY_CLIENT = os.path.join(PROJECT_ROOT, "relay_client.py")

# cloudflared.exe lives next to server.py in the repo
CLOUDFLARED_BINARY = os.path.join(PROJECT_ROOT, "cloudflared.exe")

a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[PROJECT_ROOT],
    binaries=[
        # Bundle cloudflared.exe so the frozen app can start Quick Tunnels
        # without relying on system PATH. At runtime, server.py resolves the
        # binary path via APP_DIR (sys.executable's directory when frozen).
        (CLOUDFLARED_BINARY, "."),
    ],
    datas=[
        # relay_client.py is imported by server.py; include it as a data file
        # so the frozen bundle can import it. PyInstaller's module collector
        # would also pick it up, but listing it explicitly makes the dependency
        # visible in the spec.
        (RELAY_CLIENT, "."),
    ],
    hiddenimports=[
        # Explicitly include modules that PyInstaller's static analysis may miss:
        # - pystray._win32: platform-specific backend, not imported at top level
        # - python_multipart: runtime name differs from package name
        # - uvicorn.protocols.*: dynamically loaded protocol implementations
        # - watchfiles.main: used by uvicorn[standard] for reload (not in freeze)
        "pystray._win32",
        "psutil",
        "python_multipart",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.http.httptools_impl",
        "uvicorn.protocols.websockets.wsproto_impl",
        "uvicorn.protocols.websockets.websockets_impl",
        "watchfiles.main",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Exclude packages only needed by the hosted backend (online_backend.py)
        # to keep the laptop bundle minimal.
        "psycopg",
        "psycopg_pool",
        "alembic",
        "PyJWT",
        "argon2",
        "argon2_cffi",
        "email_validator",
        "fastapi_cli",
        "fastapi_cloud_cli",
        "gunicorn",
        "uvloop",
        "pytest",
        "pytest_asyncio",
        "httpx",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="JCloudServer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,           # Windowed app (tray icon, no console window)
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(PROJECT_ROOT, "assets", "jc_logo.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="JCloudServer",
)