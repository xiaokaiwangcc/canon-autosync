"""Disposable, per-camera scan checkpoints. Never store a destination or a deletion decision."""
import hashlib
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from .backup import media_path

log = logging.getLogger("sync")
_SCHEMA = 1


def _database(target):
    folder = target.root / ".canon-autosync"
    path = folder / "cache.db"
    if folder.is_symlink() or any(Path(str(path) + suffix).is_symlink()
                                  for suffix in ("", "-journal", "-wal", "-shm")):
        raise ValueError("Unsafe cache path")
    target.checked_path(path)
    return path


def _key(target):
    return hashlib.sha256(target.source.encode()).hexdigest()


def _version(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or type(value[0]) is not int or value[0] <= 0
            or not isinstance(value[1], str) or not isinstance(value[2], str)
            or not re.fullmatch(r"(head|ranges|prefix):[0-9a-f]{64}", value[2])):
        return None
    return tuple(value)


@dataclass
class Checkpoint:
    status: str
    files: dict = field(default_factory=dict)
    pending: set = field(default_factory=set)
    context: tuple | None = None
    reviewed: bool = False
    listing: set | None = None
    recovery: set = field(default_factory=set)


def read_checkpoint(target, paths, state):
    """Resolve saved names only through the live listing. Keep insertion order as the cursor."""
    try:
        db = _database(target)
        if not db.exists():
            return Checkpoint("missingDatabase", _bootstrap(target, paths, state))
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            record = conn.execute("SELECT payload, digest FROM scans WHERE camera=?", (_key(target),)).fetchone()
        if record is None:
            return Checkpoint("noCameraCheckpoint")
        payload, digest = record
        if hashlib.sha256(payload.encode()).hexdigest() != digest:
            raise ValueError("Invalid cache checksum")
        data = json.loads(payload)
        if data["schema"] != _SCHEMA:
            return Checkpoint("invalidCheckpoint")
        if data.get("invalidated"):
            return Checkpoint("invalidated")
        identity = tuple(tuple(card) for card in data["cards"])
        counters = tuple(tuple(card) for card in data["counters"])
        previous = ((target, identity), counters)
        rows = data["files"]
        live = {path.as_posix(): path for path in paths}
        ordered = {}
        for name, version, observed in rows:
            if name not in live:
                continue
            if live[name] in ordered:
                return Checkpoint("invalidCheckpoint")
            ordered[live[name]] = (_version(version), _version(observed))
        # Older checkpoints without a pending review remain compatible.
        pending = {live[name] for name in data.get("review", []) if name in live}
        # Listing names are used only for set differences. Only live CCAPI paths
        # can enter the work queue or be resolved against the filesystem.
        listing = {Path(name) for name in data["listing"]} if "listing" in data else None
        recovery = {live[name] for name in data.get("recovery", []) if name in live}
        return Checkpoint("loaded", ordered, pending, previous, bool(data.get("storage_reviewed")),
                          listing, recovery)
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, KeyError, AttributeError) as error:
        log.warning("无法读取目录缓存，将重新核对：%s", error)
        return Checkpoint("invalidCheckpoint")


def _bootstrap(target, paths, state):
    """First upgrade: use only unambiguous records already bound to this serial."""
    found = {}
    for key, meta in state.snapshot_synced(target.root):
        version = _version(meta.get("file_version"))
        if not version:
            continue
        try:
            path = media_path(meta["href"])
        except ValueError:
            continue
        if path in paths and target.file_id(paths[path], version) == key:
            found[path] = (version, version) if path not in found else (None, None)
    return found


def _write_record(target, payload):
    db = _database(target)
    db.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(db, timeout=1)) as conn, conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("CREATE TABLE IF NOT EXISTS scans (camera TEXT PRIMARY KEY, payload TEXT, digest TEXT)")
        conn.execute("INSERT OR REPLACE INTO scans VALUES (?, ?, ?)",
                     (_key(target), payload, hashlib.sha256(payload.encode()).hexdigest()))


def invalidate_checkpoint(target):
    """Prevent a restart during a confirmed card change from restoring the previous listing."""
    try:
        _write_record(target, json.dumps({"schema": _SCHEMA, "invalidated": True}))
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError) as error:
        log.warning("无法使旧目录缓存失效：%s", error)


def save_checkpoint(target, context, versions, observed, state, pending, storage_reviewed, listing, recovery):
    try:
        rows = []
        for path in dict.fromkeys((*versions, *observed)):
            value = versions.get(path)
            version = _version(value)
            if version:
                key = target.file_id("/ccapi/ver100/contents/" + path.as_posix(), version)
                if not (state.is_synced(key) or state.is_ignored(key)):
                    version = None
            rows.append((path.as_posix(), version, _version(observed.get(path))))
        payload = json.dumps({"schema": _SCHEMA, "saved_at": time.time(), "cards": context[0][1],
                              "storage_reviewed": storage_reviewed,
                              "listing": sorted(p.as_posix() for p in listing),
                              "recovery": sorted(p.as_posix() for p in recovery),
                              "review": [p.as_posix() for p in versions if p in pending],
                              "counters": context[1], "files": rows}, separators=(",", ":"))
        _write_record(target, payload)
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError) as error:
        log.warning("无法保存目录缓存，备份不受影响：%s", error)
