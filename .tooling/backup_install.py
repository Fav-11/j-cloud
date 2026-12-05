"""Create and verify a timestamped backup of the J-Cloud user-data directory.

Never prints file contents. SQLite is snapshotted with the backup API so the
copy is consistent while the server is running.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

USER_DATA = Path(os.environ["LOCALAPPDATA"]) / "J-Cloud"
DOCS = Path(os.environ["USERPROFILE"]) / "Documents"
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")
BACKUP = DOCS / f"J-Cloud-Backup-{STAMP}"
DB_NAME = "j_cloud.db"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sqlite_integrity(path: Path) -> str:
    uri = f"file:{path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        return con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        con.close()


def key_counts(path: Path) -> dict:
    uri = f"file:{path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        tables = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        counts = {}
        for table in tables:
            counts[table] = con.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0]
        return counts
    finally:
        con.close()


def main() -> int:
    if not USER_DATA.is_dir():
        print(f"ERROR: user-data directory not found: {USER_DATA}")
        return 1
    if BACKUP.exists():
        print(f"ERROR: backup already exists: {BACKUP}")
        return 1

    source_files = sorted(
        path for path in USER_DATA.rglob("*") if path.is_file()
    )
    print(f"Source: {USER_DATA}")
    print(f"Backup: {BACKUP}")
    print(f"Source file count: {len(source_files)}")

    BACKUP.mkdir(parents=True)
    manifest = {
        "created": datetime.now().isoformat(timespec="seconds"),
        "source": str(USER_DATA),
        "files": [],
    }

    # Snapshot the database consistently while the server keeps running.
    db_source = USER_DATA / DB_NAME
    db_backup = BACKUP / DB_NAME
    if db_source.exists():
        src = sqlite3.connect(f"file:{db_source.as_posix()}?mode=ro", uri=True)
        dst = sqlite3.connect(db_backup)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.utime(db_backup, (db_source.stat().st_atime, db_source.stat().st_mtime))

    mismatches = []
    for source in source_files:
        relative = source.relative_to(USER_DATA)
        target = BACKUP / relative
        target.parent.mkdir(parents=True, exist_ok=True)

        if relative.as_posix() == DB_NAME:
            entries = [{
                "path": str(relative),
                "size": target.stat().st_size,
                "sha256": sha256(target),
                "source_size": source.stat().st_size,
                "source_sha256": sha256(source),
                "snapshot": "sqlite_backup_api",
            }]
        else:
            shutil.copy2(source, target)
            entries = [{
                "path": str(relative),
                "size": target.stat().st_size,
                "sha256": sha256(target),
                "source_size": source.stat().st_size,
                "source_sha256": sha256(source),
                "snapshot": "file_copy",
            }]

            # The live log may append between copy and hash; retry twice.
            for _ in range(2):
                if entries[0]["sha256"] == entries[0]["source_sha256"]:
                    break
                shutil.copy2(source, target)
                entries[0].update(
                    size=target.stat().st_size,
                    sha256=sha256(target),
                    source_size=source.stat().st_size,
                    source_sha256=sha256(source),
                )

            if entries[0]["sha256"] != entries[0]["source_sha256"]:
                mismatches.append(str(relative))

        manifest["files"].extend(entries)
        print(
            f"  {relative}  {entries[0]['size']} bytes  "
            f"{entries[0]['sha256'][:16]}..."
        )

    backup_files = sorted(path for path in BACKUP.rglob("*") if path.is_file())
    print(f"Backup file count: {len(backup_files)}")
    if len(backup_files) != len(source_files):
        print("ERROR: file count mismatch")
        return 1

    if mismatches:
        print("ERROR: content mismatch for: " + ", ".join(mismatches))
        return 1

    db_integrity = None
    source_counts = None
    backup_counts = None
    if db_backup.exists():
        db_integrity = sqlite_integrity(db_backup)
        source_integrity = sqlite_integrity(db_source)
        print(f"SQLite backup integrity_check: {db_integrity}")
        print(f"SQLite source integrity_check: {source_integrity}")
        if db_integrity != "ok" or source_integrity != "ok":
            print("ERROR: SQLite integrity check failed")
            return 1
        source_counts = key_counts(db_source)
        backup_counts = key_counts(db_backup)
        print("Device rows (source/backup): "
              f"{source_counts.get('devices')}/{backup_counts.get('devices')}")

    manifest["sqlite_integrity"] = db_integrity
    manifest["file_count"] = len(backup_files)
    manifest_path = BACKUP / "BACKUP_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print("VERIFIED: backup file count, file hashes, and SQLite integrity")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
