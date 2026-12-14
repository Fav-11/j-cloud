"""Install the verified J-Cloud build in place, without touching user data.

The NSIS script's .onInit uses MessageBox without /SD, so a /S upgrade can
show its "Close the J-Cloud server before upgrading" prompt. The server is
already stopped; this wrapper confirms that and dismisses only that known
informational prompt (IDOK), then reports the installer exit code.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
INSTALLER = PROJECT / "JCloudServer-Setup.exe"
DIST_EXE = PROJECT / "dist" / "JCloudServer" / "JCloudServer.exe"
INSTALL_DIR = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "J-Cloud"
INSTALLED_EXE = INSTALL_DIR / "JCloudServer.exe"

# Updated 2026-12-08 (resumable-download rebuild: server.py now carries the
# B2 resume half committed as ef519c1 — X-JCloud-Download-Token issue/rotate/
# revoke, Range continuation without usage re-charge, 403 download_session_invalid,
# 416 on completed transfers; verified inside the frozen PYZ/CArchive and by the
# smoke harness).
# build_desktop.ps1 rebuilt the frozen exe from a fresh pinned venv-build
# (SMOKE TEST PASSED) and makensis repackaged installer.nsi.
#
#   installer  JCloudServer-Setup.exe      e8d7deb7...0249bb
#   frozen exe dist/JCloudServer/JCloudServer.exe  f6f26882...684759
#
# Updated 2026-12-11 (rebuild shipping the relay upload-resume half — server.py
# B2-style /api/v1/files/upload/session, resume offset decided by the server, plus
# the Option A' phone-half support the hosted online_backend.py needs; fresh pinned
# venv-build, PyInstaller freeze SMOKE TEST PASSED, makensis repackaged
# installer.nsi). verify_bundle_vs_head.py ran against this venv-build's
# PyInstaller and returned MATCH (frozen server/relay_client/
# jcloud_pairing_recovery/jcloud_restart == HEAD):
#   installer  JCloudServer-Setup.exe      4dea8068...2d747
#   frozen exe dist/JCloudServer/JCloudServer.exe  868e9587...8adff
#
# Superseded pin from the 2026-12-09 rebuild after the Stage 6 change-password
# work (first attempt hit transient pypi.org read timeouts, retry with longer pip
# timeout succeeded, SMOKE TEST PASSED, makensis repackaged installer.nsi):
#   installer  JCloudServer-Setup.exe      b0003190...38b290
#   frozen exe dist/JCloudServer/JCloudServer.exe  9518a2ab...32da83
#
# Superseded pin from the 2026-12-07 instrumentation-only rebuild
# (DownloadTimingMiddleware, usage-check timing, relay session-close byte/time
# log; no behaviour change):
#   installer  92c767a0...dd68cd5
#   frozen exe 2eb4fa65...1517d1
#
# Superseded pins from the 2026-12-05 streaming-E2E rebuild:
#   installer  36f76d92d97801e4c5ff80246df157c9cdd475d2215ce67b0b0b8e2ff8673d91
#   frozen exe 47818e70133e87f6e27263f570d5ab14baed2770a93aefcadd2b603e2be2e773
#
# Superseded pins from the earlier 2026-12-05 clean rebuild:
#   installer  46a1c62bc7c7a933b69e5280a41812b8a255929966df9614e421571bca962533
#   frozen exe a997e12bce4879272f44a4f4b39ad4ff65928a0263b427b04384da4d55ec13d5
#
# The bundled bytecode and data files were compared module-by-module against a
# fresh compile of HEAD before these pins were set; the installer sha256
# sidecar on disk records the same installer digest.
# Updated 2026-12-12 (P0-1 rebuild: relay_client.py no longer aborts a session
# after consecutive bounded drain timeouts, and keeps draining when the queue is
# empty but the transport still holds bytes — RELAY_LARGE_TRANSFER_
# DISCONNECT_DIAGNOSIS.md §12. Fresh pinned venv-build, PyInstaller freeze,
# SMOKE TEST PASSED, bundle verified against the WORKING TREE (relay_client,
# server, jcloud_pairing_recovery, jcloud_restart and _internal/relay_client.py
# all MATCH — P0-1 is uncommitted, so the HEAD-based verify_bundle_vs_head.py
# cannot be used for this build), makensis repackaged installer.nsi):
#   installer  JCloudServer-Setup.exe      254a7d83...df0f8
#   frozen exe dist/JCloudServer/JCloudServer.exe  29cfcbbd...c6705
#
# NOTE: this bundle also carries the pre-existing uncommitted server.py work
# from earlier sessions in this checkout (STAGE6).
#
# Superseded pin from the 2026-12-11 rebuild (relay upload-resume half):
#   installer  4dea8068...2d747
#   frozen exe 868e9587...8adff
INSTALLER_HASH = "254a7d83fcb24724487b7a9cd622f3c41b65f8dad61d24a3915a9af6b01df0f8"
EXE_HASH = "29cfcbbdb82e8718b6306188099192c1e07570ee549ec5db70070fdc936c6705"
# Superseded pin from the 2026-12-08 resumable-download rebuild:
# INSTALLER_HASH = "e8d7deb7e9f0103f285260891befba58ef4cf615c6ebe72f656caaa7750249bb"
# EXE_HASH = "f6f268828f9e65f4904141c3e0714211c615d7509e0d3060bd5a716280684759"
# Superseded pin from the 2026-12-06 startup-notification rebuild:
# INSTALLER_HASH = "d4d1a07ab6091a0a5e68b58890623408f39028840eb404a4f04f2f19685b3166"
# EXE_HASH = "67d72e693576b69bc147a137963bb7423dfedab900b26a696b5348c9ea7a1c9a"
# Pins from the 2026-12-05 incremental rebuild, kept for reference:
# INSTALLER_HASH = "7c7d45e98012b8ea9419bb6375958bd033dde602f6b17c25cf1c054c7677c579"
# EXE_HASH = "941ce581d5ee58964eaba8bd27c928dc607253937b0c9458d7fd1bc6e2b90ff9"
# Older pins, kept for reference:
# INSTALLER_HASH (2026-12-01 rebuild on disk) = "0cd4d01d512d7da71d0cb4b0464c010192f5426ddc8f5e50a11c3f438bd9c618"
# INSTALLER_HASH = "aae0e91dd83a3db86de9b4300db8ba430555e09a4dcc1d587d4fde82d56a4c99"
# EXE_HASH = "f3a011ae5596b305ce6a9f54ada505ac74a543dabe674e9c2e4bb59ded6a31dd"
# INSTALLER_HASH = "03d63d6236cc13aa0be7236aee81d10199ffcb51f8e2142c5e3b64b29269884b"
# EXE_HASH = "6da848726f18727341074d3f723b4e3dc8ba415b93e9abc211ff8586c62f433a"

user32 = ctypes.WinDLL("user32", use_last_error=True)
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
user32.EnumWindows.argtypes = (EnumWindowsProc, ctypes.c_void_p)
user32.EnumWindows.restype = ctypes.c_bool


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def window_text(hwnd) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def child_texts(hwnd) -> list[str]:
    texts: list[str] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def collect(child, _lparam):
        text = window_text(child)
        if text:
            texts.append(text)
        return True

    user32.EnumChildWindows(hwnd, collect, 0)
    return texts


def installer_windows(pid: int) -> list[tuple[int, str, str]]:
    found: list[tuple[int, str, str]] = []

    @EnumWindowsProc
    def collect(hwnd, _lparam):
        window_pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
        if window_pid.value != pid:
            return True
        class_buffer = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, class_buffer, 128)
        if class_buffer.value != "#32770":
            return True
        body = " ".join(child_texts(hwnd))
        found.append((hwnd, window_text(hwnd), body))
        return True

    user32.EnumWindows(collect, 0)
    return found


def listening_on(port: int) -> bool:
    try:
        import psutil

        for conn in psutil.net_connections(kind="tcp"):
            if conn.laddr and conn.laddr.port == port and conn.status == "LISTEN":
                return True
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: could not inspect port {port}: {exc}")
    return False


def main() -> int:
    if sha256(INSTALLER) != INSTALLER_HASH:
        print("ERROR: installer hash mismatch")
        return 1
    if sha256(DIST_EXE) != EXE_HASH:
        print("ERROR: build executable hash mismatch")
        return 1
    print(f"Installer hash OK: {INSTALLER_HASH}")
    print(f"Build executable hash OK: {EXE_HASH}")

    running = [
        proc.info["pid"]
        for proc in __import__("psutil").process_iter(["pid", "name"])
        if proc.info["name"] in ("JCloudServer.exe", "cloudflared.exe")
    ]
    if running:
        print(f"ERROR: J-Cloud processes still running: {running}")
        return 1
    for port in (8000, 8443):
        if listening_on(port):
            print(f"ERROR: port {port} is still listening")
            return 1
    print("Preconditions confirmed: no J-Cloud/tunnel process; 8000/8443 free")

    print(f"Installing {INSTALLER.name} silently into {INSTALL_DIR}")
    process = subprocess.Popen(
        [str(INSTALLER), "/S", f"/D={INSTALL_DIR}"],
        cwd=str(PROJECT),
    )

    seen: set[int] = set()
    deadline = time.monotonic() + 240
    while process.poll() is None:
        if time.monotonic() > deadline:
            print("ERROR: installer did not finish within 240 seconds")
            print(f"Installer PID {process.pid} is still running")
            return 1

        for hwnd, title, body in installer_windows(process.pid):
            if hwnd in seen:
                continue
            seen.add(hwnd)
            print(f"Installer dialog: {title!r} / {body!r}")
            if "close the j-cloud server" in body.lower():
                # The server was confirmed stopped above, so OK is safe.
                user32.PostMessageW(hwnd, 0x0111, 1, 0)  # WM_COMMAND, IDOK
                print("Dismissed the known 'server is stopped' prompt with OK")

        time.sleep(0.4)

    print(f"Installer exit code: {process.returncode}")
    if process.returncode != 0:
        return 1

    if not INSTALLED_EXE.is_file():
        print(f"ERROR: installed executable missing: {INSTALLED_EXE}")
        return 1

    installed_hash = sha256(INSTALLED_EXE)
    print(f"Installed executable hash: {installed_hash}")
    if installed_hash != EXE_HASH:
        print("ERROR: installed executable hash mismatch")
        return 1

    print("INSTALL VERIFIED: installed executable matches the approved build")
    return 0


if __name__ == "__main__":
    sys.exit(main())
