import asyncio
import errno
import hashlib
import io
import json
import os
import re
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


def matches_legacy_backup(target, meta, version):
    """Legacy state lacks camera timestamps. Read the original EXIF, never NAS mtime."""
    from PIL import Image, TiffImagePlugin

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
                if directory.get(36867) == expected:
                    return True
            return False
        with Image.open(path) as image:
            exif = image.getexif()
            return exif.get_ifd(0x8769).get(36867, exif.get(36867)) == expected
    except (OSError, ValueError, TypeError, IndexError, KeyError, SyntaxError):
        return False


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
