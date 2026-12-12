import asyncio
import errno
import io
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app import access, main
from app.backup import BackupTarget, local_sample, matches_legacy_backup, media_path
from app.ccapi import CanonCamera, EventPollUnsupported
from app.config import Config, load_config, save_config
from app.state import State
from app.sync import SyncEngine

PHOTO = "/ccapi/ver130/contents/sd/DCIM/IMG_0001.JPG"
ALIAS = PHOTO.replace("ver130", "ver140")
SECOND = PHOTO.replace("0001", "0002")


class InterruptedStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"x" * (256 * 1024)
        raise httpx.RemoteProtocolError("interrupted")


class BackupBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state_file = self.workspace / "state.json"
        self.enterContext(patch("app.state.STATE_FILE", self.state_file))
        self.config = Config(nas_path=str(self.workspace / "backup"), auto_sync=False)
        self.target = BackupTarget.from_config(self.config)
        self.state = State(self.config)
        self.engine = SyncEngine(self.config, self.state)
        self.camera = CanonCamera(self.config.camera_ip)
        self.camera.device_info = AsyncMock(return_value={})
        self.camera.list_all_files = AsyncMock(return_value=[PHOTO])
        self.camera.file_version = AsyncMock(return_value=(5, "2026-09-06T12:00:00", "prefix:" + hashlib.sha256(b"photo").hexdigest()))
        self.camera.delete = AsyncMock()
        self.engine.camera = lambda: self.camera

    async def sync_response(self, response):
        if response.is_stream_consumed:
            self.camera.file_version.return_value = (
                len(response.content), self.camera.file_version.return_value[1],
                "prefix:" + hashlib.sha256(response.content).hexdigest(),
            )
        transport = httpx.MockTransport(lambda request: response)
        client = httpx.AsyncClient
        with patch("app.ccapi.httpx.AsyncClient", side_effect=lambda **kwargs: client(transport=transport, **kwargs)):
            return await self.engine.sync_once()

    def app_client(self, password=None, host="localhost", peer=("127.0.0.1", 12345)):
        for name in ("config", "state", "engine"):
            self.enterContext(patch.object(main, name, getattr(self, name)))
        self.enterContext(patch.object(main.app.state, "api_password", password))
        self.enterContext(patch("app.config.CONFIG_FILE", self.workspace / "config.json"))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, client=peer),
            base_url=f"http://{host}",
        )

    async def prime_auto_scan(self, count):
        files = [PHOTO.replace("0001", f"{n:04}") for n in range(count)]
        self.camera.list_all_files.return_value = files
        self.engine.camera_info["storage"] = {"storagelist": [
            {"name": "card1", "maxsize": 100000, "spacesize": 90000, "contentsnumber": count}
        ]}
        version = self.camera.file_version.return_value
        for href in files:
            dest = self.target.root / media_path(href)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"photo")
            self.state.mark_synced(self.target.file_id(href, version), 5, dest, href=href,
                                   root=self.target.root, version=version)
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.assertEqual(self.camera.file_version.await_count, count)
        self.camera.file_version.reset_mock()
        return files

    def seed_serial_records(self, count=30):
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.engine.camera_info["device"] = self.camera.device_info.return_value
        self.target = self.engine.backup_target()
        files = [PHOTO.replace("0001", f"{n:04}") for n in range(count)]
        self.camera.list_all_files.return_value = files
        self.engine.camera_info["storage"] = {"storagelist": [
            {"name": "card1", "maxsize": 100000, "spacesize": 90000, "contentsnumber": count}
        ]}
        version = self.camera.file_version.return_value
        for href in files:
            dest = self.target.root / media_path(href)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"photo")
            self.state.mark_synced(self.target.file_id(href, version), 5, dest, href=href,
                                   root=self.target.root, version=version)
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected original request"))
        return files

    def restart_engine(self):
        storage = self.engine.camera_info["storage"]
        self.state = State(self.config)
        self.engine = SyncEngine(self.config, self.state)
        self.engine.camera_info["storage"] = storage
        self.engine.camera = lambda: self.camera
        self.camera.file_version.reset_mock()

    async def test_upgrade_reinstall_and_ip_change_use_five_camera_checks(self):
        files = self.seed_serial_records()
        db = self.target.root / ".canon-autosync" / "cache.db"
        await self.state.flush(force=True)
        self.assertFalse(db.exists())
        first = await self.engine.sync_once(automatic=True)
        self.assertEqual((first["downloaded"], first["failed"]), (0, 0))
        self.assertEqual(self.camera.file_version.await_count, 5)
        self.assertTrue(db.is_file())
        first_checks = {c.args[0] for c in self.camera.file_version.await_args_list}
        self.assertTrue({files[0], files[15], files[-1]} <= first_checks)
        self.state_file.unlink()  # FPK data was cleared, NAS directory survived.
        self.config = self.config.model_copy(update={"camera_ip": "192.0.2.10", "delete_after_sync": True})
        self.restart_engine()
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["downloaded"], result["failed"], result["deleted"]), (0, 0, 0))
        self.assertEqual(self.engine.scan["cached"], 25)
        self.assertEqual(self.engine.scan["linked"], 30)
        self.assertEqual(self.camera.file_version.await_count, 5)
        self.assertNotEqual(first_checks, {c.args[0] for c in self.camera.file_version.await_args_list})
        self.assertEqual(State(self.config).synced_count(self.target.root), 30)
        self.camera.file_version.reset_mock()
        for _ in range(len(files)):
            if not self.engine.scan["review_pending"]:
                break
            await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["review_pending"], 0)
        self.camera.file_version.reset_mock()
        stamp = db.stat().st_mtime_ns
        await self.engine.sync_once(automatic=True)
        self.camera.file_version.assert_not_awaited()
        self.assertEqual(db.stat().st_mtime_ns, stamp)
        self.camera.download.assert_not_awaited()
        self.camera.delete.assert_not_awaited()

    async def test_reinstall_after_single_transfer_failure_retries_only_that_photo(self):
        files = self.seed_serial_records()
        new = PHOTO.replace("0001", "0030")
        files.append(new)
        self.engine.camera_info["storage"]["storagelist"][0]["contentsnumber"] = len(files)
        self.camera.download.side_effect = OSError("Interrupted transfer")
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 1)
        self.state_file.unlink()
        self.restart_engine()

        async def download(href, dest, **kwargs):
            self.assertEqual(href, new)
            return dest.write_bytes(b"photo")

        self.camera.download.side_effect = download
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["failed"], result["downloaded"]), (0, 1))
        self.assertEqual(self.camera.file_version.await_count, 6)
        self.assertEqual(self.engine.scan["cached"], 25)
        self.assertEqual([call.args[0] for call in self.camera.download.await_args_list], [new, new])

    async def test_reinstall_missing_local_sample_still_detects_card_replacement(self):
        files = self.seed_serial_records()
        await self.engine.sync_once(automatic=True)
        self.state_file.unlink()
        (self.target.root / media_path(files[7])).unlink()
        self.restart_engine()
        original = self.camera.file_version.return_value
        replacement = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        changed = {files[7], files[13]}
        self.camera.file_version.side_effect = lambda href, client: replacement if href in changed else original

        async def download(href, dest, **kwargs):
            self.assertIn(href, changed)
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = download
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["failed"], result["downloaded"]), (0, 2))
        self.assertEqual(self.camera.file_version.await_count, 30)
        self.assertEqual((self.target.root / media_path(files[13])).read_bytes(), b"photo")

    async def test_persistent_cache_swap_and_manual_bypass(self):
        files = self.seed_serial_records()
        await self.engine.sync_once(automatic=True)
        self.restart_engine()
        changed = {files[15], files[11]}
        original = self.camera.file_version.return_value
        version = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: version if href in changed else original
        async def download(href, dest, **kwargs):
            self.assertIn(href, changed)
            return dest.write_bytes(b"other")
        self.camera.download.side_effect = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 2)
        self.assertEqual(self.camera.file_version.await_count, 30)
        for href in changed:
            self.assertEqual((self.target.root / media_path(href)).read_bytes(), b"photo")
        self.restart_engine()
        self.engine.camera_info["storage"]["storagelist"][0]["serialnumber"] = "another"
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.assertEqual(self.camera.file_version.await_count, 30)
        self.restart_engine()
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        self.assertEqual(self.camera.file_version.await_count, 30)
        self.assertEqual(self.camera.download.await_count, 2)

    async def test_restarts_advance_probes_until_silent_swap_is_found(self):
        files = self.seed_serial_records()
        await self.engine.sync_once(automatic=True)
        original = self.camera.file_version.return_value
        replacement = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        # Only one photo differs, away from the first, middle and last names.
        candidates = [p for p in self.engine.file_versions
                      if p not in {media_path(files[i]) for i in (0, 15, -1)}]
        changed = next(href for href in files if media_path(href) == candidates[7])
        self.camera.file_version.side_effect = lambda href, client: replacement if href == changed else original

        async def download(href, dest, **kwargs):
            self.assertEqual(href, changed)
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = download
        for attempt in range(4):
            self.restart_engine()
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(result["downloaded"], int(attempt == 3))
            self.assertEqual(self.camera.file_version.await_count, 30 if attempt == 3 else 5)
        self.assertEqual((self.target.root / media_path(changed)).read_bytes(), b"photo")
        self.restart_engine()
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.camera.download.assert_awaited_once()

    async def test_cache_corruption_and_interruption_are_safe(self):
        self.seed_serial_records()
        db = self.target.root / ".canon-autosync" / "cache.db"
        await self.engine.sync_once(automatic=True)
        self.restart_engine()
        async def stop(href, client):
            self.engine.request_stop()
            return self.camera.file_version.return_value
        self.camera.file_version.side_effect = stop
        self.assertTrue((await self.engine.sync_once(automatic=True))["stopped"])
        self.assertTrue(self.state.sync_paused)
        self.camera.file_version.side_effect = None
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE scans SET digest='bad'")
        self.restart_engine()
        self.assertEqual((await self.engine.resume())["failed"], 0)
        self.assertEqual(self.camera.file_version.await_count, 30)
        self.restart_engine()
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 0)
        self.assertEqual(self.camera.file_version.await_count, 5)
        self.camera.download.assert_not_awaited()

    async def test_automatic_poll_rotates_checks_and_always_checks_new_files(self):
        # Test the fast-link schedule independently of OS HTTP client setup time.
        self.enterContext(patch("app.sync.perf_counter", return_value=0.0))
        files = await self.prime_auto_scan(411)
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected download"))
        visited = set()
        for _ in range(3):
            self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 0)
        self.camera.file_version.assert_not_awaited()
        self.engine._handle_card_event({"storagechanged": True})
        for _ in range(137):
            self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 0)
            self.assertEqual(self.camera.file_version.await_count, 3)
            self.assertEqual(self.engine.scan["cached"], 408)
            visited.update(call.args[0] for call in self.camera.file_version.await_args_list)
            self.camera.file_version.reset_mock()
        self.assertEqual(visited, set(files))
        self.camera.download.assert_not_awaited()
        added = PHOTO.replace("0001", "0999")
        self.camera.list_all_files.return_value = files + [added]
        self.engine.camera_info["storage"]["storagelist"][0]["contentsnumber"] += 1
        self.engine._handle_card_event({"addedcontents": [added]})
        async def download(href, dest, **kwargs):
            self.assertEqual(href, added)
            dest.write_bytes(b"photo")
            return 5
        self.camera.download = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        # A confirmed append inside the same polling window only needs the new path.
        self.assertEqual(self.camera.file_version.await_count, 1)
        self.assertEqual(self.engine.scan["cached"], 411)
        self.camera.file_version.reset_mock()
        next_photo = PHOTO.replace("0001", "1000")
        self.camera.list_all_files.return_value.append(next_photo)
        self.engine.camera_info["storage"]["storagelist"][0]["contentsnumber"] += 1
        added = next_photo
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.assertEqual(self.camera.file_version.await_count, 1)

    async def test_reconnect_during_review_cannot_publish_stale_cache(self):
        await self.prime_auto_scan(40)
        async def reconnect(href, client):
            self.engine.invalidate_scan()
            return self.camera.file_version.return_value
        self.camera.file_version.side_effect = reconnect
        self.engine._handle_card_event({"storagechanged": True})
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["reason"], "card_changed")
        self.assertIsNone(self.engine._scan_context)
        self.camera.file_version.side_effect = None
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.assertEqual(self.engine.scan["done"], 40)

    async def test_burst_cannot_starve_old_name_after_swap(self):
        files = await self.prime_auto_scan(40)
        added = [PHOTO.replace("0001", f"{n:04}") for n in range(100, 112)]
        self.camera.list_all_files.return_value = files + added
        card = self.engine.camera_info["storage"]["storagelist"][0]
        card.update(contentsnumber=52, serialnumber="replacement")
        original = self.camera.file_version.return_value
        changed = files[-1]
        async def sample(href, client):
            if href == changed:
                return (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
            return original
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"other" if href == changed else b"photo")
            return 5
        self.camera.file_version.side_effect = sample
        self.camera.download = AsyncMock(side_effect=download)
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 13)
        order = [call.args[0] for call in self.camera.download.await_args_list]
        self.assertEqual(order[:8], added[::-1][:8])
        self.assertEqual(order[8], changed)
        self.assertEqual(self.engine.scan["cached"], 0)
        self.assertEqual((self.target.root / media_path(changed)).read_bytes(), b"photo")

    async def test_slow_wifi_limits_rotation_but_still_detects_silent_swap(self):
        files = await self.prime_auto_scan(411)
        original = self.camera.file_version.return_value
        changed = files[-2]
        async def sample(href, client):
            if href == changed:
                return (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
            return original
        async def download(href, dest, **kwargs):
            self.assertEqual(href, changed)
            dest.write_bytes(b"other")
            return 5
        self.camera.file_version.side_effect = sample
        self.camera.download = download
        self.engine._handle_card_event({"storagechanged": True})
        self.engine._probe_seconds = 2.5
        with patch("app.sync.perf_counter", side_effect=[0, 2.5]):
            self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.engine._handle_card_event({"storagechanged": True})
        self.assertEqual(self.engine.scan["cached"], 410)
        self.assertEqual(self.camera.file_version.await_count, 1)
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.assertEqual(self.engine.scan["done"], 411)
        self.assertEqual(self.engine.scan["cached"], 0)

    async def test_new_photo_samples_locally_then_matches_remote_without_retransfer(self):
        del self.camera.file_version
        self.camera.list_all_files.return_value = [PHOTO, SECOND]
        calls = []
        data = bytes(range(256)) * 400
        def respond(request):
            span = request.headers.get("range")
            calls.append((request.url.path, request.url.query, span))
            if request.url.query:
                return httpx.Response(200, json={"filesize": len(data), "lastmodifieddate": "2026-09-06T12:00:00"})
            if span:
                start, end = map(int, span[6:].split("-"))
                return httpx.Response(206, content=data[start:end+1],
                                      headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"})
            return httpx.Response(200, content=data)
        self.camera.client = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond), **kw)
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 2)
        self.assertEqual([c for c in calls if c[0] == PHOTO],
                         [(PHOTO, b"kind=info", None), (PHOTO, b"", None)])
        self.assertEqual(len([c for c in calls if c[0] == SECOND]), 5)
        calls.clear()
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        self.assertFalse(any(not query and not span for _, query, span in calls))
        self.assertEqual(self.state.synced_count(self.target.root), 2)

    async def test_fast_new_photo_rejects_size_change(self):
        self.camera.file_version.return_value = (5, "", "head:" + hashlib.sha256(b"photo").hexdigest())
        await self.prime_auto_scan(1)
        self.camera.list_all_files.return_value.append(SECOND)
        self.camera.file_metadata = AsyncMock(return_value=(6, ""))
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"photo")
            return 5
        self.camera.download = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 1)
        self.assertFalse((self.target.root / media_path(SECOND)).exists())
        self.camera.file_metadata.return_value = (5, "")
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)

    async def test_new_paths_transfer_before_411_old_checks_even_after_number_wrap(self):
        files = await self.prime_auto_scan(411)
        high = PHOTO.replace("0001", "9999")
        wrapped = PHOTO.replace("DCIM", "DCIM2")
        low = PHOTO.replace("IMG_0001", "AAA_0001")
        self.camera.list_all_files.return_value = [low, *files, high, wrapped]
        order = []
        async def version(href, client):
            order.append(("check", href))
            return self.camera.file_version.return_value
        async def download(href, dest, **kwargs):
            order.append(("download", href))
            dest.write_bytes(b"photo")
            return 5
        self.camera.file_version.side_effect = version
        self.camera.download = download
        result = await self.engine.sync_once()
        self.assertEqual(result["downloaded"], 3)
        self.assertEqual(order[:6], [(step, href) for href in (wrapped, high, low)
                                     for step in ("check", "download")])
        self.assertEqual(order[6:], [("check", href) for href in reversed(files)])
        self.assertEqual(self.engine.progress["done"], 3)
        self.assertEqual(self.engine.scan["done"], 414)

    async def test_shutter_during_background_check_jumps_ahead_of_next_batch(self):
        # Test the fast-link schedule independently of OS HTTP client setup time.
        self.enterContext(patch("app.sync.perf_counter", return_value=0.0))
        files = await self.prime_auto_scan(40)
        self.engine.invalidate_scan()
        added = PHOTO.replace("0001", "9999")
        self.camera.list_all_files.side_effect = [files, files + [added]]
        card = dict(self.engine.camera_info["storage"]["storagelist"][0], contentsnumber=41)
        self.camera.storage = AsyncMock(return_value={"storagelist": [card]})
        observed = []
        async def download(href, dest, **kwargs):
            observed.append((href, self.engine.scan["done"]))
            dest.write_bytes(b"photo")
            return 5
        self.camera.download = download
        with patch("app.sync.time") as clock:
            clock.monotonic.side_effect = [0, 0, 61, 61, 62, 63]
            result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(observed, [(added, 17)])
        self.assertEqual(self.engine.scan["done"], 41)
        self.assertEqual(self.engine.scan["total"], 41)
        self.assertEqual(self.engine.pending_count, 0)

    async def test_reused_filename_transfers_before_the_rest_of_its_batch(self):
        files = await self.prime_auto_scan(35)
        original = self.camera.file_version.return_value
        async def sample(href, client):
            if href == files[-1]:
                return (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
            return original
        async def download(href, dest, **kwargs):
            self.assertEqual(self.engine.scan["done"], 1)
            dest.write_bytes(b"other")
            return 5
        self.camera.file_version.side_effect = sample
        self.camera.download = download
        result = await self.engine.sync_once()
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual([call.args[0] for call in self.camera.file_version.await_args_list], files[::-1])
        self.assertEqual(self.state.synced_count(self.target.root), 36)

    async def test_directory_replacement_between_batches_invalidates_old_queue(self):
        files = await self.prime_auto_scan(35)
        self.engine.invalidate_scan()
        latest = [files[-1], files[0]]
        self.camera.list_all_files.side_effect = [files, latest, latest]
        self.camera.storage = AsyncMock(return_value=self.engine.camera_info["storage"])
        with patch("app.sync.time") as clock:
            clock.monotonic.side_effect = [0, 0, 61, 61]
            result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["reason"], "card_changed")
        self.assertTrue(self.engine._config_changed.is_set())
        self.assertEqual(self.camera.file_version.await_count, 16)
        self.assertIsNone(self.engine._scan_context)
        self.camera.file_version.return_value = (
            5, "2026-09-06T12:00:00", "prefix:" + hashlib.sha256(b"other").hexdigest())
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"other")
            return 5
        self.camera.download = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 2)
        self.assertEqual(self.state.synced_count(self.target.root), 37)
        self.assertEqual(self.engine.scan["cached"], 0)

    async def test_priority_transfer_survives_stop_and_recheck(self):
        files = await self.prime_auto_scan(35)
        added = PHOTO.replace("0001", "9999")
        self.camera.list_all_files.return_value = [*files, added]
        async def version(href, client):
            if href != added:
                self.engine.request_stop()
            return self.camera.file_version.return_value
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"photo")
            return 5
        self.camera.file_version.side_effect = version
        self.camera.download = AsyncMock(side_effect=download)
        self.assertTrue((await self.engine.sync_once())["stopped"])
        self.camera.download.assert_awaited_once()
        self.assertEqual(State(self.config).synced_count(self.target.root), 36)
        self.camera.file_version.side_effect = None
        self.assertEqual((await self.engine.resume())["downloaded"], 0)
        self.assertEqual(self.engine.scan["done"], 35)
        self.camera.download.assert_awaited_once()

    async def test_silent_card_swap_expands_check_on_first_changed_sample(self):
        files = await self.prime_auto_scan(40)
        original = self.camera.file_version.return_value
        swapped = {files[-2], files[-3]}
        async def sample(href, client):
            if href in swapped:
                return (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
            return original
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"other")
            return 5
        self.camera.file_version.side_effect = sample
        self.camera.download = AsyncMock(side_effect=download)
        self.engine._handle_card_event({"storagechanged": True})
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.engine._handle_card_event({"storagechanged": True})
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 2)
        self.assertEqual(self.engine.scan["done"], 40)
        self.assertEqual(self.engine.scan["cached"], 0)
        self.assertEqual({call.args[0] for call in self.camera.download.await_args_list}, swapped)
        self.assertEqual(self.state.synced_count(self.target.root), 42)
        for href in swapped:
            self.assertEqual((self.target.root / media_path(href)).read_bytes(), b"photo")

    async def test_storage_event_with_confirmed_append_preserves_412_cached_files(self):
        files = await self.prime_auto_scan(412)
        card = self.engine.camera_info["storage"]["storagelist"][0]
        card["serialnumber"] = "same-card"
        await self.engine.sync_once(automatic=True)
        self.camera.file_version.reset_mock()
        new = PHOTO.replace("0001", "0999")
        self.engine._handle_card_event({"storagechanged": True, "addedcontents": [new]})
        self.camera.list_all_files.return_value = files + [new]
        self.engine.camera_info["storage"]["storagelist"][0].update(contentsnumber=413, spacesize=89995)

        async def download(href, dest, **kwargs):
            self.assertEqual(href, new)
            return dest.write_bytes(b"photo")

        self.camera.download = AsyncMock(side_effect=download)
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["downloaded"], result["failed"]), (1, 0))
        self.assertEqual(self.engine.scan["cached"], 412)
        self.assertNotIn("reason", self.engine.scan)
        self.camera.file_version.assert_awaited_once()
        self.camera.download.assert_awaited_once()

    async def test_duplicate_notifications_check_only_named_file_then_detect_replacement(self):
        files = await self.prime_auto_scan(40)
        name = files[14]
        event = {"addedcontents": [name, name.replace("ver130", "ver140")]}
        for _ in range(2):
            self.engine._handle_card_event(event)
        self.camera.download = AsyncMock(side_effect=AssertionError("Repeated original"))
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["downloaded"], result["failed"]), (0, 0))
        self.assertEqual([c.args[0] for c in self.camera.file_version.await_args_list], [name])
        self.camera.download.assert_not_awaited()
        self.camera.file_version.reset_mock()
        self.engine._handle_card_event(event)
        original = self.camera.file_version.return_value
        changed = {name, files[21]}
        replacement = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: replacement if href in changed else original

        async def download(href, dest, **kwargs):
            self.assertIn(href, changed)
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = download
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 2)
        self.assertEqual(self.engine.scan["reason"], "sampleMismatch")
        self.assertEqual(self.camera.file_version.await_count, 40)
        self.assertEqual((self.target.root / media_path(name)).read_bytes(), b"photo")

    async def test_restore_timeout_retries_named_sample_after_restart_and_detects_swap(self):
        files = self.seed_serial_records()
        await self.engine.sync_once(automatic=True)
        self.restart_engine()
        old = self.camera.file_version.return_value
        named = files[10]
        self.engine._handle_card_event({"addedcontents": [named]})

        async def timeout(href, client):
            if href == named:
                raise httpx.ReadTimeout("Camera busy")
            return old

        self.camera.file_version.side_effect = timeout
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["downloaded"], result["failed"]), (0, 1))
        self.assertEqual(self.engine.scan["done"], 6)
        self.camera.download.assert_not_awaited()
        self.restart_engine()
        changed = {named, files[17]}
        new = (*old[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: new if href in changed else old

        async def download(href, dest, **kwargs):
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = download
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["downloaded"], result["failed"]), (2, 0))
        self.assertEqual(self.engine.scan["reason"], "sampleMismatch")
        self.assertEqual({c.args[0] for c in self.camera.download.await_args_list}, changed)

    async def test_interrupted_replacement_cannot_restore_old_skip_list(self):
        files = self.seed_serial_records()
        await self.engine.sync_once(automatic=True)
        original = self.camera.file_version.return_value
        changed = {files[11], files[21]}
        replacement = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: replacement if href in changed else original
        self.engine._handle_card_event({"addedcontents": [files[11]]})

        async def stop(href, dest, **kwargs):
            self.engine.request_stop()
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = stop
        self.assertTrue((await self.engine.sync_once(automatic=True))["stopped"])
        self.restart_engine()

        async def download(href, dest, **kwargs):
            self.assertIn(href, changed)
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = download
        result = await self.engine.resume()
        self.assertEqual((result["failed"], result["downloaded"]), (0, 2))
        self.assertEqual(self.camera.file_version.await_count, 30)
        self.restart_engine()
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.assertEqual(self.camera.file_version.await_count, 5)

    async def test_repeated_storage_notifications_finish_one_review(self):
        self.enterContext(patch("app.sync.perf_counter", return_value=0.0))
        files = await self.prime_auto_scan(18)
        self.camera.download = AsyncMock(side_effect=AssertionError("Repeated original"))
        for remaining in (15, 12, 9, 6, 3, 0):
            self.engine._handle_card_event({"storagechanged": True})
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual((result["failed"], result["downloaded"]), (0, 0))
            self.assertEqual(self.engine.scan["review_pending"], remaining)
        self.assertEqual(self.camera.file_version.await_count, 18)
        self.assertEqual({c.args[0] for c in self.camera.file_version.await_args_list}, set(files))
        self.engine._handle_card_event({"storagechanged": "true"})
        await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["done"], 0)
        self.camera.download.assert_not_awaited()

    async def test_interrupted_manual_swap_does_not_reuse_pre_swap_checkpoint(self):
        await self._interrupt_manual_swap(restart=False)

    async def test_interrupted_manual_swap_on_cold_start(self):
        await self._interrupt_manual_swap(restart=True)

    async def _interrupt_manual_swap(self, restart):
        files = self.seed_serial_records()
        await self.engine.sync_once(automatic=True)
        if restart:
            self.restart_engine()
        old = self.camera.file_version.return_value
        changed = files[21]
        new = (*old[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: new if href == changed else old

        async def download(href, dest, **kwargs):
            self.assertEqual(href, changed)
            if self.camera.download.await_count == 1:
                self.engine.request_stop()
            return dest.write_bytes(b"other")

        self.camera.download.side_effect = download
        self.assertTrue((await self.engine.sync_once())["stopped"])
        self.restart_engine()
        result = await self.engine.resume()
        self.assertEqual((result["failed"], result["downloaded"]), (0, 1))
        self.assertEqual((self.target.root / media_path(changed)).read_bytes(), b"photo")

    async def test_slow_storage_review_finishes_without_redownload_or_restart(self):
        files = await self.prime_auto_scan(18)
        self.engine._handle_card_event({"storagechanged": True})
        self.camera.download = AsyncMock(side_effect=AssertionError("Repeated original"))
        for remaining in reversed(range(len(files))):
            self.engine._probe_seconds = 3.0
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual((result["downloaded"], result["failed"]), (0, 0))
            self.assertEqual(self.engine.scan["done"], 1)
            self.assertEqual(self.engine.scan["review_pending"], remaining)
        self.assertEqual({c.args[0] for c in self.camera.file_version.await_args_list}, set(files))
        self.engine._handle_card_event({"storagechanged": "true"})
        await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["done"], 0)
        self.camera.download.assert_not_awaited()

    async def test_split_events_in_either_order_keep_scans_bounded(self):
        files = await self.prime_auto_scan(40)
        card = self.engine.camera_info["storage"]["storagelist"][0]

        async def download(href, dest, **kwargs):
            return dest.write_bytes(b"photo")

        self.camera.download = AsyncMock(side_effect=download)
        for i in range(2):
            name = PHOTO.replace("0001", f"099{i}")
            files.append(name)
            card.update(contentsnumber=len(files), spacesize=card["spacesize"] - 5)
            events = [{"addedcontents": [name]}, {"storagechanged": True}]
            if i:
                events.reverse()
            for event in events:
                self.engine._handle_card_event(event)
                result = await self.engine.sync_once(automatic=True)
                self.assertEqual(result["failed"], 0)
                self.assertLessEqual(self.engine.scan["done"], 4)
        self.assertEqual([c.args[0] for c in self.camera.download.await_args_list], files[-2:])

    async def test_ambiguous_append_finds_hidden_swap_after_reinstall_and_resume(self):
        self.enterContext(patch("app.sync.perf_counter", return_value=0.0))
        files = self.seed_serial_records(412)
        await self.engine.sync_once()
        new, changed = PHOTO.replace("0001", "0999"), files[120]
        files.append(new)
        self.engine.camera_info["storage"]["storagelist"][0].update(contentsnumber=413, spacesize=89995)
        self.engine._handle_card_event({"addedcontents": [new], "storagechanged": True})
        original = self.camera.file_version.return_value
        replacement = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: replacement if href == changed else original

        async def download(href, dest, **kwargs):
            return dest.write_bytes(b"other" if href == changed else b"photo")

        self.camera.download.side_effect = download
        self.camera.file_version.reset_mock()
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(self.camera.file_version.await_args_list[0].args[0], new)
        self.assertEqual(self.engine.scan["review_pending"], 409)
        self.assertEqual(self.engine.scan["done"], 4)
        self.state_file.unlink()
        self.restart_engine()
        await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["done"], 5)
        remaining = self.engine.scan["review_pending"]
        self.assertTrue(0 < remaining <= 409)
        for _ in range(138):
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual(result["failed"], 0)
            if result["downloaded"]:
                break
            self.assertLessEqual(self.engine.scan["done"], 3)
            self.assertLess(self.engine.scan["review_pending"], remaining)
            remaining = self.engine.scan["review_pending"]
        self.assertEqual([c.args[0] for c in self.camera.download.await_args_list], [new, changed])
        self.assertEqual(self.engine.scan["review_pending"], 0)
        self.assertEqual((self.target.root / media_path(changed)).read_bytes(), b"photo")
        self.restart_engine()
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.assertEqual(self.engine.scan["done"], 5)

    async def test_storage_event_without_count_confirmation_checks_reused_names(self):
        files = await self.prime_auto_scan(12)
        new = PHOTO.replace("0001", "0999")
        self.engine._handle_card_event({"addedcontents": [new], "storagechanged": True})
        self.camera.list_all_files.return_value = files + [new]
        original = self.camera.file_version.return_value
        replacement = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: replacement if href == files[6] else original

        async def download(href, dest, **kwargs):
            return dest.write_bytes(b"photo" if href == new else b"other")

        self.camera.download = AsyncMock(side_effect=download)
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["reason"], "sampleMismatch")
        self.assertEqual(self.camera.file_version.await_count, 13)
        self.assertEqual(result["downloaded"], 2)
        self.assertEqual((self.target.root / media_path(files[6])).read_bytes(), b"photo")

    async def test_card_identity_and_manual_scan_force_full_check(self):
        files = await self.prime_auto_scan(12)
        async def check(count, automatic=True):
            self.camera.file_version.reset_mock()
            self.assertEqual((await self.engine.sync_once(automatic=automatic))["failed"], 0)
            self.assertEqual(self.camera.file_version.await_count, count)
        await check(0)
        await check(12, automatic=False)
        self.engine.camera_info["storage"]["storagelist"][0]["spacesize"] -= 1
        await check(0)
        self.engine.camera_info["storage"]["storagelist"][0]["serialnumber"] = "new"
        await check(12)
        self.engine._handle_card_event({"addedcontents": [files[-1]]})
        await check(1)
        self.engine._handle_card_event({"storagechanged": True})
        await check(0)
        self.assertEqual(self.engine.scan["review_pending"], 0)
        self.camera.list_all_files.return_value = files[1:]
        await check(0)
        self.engine._clear_info()
        await check(11)
        await check(0)

    async def test_sampling_mode_change_only_expands_once(self):
        await self.prime_auto_scan(40)
        self.camera.file_version.return_value = (5, "", "ranges:" + hashlib.sha256(b"photo").hexdigest())
        for expected in (40, 0, 0):
            self.engine._handle_card_event({"storagechanged": True})
            self.camera.file_version.reset_mock()
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual((result["downloaded"], result["failed"]), (0, 0))
            self.assertEqual(self.camera.file_version.await_count, expected)

    async def test_card_swap_with_extra_path_and_more_free_space(self):
        files = await self.prime_auto_scan(40)
        added = PHOTO.replace("0001", "0999")
        self.camera.list_all_files.return_value = files + [added]
        card = self.engine.camera_info["storage"]["storagelist"][0]
        card.update(spacesize=98000, contentsnumber=41)
        async def sample(href, client):
            if href == files[-1]:
                return (5, "2026-09-06T12:00:00", "prefix:" + hashlib.sha256(b"other").hexdigest())
            return self.camera.file_version.return_value
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"other" if href == files[-1] else b"photo")
            return 5
        self.camera.file_version.side_effect = sample
        self.camera.download = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 2)
        self.assertEqual(self.engine.scan["cached"], 0)
        self.assertEqual((self.target.root / media_path(files[-1])).read_bytes(), b"photo")

    async def test_swap_during_commit_does_not_delete_replacement(self):
        self.config.delete_after_sync = True
        original = self.camera.file_version.return_value
        changed = (*original[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = [original, changed]
        result = await self.sync_response(httpx.Response(200, content=b"photo"))
        self.assertEqual(result["delete_failed"], 1)
        self.assertEqual(self.engine.status()["phase"], "incomplete")
        self.camera.delete.assert_not_awaited()
        self.camera.file_version.side_effect = None
        self.config.delete_after_sync = False
        self.assertEqual((await self.sync_response(httpx.Response(200, content=b"other")))["downloaded"], 1)
        self.assertEqual(self.state.synced_count(self.target.root), 2)

    async def test_scan_and_transfer_progress_are_independent(self):
        self.camera.list_all_files.return_value = [PHOTO, SECOND]
        version = self.camera.file_version.return_value
        checks = []
        transfers = []
        async def sample(href, client):
            checks.append(self.engine.status())
            return version
        async def download(href, dest, **kwargs):
            transfers.append(self.engine.status())
            dest.write_bytes(b"photo")
            return 5
        self.camera.file_version.side_effect = sample
        self.camera.download = download
        await self.engine.sync_once()
        self.assertEqual([s["phase"] for s in checks], ["checking", "checking"])
        self.assertEqual([s["scan"]["done"] for s in checks], [0, 1])
        self.assertEqual(checks[1]["camera_file_count"], 2)
        self.assertEqual(checks[1]["progress"]["done"], 1)
        self.assertEqual([s["progress"]["current"] for s in transfers], [SECOND, PHOTO])
        self.assertEqual([s["phase"] for s in transfers], ["transferring", "transferring"])
        self.assertEqual([s["progress"]["done"] for s in transfers], [0, 1])
        self.assertEqual([s["scan"]["done"] for s in transfers], [1, 2])
        self.assertEqual(self.engine.status()["phase"], "complete")

    async def test_stop_during_review_keeps_progress_until_resume(self):
        await self.prime_auto_scan(8)
        async def stop(href, client):
            self.engine.request_stop()
            return self.camera.file_version.return_value
        self.camera.file_version.side_effect = stop
        self.engine._handle_card_event({"storagechanged": True})
        self.assertTrue((await self.engine.sync_once(automatic=True))["stopped"])
        self.assertEqual(self.engine.status()["phase"], "stopped")
        self.camera.file_version.side_effect = None
        self.camera.file_version.reset_mock()
        await self.engine.sync_once(automatic=True)
        self.camera.file_version.assert_not_awaited()
        await self.engine.resume()
        self.assertGreater(self.camera.file_version.await_count, 0)
        self.assertLess(self.camera.file_version.await_count, 8)

    async def test_endpoint_alias_keeps_existing_backup_and_ignore_record(self):
        first = await self.sync_response(httpx.Response(200, content=b"original"))
        self.assertEqual(first["downloaded"], 1)
        self.camera.list_all_files.return_value = [ALIAS, PHOTO]
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected download"))
        result = await self.engine.sync_once()
        self.assertEqual(result["downloaded"], 0)
        self.camera.download.assert_not_awaited()
        self.assertEqual(self.target.file_id(PHOTO), self.target.file_id(ALIAS))
        self.assertEqual((self.target.root / media_path(PHOTO)).read_bytes(), b"original")
        async with self.app_client() as client:
            response = await client.delete("/api/files", params={"path": self.engine.current_id(self.target, PHOTO)})
            self.assertEqual(response.status_code, 200)
            self.assertTrue((await client.get("/api/pending")).json()[0]["ignored"])
            response = await client.post("/api/files/restore", params={"path": ALIAS})
            self.assertEqual(response.json(), {"ok": True})
            self.assertFalse((await client.get("/api/pending")).json()[0]["ignored"])

    async def test_reinstall_exposure_time_differs_from_file_modification_time(self):
        from PIL import Image

        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        exif = Image.Exif()
        exif[36867] = "2026:09:06 12:00:01"
        Image.new("RGB", (3200, 2400)).save(dest, exif=exif)
        size = dest.stat().st_size
        self.assertGreater(size, 65536)
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.download = AsyncMock(side_effect=AssertionError("Identical original"))
        for date, mode in [("2026-09-06T12:00:02", "head"), ("2026-09-06T04:00:02+00:00", "ranges")]:
            self.engine._handle_card_event({"modifiedcontents": {"path": PHOTO}})
            self.camera.file_version.return_value = (size, date, mode + ":" + local_sample(dest, size, mode))
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual((result["failed"], result["downloaded"]), (0, 0))
            self.assertEqual(self.engine.scan["linked"], 1)
        self.camera.download.assert_not_awaited()
        async with self.app_client() as client:
            self.assertEqual((await client.get("/api/files")).json()["total"], 1)
            self.assertEqual((await client.get("/api/files?transfers_only=true")).json()["total"], 0)
        # Same path, size and timestamps, but the sampled content has changed.
        replacement = bytearray(dest.read_bytes())
        replacement[size // 2] ^= 1
        temp = self.workspace / "replacement.JPG"
        temp.write_bytes(replacement)
        self.camera.file_version.return_value = (size, date, "ranges:" + local_sample(temp, size, "ranges"))
        async def download(href, path, **kwargs):
            self.assertEqual(self.engine.progress["reason"], "verification_mismatch")
            return path.write_bytes(replacement)
        self.camera.download.side_effect = download
        self.engine._handle_card_event({"modifiedcontents": {"path": PHOTO}})
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.camera.download.assert_awaited_once()
        self.assertNotEqual(dest.read_bytes(), replacement)
        self.assertEqual(self.engine.status()["synced_count"], 2)

    async def test_same_count_card_replacement_after_storage_outage(self):
        files = self.seed_serial_records(36)
        card = self.engine.camera_info["storage"]["storagelist"][0]
        card["serialnumber"] = "A"
        await self.engine.sync_once(automatic=True)
        self.engine.camera_info["storage"] = None
        self.camera.file_version.reset_mock()
        await self.engine.sync_once(automatic=True)
        self.camera.file_version.assert_not_awaited()
        self.state_file.unlink()
        self.config = self.config.model_copy(update={"camera_ip": "192.0.2.20"})
        self.restart_engine()
        self.engine.camera_info["storage"] = {"storagelist": [dict(card, serialnumber="B")]}
        changed = files[17]
        old = self.camera.file_version.return_value
        new = (*old[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: new if href == changed else old

        async def download(href, path, **kwargs):
            self.assertEqual(href, changed)
            return path.write_bytes(b"other")

        self.camera.download.side_effect = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.assertEqual(self.camera.file_version.await_count, 36)
        self.assertEqual(self.engine.scan["reason"], "cardIdentityChanged")
        self.assertEqual((self.target.root / media_path(changed)).read_bytes(), b"photo")

    async def test_named_edit_checks_one_file_on_unidentified_card(self):
        files = await self.prime_auto_scan(40)
        changed = files[15]
        old = self.camera.file_version.return_value
        self.camera.file_version.return_value = (*old[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())

        async def download(href, path, **kwargs):
            self.assertEqual(href, changed)
            return path.write_bytes(b"other")

        self.camera.download = download
        self.engine._handle_card_event({"modifiedcontents": {"path": [changed]}})
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 1)
        self.camera.file_version.assert_awaited_once()
        self.assertEqual(self.engine.scan["cached"], 39)
        self.assertEqual((self.target.root / media_path(changed)).read_bytes(), b"photo")

    async def test_cold_directory_with_legacy_backups_limits_remote_checks(self):
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        files = [PHOTO.replace("0001", f"{i:04}") for i in range(412)]
        for href in files:
            dest = self.target.root / media_path(href)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"photo")
            self.state.mark_synced(self.target.file_id(href), 5, dest, href=href, root=self.target.root)
        self.camera.list_all_files.return_value = files
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected original"))
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["failed"], result["downloaded"]), (0, 0))
        self.assertEqual(self.engine.scan["added"], 0)
        self.assertEqual(self.engine.scan["done"], 3)
        self.assertEqual(self.engine.scan["recovery_pending"], 409)
        self.camera.download.assert_not_awaited()

    async def test_upgrade_after_old_directory_invalidation_and_restart(self):
        files = self.seed_serial_records(413)
        await self.engine.sync_once()
        db = self.target.root / ".canon-autosync" / "cache.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DELETE FROM scans")
        files.pop()
        self.restart_engine()
        await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["done"], 3)
        self.assertEqual(self.engine.scan["recovery_pending"], 409)
        self.assertEqual(self.engine.scan["added"], 0)
        self.restart_engine()
        files.pop()
        await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["removed"], 1)
        self.assertEqual(self.engine.scan["added"], 0)
        self.assertLess(self.engine.scan["recovery_pending"], 409)
        self.assertLessEqual(self.engine.scan["done"], 8)
        self.camera.download.assert_not_awaited()

    async def test_reconnect_does_not_requeue_completed_review(self):
        self.seed_serial_records(40)
        await self.engine.sync_once()
        self.restart_engine()
        await self.engine.sync_once(automatic=True)
        self.assertEqual(self.engine.scan["done"], 5)
        self.assertEqual(self.engine.scan["review_pending"], 0)
        self.camera.file_version.reset_mock()
        await self.engine.sync_once(automatic=True)
        self.camera.file_version.assert_not_awaited()

    async def test_partial_checkpoint_is_not_a_directory_or_a_transfer_queue(self):
        files = self.seed_serial_records(411)
        self.camera.list_all_files.return_value = files[:105]
        await self.engine.sync_once()
        self.assertEqual(self.engine.scan["added"], 0)
        # v1.2.13 saved completed checks without the directory snapshot.
        db = self.target.root / ".canon-autosync" / "cache.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            data = json.loads(conn.execute("SELECT payload FROM scans").fetchone()[0])
            del data["listing"], data["recovery"]
            payload = json.dumps(data)
            conn.execute("UPDATE scans SET payload=?, digest=?",
                         (payload, hashlib.sha256(payload.encode()).hexdigest()))
        self.restart_engine()
        new = PHOTO.replace("IMG_0001", "AAA_0001")
        self.camera.list_all_files.return_value = [*files, new]
        async def download(href, dest, **kwargs):
            self.assertEqual(href, new)
            return dest.write_bytes(b"photo")
        self.camera.download.side_effect = download
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(self.camera.file_version.await_args_list[0].args[0], new)
        self.assertEqual(self.engine.scan["added"], 0)
        self.assertEqual(self.engine.scan["recovery_pending"], 306)
        self.assertEqual(self.engine.scan["done"], 6)
        self.assertEqual(self.engine.pending_files(self.engine.backup_target()), [])
        self.enterContext(patch("app.sync.perf_counter", return_value=0))
        self.engine._probe_seconds = 0
        for remaining in range(303, -1, -3):
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(self.engine.scan["recovery_pending"], remaining)
            self.assertEqual(self.engine.scan["done"], 3)
        self.camera.download.assert_awaited_once()

    async def test_http_directory_delta_pause_and_resume_request_budget(self):
        from collections import Counter

        files = self.seed_serial_records(413)
        await self.engine.sync_once()
        del self.camera.list_all_files, self.camera.file_version, self.camera.download
        root = "/ccapi/ver130/contents"
        directory = root + "/sd/DCIM"
        self.camera._catalog_loaded = True
        self.camera._endpoint_cache["contents"] = root
        calls = Counter()
        downloads = []

        def serve(request):
            href = request.url.path
            if request.url.params.get("kind") == "chunked":
                calls["directory"] += 1
                entries = files if href == directory else [directory]
                return httpx.Response(200, json={"path": entries})
            if request.url.params.get("kind") == "info":
                calls["metadata"] += 1
                return httpx.Response(200, json={"filesize": 5})
            if "range" in request.headers:
                calls["range"] += 1
                return httpx.Response(206, content=b"photo", headers={"Content-Range": "bytes 0-4/5"})
            downloads.append(href)
            calls["original"] += 1
            return httpx.Response(200, content=b"photo")

        self.camera.client = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(serve), **kw)
        lost = files.pop(19)
        card = self.engine.camera_info["storage"]["storagelist"][0]
        card.update(contentsnumber=412, spacesize=95000)
        self.engine._handle_card_event({"deletedcontents": {"path": [lost]}, "storagechanged": ["card1"]})
        for storage in ({"storagelist": [card]}, None, {"storagelist": [card]}):
            self.engine.camera_info["storage"] = storage
            self.engine._handle_card_event({"storagechanged": "true"})
            calls.clear()
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(calls, {"directory": 2})
            self.assertEqual(self.engine.scan["cached"], 412)
        self.assertEqual(self.state.synced_count(self.target.root), 413)
        self.assertEqual((self.target.root / media_path(lost)).read_bytes(), b"photo")

        burst = [PHOTO.replace("0001", str(i)) for i in (5000, 5001, 5002)]
        files.extend(burst)
        calls.clear()
        async with self.app_client() as client:
            self.assertEqual((await client.post("/api/sync/stop")).status_code, 200)
            self.engine._handle_card_event({"addedcontents": burst})
            self.assertEqual((await self.engine.sync_once(automatic=True))["reason"], "paused")
            self.assertEqual(calls, {})
            self.assertTrue((await client.get("/api/status")).json()["sync_paused"])
            result = (await client.post("/api/sync/resume")).json()
        self.assertEqual(result["downloaded"], 3)
        self.assertEqual(downloads, burst[::-1])
        self.assertEqual(calls, {"directory": 2, "metadata": 3, "range": 1, "original": 3})

    async def test_http_burst_and_split_events_count_actual_original_requests(self):
        files = [PHOTO.replace("0001", f"{i:04}") for i in range(20)]
        data = {href: bytes([i]) * 50000 for i, href in enumerate(files)}
        originals = []

        def serve(request):
            href = request.url.path
            if request.url.params.get("kind") == "info":
                return httpx.Response(200, json={"filesize": len(data[href])})
            if "range" in request.headers:
                start, end = map(int, request.headers["range"][6:].split("-"))
                return httpx.Response(206, content=data[href][start:end + 1],
                                      headers={"Content-Range": f"bytes {start}-{end}/50000"})
            originals.append(href)
            return httpx.Response(200, content=data[href])

        del self.camera.file_version
        self.camera.client = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(serve), **kw)
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.list_all_files.return_value = files
        card = {"name": "card1", "contentsnumber": 20, "spacesize": 50000000}
        self.engine.camera_info["storage"] = {"storagelist": [card]}
        for href in files:
            dest = self.target.root / media_path(href)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data[href])
        await self.engine.sync_once(automatic=True)
        self.assertEqual(originals, [])
        burst = [PHOTO.replace("0001", f"{i:04}") for i in range(20, 23)]
        files.extend(burst)
        data.update({href: b"x" * 50000 for href in burst})
        card.update(contentsnumber=23, spacesize=49850000)
        for event in ({"addedcontents": burst}, {"storagechanged": True}, {"addedcontents": burst}):
            self.camera.event_poll = AsyncMock(return_value=event)
            self.assertTrue(await self.engine._event_wait())
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual(result["failed"], 0)
            self.assertLessEqual(self.engine.scan["done"], 6)
            self.assertEqual(originals, burst[::-1])
        # No new path or counter change, but a replacement in a repeated notification.
        data[burst[1]] = b"z" * 50000
        self.engine._handle_card_event({"addedcontents": [burst[1]]})
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(originals, burst[::-1] + [burst[1]])
        self.assertEqual((self.target.root / media_path(burst[1])).read_bytes(), b"x" * 50000)

    async def test_http_reinstall_and_card_swap_count_actual_original_requests(self):
        from PIL import Image

        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        exif = Image.Exif()
        exif[36867] = "2026:09:06 12:00:01"
        Image.new("RGB", (3200, 2400)).save(dest, exif=exif)
        old = dest.read_bytes()
        payload = bytearray(old)
        date = "2026-09-06T12:00:02"
        originals, samples = [], []
        def serve(request):
            if request.url.params.get("kind") == "info":
                return httpx.Response(200, json={"filesize": len(payload), "lastmodifieddate": date})
            if "range" not in request.headers:
                originals.append(bytes(payload))
                return httpx.Response(200, content=bytes(payload))
            start, end = map(int, request.headers["range"][6:].split("-"))
            samples.append(end - start + 1)
            return httpx.Response(206, content=bytes(payload[start:end + 1]),
                                  headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"})
        del self.camera.file_version
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.client = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(serve), **kw)
        moved = self.config.model_copy(update={"camera_ip": "192.0.2.10"})
        self.engine.apply_config(moved)
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 0)
        self.assertEqual(self.engine.scan["linked"], 1)
        self.assertEqual(sum(samples), 12288)
        self.assertEqual(originals, [])
        self.engine = SyncEngine(moved, State(moved))
        self.engine.camera = lambda: self.camera
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 0)
        self.assertEqual(originals, [])
        # Same exposure time and identical samples, but a new file time and
        # different bytes between the samples must not be silently merged.
        payload[20000] ^= 1
        date = "2026-10-12T12:00:02"
        self.engine._handle_card_event({"storagechanged": True})
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 0)
        self.assertEqual(originals, [bytes(payload)])
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        self.assertEqual(len(originals), 1)
        self.assertEqual(dest.read_bytes(), old)
        self.assertEqual(self.engine.status()["synced_count"], 2)

    async def test_shared_destination_is_one_row_across_pages_and_restart(self):
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        for n, path in enumerate((dest, dest, dest.with_name("IMG_0001~123456abcdef.JPG"))):
            path.write_bytes(b"photo")
            key = self.target.file_id(PHOTO, str(n))
            self.state.mark_synced(key, 5, path, href=PHOTO, root=self.target.root)
        await self.state.flush(force=True)
        self.assertEqual(State(self.config).synced_count(self.target.root), 2)
        async with self.app_client() as client:
            page = (await client.get("/api/files", params={"limit": 1, "q": "0001"})).json()
            self.assertEqual((page["total"], page["unfiltered_total"]), (2, 2))
            last = (await client.get("/api/files", params={"limit": 1, "cursor": page["next_cursor"]})).json()
            rows = page["items"] + last["items"]
            self.assertIsNone(last["next_cursor"])
            self.assertEqual(len({r["dest"] for r in rows}), 2)
            self.assertEqual(sorted(len(r["linked_ids"]) for r in rows), [1, 2])
        self.state.remove_synced(self.target.file_id(PHOTO, "0"))
        self.assertEqual(self.engine.status()["synced_count"], 2)
        self.state.remove_synced(self.target.file_id(PHOTO, "1"))
        self.assertEqual(self.engine.status()["synced_count"], 1)
        await self.state.flush(force=True)

    async def test_fpk_changed_address_links_opaque_and_versioned_records_without_download(self):
        old = BackupTarget(self.target.root, ("192.0.2.53", 8080))
        version = (5, "", "ranges:" + hashlib.sha256(b"photo").hexdigest())
        for href, previous in [(PHOTO, None), (SECOND, version)]:
            dest = self.target.root / media_path(href)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"photo")
            self.state.mark_synced(old.file_id(href, previous), 5, dest, href=href,
                                   root=old.root, version=previous)
        await self.state.flush(force=True)
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.list_all_files.return_value = [PHOTO, SECOND]
        self.camera.file_version.return_value = version
        self.camera.download = AsyncMock(side_effect=AssertionError("Should only sample"))
        self.config = self.config.model_copy(update={"camera_ip": "192.0.2.10"})
        self.engine.apply_config(self.config)
        self.config.delete_after_sync = True
        for count in (2, 0):
            result = await self.engine.sync_once(automatic=True)
            self.assertEqual((result["downloaded"], result["failed"]), (0, 0))
            self.assertEqual(self.engine.scan["linked"], count)
            self.assertEqual(self.engine.state.synced_count(old.root), 2)
            for href in (PHOTO, SECOND):
                self.assertTrue(self.engine.state.is_synced(self.engine.backup_target().file_id(href, version)))
            self.engine = SyncEngine(self.config, State(self.config))
            self.engine.camera = lambda: self.camera
        self.camera.download.assert_not_awaited()
        self.camera.delete.assert_not_awaited()

    async def test_fpk_empty_state_recovers_collision_copy_and_backs_up_replacement(self):
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.list_all_files.return_value = [PHOTO, SECOND]
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"wrong")
        copy = dest.with_name(dest.stem + "~123456abcdef-2.JPG")
        copy.write_bytes(b"photo")
        other = self.target.root / media_path(SECOND)
        other.write_bytes(b"photo")
        version = (5, "2026-09-06T12:00:00", "head:" + hashlib.sha256(b"photo").hexdigest())
        self.camera.file_version.return_value = version
        async def download(href, temp, **kwargs):
            self.assertEqual(href, PHOTO)
            temp.write_bytes(b"other")
            return 5
        self.camera.download = AsyncMock(side_effect=download)
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 0)
        self.assertEqual(self.engine.scan["linked"], 2)
        self.camera.download.assert_not_awaited()
        self.engine._handle_card_event({"storagechanged": True})
        new = (*version[:2], "head:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: new if href == PHOTO else version
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        self.camera.download.assert_awaited_once()
        self.assertEqual(copy.read_bytes(), b"photo")
        self.assertEqual(dest.read_bytes(), b"wrong")
        self.assertEqual(self.state.synced_count(self.target.root), 3)

    async def test_silent_swap_recovers_unindexed_copy_in_expanded_review(self):
        files = await self.prime_auto_scan(40)
        old = self.camera.file_version.return_value
        changed = {files[-1], files[0]}
        for href in changed:
            path = self.target.root / media_path(href)
            path.with_name(path.stem + "~123456abcdef.JPG").write_bytes(b"other")
        new = (*old[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
        self.camera.file_version.side_effect = lambda href, client: new if href in changed else old
        self.engine._handle_card_event({"storagechanged": True})
        self.camera.download = AsyncMock(side_effect=AssertionError("Collision copy exists"))
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual((result["downloaded"], result["failed"]), (0, 0))
        self.assertEqual(self.engine.scan["linked"], 2)
        self.assertEqual(self.engine.scan["done"], 40)
        self.camera.download.assert_not_awaited()

    async def test_original_replaced_before_link_is_retried_without_deleting_card(self):
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"photo")
        self.config.delete_after_sync = True
        self.camera.download = AsyncMock(side_effect=AssertionError("Wait for next scan"))
        match = self.engine._match_backups
        def replace_after_check(*args):
            result = match(*args)
            dest.write_bytes(b"replaced")
            return result
        with patch.object(self.engine, "_match_backups", side_effect=replace_after_check):
            result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.state.synced_count(self.target.root), 0)
        self.camera.download.assert_not_awaited()
        self.camera.delete.assert_not_awaited()

    async def test_old_ip_checksum_rejects_tampered_backup_with_matching_samples(self):
        size = 100000
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        original = bytes(size)
        checksum = "sha256:" + hashlib.sha256(original).hexdigest()
        self.state.mark_synced(self.target.file_id(PHOTO, checksum), size, dest,
                               href=PHOTO, root=self.target.root, version=checksum)
        dest.write_bytes(original[:-1] + b"x")
        self.engine.apply_config(self.config.model_copy(update={"camera_ip": "192.0.2.10"}))
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.file_version.return_value = (size, "", "head:" + local_sample(dest, size, "head"))
        async def download(href, temp, **kw):
            temp.write_bytes(original)
            return size
        self.camera.download = download
        result = await self.engine.sync_once(automatic=True)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(self.engine.scan["linked"], 0)
        self.assertEqual({Path(m["dest"]).read_bytes() for _, m in self.state.snapshot_synced(self.target.root)},
                         {original, original[:-1] + b"x"})

    async def test_changed_address_checks_nas_bytes_and_does_not_hide_reused_name(self):
        await self.sync_response(httpx.Response(200, content=b"photo"))
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        moved = self.config.model_copy(update={"camera_ip": "192.0.2.10"})
        self.engine.apply_config(moved)
        self.camera.file_version.return_value = None
        self.camera.download = AsyncMock(side_effect=AssertionError("No proof"))
        self.assertEqual((await self.engine.sync_once(automatic=True))["failed"], 1)
        self.camera.download.assert_not_awaited()
        self.camera.file_version.return_value = (5, "2026-09-06T12:00:00",
                                                 "ranges:" + hashlib.sha256(b"other").hexdigest())
        async def download(href, temp, **kwargs):
            temp.write_bytes(b"other")
            return 5
        self.camera.download.side_effect = download
        self.assertEqual((await self.engine.sync_once(automatic=True))["downloaded"], 1)
        self.assertEqual({Path(m["dest"]).read_bytes() for _, m in self.state.snapshot_synced(self.target.root)},
                         {b"other", b"photo"})

    async def test_link_old_ip_before_first_serial_binding(self):
        await self.sync_response(httpx.Response(200, content=b"photo"))
        previous_id = self.engine.current_id(self.target, PHOTO)
        address = {"camera_ip": self.config.camera_ip, "camera_port": self.config.camera_port}
        moved = self.config.model_copy(update={"camera_ip": "192.0.2.7"})
        self.engine.apply_config(moved)
        self.camera.device_info.return_value = {"serialnumber": "R7-test"}
        self.camera.list_all_files.return_value = [PHOTO, SECOND]
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected transfer"))
        async with self.app_client() as client:
            url = "/api/camera/link-backups"
            preview = (await client.post(url, json=address)).json()
            self.assertEqual((preview["count"], preview["remaining"]), (1, 1))
            self.assertTrue(self.state.is_synced(previous_id))
            bad = await client.post(url, json={**address, "preview_token": "stale"})
            self.assertEqual(bad.status_code, 409)
            linked = await client.post(url, json={**address, "preview_token": preview["token"]})
            self.assertEqual(linked.status_code, 200)
        restored = State(moved)
        self.assertTrue(restored.is_synced(self.engine.current_id(self.engine.backup_target(), PHOTO)))
        self.assertEqual(restored.synced_count(self.target.root), 1)
        self.assertEqual(self.engine.pending_count, 1)
        self.camera.list_all_files.return_value = [PHOTO]
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        self.camera.download.assert_not_awaited()

    async def test_same_body_skips_transfer_after_address_change_and_restart(self):
        self.camera.device_info.return_value = {"serialnumber": "12345"}
        await self.sync_response(httpx.Response(200, content=b"photo"))
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected transfer"))
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        moved = self.config.model_copy(update={"camera_ip": "192.0.2.7", "camera_port": 8081})
        engine = SyncEngine(moved, State(moved))
        engine.camera = lambda: self.camera
        self.assertEqual((await engine.sync_once())["downloaded"], 0)
        self.camera.download.assert_not_awaited()

        engine.apply_config(self.config)
        self.camera.device_info.return_value = {"serialnumber": "67890"}
        self.camera.download = AsyncMock(side_effect=OSError("simulated transfer failure"))
        self.assertEqual((await engine.sync_once())["failed"], 1)
        self.camera.download.assert_awaited_once()

    async def test_new_body_cannot_claim_address_records_without_confirmation(self):
        await self.sync_response(httpx.Response(200, content=b"photo"))
        self.camera.device_info.return_value = {"serialnumber": "other-body"}
        result = await self.sync_response(httpx.Response(200, content=b"other"))
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(self.state.synced_count(self.target.root), 2)

    async def test_same_body_reused_card_path_with_equal_size_and_time(self):
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        await self.sync_response(httpx.Response(200, content=b"first"))
        result = await self.sync_response(httpx.Response(200, content=b"other"))
        self.assertEqual(result["downloaded"], 1)
        records = self.state.snapshot_synced(self.target.root)
        self.assertEqual({Path(meta["dest"]).read_bytes() for _, meta in records}, {b"first", b"other"})
        self.assertEqual((await self.sync_response(httpx.Response(200, content=b"first")))["downloaded"], 0)

    async def test_legacy_link_checks_camera_bytes_and_requires_opt_in_for_old_ignores(self):
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"photo")
        self.state.mark_synced(self.target.file_id(PHOTO), 5, dest, href=PHOTO, root=self.target.root)
        legacy_ignore = self.target.file_id(SECOND)
        self.state.ignore(legacy_ignore, self.target.root)
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.list_all_files.return_value = [PHOTO, SECOND]
        address = {"camera_ip": self.config.camera_ip, "camera_port": self.config.camera_port}
        async with self.app_client() as client:
            url = "/api/camera/link-backups"
            preview = (await client.post(url, json=address)).json()
            self.assertEqual(preview["count"], 1)
            self.assertEqual(preview["ignored"], 0)
            self.assertEqual(preview["review_ignored"], [media_path(SECOND).as_posix()])
            version = self.camera.file_version.return_value
            self.camera.file_version.return_value = (*version[:2], "prefix:" + hashlib.sha256(b"other").hexdigest())
            self.assertEqual((await client.post(url, json={**address, "preview_token": preview["token"]})).status_code, 409)
            changed = (await client.post(url, json=address)).json()
            self.assertEqual(changed["unverified"], [media_path(PHOTO).as_posix()])
            self.assertEqual(changed["count"], 0)
            self.camera.file_version.return_value = version
            result = (await client.post(url, json={**address, "preview_token": preview["token"]})).json()
            self.assertEqual(result["remaining"], 1)
            self.assertTrue(self.state.is_ignored(legacy_ignore))
            preview = (await client.post(url, json=address)).json()
            selected = await client.post(url, json={
                **address, "preview_token": preview["token"], "confirm_ignored": preview["review_ignored"],
            })
            self.assertEqual(selected.json()["ignored"], 1)
        self.assertEqual((await self.engine.sync_once())["downloaded"], 0)
        self.camera.list_all_files.return_value = [SECOND]
        self.assertEqual((await self.sync_response(httpx.Response(200, content=b"other")))["downloaded"], 1)

    async def test_link_verified_ignore_survives_restart(self):
        self.camera.file_version.return_value = (5, "2026-09-06T12:00:00", "prefix:" + hashlib.sha256(b"photo").hexdigest())
        self.state.ignore(self.target.file_id(PHOTO, self.camera.file_version.return_value), self.target.root)
        self.target.root.mkdir()
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        params = {"camera_ip": self.config.camera_ip, "camera_port": self.config.camera_port}
        async with self.app_client() as client:
            url = "/api/camera/link-backups"
            preview = (await client.post(url, json=params)).json()
            self.assertEqual((preview["ignored"], preview["review_ignored"]), (1, []))
            self.assertEqual((await client.post(url, json={**params, "preview_token": preview["token"]})).status_code, 200)
        restored = State(self.config)
        self.assertTrue(restored.is_ignored(self.engine.current_id(self.engine.backup_target(), PHOTO)))

    async def test_unreadable_sample_defers_old_path_then_backs_up_changed_card(self):
        self.camera.device_info.return_value = {"serialnumber": "R7"}
        await self.sync_response(httpx.Response(200, content=b"first"))
        version = self.camera.file_version.return_value
        self.camera.file_version.return_value = None
        with patch.object(self.camera, "download", new_callable=AsyncMock) as download:
            for _ in range(2):
                self.assertEqual((await self.engine.sync_once())["failed"], 1)
                self.assertEqual(self.engine.pending_count, 1)
                self.assertIn("暂缓下载", self.state.last_error)
            self.camera.file_version.return_value = version
            self.assertEqual((await self.engine.sync_once())["failed"], 0)
            download.assert_not_awaited()
        self.assertEqual((await self.sync_response(httpx.Response(200, content=b"other")))["downloaded"], 1)
        self.assertEqual(self.state.synced_count(self.target.root), 2)

    async def test_pre_upgrade_dated_id_is_not_downloaded_when_info_disappears(self):
        version = self.camera.file_version.return_value
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"photo")
        key = self.target.file_id(PHOTO, version)
        self.state.mark_synced(key, 5, dest, href=PHOTO, root=self.target.root)
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected transfer"))
        self.camera.file_version.return_value = (5, "", version[2])
        self.assertEqual((await self.engine.sync_once())["failed"], 1)
        self.camera.file_version.return_value = version
        self.assertEqual((await self.engine.sync_once())["failed"], 0)
        self.assertEqual(self.engine.pending_count, 0)
        self.assertTrue(self.state.is_synced(key))
        self.camera.file_version.return_value = (5, "", version[2])
        self.assertEqual((await self.engine.sync_once())["failed"], 0)
        self.camera.download.assert_not_awaited()

    async def test_upgrade_full_hash_backup_without_camera_download(self):
        self.camera.file_version.return_value = None
        async def download(href, dest, **kwargs):
            dest.write_bytes(b"first")
            return 5
        self.camera.download = AsyncMock(side_effect=download)
        self.assertEqual((await self.engine.sync_once())["downloaded"], 1)
        self.camera.download.reset_mock()
        sample = "ranges:" + hashlib.sha256(b"first").hexdigest()
        for date in ("", "2026-09-06T12:00:00", ""):
            self.camera.file_version.return_value = (5, date, sample)
            self.assertEqual((await self.engine.sync_once())["failed"], 0)
            self.assertEqual(self.engine.pending_count, 0)
            self.assertEqual(self.state.synced_count(self.target.root), 1)
        self.camera.download.assert_not_awaited()

    async def test_deleted_backup_stays_ignored_when_date_disappears(self):
        await self.sync_response(httpx.Response(200, content=b"first"))
        version = self.camera.file_version.return_value
        key = self.target.file_id(PHOTO, version)
        async with self.app_client() as client:
            self.assertEqual((await client.delete("/api/files", params={"path": key})).status_code, 200)
        engine = SyncEngine(self.config, State(self.config))
        engine.camera = lambda: self.camera
        with patch.object(self.camera, "download", new_callable=AsyncMock) as download:
            for value in (None, (5, "", version[2]), version):
                self.camera.file_version.return_value = value
                result = await engine.sync_once()
                self.assertEqual(result["failed"], int(value is None))
            download.assert_not_awaited()
        self.camera.file_version.return_value = (5, "", "prefix:" + hashlib.sha256(b"other").hexdigest())
        async def changed(href, dest, **kwargs):
            dest.write_bytes(b"other")
            return 5
        self.camera.download = changed
        self.assertEqual((await engine.sync_once())["downloaded"], 1)

    async def test_legacy_prefix_upgrades_locally_and_detects_change_beyond_4k(self):
        payload = bytearray(b"x" * 100000)
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(payload)
        date = "2026-09-06T12:00:00"
        old = (len(payload), date, "prefix:" + local_sample(dest, len(payload), "prefix"))
        key = self.target.file_id(PHOTO, old)
        self.state.mark_synced(key, len(payload), dest, href=PHOTO, root=self.target.root)
        originals = []
        def serve(request):
            if request.url.params.get("kind") == "info":
                return httpx.Response(200, json={"filesize": len(payload), "lastmodifieddate": date})
            if "range" not in request.headers:
                originals.append(bytes(payload))
            return httpx.Response(200, content=bytes(payload))
        self.camera.file_version = CanonCamera.file_version.__get__(self.camera)
        transport = httpx.MockTransport(serve)
        with patch.object(self.camera, "client", side_effect=lambda **kw: httpx.AsyncClient(transport=transport)):
            self.assertEqual((await self.engine.sync_once())["failed"], 0)
            self.assertFalse(self.state.is_synced(key))
            self.assertEqual(originals, [])
            payload[32000] = 42
            self.assertEqual((await self.engine.sync_once())["downloaded"], 1)
            self.assertEqual(len(originals), 1)
            self.assertEqual(self.state.synced_count(self.target.root), 2)
            self.assertNotEqual(dest.read_bytes(), bytes(payload))

    async def test_range_only_scan_after_restart_and_card_change(self):
        payload = bytearray(b"x" * 50000)
        originals = []
        info = True
        def serve(request):
            if request.url.params.get("kind") == "info":
                if not info:
                    return httpx.Response(404)
                return httpx.Response(200, json={"filesize": len(payload), "lastmodifieddate": "2026-09-06T12:00:00"})
            if "range" not in request.headers:
                originals.append(bytes(payload))
                return httpx.Response(200, content=bytes(payload))
            start, end = map(int, request.headers["range"][6:].split("-"))
            self.assertLessEqual(end - start + 1, 4096)
            return httpx.Response(206, content=bytes(payload[start:end + 1]),
                                  headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"})

        self.camera.device_info.return_value = {"serialnumber": "R7"}
        self.camera.file_version = CanonCamera.file_version.__get__(self.camera)
        transport = httpx.MockTransport(serve)
        with patch.object(self.camera, "client", side_effect=lambda **kw: httpx.AsyncClient(transport=transport)):
            self.assertEqual((await self.engine.sync_once())["downloaded"], 1)
            moved = self.config.model_copy(update={"camera_ip": "192.0.2.7"})
            engine = SyncEngine(moved, State(moved))
            engine.camera = lambda: self.camera
            info = False
            for _ in range(2):
                self.assertEqual((await engine.sync_once())["failed"], 0)
                self.assertEqual(engine.pending_count, 0)
            self.assertEqual(len(originals), 1)
            payload[len(payload) // 2] = 42
            self.assertEqual((await engine.sync_once())["downloaded"], 1)
            info = True
            self.assertEqual((await engine.sync_once())["downloaded"], 0)
            self.assertEqual(len(originals), 2)
            records = engine.state.snapshot_synced(self.target.root)
            self.assertEqual(len(records), 2)
            self.assertEqual({Path(meta["dest"]).read_bytes() for _, meta in records}, set(originals))

    def test_legacy_r7_cr3_requires_matching_embedded_exif_time(self):
        import struct

        dest = self.target.root / "photo.CR3"
        dest.parent.mkdir()
        date = b"2026:09:06 12:00:00" + bytes(1)
        tiff = b"II" + struct.pack("<HIH", 42, 8, 1)
        tiff += struct.pack("<HHIII", 36867, 2, len(date), 26, 0) + date
        dest.write_bytes(struct.pack(">I", len(tiff) + 8) + b"CMT2" + tiff + bytes(20000))
        size = dest.stat().st_size
        sample = "ranges:" + local_sample(dest, size, "ranges")
        meta = {"size": size, "dest": str(dest)}
        self.assertTrue(matches_legacy_backup(self.target, meta, (size, "2026-09-06T12:00:00", sample)))
        self.assertFalse(matches_legacy_backup(self.target, meta, (size, "2026-12-12T12:00:00", sample)))

    async def test_new_camera_address_reuses_identical_backup(self):
        await self.sync_response(httpx.Response(200, content=b"photo"))
        old_id = self.engine.current_id(self.target, PHOTO)
        self.config.camera_ip = "192.0.2.7"
        new_id = self.engine.current_id(BackupTarget.from_config(self.config), PHOTO)
        self.assertNotEqual(old_id, new_id)
        await self.sync_response(httpx.Response(200, content=b"photo"))
        dest = self.target.root / media_path(PHOTO)
        self.assertEqual(list(dest.parent.iterdir()), [dest])
        async with self.app_client() as client:
            first = await client.delete("/api/files", params={"path": old_id})
            self.assertFalse(first.json()["deleted_file"])
            self.assertEqual(dest.read_bytes(), b"photo")
            last = await client.delete("/api/files", params={"path": new_id})
            self.assertTrue(last.json()["deleted_file"])
            self.assertFalse(dest.exists())

    async def test_stale_delete_and_record_only_never_unlink_replacement(self):
        await self.sync_response(httpx.Response(200, content=b"photo"))
        dest = self.target.root / media_path(PHOTO)
        async with self.app_client() as client:
            file = (await client.get("/api/files")).json()["items"][0]
            dest.unlink()
            missing = (await client.get("/api/files")).json()["items"][0]
            self.assertFalse(missing["exists"])
            dest.write_bytes(b"replacement")
            for params in ({"record_only": True}, {"stamp": file["stamp"]}):
                response = await client.delete("/api/files", params={"path": file["id"], **params})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(dest.read_bytes(), b"replacement")
                self.assertTrue(self.state.is_synced(file["id"]))
            dest.unlink()
            response = await client.delete("/api/files", params={"path": file["id"], "record_only": True})
            self.assertFalse(response.json()["deleted_file"])
            self.assertTrue(self.state.is_ignored(file["id"]))

    async def test_delete_shared_backup_while_scanning_requires_current_links(self):
        await self.sync_response(httpx.Response(200, content=b"photo"))
        self.config.camera_ip = "192.0.2.7"
        await self.sync_response(httpx.Response(200, content=b"photo"))
        dest = self.target.root / media_path(PHOTO)
        async with self.app_client() as client:
            file = (await client.get("/api/files")).json()["items"][0]
            self.assertEqual(len(file["linked_ids"]), 2)
            self.engine.syncing = True
            stale = await client.delete("/api/files", params={"path": file["id"], "linked": [file["id"]]})
            self.assertEqual(stale.status_code, 409)
            self.assertTrue(dest.is_file())
            result = await client.delete("/api/files", params={"path": file["id"], "linked": file["linked_ids"]})
            self.assertTrue(result.json()["deleted_file"])
            self.assertFalse(dest.exists())
            self.assertEqual((await client.get("/api/files")).json()["total"], 0)
            self.assertTrue(all(self.state.is_ignored(key) for key in file["linked_ids"]))
            self.camera.delete.assert_not_awaited()

    async def test_interrupted_download_preserves_existing_file(self):
        existing = self.target.root / media_path(PHOTO)
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"existing backup")
        result = await self.sync_response(httpx.Response(200, stream=InterruptedStream()))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(existing.read_bytes(), b"existing backup")
        self.assertEqual(list(existing.parent.iterdir()), [existing])
        self.assertFalse(self.state.is_synced(self.target.file_id(PHOTO)))
        self.camera.delete.assert_not_awaited()

    async def test_bad_http_responses_never_publish_or_delete(self):
        self.config.delete_after_sync = True
        for response in (
            httpx.Response(200, content=b""),
            httpx.Response(200, headers={"Content-Length": "10"}, content=b"short"),
            httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"{}"),
            httpx.Response(206, content=b"partial"),
        ):
            with self.subTest(status=response.status_code, headers=response.headers):
                result = await self.sync_response(response)
                self.assertEqual(result["failed"], 1)
                self.assertEqual(list((self.target.root / media_path(PHOTO)).parent.iterdir()), [])
                self.camera.delete.assert_not_awaited()

    async def test_same_name_with_different_bytes_gets_a_separate_destination(self):
        existing = self.target.root / media_path(PHOTO)
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"existing backup")
        result = await self.sync_response(httpx.Response(200, content=b"new content"))
        self.assertEqual(result["downloaded"], 1)
        [(_, record)] = self.state.snapshot_synced(self.target.root)
        self.assertNotEqual(Path(record["dest"]), existing)
        self.assertEqual(Path(record["dest"]).read_bytes(), b"new content")
        self.assertEqual(existing.read_bytes(), b"existing backup")

    async def test_retry_reuses_byte_identical_file_after_interrupted_commit(self):
        existing = self.target.root / media_path(PHOTO)
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"complete")
        self.camera.file_version.return_value = (8, "", "ranges:" + hashlib.sha256(b"complete").hexdigest())
        self.camera.download = AsyncMock(side_effect=AssertionError("Unexpected download"))
        result = await self.engine.sync_once()
        self.assertEqual(result["downloaded"], 0)
        self.camera.download.assert_not_awaited()
        self.assertEqual(list(existing.parent.iterdir()), [existing])
        self.assertEqual(self.state.get_synced(self.engine.current_id(self.target, PHOTO), self.target.root)["dest"], str(existing))

    @unittest.skipIf(os.name == "nt", "Windows uses an exclusive rename")
    async def test_network_share_without_hard_links_can_publish(self):
        with patch("app.backup.os.link", side_effect=OSError(errno.ENOTSUP, "No hard links")):
            result = await self.sync_response(httpx.Response(200, content=b"complete"))
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual((self.target.root / media_path(PHOTO)).read_bytes(), b"complete")

    async def test_state_failure_never_deletes_and_dirty_state_can_retry(self):
        self.config.delete_after_sync = True
        with patch.object(self.state, "_write_atomic", side_effect=OSError("storage offline")):
            result = await self.sync_response(httpx.Response(200, content=b"complete"))
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["delete_failed"], 1)
        self.camera.delete.assert_not_awaited()
        self.assertFalse(self.state_file.exists())
        await self.state.flush(force=True)
        self.assertTrue(State(self.config).is_synced(self.engine.current_id(self.target, PHOTO)))

    async def test_delete_sees_file_and_record_committed_to_disk(self):
        self.config.delete_after_sync = True

        async with self.app_client() as client:
            async def delete(href):
                file_id = self.engine.current_id(self.target, href)
                record = State(self.config).get_synced(file_id, self.target.root)
                response = await client.delete("/api/files", params={"path": file_id})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(Path(record["dest"]).read_bytes(), b"complete")

            self.camera.delete.side_effect = delete
            result = await self.sync_response(httpx.Response(200, content=b"complete"))
        self.assertEqual(result["deleted"], 1)
        self.camera.delete.assert_awaited_once_with(PHOTO)

    async def test_stop_cleans_up_staging_and_leaves_source(self):
        self.config.delete_after_sync = True

        async def stop(href, dest, **kwargs):
            dest.write_bytes(b"complete")
            self.engine.request_stop()
            return 8

        self.camera.download = AsyncMock(side_effect=stop)
        self.assertEqual(await self.engine.sync_once(), {"stopped": True})
        self.assertEqual(list((self.target.root / media_path(PHOTO)).parent.iterdir()), [])
        self.camera.delete.assert_not_awaited()

    async def test_cancelled_batch_cleans_up_staging_and_leaves_source(self):
        started = asyncio.Event()

        async def download(href, dest, **kwargs):
            dest.write_bytes(b"partial")
            started.set()
            await asyncio.Future()

        self.camera.download = AsyncMock(side_effect=download)
        task = asyncio.create_task(self.engine.sync_once())
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.engine.syncing)
        self.assertEqual(list((self.target.root / media_path(PHOTO)).parent.iterdir()), [])
        self.camera.delete.assert_not_awaited()

    async def test_running_batch_rejects_settings_change_and_other_syncs(self):
        started = asyncio.Event()
        release = asyncio.Event()
        self.camera.list_all_files.return_value = [PHOTO, SECOND]

        async def download(href, dest, **kwargs):
            started.set()
            await release.wait()
            dest.write_bytes(b"photo")
            return 5

        self.camera.download = AsyncMock(side_effect=download)
        new_config = Config(nas_path=str(self.workspace / "new"), delete_after_sync=True)
        async with self.app_client() as client:
            batch = asyncio.create_task(self.engine.sync_once())
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual((await client.post("/api/config", json=new_config.model_dump())).status_code, 409)
                self.assertTrue((await client.post("/api/sync")).json()["skipped"])
            finally:
                release.set()
                await batch
            self.camera.delete.assert_not_awaited()
            self.assertEqual(len(self.state.snapshot_synced(self.target.root)), 2)
            self.assertFalse(Path(new_config.nas_path).exists())
            self.assertEqual((await client.post("/api/config", json=new_config.model_dump())).status_code, 200)
            self.assertEqual((await client.get("/api/files")).json()["total"], 0)
            self.assertEqual((await client.post("/api/config", json=self.config.model_dump())).status_code, 200)
            self.assertEqual((await client.get("/api/files")).json()["total"], 2)

    async def test_unsupported_event_poll_honors_interval(self):
        self.config.auto_sync = True
        self.engine.check_camera = AsyncMock(return_value=True)
        self.engine.refresh_camera_info = AsyncMock()
        self.engine.sync_once = AsyncMock()
        self.camera.event_poll = AsyncMock(side_effect=EventPollUnsupported)
        sleeping = asyncio.Event()

        async def wait(interval):
            self.assertEqual(interval, self.config.poll_interval)
            sleeping.set()
            await asyncio.Future()

        self.engine._wait_for_config = wait
        self.engine.start()
        try:
            await asyncio.wait_for(sleeping.wait(), 2)
            self.assertEqual(self.engine.sync_mode, "poll")
            self.engine.sync_once.assert_awaited_once()
        finally:
            await self.engine.stop()

    async def test_migrates_legacy_paths_and_preserves_existing_ignores(self):
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"legacy")
        self.state_file.write_text(json.dumps({
            "synced": {PHOTO: {"size": 6, "dest": str(dest), "synced_at": "2026-09-06T12:00:00"}},
            "ignored": [SECOND],
            "last_sync": None,
            "last_error": None,
        }), encoding="utf-8")
        migrated = State(self.config)
        self.assertTrue(migrated.is_synced(self.target.file_id(ALIAS)))
        self.assertTrue(migrated.is_ignored(self.target.file_id(SECOND.replace("ver130", "ver140"))))
        await migrated.flush(force=True)
        self.assertTrue(State(self.config).is_synced(self.target.file_id(ALIAS)))

    async def test_migration_does_not_trust_legacy_truncated_file(self):
        dest = self.target.root / media_path(PHOTO)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"short")
        self.state_file.write_text(json.dumps({
            "synced": {PHOTO: {"size": 9, "dest": str(dest), "synced_at": "2026-09-06T12:00:00"}},
            "last_sync": None,
            "last_error": None,
        }), encoding="utf-8")
        self.assertFalse(State(self.config).is_synced(self.target.file_id(ALIAS)))
        self.assertEqual(dest.read_bytes(), b"short")

    async def test_backup_root_and_camera_address_scope_file_identity(self):
        other_camera = BackupTarget.from_config(self.config.model_copy(update={"camera_ip": "192.0.2.1"}))
        other_root = BackupTarget.from_config(self.config.model_copy(update={"nas_path": str(self.workspace / "other")}))
        self.assertNotEqual(other_camera.file_id(PHOTO), self.target.file_id(PHOTO))
        self.assertNotEqual(other_root.file_id(PHOTO), self.target.file_id(PHOTO))

    async def test_rejects_untrusted_paths_and_symlink_escapes(self):
        for href in (
            PHOTO.replace("sd", ".."),
            PHOTO.replace("sd", "%2e%2e"),
            PHOTO.replace("sd", "C%3a"),
            PHOTO.replace("sd", "foo%2fbar"),
            "//host" + PHOTO,
            PHOTO + "?kind=info",
        ):
            with self.subTest(href=href):
                with self.assertRaises(ValueError):
                    media_path(href)
        self.target.root.mkdir()
        outside = self.workspace / "elsewhere"
        outside.mkdir()
        try:
            (self.target.root / "sd").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks unavailable")
        self.camera.download = AsyncMock()
        self.assertEqual((await self.engine.sync_once())["failed"], 1)
        self.camera.download.assert_not_awaited()

    async def test_network_auth_blocks_unauthenticated_and_cross_origin_requests(self):
        async with self.app_client(password="test-password", host="nas.local", peer=("192.0.2.42", 12345)) as client:
            unauthorized = await client.post("/api/config", json=self.config.model_dump())
            self.assertEqual(unauthorized.status_code, 401)
            self.assertIn("Basic", unauthorized.headers["www-authenticate"])
            self.assertEqual((await client.get("/api/status", auth=("canon", "wrong"))).status_code, 401)
            self.assertEqual((await client.get("/api/status", auth=("canon", "test-password"))).status_code, 200)
            self.assertEqual((await client.post(
                "/api/config", json=self.config.model_dump(), auth=("canon", "test-password"),
                headers={"Origin": "http://other.local"},
            )).status_code, 403)
            self.assertEqual((await client.post(
                "/api/config", json=self.config.model_dump(), auth=("canon", "test-password"),
                headers={"Origin": "http://nas.local"},
            )).status_code, 200)

    async def test_preview_requires_a_backup_record_even_for_authenticated_client(self):
        await self.sync_response(httpx.Response(200, content=b"backup"))
        unrelated = self.target.root / "unrelated.txt"
        unrelated.write_bytes(b"private")
        async with self.app_client() as client:
            self.assertEqual((await client.get("/api/preview", params={"path": str(unrelated)})).status_code, 404)
            response = await client.get("/api/preview", params={"id": self.engine.current_id(self.target, PHOTO)})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"backup")
            self.assertIn("private", response.headers["cache-control"])

    async def test_backup_thumbnails_apply_exif_orientation(self):
        from PIL import Image

        self.enterContext(patch.object(main, "THUMB_CACHE_DIR", self.workspace / "thumbs"))
        image = Image.new("RGB", (80, 40), "blue")
        image.paste("red", (0, 0, 40, 40))
        async with self.app_client() as client:
            for tag in (1, 6, 8):
                href = PHOTO.replace("0001", str(tag))
                path = self.target.root / media_path(href)
                path.parent.mkdir(parents=True, exist_ok=True)
                exif = Image.Exif()
                exif[274] = tag
                image.save(path, exif=exif)
                key = self.target.file_id(href)
                self.state.mark_synced(key, path.stat().st_size, path, href=href, root=self.target.root)
                response = await client.get("/api/preview", params={"id": key, "size": 40})
                self.assertEqual(response.status_code, 200)
                with Image.open(io.BytesIO(response.content)) as thumb:
                    self.assertEqual(thumb.size, (40, 20) if tag == 1 else (20, 40))
                    red, _, blue = thumb.getpixel((5, 5))
                    self.assertEqual(red > blue, tag != 8)
                    self.assertEqual(thumb.getexif().get(274, 1), 1)

    async def test_thumbnail_endpoint_cannot_serve_camera_html(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"Content-Type": "text/html"}, text="<script>alert(1)</script>",
        ))
        client_class = httpx.AsyncClient
        async with self.app_client() as client:
            with patch("app.main.httpx.AsyncClient", side_effect=lambda **kwargs: client_class(transport=transport, **kwargs)):
                response = await client.get("/api/thumb", params={"path": PHOTO})
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("<script>", response.text)

    async def test_without_password_both_peer_and_host_must_be_local(self):
        async with self.app_client(host="unrelated.local") as client:
            self.assertEqual((await client.get("/api/status")).status_code, 403)
        async with self.app_client(peer=("192.0.2.42", 12345)) as client:
            self.assertEqual((await client.get("/api/status")).status_code, 403)

    async def test_manual_scan_groups_identical_backup_contents(self):
        for name, content in (("a", b"same"), ("b", b"same"), ("c", b"diff"), ("d", b"unique")):
            href = PHOTO.replace("0001", name)
            dest = self.target.root / media_path(href)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            self.state.mark_synced(self.target.file_id(href), len(content), dest, href=href, root=self.target.root)
        async with self.app_client() as client:
            response = await client.post("/api/files/duplicates")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["groups"], [["sd/DCIM/IMG_a.JPG", "sd/DCIM/IMG_b.JPG"]])
        group = response.json()["results"][0]
        first, second = group["files"]
        original = self.target.root / first["path"]
        copy = self.target.root / second["path"]
        url = "/api/files/duplicates/remove"
        plan = {"keep": first["id"], "remove": [second["id"]], "digest": group["digest"]}
        async with self.app_client() as client:
            self.engine.syncing = True
            self.assertEqual((await client.post(url, json=[plan])).status_code, 409)
            self.engine.syncing = False
            for path in (original, copy):
                path.write_bytes(b"diff")
                self.assertEqual((await client.post(url, json=[plan])).json()["skipped"], 1)
                self.assertTrue(copy.exists())
                path.write_bytes(b"same")
            other = "a" * 64
            self.state.mark_synced(other, 4, copy, href=PHOTO, root=self.target.root.parent)
            self.assertEqual((await client.post(url, json=[plan])).json()["skipped"], 1)
            params = {"path": second["id"], "linked": [second["id"]]}
            self.assertEqual((await client.delete("/api/files", params=params)).status_code, 409)
            self.assertTrue(copy.exists())
            self.state.remove_synced(other)
            reverse = {**plan, "keep": second["id"], "remove": [first["id"]]}
            self.assertEqual((await client.post(url, json=[plan, reverse])).json()["removed"], [])
            self.assertEqual((await client.post(url, json=[plan])).json()["removed"], [second["id"]])
            self.assertEqual((await client.post(url, json=[plan])).json()["removed"], [])
            self.assertEqual((await client.post("/api/files/duplicates")).json()["results"], [])
        self.assertEqual(original.read_bytes(), b"same")
        self.assertFalse(copy.exists())
        persisted = State(self.config)
        self.assertTrue(persisted.is_ignored(second["id"]))
        self.assertTrue(persisted.is_synced(first["id"]))
        self.assertFalse(persisted.is_synced(second["id"]))
        self.camera.delete.assert_not_awaited()

    async def test_fpk_accepts_network_requests_without_password(self):
        (self.workspace / "api-password").write_text("old-password", encoding="utf-8")
        with patch("app.access.DATA_DIR", self.workspace), patch.dict(
            os.environ, {"CANON_ALLOW_PASSWORDLESS_NETWORK": "1"}, clear=True,
        ):
            async with self.app_client(password=access.api_password(), host="nas.local", peer=("192.168.1.5", 12345)) as client:
                self.assertEqual((await client.get("/api/status")).status_code, 200)
                response = await client.post("/api/config", json=self.config.model_dump(), headers={"Origin": "http://other.local"})
                self.assertEqual(response.status_code, 403)

    def test_generated_api_password_is_reused(self):
        with patch("app.access.DATA_DIR", self.workspace), patch.dict(
            os.environ, {"CANON_REQUIRE_AUTH": "1", "CANON_API_PASSWORD": ""},
        ):
            password = access.api_password()
            self.assertGreaterEqual(len(password), 32)
            self.assertEqual(access.api_password(), password)
            if os.name != "nt":
                self.assertEqual((self.workspace / "api-password").stat().st_mode & 0o777, 0o600)

    def test_legacy_system_encoding_is_read_and_rewritten_as_utf8(self):
        config_file = self.workspace / "config.json"
        config_file.write_bytes(json.dumps({"nas_path": "café"}, ensure_ascii=False).encode("cp1252"))
        with (
            patch("app.config.CONFIG_FILE", config_file),
            patch("app.config.locale.getpreferredencoding", return_value="cp1252"),
            patch.dict(os.environ, {"NAS_PATH": "", "CANON_IP": ""}),
        ):
            loaded = load_config()
            self.assertEqual(loaded.nas_path, "café")
            loaded.nas_path = "照片"
            save_config(loaded)
            self.assertEqual(load_config().nas_path, "照片")
            self.assertIn("照片", config_file.read_text(encoding="utf-8"))
