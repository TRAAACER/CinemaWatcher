from __future__ import annotations

import ctypes
import json
import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from cinema_watcher.config import _DataBlob, load_config, save_config
from cinema_watcher.models import AppConfig, NotificationSettings
from cinema_watcher.performance import (
    _FlashInfo,
    _JobObjectBasicLimitInformation,
    _JobObjectExtendedLimitInformation,
    _ProcessPowerThrottlingState,
)


class ConfigTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_notification_secret_is_encrypted_at_rest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"CINEMA_WATCHER_DATA_DIR": temporary}
        ):
            config = AppConfig.default()
            config.notification = NotificationSettings("bark", "secret-token", "https://example.com/hook-secret")
            save_config(config)
            raw = json.loads((Path(temporary) / "config.json").read_text(encoding="utf-8"))
            self.assertTrue(raw["notification"]["token"].startswith("dpapi:"))
            self.assertNotIn("secret-token", raw["notification"]["token"])
            loaded = load_config()
            self.assertEqual(loaded.notification.token, "secret-token")
            self.assertEqual(loaded.notification.webhook_url, "https://example.com/hook-secret")

    def test_v010_config_loads_and_preserves_selected_scope_without_expanding(self) -> None:
        legacy_payload = {
            "poll_seconds": 30,
            "cinemas": [
                {
                    "id": "cin-1",
                    "name": "旧影院",
                    "url": "https://www.maoyan.com/cinema/12345",
                    "enabled": True,
                    "unknown_extra": 123,
                }
            ],
            "rules": [
                {
                    "id": "rule-1",
                    "pattern": "示例电影",
                    "mode": "contains",
                    "enabled": True,
                },
                {
                    "id": "rule-orphan",
                    "pattern": "限定已删影院",
                    "mode": "contains",
                    "enabled": True,
                    "cinema_ids": ["deleted-cinema-id"],
                },
            ],
            "notification": {
                "provider": "serverchan",
                "token": "plain-key",
                "webhook_url": "",
            },
        }
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"CINEMA_WATCHER_DATA_DIR": temporary}
        ):
            (Path(temporary) / "config.json").write_text(
                json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8"
            )
            loaded = load_config()
            self.assertEqual(loaded.poll_seconds, 30)
            self.assertEqual(len(loaded.cinemas), 1)
            self.assertEqual(loaded.cinemas[0].url, "https://www.maoyan.com/cinema/12345?cinemaId=12345")
            self.assertEqual(loaded.rules[0].scope_mode, "all")
            self.assertTrue(loaded.rules[0].applies_to_cinema("cin-1"))
            # Orphaned selected rule MUST stay selected with empty targets, never expand to cin-1
            self.assertEqual(loaded.rules[1].scope_mode, "selected")
            self.assertEqual(loaded.rules[1].cinema_ids, [])
            self.assertFalse(loaded.rules[1].applies_to_cinema("cin-1"))

    def test_corrupt_dpapi_secret_preserves_ciphertext_across_resave(self) -> None:
        payload = {
            "poll_seconds": 60,
            "cinemas": [
                {"id": "cin-1", "name": "保留影院", "url": "https://www.maoyan.com/cinema/12345", "enabled": True}
            ],
            "rules": [{"id": "r-1", "pattern": "示例影片", "mode": "contains", "enabled": True}],
            "notification": {"provider": "bark", "token": "dpapi:CORRUPT_CIPHER", "webhook_url": ""},
        }
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"CINEMA_WATCHER_DATA_DIR": temporary}
        ), patch("cinema_watcher.config._unprotect_text", side_effect=OSError("DPAPI failed")):
            (Path(temporary) / "config.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            loaded = load_config()
            self.assertEqual(loaded.cinemas[0].name, "保留影院")
            self.assertEqual(loaded.notification.token, "")
            self.assertTrue(loaded.notification.secret_load_error)

            # Saving another setting without replacing token must preserve original ciphertext
            loaded.poll_seconds = 90
            save_config(loaded)
            resaved = json.loads((Path(temporary) / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(resaved["notification"]["token"], "dpapi:CORRUPT_CIPHER")

    def test_concurrent_save_config_uses_unique_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"CINEMA_WATCHER_DATA_DIR": temporary}
        ):
            errors: list[Exception] = []

            def writer(poll: int) -> None:
                try:
                    for _ in range(10):
                        cfg = AppConfig.default()
                        cfg.poll_seconds = poll
                        save_config(cfg)
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=writer, args=(30,))
            t2 = threading.Thread(target=writer, args=(90,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(errors, [])
            loaded = load_config()
            self.assertIn(loaded.poll_seconds, {30, 90})

    @unittest.skipUnless(os.name == "nt", "Windows ABI struct sizes")
    def test_windows_ctypes_struct_abi_sizes(self) -> None:
        is_64bit = struct.calcsize("P") == 8
        self.assertEqual(ctypes.sizeof(_ProcessPowerThrottlingState), 12)
        self.assertEqual(ctypes.sizeof(_JobObjectBasicLimitInformation), 64 if is_64bit else 48)
        self.assertEqual(ctypes.sizeof(_JobObjectExtendedLimitInformation), 144 if is_64bit else 112)
        self.assertEqual(ctypes.sizeof(_DataBlob), 16 if is_64bit else 8)
        self.assertEqual(ctypes.sizeof(_FlashInfo), 32 if is_64bit else 20)


if __name__ == "__main__":
    unittest.main()
