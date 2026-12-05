"""Verify dist/JCloudServer/JCloudServer.exe bundles exactly the HEAD sources.

The bundle stores code objects; the authoritative comparison is code-object
equality (which covers names, varnames, consts, bytecode, linetable,
positions and filenames), not a marshal byte dump -- Python 3.14 code objects
are not marshal.dumps-able at the default version.
"""
import os
import subprocess
import sys

from PyInstaller.archive.readers import CArchiveReader

PROJECT = r"C:\Users\FAV-11\Documents\j-cloud project"
EXE = os.path.join(PROJECT, "dist", "JCloudServer", "JCloudServer.exe")

PYZ_MODULES = [
    ("jcloud_pairing_recovery", "jcloud_pairing_recovery.py"),
    ("jcloud_restart", "jcloud_restart.py"),
    ("relay_client", "relay_client.py"),
]

failures = []


def head_bytes(relpath):
    return subprocess.check_output(["git", "show", "HEAD:" + relpath], cwd=PROJECT)


def main():
    arch = CArchiveReader(EXE)

    pyz = [n for n, e in arch.toc.items() if e[4] == "z"]
    print(f"CArchive PYZ entries: {pyz}")
    if len(pyz) != 1:
        failures.append(f"expected exactly one PYZ entry, got {pyz}")
        return 1
    reader = arch.open_embedded_archive(pyz[0])
    print(f"PYZ modules: {len(reader.toc)}\n")

    print("PYZ project modules vs HEAD:")
    for module, relpath in PYZ_MODULES:
        try:
            bundled = reader.extract(module)
        except KeyError:
            failures.append(f"{module}: not in PYZ")
            print(f"  {module:26s} MISSING")
            continue
        fresh = compile(head_bytes(relpath), bundled.co_filename, "exec")
        if bundled == fresh:
            print(f"  {module:26s} MATCHES HEAD ({relpath})")
        else:
            failures.append(f"{module}: bytecode differs from HEAD ({relpath})")
            print(f"  {module:26s} DIFFERS from HEAD ({relpath})")

    scripts = [n for n, e in arch.toc.items() if e[4] in ("s", "s1", "s2")]
    if "server" not in scripts:
        failures.append("entry script 'server' is not in the archive")
    print("\nCArchive entry script vs HEAD:")
    for name in scripts:
        if name != "server":
            continue
        bundled = arch.extract(name)
        import marshal

        bundled = marshal.loads(bundled)
        fresh = compile(head_bytes("server.py"), bundled.co_filename, "exec")
        if bundled == fresh:
            print(f"  {'server':26s} MATCHES HEAD (server.py)")
        else:
            failures.append("server: bytecode differs from HEAD (server.py)")
            print(f"  {'server':26s} DIFFERS from HEAD (server.py)")
    print(f"  (other scripts, all PyInstaller runtime hooks: "
          f"{[s for s in scripts if s != 'server']})")

    print("\nData files:")
    relay = os.path.join(PROJECT, "dist", "JCloudServer", "_internal", "relay_client.py")
    with open(relay, "rb") as fp:
        on_disk = fp.read()
    if on_disk == head_bytes("relay_client.py"):
        print("  _internal/relay_client.py   MATCHES HEAD")
    else:
        failures.append("_internal/relay_client.py differs from HEAD")
        print("  _internal/relay_client.py   DIFFERS from HEAD")

    cfd = os.path.join(PROJECT, "dist", "JCloudServer", "_internal", "cloudflared.exe")
    size = os.path.getsize(cfd)
    if size == 54841128:
        print(f"  _internal/cloudflared.exe   present ({size} bytes)")
    else:
        failures.append(f"cloudflared.exe unexpected size {size}")
        print(f"  _internal/cloudflared.exe   UNEXPECTED SIZE {size}")

    print()
    if failures:
        print("RESULT: MISMATCH")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("RESULT: MATCH - the frozen bundle equals HEAD")
    return 0


if __name__ == "__main__":
    sys.exit(main())