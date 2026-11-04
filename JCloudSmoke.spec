# -*- mode: python ; coding: utf-8 -*-
import os
PROJECT_ROOT = r'C:\Users\FAV-11\Documents\j-cloud project'
a = Analysis(
    [os.path.join(PROJECT_ROOT, 'smoke.py')],
    pathex=[PROJECT_ROOT],
    binaries=[],
    datas=[
        (os.path.join(PROJECT_ROOT, 'smoke.py'), '.'),
    ],
    hiddenimports=[
        'pystray._win32',
        'python_multipart',
        'uvicorn.protocols.http.h11_impl',
        'uvicorn.protocols.http.httptools_impl',
        'uvicorn.protocols.websockets.wsproto_impl',
        'uvicorn.protocols.websockets.websockets_impl',
        'watchfiles.main',
    ],
    excludes=[
        'psycopg', 'psycopg_pool', 'alembic', 'PyJWT', 'argon2', 'argon2_cffi',
        'email_validator', 'fastapi_cli', 'fastapi_cloud_cli', 'gunicorn',
        'uvloop', 'pytest', 'pytest_asyncio', 'httpx',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name='JCloudSmoke',
    debug=False, bootloader_ignore_signals=False, strip=False, upx=True,
    console=True,  # Console so we can see output if needed
    disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=True, upx_exclude=[], name='JCloudSmoke')
