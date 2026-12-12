import asyncio
import hashlib
import logging
import time
from collections import deque
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx

from .backup import (
    BackupTarget, local_sample, media_path, publish_backup,
    run_io, unindexed_backups, verified_local_copy,
)
from .ccapi import CanonCamera, CameraUnreachable, CapabilityUnsupported, EventPollUnsupported, HeadVersion, SyncStopped
from .config import APP_VERSION, Config
from .state import State
from .scan_cache import invalidate_checkpoint, read_checkpoint, save_checkpoint

log = logging.getLogger("sync")

IMAGE_EXTS = {".jpg", ".jpeg", ".cr3", ".cr2", ".heif", ".hif", ".mp4", ".mov"}
REVIEW_BATCH = 3
REVIEW_SECONDS = 2.0
CHECK_BATCH = 16
PRIORITY_BURST = 8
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


def _unchanged(target, meta, stamp):
    try:
        dest = Path(meta["dest"])
        return not dest.is_symlink() and _file_stamp(target.checked_path(dest).stat()) == stamp
    except (OSError, ValueError, RuntimeError):
        return False


class CardChanged(Exception):
    """The in-flight listing can no longer be trusted."""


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
        self.invalidate_scan(restore=True)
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
        self.invalidate_scan(restore=True)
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
                self.invalidate_scan(restore=True)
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
        self.invalidate_scan(restore=True)
        ok = await self.check_camera()
        if ok:
            self.state.set_error(None)
            await self.refresh_camera_info(force=True)
        return ok

    def _clear_info(self):
        self.invalidate_scan(restore=True)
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

    def invalidate_scan(self, *, restore=False, reason=None):
        self._restore_allowed = restore
        self._scan_reason = reason
        self._announced = set()
        self._storage_event = False
        self._storage_reviewed = False
        self._modified = set()
        self._unlocated_change = False
        self._listing = None
        self._recovery_waiting = set()
        self._review_pending = set()
        self._scan_epoch = object()
        self._scan_context = None
        self._probe_seconds = 0.0
        self._observed_versions = {}

    def _card_context(self, target):
        # CCAPI doesn't guarantee a card serial. Separate stable fields from
        # counters which normally change when a photo is added.
        cards = (self.camera_info["storage"] or {}).get("storagelist") or []
        cards = sorted((card for card in cards if isinstance(card, dict)), key=lambda card: str(card.get("name")))
        identity = tuple(tuple(card.get(k) for k in ("name", "maxsize", "serialnumber", "id", "label"))
                         for card in cards)
        counters = tuple((card.get("spacesize"), card.get("contentsnumber")) for card in cards)
        return (target, identity), counters

    @staticmethod
    def _card_changed(previous, current):
        if previous is None:
            return False
        (target, old), _ = previous
        (new_target, new), _ = current
        if target != new_target:
            return True
        if not new:
            return False
        if not old:
            return any(card[2] for card in new)
        # Treat numeric and string representations of the same capacity/ID equally.
        return len(old) != len(new) or any(
            str(a) != str(b) and b not in (None, "") and (a not in (None, "") or i == 2)
            for before, after in zip(old, new)
            for i, (a, b) in enumerate(zip(before, after))
        )

    @staticmethod
    def _retain_card_info(previous, current):
        if previous is None or previous[0][0] != current[0][0]:
            return current
        (target, cards), counters = current
        if not cards:
            return previous
        old = previous[0][1]
        if len(cards) == len(old):
            cards = tuple(tuple(a if b in (None, "") else b for a, b in zip(before, after))
                          for before, after in zip(old, cards))
        return (target, cards), counters

    def _probe_limit(self, count):
        if self._probe_seconds <= 0:
            return count
        return min(count, max(1, int(REVIEW_SECONDS / self._probe_seconds)))

    def _restore_local(self, target, paths, checkpoint, records):
        """Validate the NAS side before a camera sample can be skipped."""
        versions, observed, recovered = {}, {}, []
        for path, (version, sample) in checkpoint.items():
            if self._stop_requested:
                raise SyncStopped()
            if not sample:
                continue
            # Even if this NAS copy is unavailable, a changed camera sample
            # under its name is evidence that the other paths need checking.
            observed[path] = sample
            if not version:
                continue  # Failed probes must be retried, never skipped.
            key = target.file_id(paths[path], version)
            if self.state.is_ignored(key):
                versions[path] = version
                continue
            for old, meta in records.get(path, ()):
                if old is not None and old != key:
                    continue
                try:
                    dest = target.checked_path(Path(meta["dest"]))
                    stamp = _file_stamp(dest.stat())
                    if not verified_local_copy(target, meta, version):
                        continue
                except (OSError, RuntimeError, ValueError):
                    continue
                if old is None:
                    recovered.append((key, meta, version, stamp))
                versions[path] = version
                break
        return versions, observed, recovered

    def _reuse_versions(self, target, paths, restoring):
        old = self.file_versions
        if not restoring and self._scan_context is None:
            return {}
        reusable = {}
        # Freshly checked paths move to the end, including across restarts.
        for path, version in old.items():
            if path not in paths or not isinstance(version, tuple):
                continue
            key = target.file_id(paths[path], version)
            if self.state.is_synced(key) or self.state.is_ignored(key):
                reusable[path] = version
        if restoring and reusable:
            # Sample across the card plus the next path due for review. Repeated
            # reconnects must not starve names between the fixed landmarks.
            ordered = sorted(reusable)
            probes = {ordered[0], ordered[len(ordered) // 2], ordered[-1]}
            for path in reusable:
                if len(probes) == 5:
                    break
                probes.add(path)
            for path in probes:
                reusable.pop(path)
        return reusable

    def _has_card_serial(self):
        cards = (self.camera_info["storage"] or {}).get("storagelist") or []
        if len(cards) != 1 or not isinstance(cards[0], dict):
            return False
        serial = cards[0].get("serialnumber")
        return isinstance(serial, str) and bool(serial.strip().strip("0"))

    def _plan_event_checks(self, paths, context, cached, defer_review):
        """Remove due paths from this poll's skip set, keeping old samples for comparison."""
        announced, self._announced = self._announced, set()
        storage_event, self._storage_event = self._storage_event, False
        # Announcements may be repeated or arrive separately from the storage
        # notification. Verify the named files even when the listing is unchanged.
        for path in announced:
            cached.pop(path, None)
        additions = paths.keys() - self._listing if self._listing is not None else set()
        removed = self._listing - paths.keys() if self._listing is not None else set()
        self.scan.update(added=len(additions), removed=len(removed))
        if additions or removed:
            self._storage_reviewed = False
        if removed and not additions and (len(removed) == 1 or removed <= announced):
            self.scan["reason"] = "pathsRemoved"
            self._storage_reviewed = True
        elif removed:
            storage_event = True
        if additions and self._scan_context and not removed:
            before, after = self._scan_context[1], context[1]
            for (free, _), (new_free, _) in zip(before, after):
                try:
                    if int(new_free) > int(free):
                        storage_event = True
                except (TypeError, ValueError):
                    continue
        needs_review = self._unlocated_change or not self._has_card_serial()
        self._unlocated_change = False
        if cached and storage_event and not self._storage_reviewed and needs_review:
            # Identical notifications carry no generation or transaction ID.
            # Accumulate work once for this listing, even across a restart.
            if not self._review_pending:
                self._review_pending.update(cached)
            self._storage_reviewed = True
            self.scan["reason"] = "storageReview"
        elif announced & paths.keys() and not additions:
            self.scan["reason"] = "namedChange"
        self._listing = set(paths)
        self._review_pending.intersection_update(cached)
        if self._review_pending and not defer_review:
            due = [p for p in cached if p in self._review_pending]
            if storage_event and len(due) >= 3:
                ordered = sorted(due)
                # Always include the oldest unchecked name to prevent starvation.
                landmarks = (due[0], ordered[-1], ordered[len(ordered) // 2], ordered[0])
                due = list(dict.fromkeys(landmarks))
            for path in due[:self._probe_limit(REVIEW_BATCH)]:
                del cached[path]
        self._review_pending.intersection_update(cached)
        self.scan["review_pending"] = len(self._review_pending)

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

    def _backup_index(self, target, candidates, full):
        """Index once, so a small check batch never rescans the whole NAS history."""
        records, exclusions = {}, {}
        for key, meta in self.state.snapshot_synced(target.root):
            try:
                path = media_path(meta["href"])
            except ValueError:
                continue
            records.setdefault(path, []).append((key, meta))
        # A fresh FPK may have only the photo directory. Index before deciding
        # which paths can bypass remote sampling, including mid-scan additions.
        if not full:
            candidates = {p: href for p, href in candidates.items() if p not in records}
        self._recover_paths(target, records, candidates)
        for entry in self.state.ignored_versions(target.root):
            exclusions.setdefault(media_path(entry[1]), []).append(entry)
        # Old exclusions can be opaque IDs without a recoverable path.
        opaque = len(self.state.snapshot_ignored(target.root)) > sum(map(len, exclusions.values()))
        return records, exclusions, opaque

    @staticmethod
    def _recover_paths(target, records, candidates):
        if not candidates:
            return
        claimed = {Path(m["dest"]) for items in records.values() for _, m in items}
        for path, meta in unindexed_backups(target, candidates, claimed):
            records.setdefault(path, []).append((None, meta))

    @staticmethod
    def _media_paths(files):
        paths = {}
        for href in files:
            if Path(href).suffix.lower() in IMAGE_EXTS:
                try:
                    paths.setdefault(media_path(href), href)
                except ValueError:
                    continue
        return paths

    async def _scan_batches(self, cam, target, files, automatic, removed):
        epoch = self._scan_epoch
        context = self._card_context(target)
        last_listing = time.monotonic()
        paths = self._media_paths(files)
        index = None
        restoring = False
        missing_checkpoint = set()
        self.scan.update(files=len(files), total=len(paths))
        if automatic and self._restore_allowed and target.source:
            saved = await run_io(
                read_checkpoint, target, paths, self.state,
            )
            if epoch is not self._scan_epoch:
                raise CardChanged()
            checkpoint = saved.files
            log.info("读取目录缓存：%s，匹配当前路径 %d/%d", saved.status, len(checkpoint), len(paths))
            self._review_pending = saved.pending
            self._storage_reviewed = saved.reviewed
            self._listing = saved.listing
            self._recovery_waiting = saved.recovery
            self.file_versions = {}
            self._scan_context = saved.context
            if saved.status == "invalidated" or self._card_changed(saved.context, context):
                checkpoint = {}
                self._scan_reason = "cardIdentityChanged"
            elif saved.status in {"missingDatabase", "noCameraCheckpoint"} or (
                    saved.status == "loaded" and saved.listing is None):
                missing_checkpoint = paths.keys() - checkpoint.keys()
            if checkpoint:
                self.phase = "matching"
                index = await run_io(self._backup_index, target, paths, True)
                versions, samples, recovered = await run_io(
                    self._restore_local, target, paths, checkpoint, index[0],
                )
                async with self.backup_lock:
                    for key, meta, version, stamp in recovered:
                        if self._stop_requested:
                            raise SyncStopped()
                        if epoch is not self._scan_epoch:
                            raise CardChanged()
                        if await run_io(_unchanged, target, meta, stamp):
                            if self.state.upgrade_version(None, key, meta, version, source=target.source):
                                self.scan["linked"] += 1
                if epoch is not self._scan_epoch:
                    raise CardChanged()
                self.file_versions = versions
                self._observed_versions = samples
                restoring = bool(versions)
                log.info("目录缓存恢复：当前目录 %d 项，匹配缓存 %d 项，本地验证通过 %d 项",
                         len(paths), len(checkpoint), len(versions))
        self._restore_allowed = False
        if self._scan_reason == "cardIdentityChanged" or self._card_changed(self._scan_context, context):
            self._listing = None
            self.file_versions = {}
            self._observed_versions = {}
            self._review_pending.clear()
            self._storage_reviewed = False
            self._scan_reason = "cardIdentityChanged"
        else:
            context = self._retain_card_info(self._scan_context, context)
        cached = self._reuse_versions(target, paths, restoring) if automatic else {}
        if automatic and paths and not cached and not restoring:
            self.scan["reason"] = self._scan_reason or "noReusableCache"
            log.info("目录共 %d 项，原因 %s", len(paths), self.scan["reason"])
        change_reason = self._scan_reason
        self._scan_reason = None
        new_paths = paths.keys() - self._listing if self._listing is not None else set()
        named = self._announced.copy()
        modified, self._modified = self._modified, set()
        self._plan_event_checks(paths, context, cached, restoring or bool(self._recovery_waiting))
        if change_reason:
            self.scan["reason"] = change_reason
        if target.source and (change_reason or not automatic):
            await run_io(invalidate_checkpoint, target)
        observed = self._observed_versions

        self.scan.update(total=len(paths) - len(cached), cached=len(cached), restored=restoring)
        if index is None:
            candidates = {p: href for p, href in paths.items() if p not in cached}
            index = await run_io(self._backup_index, target, candidates, not cached) if candidates else ({}, {}, False)
        records, exclusions, opaque = index
        # Old checkpoints contain completed probes, not a complete directory listing.
        # Leave known NAS names without a probe for bounded recovery. New names
        # without NAS history and explicitly announced changes still run immediately.
        if not automatic or change_reason:
            self._recovery_waiting.clear()
        else:
            self._recovery_waiting.update(missing_checkpoint.intersection(records.keys() | exclusions.keys()))
            self._recovery_waiting.intersection_update(paths)
            self._recovery_waiting.difference_update(named | new_paths)
            budget = 0 if restoring and missing_checkpoint else self._probe_limit(REVIEW_BATCH)
            due = sorted(self._recovery_waiting, reverse=True)[:budget]
            self._recovery_waiting.difference_update(due)
        if self._recovery_waiting:
            self.scan["reason"] = "recoveringHistory"
        self.scan["recovery_pending"] = len(self._recovery_waiting)
        self.scan["total"] -= len(self._recovery_waiting)
        sample_mode = next((v[2].partition(":")[0] for v in observed.values() if v), None)
        # Separate queues allow new shots to jump ahead of unfinished history.
        fresh, history = deque(), deque()
        for path in sorted(paths, reverse=True):
            if path not in cached and path not in self._recovery_waiting:
                if path in new_paths or (path not in records and path not in exclusions):
                    fresh.append(path)
                else:
                    history.append(path)

        if epoch is not self._scan_epoch:
            raise CardChanged()
        # Keep the rotation order separate from the descending display order.
        self.camera_files = files
        self.file_versions = dict(cached)
        self._observed_versions = {p: v for p, v in observed.items() if p in paths}
        self._scan_context = context
        self.pending_count = 0
        if target.source and (fresh or history):
            await self._save_scan(target)
        # Yield each new path immediately. Old paths share a connection per
        # bounded batch; the caller drains each batch before checking the next.
        burst = 0
        while fresh or history:
            if epoch is not self._scan_epoch:
                raise CardChanged()
            if self._stop_requested:
                raise SyncStopped()
            self.active_backup = None
            self.progress["current"] = None
            if automatic and time.monotonic() - last_listing >= self.config.poll_interval:
                # Do not interrupt a transfer or open a second CCAPI connection.
                self.phase = "scanning"
                latest = await cam.list_all_files(on_directory=self._directory_progress)
                last_listing = time.monotonic()
                current = self._media_paths(latest)
                additions = sorted(current.keys() - paths.keys(), reverse=True)
                await self._refresh_storage(cam, self.camera_info)
                updated = self._card_context(target)
                unexpected_removal = (paths.keys() - current.keys()) - removed
                if (self._card_changed(context, updated) or (removed & current.keys())
                        or len(unexpected_removal) > max(1, len(paths) // 2)):
                    if target.source:
                        await run_io(invalidate_checkpoint, target)
                    self.invalidate_scan(reason="directoryReplaced" if unexpected_removal else "cardIdentityChanged")
                    raise CardChanged()
                context = self._retain_card_info(context, updated)
                self._scan_context = context
                if unexpected_removal:
                    fresh = deque(p for p in fresh if p in current)
                    history = deque(p for p in history if p in current)
                    for p in unexpected_removal:
                        cached.pop(p, None)
                        self.file_versions.pop(p, None)
                        self._observed_versions.pop(p, None)
                    self._recovery_waiting.intersection_update(current)
                    self.scan["recovery_pending"] = len(self._recovery_waiting)
                    self._review_pending.intersection_update(current)
                    self.scan.update(cached=len(cached), review_pending=len(self._review_pending))
                    self.scan["removed"] += len(unexpected_removal)
                    self.scan["total"] = self.scan["done"] + len(fresh) + len(history)
                paths = current
                self._listing = set(current)
                self.scan["added"] += len(additions)
                self.camera_files = latest
                self.scan.update(files=len(latest), total=self.scan["total"] + len(additions), current=None)
                if additions:
                    await run_io(self._recover_paths, target, records, {p: current[p] for p in additions})
                fresh.extendleft(reversed(additions))
                if self._stop_requested:
                    raise SyncStopped()
            if not fresh and not history:
                break
            # Bound starvation if new shots keep arriving faster than Wi-Fi.
            if fresh and (not history or burst < PRIORITY_BURST):
                batch = [fresh.popleft()]
                burst += 1
            else:
                burst = 0
                limit = self._probe_limit(CHECK_BATCH) if automatic else CHECK_BATCH
                if fresh:
                    limit = 1
                batch = [history.popleft() for _ in range(min(len(history), limit))]
            reviewing = batch[0] in records or batch[0] in exclusions
            self.phase = "reviewing" if reviewing else "checking"
            # Only a genuinely unseen path can skip the pre-download samples.
            # Use the camera's observed scheme so later checks produce the same ID.
            local_probe = None
            if (automatic and not reviewing and batch[0] not in observed
                    and not opaque and not self.config.delete_after_sync
                    and sample_mode in ("ranges", "head")):
                href = paths[batch[0]]
                self.scan["current"] = href
                async with cam.client(timeout=cam.timeout) as client:
                    size, date = await cam.file_metadata(href, client)
                    version = None
                    if size:
                        local_probe = (size, date, sample_mode)
                    else:
                        # Missing size: keep the original remote size/identity checks.
                        try:
                            sample = await cam.sample_version(href, client, size, date)
                            version = sample[:3] if sample else None
                        except (CameraUnreachable, httpx.HTTPError):
                            pass
                versions = {batch[0]: version}
                self.scan["done"] += 1
            else:
                started = perf_counter()
                versions = await self.read_versions(cam, [paths[p] for p in batch], sync_batch=True)
                elapsed = (perf_counter() - started) / len(versions)
                self._probe_seconds = max(elapsed, self._probe_seconds * 0.8)
                sample_mode = next((v[2].partition(":")[0] for v in versions.values() if v), sample_mode)
            # A new version under an old name also gets immediate service.
            # Return the untouched suffix to the front in its original order.
            if len(versions) < len(batch):
                history.extendleft(reversed(batch[len(versions):]))
                batch = list(versions)
            if self._stop_requested:
                raise SyncStopped()
            self.scan["current"] = None
            unexpected_change = any(
                p not in modified and self._version_changed(observed.get(p), v) for p, v in versions.items()
            )
            if unexpected_change and (cached or self._recovery_waiting) and not self._has_card_serial():
                # New evidence invalidates every unchecked proof for this card.
                if target.source:
                    await run_io(invalidate_checkpoint, target)
                remaining = sorted(cached, reverse=True)
                for path in remaining:
                    del self.file_versions[path]
                    self._observed_versions.pop(path, None)
                history.extend(remaining)
                history.extend(sorted(self._recovery_waiting, reverse=True))
                self._recovery_waiting.clear()
                self.scan["recovery_pending"] = 0
                cached = {}
                await run_io(self._recover_paths, target, records, paths)
                self._review_pending.clear()
                self.scan.update(total=len(paths), cached=0, restored=False, reason="sampleMismatch", review_pending=0)
                log.info("旧文件样本变化，扩大至整卡核对 %d 项", len(paths))
            # A timeout is not evidence of a swap. Keep the last good sample
            # for comparison on retry, but leave file_versions unresolved.
            for path, value in versions.items():
                self._observed_versions[path] = value or observed.get(path)
            known, uncertain = set(), set()
            if reviewing:
                self.phase = "matching"
                known, matches, uncertain = await run_io(
                    self._match_backups, target, versions,
                    [record for p in batch for record in records.get(p, ())],
                    [entry for p in batch for entry in exclusions.get(p, ())],
                )
                async with self.backup_lock:
                    if self._stop_requested:
                        raise SyncStopped()
                    if epoch is not self._scan_epoch:
                        raise CardChanged()
                    for old, new, meta, version, preserve, stamp in matches:
                        if stamp is not None and not await run_io(_unchanged, target, meta, stamp):
                            uncertain.add(media_path(meta["href"]))
                            continue
                        linked = self.state.upgrade_version(
                            old, new, meta, version, source=target.source, preserve=preserve,
                        )
                        if linked and old != new:
                            self.scan["linked"] += 1
            self.file_versions.update(versions)
            transfers, deferred = [], []
            for path in batch:
                href = paths[path]
                version = versions[path]
                key = target.file_id(href, version)
                if version and (self.state.is_synced(key) or self.state.is_ignored(key)):
                    continue
                if (version is None and path in known) or path in uncertain:
                    deferred.append(href)
                else:
                    sizes = {m["size"] for _, m in records.get(path, ())}
                    if not sizes:
                        reason = "no_record"
                    elif version and version[0] not in sizes:
                        reason = "size_changed"
                    else:
                        reason = "verification_mismatch"
                    transfers.append((href, key, local_probe, reason))
            if epoch is not self._scan_epoch:
                raise CardChanged()
            yield transfers, deferred
        if epoch is not self._scan_epoch:
            raise CardChanged()
        if removed:
            deleted_hrefs = {paths.get(p) for p in removed}
            self.camera_files = [href for href in self.camera_files if href not in deleted_hrefs]
            self._listing.difference_update(removed)
            for path in removed:
                self.file_versions.pop(path, None)
                self._observed_versions.pop(path, None)
            self.scan["files"] = len(self.camera_files)
        self._scan_context = context

    async def read_versions(self, cam, files, *, sync_batch=False):
        """Sync yields on a potential transfer. Manual record linking needs the whole list."""
        versions = {}
        target = self.backup_target()
        async with cam.client(timeout=cam.timeout) as client:
            for href in files:
                if sync_batch and self._stop_requested:
                    raise SyncStopped()
                if Path(href).suffix.lower() not in IMAGE_EXTS:
                    continue
                try:
                    path = media_path(href)
                except ValueError:
                    continue
                if path not in versions:
                    if sync_batch:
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
                    if sync_batch:
                        self.scan["done"] += 1
                        if versions[path]:
                            key = target.file_id(href, versions[path])
                            if not self.state.is_synced(key) and not self.state.is_ignored(key):
                                break  # Close the probe connection before a possible download.
        return versions

    def _match_backups(self, target, versions, records, exclusions):
        """Reconcile missing dates and pre-upgrade records before any original transfer."""
        known = set()
        uncertain = set()
        matches = []
        for key, meta in records:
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
                matches.append((key, key, meta, version, False, None))
            if self.state.is_synced(new_id) or self.state.is_ignored(new_id):
                continue
            if target.source and meta.get("source") and meta["source"] != target.source:
                continue  # Never rebind a known different body.
            date_changed = (isinstance(previous, (list, tuple)) and previous[1] and version[1]
                            and previous[1] != version[1])
            if key is None or previous is None or target.file_id(href, previous) != key or date_changed:
                # Address hashes are irreversible. Verify the local file instead
                # of relying on the old IP being available after reinstallation.
                try:
                    dest = target.checked_path(Path(meta["dest"]))
                    stamp = _file_stamp(dest.stat())
                    if verified_local_copy(target, meta, version):
                        if isinstance(previous, str) and _legacy_checksum(dest, stamp) != previous:
                            continue
                        if key and previous is None and not version[1] and version[2].startswith("prefix:"):
                            uncertain.add(path)  # A legacy prefix alone cannot identify the old binding.
                            continue
                        if isinstance(previous, (list, tuple)) and previous[1] and not version[1]:
                            version = (version[0], previous[1], version[2])
                            versions[path] = version
                            new_id = target.file_id(href, version)
                        # With no serial keep the former address binding too, unless
                        # this is an upgrade of the current address's own ID.
                        owned = key == target.file_id(href) or (previous and target.file_id(href, previous) == key)
                        if key and not target.source and previous is None and version[2].startswith("head:"):
                            prefix = local_sample(Path(meta["dest"]), version[0], "prefix")
                            if prefix:
                                owned = owned or key == target.file_id(href, (*version[:2], "prefix:" + prefix))
                        matches.append((key, new_id, meta, version, not (target.source or owned), stamp))
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, RuntimeError):
                    uncertain.add(path)
                continue
            stamp = None
            if isinstance(previous, (list, tuple)):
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
            else:
                # Full-download fallback records carry the NAS checksum.
                try:
                    dest = target.checked_path(Path(meta["dest"]))
                    stamp = _file_stamp(dest.stat())
                    if not verified_local_copy(target, meta, version):
                        continue
                    if _legacy_checksum(dest, stamp) != previous:
                        continue
                except (OSError, ValueError, RuntimeError):
                    continue
            matches.append((key, new_id, meta, version, False, stamp))
        for key, href, previous in exclusions:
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
        if automatic and self.state.sync_paused:
            return {"skipped": True, "reason": "paused"}
        self._stop_requested = False
        self.syncing = True
        self.phase = "scanning"
        self.scan = {"files": None, "total": 0, "done": 0, "cached": 0, "linked": 0, "current": None}
        config = self.config
        target = None
        checkpoint_epoch = self._scan_epoch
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
            if checkpoint_epoch is not self._scan_epoch:
                raise CardChanged()
            removed = set()
            failed: list[tuple[str, str]] = []
            deleted = delete_failed = unverified = 0
            checkpoint_at = asyncio.get_running_loop().time()
            async for transfers, deferred in self._scan_batches(cam, target, files, automatic, removed):
                if target.source and asyncio.get_running_loop().time() - checkpoint_at >= 30:
                    await self.state.flush(force=True)
                    if checkpoint_epoch is not self._scan_epoch:
                        raise CardChanged()
                    await self._save_scan(target)
                    checkpoint_at = asyncio.get_running_loop().time()
                self.pending_count += len(deferred) + len(transfers)
                unverified += len(deferred)
                failed.extend((href, "无法核对相机文件") for href in deferred)
                if not transfers:
                    continue
                self.phase = "transferring"
                self.progress["total"] += len(transfers)
                for cam_path, file_id, local_probe, reason in transfers:
                    if self._stop_requested:
                        raise SyncStopped()
                    try:
                        self.active_backup = None
                        self.progress.update(current=cam_path, reason=reason)
                        log.info("下载原图 %s (%s)", cam_path, reason)
                        path = media_path(cam_path)
                        version = self.file_versions.get(path)
                        dest, size, file_id = await self._download(
                            cam, target, cam_path, file_id, version, local_probe
                        )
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
                                    removed.add(path)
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
            if self._stop_requested:
                raise SyncStopped()
            self.recount_pending()
            self.phase = "saving"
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
            if self.progress["total"] or failed:
                log.info("同步完成：%s", result)
            return result
        except CardChanged:
            self._config_changed.set()
            log.info("存储卡信息已变化，丢弃旧队列并重新扫描")
            self.state.set_error("存储卡信息已变化，将重新扫描", "Storage changed. Scanning the card again.")
            return {"skipped": True, "reason": "card_changed"}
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
            self.scan["current"] = None
            self.progress["current"] = None
            try:
                await self.state.flush(force=True)
                # A completed listing can contain failed transfers. The checkpoint
                # excludes their versions so those paths alone are retried.
                if (target and target.source and self._scan_context and checkpoint_epoch is self._scan_epoch
                        and (self.scan["done"] or self.scan.get("removed") or self.scan.get("added"))):
                    await self._save_scan(target)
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

    async def _save_scan(self, target):
        await run_io(save_checkpoint, target, self._scan_context, self.file_versions, self._observed_versions,
                     self.state, self._review_pending, self._storage_reviewed,
                     self._listing, self._recovery_waiting)

    async def _download(self, cam: CanonCamera, target: BackupTarget, href: str, file_id: str, version, local_probe=None) -> tuple[Path | None, int, str]:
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
            if local_probe:
                expected, date, mode = local_probe
                if size != expected:
                    raise ValueError("相机文件大小已变化，将在下次同步时重新核对")
                digest = await run_io(local_sample, temp, size, mode)
                if not digest:
                    raise ValueError("无法核对下载的文件")
                version = (size, date, mode + ":" + digest)
                file_id = target.file_id(href, version)
                path = media_path(href)
                self.file_versions[path] = self._observed_versions[path] = version
                if self.state.is_synced(file_id) or self.state.is_ignored(file_id):
                    return None, size, file_id
            elif version is None:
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
                self.state.mark_synced(file_id, size, published, href=href, root=target.root,
                                       version=version, source=target.source)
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
            if not value or (isinstance(value, str) and value.lower() in {"false", "0"}):
                continue
            if key in {"cardchanged", "cardremoved", "cardinserted", "cardformatted", "storageformatted",
                       "storageremoved", "storageadded"}:
                self.invalidate_scan(reason="cardIdentityChanged")
                return
            if key in {"addedcontents", "changedcontents", "modifiedcontents", "deletedcontents"}:
                names = set()
                items = [value]
                while items:
                    item = items.pop()
                    if isinstance(item, dict):
                        items.append(item.get("path"))
                    elif isinstance(item, list):
                        items.extend(item)
                    elif isinstance(item, str):
                        try:
                            names.add(media_path(item))
                        except ValueError:
                            pass
                self._announced.update(names)
                if key in {"modifiedcontents", "changedcontents"}:
                    self._modified.update(names)
                    self._unlocated_change |= not names
                if not names:
                    self._storage_event = True
            elif "storage" in key or "card" in key:
                self._storage_event = True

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
                    async with asyncio.timeout(deadline - time.monotonic()):
                        events = await cam.event_poll(client=poll_client)
                except TimeoutError:
                    break
                except EventPollUnsupported:
                    log.info("相机不支持事件轮询，降级为定时扫描")
                    self.sync_mode = "poll"
                    self.event_listening = False
                    return False
                except CameraUnreachable:
                    self.camera_online = False
                    self.invalidate_scan()
                    return False
                except httpx.HTTPError as e:
                    # 相机忙碌等场景 polling 可能返回 4xx：记录后降级，下一轮循环重试
                    log.warning("事件轮询出错：%r，5 秒后重试", e)
                    self.event_listening = False
                    await asyncio.sleep(5)
                    return False
                if events:
                    self._handle_card_event(events)
                    if self._scan_reason == "cardIdentityChanged":
                        target = self.backup_target()
                        if target.source:
                            await run_io(invalidate_checkpoint, target)
                    log.info("收到相机事件（%s），立即触发同步", ",".join(events))
                    return True
                # 相机仍未挂起长轮询、立即返回空响应时：限速到约 1 次/秒，避免空转打满相机
                await asyncio.sleep(max(0.0, 1.0 - (time.monotonic() - started)))
        if not self._review_pending:
            self._storage_reviewed = False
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
        self.state.set_sync_paused(True)

    async def resume(self):
        if self.syncing or self.cleaning_duplicates:
            return {"skipped": True, "reason": "busy"}
        self.state.set_sync_paused(False)
        return await self.sync_once(automatic=True)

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
            path = media_path(href)
            if path in self._recovery_waiting:
                continue
            if path not in self.file_versions and (self.syncing or self.phase in ("stopped", "incomplete")):
                continue  # Not checked yet; do not mislabel old files as pending.
            verified = self.file_versions.get(path) is not None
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
            "phase": "stopped" if self.state.sync_paused and not self.syncing else self.phase,
            "sync_paused": self.state.sync_paused,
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
