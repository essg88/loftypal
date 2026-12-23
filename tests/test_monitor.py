"""Behavior of the algorand_monitor poll, failover, and lookup commands.

The script stores its watermark at /opt/algorand_monitor. Tests redirect that
prefix into a temp directory and stub HTTP, then run the script the way cron
does.
"""

import contextlib
import io
import json
import logging
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PREFIX = "/opt/algorand_monitor"
SCRIPT = Path(__file__).resolve().parents[1] / "algorand_monitor"

CONFIG = {
    "wallet": "WALLETADDR",
    "webhook": "https://discord.example/hook",
    "test_webhook": "https://discord.example/test",
    "endpoints": [
        {"algod": "https://algod-a.example", "indexer": "https://idx-a.example"},
        {"algod": "https://algod-b.example", "indexer": "https://idx-b.example"},
    ],
}


def asset(name, unit, round_num, asset_id=42):
    return {
        "created-asset-index": asset_id,
        "confirmed-round": round_num,
        "asset-config-transaction": {"params": {"name": name, "unit-name": unit}},
    }


class Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = {} if payload is None else payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"status {self.status_code}")

    def json(self):
        return self._payload


class MonitorScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="algo-monitor-"))
        (self.tmp / "config.json").write_text(json.dumps(CONFIG))
        self.calls = []
        self.posts = []
        self._real_open = open
        self._real_replace = os.replace

    def tearDown(self):
        for handler in logging.root.handlers[:]:
            handler.flush()
            handler.close()
            logging.root.removeHandler(handler)
        for child in self.tmp.iterdir():
            if child.is_file():
                child.unlink()
        self.tmp.rmdir()

    def saved_round(self, value):
        (self.tmp / "last_round.txt").write_text(str(value))

    def read_saved_round(self):
        path = self.tmp / "last_round.txt"
        if not path.exists():
            return None
        return path.read_text()

    def log_text(self):
        for handler in logging.root.handlers:
            handler.flush()
        path = self.tmp / "monitor.log"
        if not path.exists():
            return ""
        return path.read_text()

    def redirect_path(self, file):
        text = os.fspath(file)
        if text.startswith(PREFIX):
            relative = text[len(PREFIX):].lstrip("/")
            dest = self.tmp / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            return str(dest)
        return file

    def redirect_open(self, file, *args, **kwargs):
        return self._real_open(self.redirect_path(file), *args, **kwargs)

    def redirect_replace(self, src, dst):
        return self._real_replace(self.redirect_path(src), self.redirect_path(dst))

    def run_script(self, argv, transport):
        stdout = io.StringIO()

        def fake_get(url, params=None, timeout=None, **kwargs):
            self.calls.append((url, params))
            return transport(url, params)

        def fake_post(url, json=None, timeout=None, **kwargs):
            self.posts.append(json)
            return Resp(200, {})

        exit_code = 0
        with patch("builtins.open", self.redirect_open), patch(
            "os.replace", self.redirect_replace
        ), patch("requests.get", fake_get), patch("requests.post", fake_post), patch.object(
            sys, "argv", ["algorand_monitor", *argv]
        ), contextlib.redirect_stdout(stdout):
            try:
                runpy.run_path(str(SCRIPT), run_name="__main__")
            except SystemExit as error:
                exit_code = error.code
        return stdout.getvalue(), exit_code

    def indexer_urls(self):
        return [url for url, _params in self.calls if "/v2/transactions" in url]

    def test_poll_resumes_from_saved_round(self):
        self.saved_round(100)

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 500})
            if params and params.get("min-round") == 101:
                return Resp(
                    200,
                    {
                        "current-round": 200,
                        "transactions": [asset("Maple St", "MAPLE", 150)],
                    },
                )
            return Resp(200, {"current-round": 200, "transactions": []})

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            [body["content"] for body in self.posts],
            [
                "New asset created: Maple St. Link: https://www.lofty.ai/property_deal/MAPLE"
            ],
        )
        self.assertEqual(self.read_saved_round(), "200")
        self.assertTrue(all(params.get("min-round") == 101 for _url, params in self.calls if params and "min-round" in params))

    def test_empty_indexer_page_is_success(self):
        self.saved_round(100)

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 500})
            return Resp(200, {"current-round": 180, "transactions": []})

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.posts, [])
        self.assertNotIn("All Indexer endpoints failed to respond.", self.log_text())
        self.assertEqual(self.read_saved_round(), "180")
        self.assertEqual(self.indexer_urls(), ["https://idx-a.example/v2/transactions"])

    def test_indexer_failure_keeps_saved_round(self):
        self.saved_round(100)

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 500})
            return Resp(500, {})

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.read_saved_round(), "100")
        self.assertIn("All Indexer endpoints failed to respond.", self.log_text())

    def test_second_indexer_empty_page_is_success(self):
        self.saved_round(100)

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 500})
            if "idx-a" in url:
                return Resp(500, {})
            return Resp(200, {"current-round": 180, "transactions": []})

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.posts, [])
        self.assertNotIn("All Indexer endpoints failed to respond.", self.log_text())
        self.assertEqual(self.read_saved_round(), "180")
        self.assertEqual((self.tmp / "primary_indexer.txt").read_text(), "https://idx-b.example")

    def test_broken_page_does_not_count_as_a_finished_scan(self):
        self.saved_round(100)

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 100})
            if "idx-a" in url:
                if params and params.get("next") == "p2":
                    return Resp(500, {})
                return Resp(
                    200,
                    {
                        "current-round": 200,
                        "next-token": "p2",
                        "transactions": [asset("Partial", "PART", 110, asset_id=1)],
                    },
                )
            return Resp(
                200,
                {
                    "current-round": 200,
                    "transactions": [asset("Maple St", "MAPLE", 150)],
                },
            )

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            [body["content"] for body in self.posts],
            [
                "New asset created: Maple St. Link: https://www.lofty.ai/property_deal/MAPLE"
            ],
        )
        self.assertEqual(self.read_saved_round(), "200")

    def test_second_poll_does_not_notify_again(self):
        self.saved_round(100)

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 500})
            min_round = (params or {}).get("min-round", 0)
            if min_round <= 150:
                return Resp(
                    200,
                    {
                        "current-round": 200,
                        "transactions": [asset("Maple St", "MAPLE", 150)],
                    },
                )
            return Resp(200, {"current-round": 210, "transactions": []})

        self.run_script([], transport)
        self.run_script([], transport)

        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.read_saved_round(), "210")

    def test_first_run_seeds_the_chain_tip(self):
        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(200, {"last-round": 500})
            min_round = (params or {}).get("min-round", 0)
            if min_round <= 150:
                return Resp(
                    200,
                    {
                        "current-round": 500,
                        "transactions": [asset("Old House", "OLD", 20, asset_id=7)],
                    },
                )
            return Resp(200, {"current-round": 500, "transactions": []})

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.read_saved_round(), "500")

    def test_algod_down_on_first_run_does_not_replay_history(self):
        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(500, {})
            return Resp(
                200,
                {
                    "current-round": 500,
                    "transactions": [asset("Old House", "OLD", 20, asset_id=7)],
                },
            )

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.posts, [])
        self.assertIsNone(self.read_saved_round())
        self.assertIn("All Algod endpoints failed to respond.", self.log_text())

    def test_corrupt_saved_round_does_not_replay_history(self):
        (self.tmp / "last_round.txt").write_text("nope")

        def transport(url, params):
            if url.endswith("/v2/status"):
                return Resp(500, {})
            return Resp(
                200,
                {
                    "current-round": 500,
                    "transactions": [asset("Old House", "OLD", 20, asset_id=7)],
                },
            )

        _stdout, exit_code = self.run_script([], transport)

        self.assertEqual(exit_code, 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.read_saved_round(), "nope")

    def test_last_command_empty_page_is_no_assets(self):
        def transport(url, params):
            if "idx-a" in url:
                return Resp(200, {"current-round": 180, "transactions": []})
            return Resp(
                200,
                {"current-round": 180, "transactions": [asset("Maple St", "MAPLE", 150)]},
            )

        stdout, exit_code = self.run_script(["--last"], transport)

        self.assertEqual(exit_code, 0)
        self.assertIn("No assets found.", stdout)
        self.assertNotIn("All Indexer endpoints failed to respond.", stdout)
        self.assertNotIn("All Indexer endpoints failed to respond.", self.log_text())
        self.assertEqual(self.indexer_urls(), ["https://idx-a.example/v2/transactions"])

    def test_last_command_uses_the_next_indexer_after_failure(self):
        def transport(url, params):
            if "idx-a" in url:
                return Resp(500, {})
            return Resp(
                200,
                {"current-round": 180, "transactions": [asset("Maple St", "MAPLE", 150)]},
            )

        stdout, exit_code = self.run_script(["--last"], transport)

        self.assertEqual(exit_code, 0)
        self.assertIn("Last asset: Maple St (ID: 42)", stdout)
        self.assertEqual((self.tmp / "primary_indexer.txt").read_text(), "https://idx-b.example")

    def test_last_command_all_indexers_failed_is_not_no_assets(self):
        def transport(url, params):
            return Resp(500, {})

        stdout, exit_code = self.run_script(["--last"], transport)

        self.assertEqual(exit_code, 1)
        self.assertIn("All Indexer endpoints failed to respond.", stdout)
        self.assertNotIn("No assets found.", stdout)
        self.assertIn("All Indexer endpoints failed to respond.", self.log_text())

    def test_send_last_asset_all_indexers_failed_does_not_claim_empty(self):
        def transport(url, params):
            return Resp(500, {})

        stdout, exit_code = self.run_script(
            ["--send-last-asset", "--webhook", "prod"], transport
        )

        self.assertEqual(exit_code, 1)
        self.assertEqual(self.posts, [])
        self.assertIn("All Indexer endpoints failed to respond.", stdout)
        self.assertNotIn("No assets found to send.", stdout)


if __name__ == "__main__":
    unittest.main()
