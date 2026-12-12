from contextlib import asynccontextmanager
from datetime import datetime
import asyncio
import hashlib
import io
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import httpx
from pydantic import BaseModel, Field, field_validator
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .access import api_password, protect_requests
from .backup import BackupTarget, matches_legacy_backup, media_path, run_io
from .ccapi import CanonCamera, CameraUnreachable, CapabilityUnsupported
from .camera_tls import discover_fingerprint
from .config import Config, DATA_DIR, load_config, save_config
from .log import attach_uvicorn_to_file, setup_logging
from .state import State
from .sync import IMAGE_EXTS, SyncEngine

setup_logging()
log = logging.getLogger("api")

config = load_config()
state = State(config)
engine = SyncEngine(config, state)


@asynccontextmanager
async def lifespan(app: FastAPI):
    attach_uvicorn_to_file()  # uvicorn 此时已完成自身日志配置，挂上文件 handler
    log.info(
        "服务启动：相机 %s:%s，备份目录 %s",
        config.camera_ip, config.camera_port, config.nas_path,
    )
    engine.start()
    try:
        yield
    finally:
        await engine.stop()
        await state.flush(force=True)
        log.info("服务已停止")


app = FastAPI(title="canon-nas", lifespan=lifespan)
app.state.api_password = api_password()
app.middleware("http")(protect_requests)


async def save_state() -> None:
    try:
        await state.flush(force=True)
    except OSError as error:
        log.exception("无法保存同步记录")
        raise HTTPException(503, "Could not save backup state") from error


def requested_id(path: str, target: BackupTarget) -> str:
    if path.startswith("/"):
        try:
            return engine.current_id(target, path)
        except ValueError as error:
            raise HTTPException(400, "Invalid camera file path") from error
    return path


@app.get("/api/status")
def get_status():
    return engine.status()


@app.get("/api/config")
def get_config():
    return config.model_dump()


class CameraAddress(BaseModel):
    camera_ip: str
    camera_port: int = Field(ge=1, le=65535)

    @field_validator("camera_ip")
    @classmethod
    def nonblank_host(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Camera address is required")
        return value.strip()


class LegacyCameraAddress(CameraAddress):
    preview_token: str | None = None
    confirm_ignored: list[str] = Field(default_factory=list)


@app.post("/api/camera/link-backups")
async def link_camera_backups(old: LegacyCameraAddress):
    if engine.syncing or engine.cleaning_duplicates:
        raise HTTPException(409, "请先停止当前同步")
    cfg = engine.config
    cam = engine.camera()
    try:
        device = await cam.device_info()
        serial = device.get("serialnumber")
        if not isinstance(serial, str) or not serial.strip():
            raise HTTPException(409, "未能读取机身序列号")
        serial = serial.strip()
        files = await cam.list_all_files()
        versions = await engine.read_versions(cam, files)
    except (CameraUnreachable, httpx.HTTPError, CapabilityUnsupported) as error:
        raise HTTPException(503, "读取相机信息失败，请确认相机已连接") from error
    if engine.config is not cfg or engine.syncing or engine.cleaning_duplicates:
        raise HTTPException(409, "相机设置或同步状态已改变，请重新预览")
    engine.camera_info["device"] = device
    target = engine.backup_target()
    previous = BackupTarget(target.root, (old.camera_ip.casefold(), old.camera_port))

    def find_matches():
        if not target.root.is_dir():
            raise HTTPException(503, "备份目录不可访问")
        matches = []
        ignored = []
        review_ignored = {}
        unverified = []
        pending = 0
        for path, version in versions.items():
            # media_path is independent of CCAPI version; use one canonical href.
            href = "/ccapi/ver100/contents/" + path.as_posix()
            new = target.file_id(href, version)
            if version and (state.is_synced(new) or state.is_ignored(new)):
                continue
            pending += 1
            legacy = previous.file_id(href)
            if not version:
                if state.is_synced(legacy) or state.is_ignored(legacy):
                    unverified.append(path.as_posix())
                continue
            stamped = previous.file_id(href, version)
            meta = state.get_synced(stamped, target.root)
            if meta:
                try:
                    dest = target.checked_path(Path(meta["dest"]))
                    if dest.is_file() and dest.stat().st_size == version[0] == meta["size"]:
                        matches.append((stamped, new, meta))
                        continue
                except (ValueError, OSError):
                    pass
            meta = state.get_synced(legacy, target.root)
            if meta:
                if matches_legacy_backup(target, meta, version):
                    matches.append((legacy, new, meta))
                else:
                    unverified.append(path.as_posix())
            elif state.is_ignored(stamped):
                ignored.append((stamped, new))
            elif state.is_ignored(legacy):
                review_ignored[path.as_posix()] = (legacy, new)
        return matches, ignored, review_ignored, sorted(unverified), pending

    matches, ignored, review, unverified, pending = await run_io(find_matches)
    if engine.config is not cfg or engine.syncing or engine.cleaning_duplicates or engine.camera_info["device"] != device:
        raise HTTPException(409, "相机或同步状态已改变，请重新预览")
    signature = [
        serial, str(target.root), previous.address, pending,
        sorted((a, b, m["dest"], m["size"], m["synced_at"]) for a, b, m in matches),
        sorted(ignored), sorted(review.items()), unverified,
    ]
    token = hashlib.sha256(json.dumps(signature).encode()).hexdigest()
    if old.preview_token is not None:
        selected = set(old.confirm_ignored)
        if selected - review.keys() or old.preview_token != token:
            raise HTTPException(409, "匹配记录已变化，请重新预览")
        ignored.extend(review[path] for path in selected)
        if engine.backup_lock.locked() or not state.relink_backups(matches, ignored, target.root):
            raise HTTPException(409, "匹配记录已变化，请重新预览")
        await save_state()
        engine.invalidate_scan()
        engine.camera_files = files
        engine.file_versions = versions
        engine.recount_pending()
    return {"serial": serial, "count": len(matches), "ignored": len(ignored),
            "review_ignored": sorted(review), "unverified": unverified,
            "remaining": pending - len(matches) - len(ignored), "token": token}


@app.post("/api/camera/fingerprint")
async def camera_fingerprint(cfg: CameraAddress):
    if engine.syncing or engine.cleaning_duplicates:
        raise HTTPException(409, "Wait for the current sync to finish before pairing")
    try:
        return {"fingerprint": await discover_fingerprint(cfg.camera_ip, cfg.camera_port)}
    except (OSError, ValueError) as error:
        raise HTTPException(502, "Could not read the camera certificate") from error


@app.post("/api/config")
async def update_config(cfg: Config):
    global config
    if engine.syncing or engine.cleaning_duplicates or engine.backup_lock.locked():
        raise HTTPException(409, "Wait for the current sync to finish before changing settings")
    if cfg.camera_protocol == "https" and not cfg.camera_fingerprint:
        raise HTTPException(422, "Confirm the camera certificate before saving")
    if cfg.camera_protocol == "http":
        cfg.camera_fingerprint = None
    save_config(cfg)
    config = cfg
    engine.apply_config(cfg)
    log.info("配置已更新：%s", cfg.model_dump_json())
    return cfg.model_dump()


@app.post("/api/sync")
async def trigger_sync():
    return await engine.sync_once()


@app.post("/api/sync/resume")
async def resume_sync():
    return await engine.resume()


@app.post("/api/sync/stop")
async def stop_sync():
    engine.request_stop()
    await save_state()
    return {"ok": True}


@app.post("/api/reconnect")
async def reconnect_camera():
    ok = await engine.reconnect()
    return {"ok": ok, "camera_online": ok}


def _file_stamp(info):
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


@app.get("/api/files")
def list_synced(
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    q: str = "",
    cursor: str | None = None,
    transfers_only: bool = False,
):
    boundary = None
    if cursor is not None:
        timestamp, _, file_id = cursor.partition("|")
        try:
            datetime.fromisoformat(timestamp)
        except ValueError as error:
            raise HTTPException(400, "Invalid backup cursor") from error
        if not re.fullmatch(r"[0-9a-f]{64}", file_id) or offset:
            raise HTTPException(400, "Invalid backup cursor or offset")
        boundary = (timestamp, file_id)

    # 快照在锁内复制：同步主循环会并发写 state.synced，直接遍历可能抛
    # RuntimeError（dictionary changed size during iteration）导致接口 500
    target = BackupTarget.from_config(config)
    # Keep all source IDs for sync and safe deletion. Group by the actual
    # destination before pagination so aliases cannot leak onto another page.
    destinations, visible = {}, {}
    query = q.strip().lower()
    for key, meta in state.snapshot_synced(target.root):
        dest = meta["dest"]
        destinations.setdefault(dest, []).append(key)
        if transfers_only and meta.get("linked_only"):
            continue
        if query and query not in meta["href"].rsplit("/", 1)[-1].lower():
            continue
        rank = (meta["synced_at"], key)
        if dest not in visible or rank > visible[dest][0]:
            visible[dest] = (rank, key, meta)
    unfiltered_total = len(destinations)
    items = [(key, meta) for _, key, meta in visible.values()]
    total = len(items)
    if boundary is not None:
        # Use the sort key rather than looking up the boundary record, which may have been removed.
        items = [(key, meta) for key, meta in items if (meta["synced_at"], key) < boundary]
    items.sort(key=lambda kv: (kv[1]["synced_at"], kv[0]), reverse=True)
    page = items[offset : offset + limit]
    next_cursor = None
    if offset + limit < len(items):
        last_id, last_meta = page[-1]
        next_cursor = f"{last_meta['synced_at']}|{last_id}"
    # 校验 dest 是否真实存在：用户在备份目录手动删文件后记录仍在，
    # 前端据此标记「已删除」而非误报缩略图加载失败（每页最多 200 条 stat，开销可忽略）
    # NAS 掉线/未挂载时 is_file 全为 False，会把正常记录误标「已删除」；
    # 根目录不可达时跳过存在性校验（exists=None，前端按未知处理不误标）
    nas_ok = target.root.is_dir()
    result = []
    for file_id, meta in page:
        dest = meta.get("dest")
        exists, stamp = None, None
        if nas_ok and dest:
            try:
                info = Path(dest).stat()
                exists = stat.S_ISREG(info.st_mode)
                stamp = _file_stamp(info)
            except FileNotFoundError:
                exists = False
            except OSError:
                pass  # An inaccessible file is not necessarily missing.
        result.append({
            "id": file_id,
            "stamp": stamp,
            "path": meta["href"],
            "dest": dest,
            "linked_ids": sorted(destinations[dest]),
            "size": meta["size"],
            "synced_at": meta["synced_at"],
            "exists": exists,
        })
    return {"total": total, "unfiltered_total": unfiltered_total, "items": result, "next_cursor": next_cursor}


@app.delete("/api/files")
async def delete_synced(
    path: str = Query(...), linked: list[str] | None = Query(None),
    record_only: bool = False, stamp: str | None = None,
):
    async with engine.backup_lock:
        return await _delete_synced(path, linked, record_only, stamp)


async def _delete_synced(path: str, linked: list[str] | None, record_only: bool, stamp: str | None):
    """删除一条已备份记录及其 NAS 上的文件。仅允许删除 nas_path 内的文件，防目录穿越。"""
    if engine.cleaning_duplicates:
        raise HTTPException(409, "backup_busy")
    target = engine.backup_target()
    file_id = requested_id(path, target)
    meta = state.get_synced(file_id, target.root)
    if meta is None:
        raise HTTPException(404, "记录不存在")
    dest = meta.get("dest")
    if dest and dest == engine.active_backup:
        raise HTTPException(409, "backup_busy")
    ids = [file_id]
    if linked and dest:
        ids = sorted(key for key, item in state.snapshot_synced(target.root) if item.get("dest") == dest)
        if sorted(linked) != ids:
            raise HTTPException(409, "backup_changed")
    deleted_file = False
    if dest:
        def _delete_file():
            if not target.root.is_dir():
                raise HTTPException(503, "备份目录不可访问，请检查 NAS 挂载状态")
            target.checked_path(Path(dest))
            path = Path(dest)
            try:
                info = path.lstat()
            except FileNotFoundError:
                if stamp:
                    raise HTTPException(409, "backup_changed")
                return False
            if record_only or (stamp and stamp != _file_stamp(info)):
                raise HTTPException(409, "backup_changed")
            if state.destination_claimed(dest, set(ids)):
                if linked:
                    raise HTTPException(409, "backup_changed")
                return False
            path.unlink()
            return True

        try:
            deleted_file = await run_io(_delete_file)
        except PermissionError as error:
            raise HTTPException(403, "backup_permission") from error
        except (OSError, ValueError) as error:
            raise HTTPException(409, "Could not delete the backup file") from error
    for key in ids:
        state.ignore(key, target.root)
        state.remove_synced(key)
    await save_state()
    engine.recount_pending()
    return {"ok": True, "deleted_file": deleted_file}


@app.post("/api/files/restore")
async def restore_ignored(path: str = Query(...)):
    """把文件移出忽略名单：待备份列表和自动同步会重新包含它。"""
    target = engine.backup_target()
    file_id = requested_id(path, target)
    if engine.cleaning_duplicates:
        raise HTTPException(409, "backup_busy")
    restored = file_id in state.snapshot_ignored(target.root) and state.unignore(file_id)
    if restored:
        await save_state()
    engine.recount_pending()
    return {"ok": restored}


_duplicate_scan_lock = threading.Lock()


def _backup_file(target, meta):
    path = Path(meta["dest"])
    if path.is_symlink() or target.root.resolve() / path.relative_to(target.root) != target.checked_path(path):
        raise ValueError("Untrusted backup path")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Not a regular file")
    return path, info


def _verified_digest(path, initial):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
        final = path.stat()
        if (initial.st_size != final.st_size or initial.st_mtime_ns != final.st_mtime_ns
                or not os.path.samestat(initial, final) or not os.path.samestat(initial, os.fstat(source.fileno()))):
            raise ValueError("File changed")
    return digest.hexdigest()


@app.post("/api/files/duplicates")
def find_duplicates():
    if not _duplicate_scan_lock.acquire(blocking=False):
        raise HTTPException(409, "A duplicate scan is already running")
    try:
        target = BackupTarget.from_config(config)
        if not target.root.is_dir():
            raise HTTPException(503, "Backup directory unavailable")
        sizes = {}
        seen = set()
        skipped = 0
        for key, meta in state.snapshot_synced(target.root):
            try:
                path, info = _backup_file(target, meta)
                if path in seen:
                    continue
                seen.add(path)
                sizes.setdefault(info.st_size, []).append((key, path, info, meta))
            except (OSError, ValueError, RuntimeError):
                skipped += 1

        results = []
        for size, candidates in sizes.items():
            if len(candidates) < 2:
                continue
            hashes = {}
            for key, path, info, meta in candidates:
                try:
                    digest = _verified_digest(path, info)
                    hashes.setdefault(digest, []).append({
                        "id": key, "path": path.relative_to(target.root).as_posix(),
                        "synced_at": meta["synced_at"],
                    })
                except (OSError, ValueError, RuntimeError):
                    skipped += 1
            for digest, files in hashes.items():
                if len(files) < 2:
                    continue
                files.sort(key=lambda f: (
                    bool(re.search(r"~[0-9a-f]{12}(-[0-9]+)?[.]", f["path"])),
                    f["synced_at"], f["path"],
                ))
                results.append({"digest": digest, "size": size, "files": files})
        results.sort(key=lambda group: group["files"][0]["path"])
        groups = [sorted(f["path"] for f in group["files"]) for group in results]
        return {"groups": sorted(groups), "results": results, "skipped": skipped}
    finally:
        _duplicate_scan_lock.release()


class DuplicateSelection(BaseModel):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    keep: str
    remove: list[str] = Field(min_length=1)


def _remove_duplicates(target, selections):
    records = dict(state.snapshot_synced(target.root))
    by_path = {}
    for key, meta in records.items():
        by_path.setdefault(Path(meta["dest"]), []).append(key)
    removed = []
    skipped = 0
    keepers = {Path(records[item.keep]["dest"]) for item in selections if item.keep in records}
    for item in selections:
        try:
            keep, original = _backup_file(target, records[item.keep])
            if _verified_digest(keep, original) != item.digest:
                raise ValueError("Keeper changed")
        except (KeyError, OSError, ValueError, RuntimeError):
            skipped += len(item.remove)
            continue
        for key in item.remove:
            try:
                path, info = _backup_file(target, records[key])
                if (path in keepers or os.path.samestat(original, info)
                        or state.destination_claimed(str(path), set(by_path[path]))
                        or _verified_digest(path, info) != item.digest):
                    raise ValueError("Copy changed")
                current = keep.stat()
                if (not os.path.samestat(original, current) or original.st_mtime_ns != current.st_mtime_ns
                        or original.st_size != current.st_size or keep.is_symlink()):
                    raise ValueError("Keeper changed")
                path.unlink()
                for record in by_path[path]:
                    state.ignore(record, target.root)
                    state.remove_synced(record)
                removed.append(key)
            except (KeyError, OSError, ValueError, RuntimeError):
                skipped += 1
    return {"removed": removed, "skipped": skipped}


@app.post("/api/files/duplicates/remove")
async def remove_duplicates(selections: list[DuplicateSelection]):
    if engine.syncing or engine.backup_lock.locked() or not _duplicate_scan_lock.acquire(blocking=False):
        raise HTTPException(409, "Wait for sync and duplicate scans to finish")
    engine.cleaning_duplicates = True
    try:
        return await run_io(_remove_duplicates, BackupTarget.from_config(config), selections)
    finally:
        try:
            engine.recount_pending()
            await save_state()
        finally:
            engine.cleaning_duplicates = False
            _duplicate_scan_lock.release()


@app.post("/api/files/cleanup-missing")
async def cleanup_missing():
    """批量清理已从备份目录删除的同步记录：仅移除 dest 已不存在的记录，
    存在的文件不受影响；与单个删除一致，相机上的原文件加入忽略名单不再自动传回。
    """
    if engine.syncing or engine.cleaning_duplicates:
        raise HTTPException(409, "Wait for the current sync to finish before cleaning up backups")
    # NAS 掉线/未挂载时 is_file 全为 False，会误清全部记录并加入忽略名单，先检查根目录可达
    target = BackupTarget.from_config(config)

    def _scan_missing() -> list:
        if not target.root.is_dir():
            raise HTTPException(503, "备份目录不可访问，请检查 NAS 挂载状态")
        missing = []
        for file_id, meta in state.snapshot_synced(target.root):
            dest = meta.get("dest")
            if dest and not Path(dest).is_file():
                missing.append((file_id, meta))
        return missing

    # 网络挂载盘上逐条 stat 是同步网络 IO，放线程池执行避免阻塞事件循环
    removed = 0
    missing = await run_io(_scan_missing)
    if engine.syncing or engine.cleaning_duplicates:
        raise HTTPException(409, "Wait for the current sync to finish before cleaning up backups")
    for file_id, meta in missing:
        if state.get_synced(file_id, target.root) is meta:
            state.ignore(file_id, target.root)
            state.remove_synced(file_id)
            removed += 1
    if removed:
        await save_state()
        engine.recount_pending()
        log.info("已批量清理 %d 条已删除的备份记录", removed)
    return {"removed": removed}


@app.post("/api/files/clear-ignored")
async def clear_ignored():
    """批量清除手动删除备份留下的忽略记录（等于批量恢复备份）：
    相机上仍存在的原文件会重新进入待备份列表并自动同步。
    """
    if engine.cleaning_duplicates:
        raise HTTPException(409, "backup_busy")
    cleared = 0
    for path in state.snapshot_ignored(BackupTarget.from_config(config).root):
        if state.unignore(path):
            cleared += 1
    if cleared:
        await save_state()
        engine.recount_pending()
        log.info("已批量清除 %d 条忽略记录", cleared)
    return {"cleared": cleared}


@app.get("/api/pending")
def list_pending():
    items = [
        {"path": href, "ignored": ignored}
        for href, _, ignored in engine.pending_files(engine.backup_target(), include_ignored=True)
    ]
    # 被忽略（手动删除备份）的排在最后，不打扰正常待备份浏览
    items.sort(key=lambda x: x["ignored"])
    return items


# 相机单连接处理能力弱：并发缩略图请求会触发 503，连续请求会逐渐卡死。
# 保护：信号量限制小并发窗口 + 请求失败重试 + 内存缓存（轮询刷新不再重复打相机）
# 再加浏览器缓存头：切页/刷新后命中本地缓存，不再请求后端
_thumb_sem = asyncio.Semaphore(2)
_thumb_cache: dict[tuple[str, str | None, str], tuple[bytes, str]] = {}
_CACHE_HEADERS = {
    "Cache-Control": "private, max-age=600",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}
_CAMERA_THUMB_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

@app.get("/api/thumb")
async def thumbnail(path: str = Query(...)):
    try:
        media_path(path)
    except ValueError as error:
        raise HTTPException(400, "Invalid camera file path") from error
    cam: CanonCamera = engine.camera()
    key = (cam.base, cam.fingerprint, path)
    cached = _thumb_cache.get(key)
    if cached:
        return StreamingResponse(iter([cached[0]]), media_type=cached[1], headers=_CACHE_HEADERS)
    try:
        async with cam.client(timeout=10) as client:  # 重试复用同一连接
            for attempt in range(2):
                async with _thumb_sem:
                    cached = _thumb_cache.get(key)
                    if cached:
                        return StreamingResponse(iter([cached[0]]), media_type=cached[1], headers=_CACHE_HEADERS)
                    resp = await client.get(cam.thumb_url(path))
                if resp.status_code == 503 and attempt == 0:
                    # 退避在信号量外等待，重试期间不占用并发槽
                    await asyncio.sleep(1)
                    continue
                resp.raise_for_status()
                media_type = resp.headers.get("content-type", "image/jpeg").partition(";")[0].lower()
                if media_type == "application/octet-stream" and resp.content.startswith(b"\xff\xd8"):
                    media_type = "image/jpeg"
                if media_type not in _CAMERA_THUMB_TYPES:
                    raise HTTPException(502, "Unexpected camera thumbnail type")
                if len(_thumb_cache) > 200:
                    # 只清最旧的一半，保留近期热图
                    for old in list(_thumb_cache)[: len(_thumb_cache) // 2]:
                        del _thumb_cache[old]
                _thumb_cache[key] = (resp.content, media_type)
                return StreamingResponse(iter([resp.content]), media_type=media_type, headers=_CACHE_HEADERS)
    except (CameraUnreachable, httpx.HTTPError) as e:
        raise HTTPException(502, f"获取缩略图失败：相机连接异常（{e}）")


THUMB_CACHE_DIR = DATA_DIR / "thumb_cache"
THUMB_CACHE_MAX = 1000  # 磁盘缓存文件数上限，超出时按修改时间淘汰最旧的一半


def _thumb_cache_file(path: str, size: int, mtime: int) -> Path:
    # key 含源文件 mtime：同名文件被覆盖（重新同步）后自动生成新缩略图
    key = hashlib.sha1(f"oriented-v1:{path}:{size}:{mtime}".encode()).hexdigest()
    return THUMB_CACHE_DIR / f"{key}.jpg"


def _write_thumb_cache(cache_file: Path, content: bytes) -> None:
    """写磁盘缓存；写失败（磁盘满等）仅跳过，不影响本次响应。写后淘汰超量旧文件。"""
    try:
        THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # 临时文件 + rename 原子写入，避免并发请求互相写坏缓存文件
        fd, tmp = tempfile.mkstemp(dir=THUMB_CACHE_DIR, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            os.replace(tmp, cache_file)
        except Exception:
            Path(tmp).unlink(missing_ok=True)  # 清理残留临时文件
            raise
        files = list(THUMB_CACHE_DIR.glob("*.jpg"))
        if len(files) > THUMB_CACHE_MAX:
            files.sort(key=lambda f: f.stat().st_mtime)
            for old in files[: len(files) // 2]:
                old.unlink(missing_ok=True)
    except OSError:
        pass


# Pillow 无法解码视频，mp4/mov 缩略图改用 ffmpeg 提取首帧
# （打包环境优先用 CI 裁剪编译的最小化 ffmpeg，其余情况用 imageio-ffmpeg 自带完整静态二进制）
_VIDEO_EXTS = {".mp4", ".mov"}
# 相机 RAW 文件 Pillow 同样无法解码，但文件内嵌相机生成的 JPEG 预览图，用 rawpy（libraw）提取
_RAW_EXTS = {".cr3", ".cr2", ".raw", ".nef", ".arw", ".dng"}
# ffmpeg 解码首帧是 CPU 密集操作：限制并发，避免一次加载多个视频时打满 CPU
_video_thumb_sem = threading.Semaphore(2)


def _ffmpeg_exe() -> str | None:
    """定位 ffmpeg：优先打包附带的最小化二进制（sys._MEIPASS/ffmpeg/），否则回退 imageio-ffmpeg。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        for name in ("ffmpeg.exe", "ffmpeg"):
            p = Path(base) / "ffmpeg" / name
            if p.is_file():
                return str(p)
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _raw_jpeg(target: Path) -> bytes | None:
    """提取 RAW 文件内嵌的 JPEG 预览图；rawpy 未安装或提取失败返回 None。"""
    try:
        import rawpy
    except ImportError:
        return None
    try:
        with rawpy.imread(str(target)) as raw:
            thumb = raw.extract_thumb()
            if thumb.format == rawpy.ThumbFormat.JPEG:
                return thumb.data
    except Exception:
        return None
    return None


def _video_thumb(target: Path, size: int) -> bytes:
    """用 ffmpeg 提取视频首帧生成 JPEG 缩略图。"""
    exe = _ffmpeg_exe()
    if not exe:
        raise RuntimeError("未找到 ffmpeg，无法生成视频缩略图")
    # PyInstaller 打包后二进制可能丢失执行权限（macOS 常见），确保可执行
    if not os.access(exe, os.X_OK):
        os.chmod(exe, 0o755)
    # -ss 0.1 跳过片头黑帧；scale 在 size 盒子内等比缩放、只缩小不放大（与 Pillow thumbnail 一致）
    cmd = [
        exe, "-nostdin", "-loglevel", "error",
        "-ss", "0.1", "-i", str(target),
        "-frames:v", "1", "-an",
        "-vf", f"scale='min({size},iw)':'min({size},ih)':force_original_aspect_ratio=decrease",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "-",
    ]
    with _video_thumb_sem:
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg 提取视频帧失败: {proc.stderr.decode(errors='replace')[-200:]}")
    return proc.stdout


@app.get("/api/preview")
def preview(path: str | None = None, size: int | None = None, id: str | None = None):
    """预览已备份到 NAS 的文件：仅允许 nas_path 目录内的文件，防目录穿越。
    带 size 时生成缩略图（图片用 Pillow，视频用 ffmpeg 提取首帧，RAW 提取内嵌 JPEG 预览；
    结果磁盘缓存，避免每次请求都解码原文件），否则返回原文件（RAW 返回内嵌 JPEG）。
    """
    backup = BackupTarget.from_config(config)
    if id is not None:
        meta = state.get_synced(id, backup.root)
    else:
        meta = next((meta for _, meta in state.snapshot_synced(backup.root) if meta["dest"] == path), None)
    if not meta:
        raise HTTPException(404, "备份记录不存在")
    try:
        target = backup.checked_path(Path(meta["dest"]))
    except ValueError as error:
        raise HTTPException(400, "文件不在备份目录内") from error
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    if not size:
        # RAW 本体浏览器无法渲染，直出内嵌 JPEG；提取失败时退回原文件
        if target.suffix.lower() in _RAW_EXTS:
            raw_jpeg = _raw_jpeg(target)
            if raw_jpeg:
                return Response(raw_jpeg, media_type="image/jpeg", headers=_CACHE_HEADERS)
        return FileResponse(target, headers=_CACHE_HEADERS)
    cache_file = _thumb_cache_file(str(target), size, target.stat().st_mtime_ns)
    if cache_file.is_file():
        return FileResponse(cache_file, headers=_CACHE_HEADERS)
    try:
        if target.suffix.lower() in _VIDEO_EXTS:
            content = _video_thumb(target, size)
        else:
            from PIL import Image, ImageOps

            # RAW 文件先提取内嵌 JPEG 再缩放，其余直接 Pillow 解码
            raw_jpeg = _raw_jpeg(target) if target.suffix.lower() in _RAW_EXTS else None
            with Image.open(io.BytesIO(raw_jpeg) if raw_jpeg else target) as img:
                img.thumbnail((size, size))
                oriented = ImageOps.exif_transpose(img)
                if oriented.mode not in ("RGB", "L"):
                    oriented = oriented.convert("RGB")
                buf = io.BytesIO()
                oriented.save(buf, "JPEG", quality=80)
                content = buf.getvalue()
    except Exception:
        raise HTTPException(415, "该格式不支持缩略图")
    _write_thumb_cache(cache_file, content)
    return Response(content, media_type="image/jpeg", headers=_CACHE_HEADERS)


STATIC_DIR = Path(__file__).resolve().parent / "static"
if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
