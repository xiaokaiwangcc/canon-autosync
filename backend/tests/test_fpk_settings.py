import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.config import load_config, save_config


FPK = Path(__file__).resolve().parents[2] / "fpk" / "canon-autosync"


@unittest.skipIf(os.name == "nt", "fnOS uses Bash")
class FpkSettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = self.root / "config.json"
        self.enterContext(patch("app.config.CONFIG_FILE", self.cfg))
        self.enterContext(patch.dict(os.environ, CANON_CONFIG_ENV_DEFAULTS="1", CANON_IP="192.168.5.53"))
        self.folder = self.root / 'photos "佳能"'
        self.install = dict(wizard_camera_ip="192.168.5.53", wizard_backup_dir=str(self.folder))
        self.run_script(**self.install)

    def run_script(self, *args, check=True, **fields):
        env = dict(os.environ, TRIM_PKGVAR=str(self.root), **fields)
        return subprocess.run(["bash", str(FPK / "cmd" / "write_config"), *args],
                              env=env, check=check, capture_output=True)

    def test_reinstall_keeps_web_changes_and_config_updates_only_explicit_fields(self):
        cfg = load_config()
        self.assertEqual(cfg.nas_path, str(self.folder))
        cfg.camera_ip = "192.168.5.10"
        cfg.camera_port = 8081
        cfg.poll_interval = 47
        cfg.auto_sync = False
        save_config(cfg)
        self.run_script(**self.install)
        self.run_script("update", **self.install)
        self.assertEqual(load_config(), cfg)
        self.run_script("update", wizard_new_backup_dir=str(self.root / "new"))
        cfg.nas_path = str(self.root / "new")
        self.assertEqual(load_config(), cfg)
        self.run_script("update", wizard_new_camera_ip="192.168.5.11")
        cfg.camera_ip = "192.168.5.11"
        self.assertEqual(load_config(), cfg)
        bad = self.run_script("update", check=False, wizard_new_camera_ip="999.0.0.0")
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(load_config(), cfg)

    def test_wizards_do_not_supply_stale_ip(self):
        for name in ("install", "config"):
            wizard = json.loads((FPK / "wizard" / name).read_text(encoding="utf-8"))
            fields = [item for item in wizard[0]["items"] if item.get("field", "").endswith("camera_ip")]
            self.assertEqual([field["initValue"] for field in fields], [""])
