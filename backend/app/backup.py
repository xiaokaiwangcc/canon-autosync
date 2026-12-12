import asyncio
import errno
import hashlib
import io
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

from .config import Config

_CONTENTS_PATH = re.compile(r"/ccapi/ver\d+/contents/(.+)")


def media_path(href: str) -> Path:
    """Map an origin-relative CCAPI href to a safe path inside a backup."""
    url = urlsplit(href)
    match = _CONTENTS_PATH.fullmatch(url.path)
    if url.scheme or url.netloc or url.query or url.fragment or not match:
        raise ValueError(f"Invalid CCAPI file path: {href!r}")
    parts = match[1].split("/")
    for part in map(unquote, parts):
        if (
            part in ("", ".", "..")
            or any(char in part for char in '/\\:<>"|?*')
            or any(ord(char) < 32 for char in part)
            or part.endswith((" ", "."))
            or PureWindowsPath(part).is_reserved()
        ):
            raise ValueError(f"Invalid CCAPI file path: {href!r}")
    return Path(*parts)


@dataclass(frozen=True)
class BackupTarget:
    root: Path
    address: tuple[str, int]
    source: tuple[str, int] | str | None = None

    @classmethod
    def from_config(cls, config: Config):
        return cls(Path(os.path.abspath(config.nas_path)), (config.camera_ip.casefold(), config.camera_port))

    def file_id(self, href: str, version=None) -> str:
        identity = (str(self.root), self.source or self.address, media_path(href).as_posix())
        if version is not None:
            identity += (version,)
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def checked_path(self, path: Path) -> Path:
        root = self.root.resolve()
        resolved = path.resolve()
        if root not in resolved.parents:
            raise ValueError("File is outside the backup directory")
        return resolved

    def prepare_directory(self, dest: Path) -> None:
        self.checked_path(dest)
        missing = []
        directory = dest.parent
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        dest.parent.mkdir(parents=True, exist_ok=True)
        for created in reversed(missing):
            _sync_directory(created.parent)


SAMPLE_BYTES = 4096
PREFIX_BYTES = 64 * 1024


def sample_offsets(size):
    if size <= 3 * SAMPLE_BYTES:
        return [(0, size)]
    return [(0, SAMPLE_BYTES), ((size - SAMPLE_BYTES) // 2, SAMPLE_BYTES), (size - SAMPLE_BYTES, SAMPLE_BYTES)]


def local_sample(path, size, mode):
    offsets = sample_offsets(size)
    if mode == "prefix":
        offsets = offsets[:1]
    elif mode == "head":
        offsets = [(0, min(size, PREFIX_BYTES))]
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for offset, length in offsets:
            source.seek(offset)
            data = source.read(length)
            if len(data) != length:
                return None
            digest.update(data)
    return digest.hexdigest()


def unindexed_backups(target, paths, claimed):
    """Find only originals and collision copies in the listed camera directories."""
    folders = {}
    for path, href in paths.items():
        folders.setdefault(path.parent, {})[path.name] = (path, href)
    for folder, wanted in folders.items():
        directory = target.root / folder
        try:
            if folder != Path("."):
                target.checked_path(directory)
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if name not in wanted:
                        name = re.sub(r"~[0-9a-f]{12}(?:-[0-9]+)?(?=\.[^.]+$)", "", name)
                    if name not in wanted or Path(entry.path) in claimed:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    path, href = wanted[name]
                    yield path, {"href": href, "root": str(target.root), "dest": entry.path,
                                 "size": info.st_size,
                                 "synced_at": datetime.fromtimestamp(info.st_mtime).isoformat(timespec="seconds")}
        except (FileNotFoundError, ValueError, RuntimeError):
            continue  # prepare_directory rejects escapes before download.


def _compatible_modified_times(first, second):
    """Only tolerate a change of representation, not a new modification date."""
    a, b = datetime.fromisoformat(first), datetime.fromisoformat(second)
    if (a.tzinfo is None) == (b.tzinfo is None):
        return a == b
    # Some responses omit the UTC offset. Require a plausible zone shift
    # plus matching capture data in the verified sample (checked by caller).
    delta = abs((a.replace(tzinfo=None) - b.replace(tzinfo=None)).total_seconds())
    return delta <= 14 * 3600 and delta % 900 == 0


def verified_local_copy(target, meta, version):
    """Compare actual NAS bytes, never infer a match from a path or timestamp."""
    dest = Path(meta["dest"])
    if dest.is_symlink():
        return False
    dest = target.checked_path(dest)
    before = dest.stat()
    size, date, sample = version
    mode, digest = sample.split(":", 1)
    if not stat.S_ISREG(before.st_mode) or before.st_size != size or size != meta["size"]:
        return False
    if mode not in ("head", "ranges") and not (mode == "prefix" and size <= SAMPLE_BYTES):
        return False
    previous = meta.get("file_version")
    previous_date = None
    if isinstance(previous, (list, tuple)):
        previous_date = previous[1]
        if previous[2].startswith(mode + ":") and previous[2] != sample:
            return False
    if local_sample(dest, size, mode) != digest:
        return False
    # CCAPI reports modification time, while EXIF describes exposure time.
    # If clocks differ, require proof in the bytes actually sampled on camera.
    covered = min(size, PREFIX_BYTES) if mode == "head" else sample_offsets(size)[0][1]
    if date and date != previous_date and covered < size:
        if previous_date and not _compatible_modified_times(previous_date, date):
            return False
        taken = _original_time(dest)
        if previous_date or (taken and taken != datetime.fromisoformat(date).strftime("%Y:%m:%d %H:%M:%S")):
            if not isinstance(taken, str) or not re.fullmatch(r"\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2}", taken, re.ASCII):
                return False
            with dest.open("rb") as original:
                if taken.encode("ascii") not in original.read(covered):
                    return False
    after = dest.stat()
    if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns or after.st_size != size:
        raise OSError("Backup changed during verification")
    return True


def matches_legacy_backup(target, meta, version):
    """Legacy state lacks camera timestamps. Read the original EXIF, never NAS mtime."""
    try:
        path = target.checked_path(Path(meta["dest"]))
        if not path.is_file() or path.stat().st_size != meta["size"] or meta["size"] != version[0]:
            return False
        mode, digest = version[2].split(":", 1)
        if local_sample(path, version[0], mode) != digest:
            return False
        if version[0] <= 3 * SAMPLE_BYTES:
            return True  # The sample covers the entire file.
        expected = datetime.fromisoformat(version[1]).strftime("%Y:%m:%d %H:%M:%S")
        return _original_time(path) == expected
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def _original_time(path):
    from PIL import Image, TiffImagePlugin

    try:
        if path.suffix.lower() == ".cr3":
            # Canon puts the Exif IFD in a CMT2 box with its own TIFF header.
            with path.open("rb") as source:
                header = source.read(4 * 1024 * 1024)
            for box in re.finditer(rb"CMT2(?=II\x2a\x00|MM\x00\x2a)", header, re.DOTALL):
                offset = box.start()
                length = int.from_bytes(header[offset - 4:offset], "big")
                if length < 16 or offset - 4 + length > len(header):
                    continue
                tiff = io.BytesIO(header[offset + 4:offset - 4 + length])
                prefix = tiff.read(8)
                directory = TiffImagePlugin.ImageFileDirectory_v2(prefix)
                tiff.seek(int.from_bytes(prefix[4:], "little" if prefix[:2] == b"II" else "big"))
                directory.load(tiff)
                if directory.get(36867):
                    return directory.get(36867)
            return None
        with Image.open(path) as image:
            exif = image.getexif()
            return exif.get_ifd(0x8769).get(36867, exif.get(36867))
    except (OSError, ValueError, TypeError, IndexError, KeyError, SyntaxError):
        return None


async def run_io(fn, *args):
    """Wait for outstanding file I/O before unwinding on cancellation."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _same_content(left: Path, right: Path) -> bool:
    if not right.is_file() or left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as source, right.open("rb") as existing:
        while chunk := source.read(1024 * 1024):
            if chunk != existing.read(len(chunk)):
                return False
    return True


def _publish_new(temp: Path, dest: Path) -> None:
    if os.name == "nt":
        os.rename(temp, dest)  # Fails if the destination exists on Windows.
        return
    try:
        os.link(temp, dest)  # Atomically creates the destination without replacing it.
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EMLINK):
            raise
        # Some network shares lack hard links. Reserve the name without replacing
        # existing files, then atomically replace our reservation.
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            os.replace(temp, dest)
        except OSError:
            dest.unlink(missing_ok=True)
            raise


def publish_backup(
    target: BackupTarget, temp: Path, dest: Path, file_id: str,
) -> Path:
    """Publish a complete file and keep any existing file with different contents."""
    attempt = 0
    candidate = dest
    while True:
        target.checked_path(candidate)
        if not candidate.is_symlink():
            if not candidate.exists():
                try:
                    _publish_new(temp, candidate)
                except FileExistsError:
                    pass  # Another writer claimed the name after our check.
                else:
                    _sync_directory(candidate.parent)
                    return candidate
            elif _same_content(temp, candidate):
                # Multiple source records can reference one verified backup.
                with candidate.open("rb+" if os.name == "nt" else "rb") as handle:
                    os.fsync(handle.fileno())
                _sync_directory(candidate.parent)
                return candidate
        attempt += 1
        suffix = f"~{file_id[:12]}" if attempt == 1 else f"~{file_id[:12]}-{attempt}"
        candidate = dest.with_name(f"{dest.stem}{suffix}{dest.suffix}")


def _sync_directory(directory: Path) -> None:
    # Windows does not allow opening a directory with os.open.
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
