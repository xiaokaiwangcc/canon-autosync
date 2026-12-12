import asyncio
import hashlib
import logging
import time
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import httpx

from .backup import BackupTarget, local_sample, matches_legacy_backup, media_path, publish_backup, run_io
from .ccapi import CanonCamera, CameraUnreachable, CapabilityUnsupported, EventPollUnsupported, HeadVersion, SyncStopped
from .config import APP_VERSION, Config
from .state import State

log = logging.getLogger("sync")

IMAGE_EXTS = {".jpg", ".jpeg", ".cr3", ".cr2", ".heif", ".hif", ".mp4", ".mov"}
VERIFY_ROUNDS = 20
INFO_REFRESH_INTERVAL = 60  # 电量/温度/卡状态刷新间隔（秒）


@lru_cache(maxsize=8192)
def _legacy_checksum(path, stamp):
    """Avoid rehashing unchanged NAS files during repeated metadata outages."""
    with path.open("rb") as source:
        checksum = "sha256:" + hashlib.file_digest(source, "sha256").hexdigest()
    if _file_stamp(path.stat()) != stamp:
        raise ValueError("Backup changed during verification")
    return checksum


def _file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class SyncEngine:
    def __init__(self, config: Config, state: State):
        self.config = config
        self.state = state
        self.backup_lock = asyncio.Lock()
        self.active_backup = None
        self.cleaning_duplicates = False
        self.syncing = False
        self.camera_online = False
        self.phase = "idle"
        self.scan = {}
        self.invalidate_scan()
        self.camera_files: list[str] = []
        self.file_versions = {}
        self.progress = {"current": None, "done": 0, "total": 0}
        self.camera_info = {
            "device": None,
            "battery": None,
            "temperature": None,
            "storage": None,
        }
        self.camera_warning: tuple[str, str] | None = None
        self.sync_mode = "poll"  # "event" 事件驱动 | "poll" 定时扫描
        self.event_listening = False
        self.pending_count = 0  # 待备份数量缓存，status() 直接读取，避免每次轮询全量遍历
        self._task: asyncio.Task | None = None
        self._info_refreshed_at = 0.0
        self._device_fetched = False
        self._stop_requested = False
        self._camera_client: CanonCamera | None = None
        self._camera_address: tuple[str, int, str, str | None] | None = None
        self._config_changed = asyncio.Event()

    def camera(self) -> CanonCamera:
        address = self.config.camera_connection
        if self._camera_client is None or self._camera_address != address:
            self._camera_client = CanonCamera(
                self.config.camera_ip, self.config.camera_port,
                protocol=self.config.camera_protocol, fingerprint=self.config.camera_fingerprint,
            )
            self._camera_address = address
        return self._camera_client

    def apply_config(self, config: Config) -> None:
        self.invalidate_scan()
        self.phase = "idle"
        self.scan = {}
        self.progress = {"current": None, "done": 0, "total": 0}
        previous = self.config
        self.config = config
        if previous.camera_connection != config.camera_connection:
            self.camera_files = []
            self.file_versions = {}
            self.camera_online = False
            self.camera_warning = None
            self._clear_info()
        self.recount_pending()
        self._config_changed.set()

    async def check_camera(self) -> bool:
        config = self.config
        was_online = self.camera_online
        try:
            await self.camera().ping()
            if config is not self.config:
                return False
            self.camera_online = True
            if not was_online:
                self.invalidate_scan()
                log.info("相机已连接：%s:%s", self.config.camera_ip, self.config.camera_port)
            if not was_online and self.state.last_error:
                self.state.set_error(None)  # 恢复连接后清除错误提示
        except CameraUnreachable as e:
            if config is not self.config:
                return False
            self.camera_online = False
            messages = self._unreachable_messages(e)
            if self.state.error_messages() != messages:
                # 仅在提示变化时写入/记日志，避免离线段每 5 秒刷屏
                log.warning("相机连接失败：%s", e)
                self.state.set_error(*messages)
            self._clear_info()
        except Exception as e:
            if config is not self.config:
                return False
            self.camera_online = False
            log.exception("相机状态检查出错：%s", e)
            self.state.set_error(f"相机状态检查出错：{e}", f"Camera status check failed ({e}).")
            self._clear_info()
        return self.camera_online

    def _unreachable_messages(self, error: CameraUnreachable) -> tuple[str, str]:
        addr = self.camera().base
        return (
            f"相机连接失败（{error}）。请在浏览器中访问 {addr} 检查 CCAPI 是否通畅："
            "能打开说明网络正常，可点击「重试连接」；"
            "打不开请检查相机配置——相机是否开机并连接同一网络、"
            "相机菜单中是否已开启 CCAPI 网络设置、相机 IP 是否发生变化，修改后保存设置再重试。",
            f"Could not connect to the camera. Open {addr}/ccapi/ in a browser to check CCAPI. "
            "If it opens, select Reconnect. Otherwise, check that the camera is on the same network "
            "with CCAPI enabled. If its IP address changed, update Settings and reconnect. "
            f"Camera response ({error.english})",
        )

    async def reconnect(self) -> bool:
        """立即重连相机并刷新设备信息（由前端重试按钮触发）。"""
        self.invalidate_scan()
        ok = await self.check_camera()
        if ok:
            self.state.set_error(None)
            await self.refresh_camera_info(force=True)
        return ok

    def _clear_info(self):
        self.invalidate_scan()
        self.camera_info = {
            "device": None,
            "battery": None,
            "temperature": None,
            "storage": None,
        }
        self._device_fetched = False
        self._info_refreshed_at = 0.0
        self.event_listening = False

    def backup_target(self) -> BackupTarget:
        target = BackupTarget.from_config(self.config)
        device = self.camera_info["device"] or {}
        serial = device.get("serialnumber")
        serial = serial.strip() if isinstance(serial, str) else None
        return replace(target, source=f"serial:{serial}") if serial else target

    async def _read_device(self):
        config = self.config
        try:
            device = await self.camera().device_info()
        except CapabilityUnsupported:
            device = None
        if config is self.config:
            self.camera_info["device"] = device
            self._device_fetched = True

    async def refresh_camera_info(self, force: bool = False) -> None:
        """刷新电量/温度/卡状态（节流）；设备信息仅在首次连接后获取一次。

        CCAPI 原始响应与前端展示/健康检查字段不同名，且新旧固件格式不同，在此统一转换：
        - 旧固件：battery 返回 {"battery": "0"/"1"/"2"/"AC"}，temperature 返回 {"temperature": "normal"}；
        - 新固件（EOS R5/R6/R7 等）：battery 返回 {"level": "high"/"middle"/"low"/"empty" 或 "full"/"partial",
          "name": "LP-E6NH", ...}（实测 R7 固件 1.8.0 返回 level=high），temperature 返回 {"status": "normal"}。
        归一化为前端语义档位 level/status 格式；CCAPI 只有档位无精确百分比，percentage 为档位估算值。
        """
        config = self.config
        cam = self.camera()
        info = self.camera_info
        if not self._device_fetched:
            try:
                await self._read_device()
            except Exception:
                info["device"] = None
        if config is not self.config:
            return
        now = time.monotonic()
        if not force and now - self._info_refreshed_at < INFO_REFRESH_INTERVAL:
            if config.auto_sync:
                await self._refresh_storage(cam, info)
            return
        self._info_refreshed_at = now
        try:
            raw = await cam.battery()
            # 新旧固件电量键不同：新固件 level（high/middle/low/empty 或 full/partial），旧固件 battery（0/1/2/AC）
            level_map = {
                "0": "empty", "1": "middle", "2": "high", "AC": "ac",
                "high": "high", "full": "high",
                "middle": "middle", "partial": "middle",
                "low": "low", "empty": "empty",
            }
            # 档位 → 估算百分比（CCAPI 无精确电量，供前端进度条展示）
            pct_map = {
                "0": 0, "1": 50, "2": 75, "AC": 100,
                "high": 75, "full": 100,
                "middle": 50, "partial": 50,
                "low": 25, "empty": 0,
            }
            raw_level = raw.get("level") or raw.get("battery")
            level = level_map.get(raw_level, "unknown")
            if level == "unknown":
                log.warning("未识别的电池档位 %r，原始响应：%s", raw_level, raw)
            info["battery"] = {
                "level": level,
                "percentage": pct_map.get(raw_level) if raw_level is not None else None,
                "name": raw.get("name"),  # 携带电池型号（如 LP-E6NH），前端展示用
            }
        except Exception:
            info["battery"] = None
        try:
            raw = await cam.temperature()
            # 新固件 status 键，旧固件 temperature 键，取值语义相同（normal/high/error）
            info["temperature"] = {
                "status": raw.get("status") or raw.get("temperature") or "unknown",
            }
        except Exception:
            info["temperature"] = None
        await self._refresh_storage(cam, info)

    async def _refresh_storage(self, cam, info):
        try:
            info["storage"] = await cam.storage()
        except Exception:
            info["storage"] = None

    async def _guard_health(self) -> tuple[str, str] | None:
        """同步前的健康检查，返回阻止同步的原因（None 表示允许）。"""
        temp = self.camera_info.get("temperature") or {}
        if temp.get("status") in ("high", "error"):
            return (
                f"相机温度过高（{temp.get('status')}），暂停同步以防止过热断连",
                "Sync paused. Let the camera cool down before resuming.",
            )
        batt = self.camera_info.get("battery") or {}
        if batt.get("level") == "empty":
            return "相机电量耗尽，暂停同步", "Sync paused because the camera battery is empty."
        # CCAPI 只有三档电量，无 "low" 档："middle"（中等）即应提醒充电
        if batt.get("level") in ("middle", "low"):
            self.camera_warning = (
                "相机电量不足，建议连接充电器后再进行大批量传输",
                "The camera battery is low. Connect a charger before transferring large batches.",
            )
        else:
            self.camera_warning = None
        return None

    def invalidate_scan(self):
        self._scan_context = None
        self._observed_versions = {}

    def _card_context(self, target):
        # CCAPI doesn't guarantee a card serial. Separate stable fields from
        # counters which normally change when a photo is added.
        cards = (self.camera_info["storage"] or {}).get("storagelist") or []
        identity = tuple(tuple(card.get(k) for k in ("name", "maxsize", "serialnumber", "id", "label"))
                         for card in cards)
        counters = tuple((card.get("spacesize"), card.get("contentsnumber")) for card in cards)
        return (target, identity), counters

    def _reuse_versions(self, target, paths, context):
        if self._scan_context is None or self._scan_context[0] != context[0]:
            return {}
        old = self.file_versions
        if not old.keys() <= paths.keys():
            return {}  # Removed paths, card format or replacement.
        before, after = self._scan_context[1], context[1]
        if before != after:
            added = len(paths) - len(old)
            if not added:
                return {}
            # Appending photos cannot increase free space or reduce a slot's
            # file count. A count delta inconsistent with the new paths also
            # warrants a full check, even if every old filename is still there.
            try:
                growth = 0
                for (free, count), (new_free, new_count) in zip(before, after):
                    if free != new_free and int(new_free) > int(free):
                        return {}
                    delta = int(new_count) - int(count)
                    if delta < 0:
                        return {}
                    growth += delta
                if growth != added:
                    return {}
            except (TypeError, ValueError, OverflowError):
                return {}
        reusable = {}
        # Previous scans append freshly checked paths last. Keep that order so
        # new captures cannot starve older names at the end of the directory.
        for path, version in old.items():
            href = paths[path]
            if not isinstance(version, tuple):
                continue
            key = target.file_id(href, version)
            if self.state.is_synced(key) or self.state.is_ignored(key):
                reusable[path] = version
        # Round-robin verification covers a silent swap even when all names,
        # storage statistics and camera identity are indistinguishable.
        if reusable:
            count = (len(reusable) + VERIFY_ROUNDS - 1) // VERIFY_ROUNDS
            for path in list(reusable)[:count]:
                del reusable[path]
        return reusable

    @staticmethod
    def _version_changed(old, new):
        if not new or not isinstance(old, tuple):
            return False
        if old[0] != new[0] or (old[1] and new[1] and old[1] != new[1]):
            return True
        # A change of sampling method also needs verification against the NAS.
        return old[2] != new[2]

    def _directory_progress(self, directory, count):
        if self._stop_requested:
            raise SyncStopped()
        self.scan.update(files=count, current=directory)

    async def _scan_files(self, cam, target, files, automatic):
        paths = {}
        for href in files:
            if Path(href).suffix.lower() in IMAGE_EXTS:
                try:
                    paths.setdefault(media_path(href), href)
                except ValueError:
                    continue
        context = self._card_context(target)
        cached = self._reuse_versions(target, paths, context) if automatic else {}
        self._scan_context = None  # Interrupted scans cannot authorize future reuse.
        work = [href for path, href in paths.items() if path not in cached]
        self.scan.update(files=len(files), total=len(work), cached=len(cached))
        self.phase = "checking"
        checked = await self.read_versions(cam, work, stoppable=True)
        if cached and any(self._version_changed(self._observed_versions.get(p), v) for p, v in checked.items()):
            # A reused name changed. Verify all remaining paths now.
            self.scan.update(total=len(paths), cached=0)
            checked.update(await self.read_versions(cam, [paths[p] for p in cached], stoppable=True))
            cached = {}
        if self._stop_requested:
            raise SyncStopped()
        # Matching can restore a dated record with a different sample format.
        # Compare future probes with what the camera actually returned.
        self._observed_versions = {p: self._observed_versions[p] for p in cached}
        self._observed_versions.update(checked)
        self.phase = "matching"
        self.scan["current"] = None
        return {**cached, **checked}, context

    async def read_versions(self, cam, files, *, stoppable=False):
        versions = {}
        target = self.backup_target()
        async with cam.client(timeout=cam.timeout) as client:
            for href in files:
                if stoppable and self._stop_requested:
                    raise SyncStopped()
                if Path(href).suffix.lower() not in IMAGE_EXTS:
                    continue
                try:
                    path = media_path(href)
                except ValueError:
                    continue
                if path not in versions:
                    if stoppable:
                        self.scan["current"] = href
                    try:
                        version = await cam.file_version(href, client)
                        if isinstance(version, HeadVersion):
                            # Legacy exclusions have no local file left to recheck.
                            old = (version.size, version.date, version.legacy_prefix)
                            version = old if self.state.is_ignored(target.file_id(href, old)) else version[:3]
                        versions[path] = version
                    except (CameraUnreachable, httpx.HTTPError):
                        versions[path] = None
                    if stoppable:
                        self.scan["done"] += 1
        return versions

    def _match_backups(self, target, versions):
        """Reconcile missing dates and pre-upgrade records before any original transfer."""
        known = set()
        uncertain = set()
        matches = []
        for key, meta in self.state.snapshot_synced(target.root):
            if self._stop_requested:
                raise SyncStopped()
            href = meta["href"]
            try:
                path = media_path(href)
            except ValueError:
                continue
            known.add(path)
            version = versions.get(path)
            if not version or version[0] != meta["size"]:
                continue
            new_id = target.file_id(href, version)
            previous = meta.get("file_version")
            if new_id == key and previous is None:
                # Backfill pre-upgrade IDs while metadata is available.
                matches.append((key, key, meta, version))
            if self.state.is_synced(new_id) or self.state.is_ignored(new_id):
                continue
            if previous and target.file_id(href, previous) != key:
                continue  # A different camera owns this record.
            if isinstance(previous, (list, tuple)):
                if previous[1] and version[1] and previous[1] != version[1]:
                    continue
                if previous[2] != version[2]:
                    mode, digest = version[2].split(":", 1)
                    if previous[2].startswith(mode + ":"):
                        continue
                    try:
                        dest = target.checked_path(Path(meta["dest"]))
                        if dest.stat().st_size != version[0] or local_sample(dest, version[0], mode) != digest:
                            continue
                    except (OSError, ValueError, RuntimeError):
                        continue
                if previous[1]:
                    # Keep the stronger dated identity through a temporary info outage.
                    versions[path] = tuple(previous)
                    continue
            elif key == target.file_id(href) and version[1]:
                if not matches_legacy_backup(target, meta, version):
                    continue
            else:
                # Older full-download fallbacks stored only a hash-derived ID.
                # Prove ownership locally instead of fetching the camera original.
                try:
                    dest = target.checked_path(Path(meta["dest"]))
                    mode, digest = version[2].split(":", 1)
                    if dest.stat().st_size != version[0] or local_sample(dest, version[0], mode) != digest:
                        continue
                    if mode == "head" and version[1] and previous is None:
                        old = (version[0], version[1], "prefix:" + local_sample(dest, version[0], "prefix"))
                        if target.file_id(href, old) == key:
                            matches.append((key, new_id, meta, version))
                            continue
                    checksum = _legacy_checksum(dest, _file_stamp(dest.stat()))
                    if target.file_id(href, checksum) != key:
                        # Pre-upgrade dated IDs cannot be reconstructed without a date.
                        # Never claim a different camera's record or download to compare.
                        if not version[1] and previous is None:
                            uncertain.add(path)
                        continue
                except (OSError, ValueError, RuntimeError):
                    continue
            matches.append((key, new_id, meta, version))
        for key, href, previous in self.state.ignored_versions(target.root):
            if target.file_id(href, previous) != key:
                continue
            path = media_path(href)
            known.add(path)
            version = versions.get(path)
            if not version or not isinstance(previous, (list, tuple)):
                continue
            if previous[0] == version[0] and previous[2] == version[2] and not (previous[1] and version[1]):
                versions[path] = tuple(previous)
        return known, matches, uncertain

    def current_id(self, target, href):
        return target.file_id(href, self.file_versions.get(media_path(href)))

    async def sync_once(self, *, automatic=False) -> dict:
        if self.syncing or self.cleaning_duplicates:
            return {"skipped": True, "reason": "正在同步中，已跳过"}
        self._stop_requested = False
        self.syncing = True
        self.phase = "scanning"
        self.scan = {"files": None, "total": 0, "done": 0, "cached": 0, "current": None}
        config = self.config
        self.progress = {"current": None, "done": 0, "total": 0}
        try:
            health_error = await self._guard_health()
            if health_error:
                log.warning("同步被暂停：%s", health_error[0])
                self.state.set_error(*health_error)
                return {"error": health_error[0]}
            await self._read_device()
            target = self.backup_target()
            cam = self.camera()
            files = await cam.list_all_files(on_directory=self._directory_progress)
            versions, context = await self._scan_files(cam, target, files, automatic)
            known, matches, uncertain = await run_io(self._match_backups, target, versions)
            async with self.backup_lock:
                if self._stop_requested:
                    raise SyncStopped()
                for old, new, meta, version in matches:
                    self.state.upgrade_version(old, new, meta, version)
            self.file_versions = versions
            self.camera_files = files
            pending = self.pending_files(target)
            self.pending_count = len(pending)
            failed: list[tuple[str, str]] = []
            transfers = []
            for href, file_id, _ in pending:
                path = media_path(href)
                if (versions.get(path) is None and path in known) or path in uncertain:
                    failed.append((href, "无法核对相机文件"))
                else:
                    transfers.append((href, file_id))
            unverified = len(failed)
            self.phase = "transferring" if transfers else "saving"
            self.progress["total"] = len(transfers)
            if pending:
                log.info("开始同步：待备份 %d 个文件", len(pending))
            deleted = 0
            delete_failed = 0
            for cam_path, file_id in transfers:
                if self._stop_requested:
                    log.info("同步已手动停止（已完成 %d/%d）", self.progress["done"], len(transfers))
                    return {"stopped": True}
                try:
                    self.active_backup = None
                    self.progress["current"] = cam_path
                    path = media_path(cam_path)
                    version = self.file_versions.get(path)
                    dest, size, file_id = await self._download(cam, target, cam_path, file_id, version)
                    if dest is None:
                        self.progress["total"] -= 1
                        self.pending_count = max(0, self.pending_count - 1)
                        continue
                    log.info("已备份 %s → %s（%.1f MB）", cam_path, dest, size / 1024 / 1024)
                    if self.pending_count > 0:
                        self.pending_count -= 1
                    self.progress["done"] += 1
                    if config.delete_after_sync and not self._stop_requested:
                        try:
                            await self.state.flush(force=True)
                            # A card can be replaced while the file or state is being
                            # written. Never delete by a stale path alone.
                            if not self._stop_requested:
                                async with cam.client(timeout=cam.timeout) as client:
                                    fresh = await cam.file_version(cam_path, client)
                                if not fresh or not version or fresh[:3] != version:
                                    raise ValueError("无法确认卡上仍是刚备份的原件，已保留")
                            if not self._stop_requested:
                                await cam.delete(cam_path)
                                deleted += 1
                        except Exception as e:
                            delete_failed += 1
                            log.warning("已备份但删除卡上文件失败：%s（%s）", cam_path, e)
                            self.camera_warning = (
                                f"已备份但删除卡上文件失败：{cam_path}（{e}）",
                                f"Backup complete, but the camera could not delete {cam_path} ({e}).",
                            )
                except SyncStopped:
                    raise
                except (CameraUnreachable, httpx.HTTPError, OSError, ValueError) as e:
                    # 一张文件失败不应阻塞整批；未标记为 synced，下一轮会继续重试。
                    failed.append((cam_path, str(e)))
                    log.warning("备份失败，跳过后继续：%s（%s）", cam_path, e)
            self.phase = "saving"
            self._scan_context = None if delete_failed else context
            self.state.set_last_sync()
            if unverified:
                self.state.set_error(
                    f"{len(failed)} 个文件待重试，其中 {unverified} 个同名文件缺少核对信息，已暂缓下载。请保持相机连接。",
                    f"{len(failed)} files pending retry. Could not verify {unverified} previously seen paths. Keep the camera connected.",
                )
            elif failed:
                count, first_path = len(failed), failed[0][0]
                self.state.set_error(
                    f"{count} 个文件备份失败，将在下次同步时重试：{first_path}",
                    f"Failed backups ({count}). The next sync will retry the affected files, including {first_path}.",
                )
            else:
                self.state.set_error(None)
            result = {"downloaded": self.progress["done"], "failed": len(failed), "deleted": deleted}
            if delete_failed:
                self.phase = "incomplete"
                result["delete_failed"] = delete_failed
            if pending:
                log.info("同步完成：%s", result)
            return result
        except SyncStopped:
            log.info("同步已手动停止（已完成 %d/%d）", self.progress["done"], self.progress["total"])
            return {"stopped": True}
        except CameraUnreachable as e:
            self.camera_online = False
            messages = self._unreachable_messages(e)
            log.warning("同步中断：相机连接失败（%s）", e)
            self.state.set_error(*messages)
            return {"error": messages[0]}
        except Exception as e:
            msg = f"同步出错：{e}"
            log.exception("同步出错：%s", e)
            self.state.set_error(msg, f"Sync failed ({e}).")
            return {"error": msg}
        finally:
            self.active_backup = None
            if self.phase != "saving":
                self.invalidate_scan()
            self.scan["current"] = None
            self.progress["current"] = None
            try:
                await self.state.flush(force=True)
            except OSError as error:
                log.exception("同步记录保存失败")
                self.state.set_error(f"同步记录保存失败：{error}", f"Could not save sync state ({error}).")
            finally:
                self.syncing = False
                if self._stop_requested:
                    self.phase = "stopped"
                elif self.state.last_error or self.phase != "saving":
                    self.phase = "incomplete"
                else:
                    self.phase = "complete"

    async def _download(self, cam: CanonCamera, target: BackupTarget, href: str, file_id: str, version) -> tuple[Path | None, int, str]:
        dest = target.root / media_path(href)
        await run_io(target.prepare_directory, dest)
        temp = dest.with_name(f".canon-autosync-{uuid4().hex}.part")
        try:
            size = await cam.download(
                href, temp,
                should_stop=lambda: self._stop_requested,
                on_slow=self._warn_slow_transfer,
            )
            if self._stop_requested:
                raise SyncStopped()
            if version is None:
                def content_id():
                    digest = hashlib.sha256()
                    with temp.open("rb") as source:
                        while block := source.read(1024 * 1024):
                            digest.update(block)
                    return "sha256:" + digest.hexdigest()

                version = await run_io(content_id)
                file_id = target.file_id(href, version)
                self.file_versions[media_path(href)] = version
                if self.state.is_synced(file_id) or self.state.is_ignored(file_id):
                    return None, size, file_id
            else:
                mode, digest = version[2].split(":", 1)
                if version[0] != size or await run_io(local_sample, temp, size, mode) != digest:
                    raise ValueError("扫描后相机文件已变化，将在下次同步时重新核对")
            async with self.backup_lock:
                published = await run_io(publish_backup, target, temp, dest, file_id)
                self.active_backup = str(published)
                self.state.mark_synced(file_id, size, published, href=href, root=target.root, version=version)
            return published, size, file_id
        finally:
            try:
                await run_io(lambda: temp.unlink(missing_ok=True))
            except OSError:
                log.exception("无法删除未完成的下载：%s", temp)

    def _warn_slow_transfer(self, rate: float) -> None:
        """传输速率持续偏低：提示可能是 Wi-Fi 信号弱，不中止同步。"""
        log.warning("传输速率偏低（%.0f KB/s），可能是 Wi-Fi 信号弱", rate / 1024)
        self.camera_warning = (
            f"传输速率偏低（{rate / 1024:.0f} KB/s），可能是 Wi-Fi 信号弱，"
            "建议将相机靠近路由器后再继续大批量备份",
            f"Slow transfer ({rate / 1024:.0f} KB/s). The Wi-Fi signal may be weak. "
            "Move the camera closer to the router before transferring large batches.",
        )

    def _handle_card_event(self, events):
        for name, value in events.items():
            key = name.lower()
            if any(word in key for word in ("storage", "card", "deleted", "changedcontents", "modifiedcontents")):
                self.invalidate_scan()
                return
            if key == "addedcontents":
                # A newly announced path that already exists may be a reused number.
                try:
                    if not isinstance(value, list) or any(
                        not isinstance(href, str) or media_path(href) in self.file_versions for href in value
                    ):
                        self.invalidate_scan()
                except ValueError:
                    self.invalidate_scan()

    async def _event_wait(self) -> bool:
        """事件驱动等待：收到相机事件返回 True；超过兜底间隔无事件返回 False（触发扫描）。"""
        cam = self.camera()
        self.sync_mode = "event"
        deadline = time.monotonic() + max(self.config.poll_interval, 10)
        # 整个等待窗口复用同一连接：相机对新建连接的轮询立即返回空响应，
        # 只有复用连接长轮询才会真正挂起，事件才能秒级送达
        try:
            client = cam.client()
        except CameraUnreachable:
            self.camera_online = False
            return False
        async with client as poll_client:
            while time.monotonic() < deadline and not self._config_changed.is_set():
                started = time.monotonic()
                try:
                    events = await cam.event_poll(client=poll_client)
                except EventPollUnsupported:
                    log.info("相机不支持事件轮询，降级为定时扫描")
                    self.sync_mode = "poll"
                    self.event_listening = False
                    return False
                except CameraUnreachable:
                    self.camera_online = False
                    return False
                except httpx.HTTPError as e:
                    # 相机忙碌等场景 polling 可能返回 4xx：记录后降级，下一轮循环重试
                    log.warning("事件轮询出错：%r，5 秒后重试", e)
                    self.event_listening = False
                    await asyncio.sleep(5)
                    return False
                if events:
                    self._handle_card_event(events)
                    log.info("收到相机事件（%s），立即触发同步", ",".join(events))
                    return True
                # 相机仍未挂起长轮询、立即返回空响应时：限速到约 1 次/秒，避免空转打满相机
                await asyncio.sleep(max(0.0, 1.0 - (time.monotonic() - started)))
        return False

    async def _loop(self):
        while True:
            try:
                self._config_changed.clear()
                if await self.check_camera():
                    await self.refresh_camera_info()
                    if self._config_changed.is_set():
                        continue
                    if self.config.auto_sync:
                        await self.sync_once(automatic=True)
                    if self.config.sync_on_event:
                        self.event_listening = True
                        changed = await self._event_wait()
                        self.event_listening = False
                        if changed:
                            continue  # 相机有变化，立即重新同步
                        if self.sync_mode == "poll":
                            await self._wait_for_config(self.config.poll_interval)
                    else:
                        self.sync_mode = "poll"
                        await self._wait_for_config(self.config.poll_interval)
                else:
                    await self._wait_for_config(5)
            except Exception as e:
                # 兜底：任何未捕获异常都不能让主循环死亡
                log.exception("同步主循环异常：%r", e)
                await asyncio.sleep(5)

    async def _wait_for_config(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._config_changed.wait(), timeout)
        except TimeoutError:
            pass

    def request_stop(self) -> None:
        """请求停止当前同步（前端「停止同步」按钮触发，下一数据块到达时生效）。"""
        self._stop_requested = True

    def start(self):
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def pending_files(self, target: BackupTarget, include_ignored: bool = False) -> list[tuple[str, str, bool]]:
        pending = {}
        for href in self.camera_files:
            if Path(href).suffix.lower() not in IMAGE_EXTS:
                continue
            try:
                file_id = self.current_id(target, href)
            except ValueError:
                log.warning("跳过无效的相机文件路径：%r", href)
                continue
            verified = self.file_versions.get(media_path(href)) is not None
            ignored = verified and self.state.is_ignored(file_id)
            if (not verified or not self.state.is_synced(file_id)) and (include_ignored or not ignored):
                pending.setdefault(file_id, (href, file_id, ignored))
        return list(pending.values())

    def recount_pending(self) -> None:
        """已备份记录被清空后（如更换备份目录）重算待备份数，让 status 立即反映。"""
        self.pending_count = len(self.pending_files(self.backup_target()))
        if self.pending_count and self.phase == "complete":
            self.phase = "idle"
            self.scan = {}
            self.progress = {"current": None, "done": 0, "total": 0}

    def status(self) -> dict:
        error, error_en = self.state.error_messages()
        root = BackupTarget.from_config(self.config).root
        warning, warning_en = self.camera_warning or (None, None)
        return {
            "camera_online": self.camera_online,
            "camera_ip": self.config.camera_ip,
            "camera_port": self.config.camera_port,
            "ccapi": self.camera().capabilities(),
            "camera": self.camera_info,
            "camera_warning": warning,
            "camera_warning_en": warning_en,
            "sync_mode": self.sync_mode,
            "event_listening": self.event_listening,
            "nas_path": self.config.nas_path,
            "auto_sync": self.config.auto_sync,
            "sync_on_event": self.config.sync_on_event,
            "delete_after_sync": self.config.delete_after_sync,
            "poll_interval": self.config.poll_interval,
            "syncing": self.syncing,
            "phase": self.phase,
            "scan": dict(self.scan),
            "progress": dict(self.progress),
            "camera_file_count": self.scan.get("files") if self.syncing else len(self.camera_files),
            "pending_count": self.pending_count,
            "ignored_count": len(self.state.snapshot_ignored(root)),
            "version": APP_VERSION,
            "synced_count": self.state.synced_count(root),
            "last_sync": self.state.last_sync,
            "last_error": error,
            "last_error_en": error_en,
        }
