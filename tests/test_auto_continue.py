#!/usr/bin/env python3
"""Unit and Windows-specific verification tests for chatgpt-auto-continue-win."""

import ctypes
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

import chatgpt_auto_continue as cac
import chatgpt_ui_helper as cui


class TestTranscriptAnalysis(unittest.TestCase):
    def _write_jsonl(self, path: Path, lines: list[dict]) -> None:
        with open(path, "w", encoding="utf-8") as f:
            for obj in lines:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def test_detects_five_hour_usage_limit_with_curly_apostrophe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.jsonl"
            self._write_jsonl(
                p,
                [
                    {
                        "timestamp": "2026-12-23T10:49:26.774Z",
                        "ordinal": 1742,
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "limit_id": "codex",
                                "primary": {
                                    "used_percent": 100.0,
                                    "window_minutes": 300,
                                    "resets_at": 1798037354,
                                },
                                "secondary": {
                                    "used_percent": 59.0,
                                    "window_minutes": 10080,
                                    "resets_at": 1798329878,
                                },
                            },
                        },
                    },
                    {
                        "timestamp": "2026-12-23T10:49:27.376Z",
                        "ordinal": 1746,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "completed_at": 1798022967,
                            "error": {
                                "message": "You\u2019ve hit your usage limit. Upgrade to Pro, or try again at 10:49 PM.",
                                "codex_error_info": "usage_limit_exceeded",
                            },
                        },
                    },
                ],
            )
            lt = cac.analyze_transcript_for_limit(p, "thread-1", title="Test Chat")
            self.assertIsNotNone(lt)
            assert lt is not None
            self.assertTrue(lt.is_five_hour_limit)
            self.assertEqual(lt.primary_resets_at, 1798037354)
            self.assertEqual(lt.limit_event_ordinal, 1746)

    def test_ignores_thread_already_continued(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.jsonl"
            self._write_jsonl(
                p,
                [
                    {
                        "timestamp": "2026-12-23T10:49:27.376Z",
                        "ordinal": 10,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "completed_at": 1798022967,
                            "error": {
                                "message": "You've hit your usage limit.",
                                "codex_error_info": "usage_limit_exceeded",
                            },
                        },
                    },
                    {
                        "timestamp": "2026-12-23T14:50:00.000Z",
                        "ordinal": 11,
                        "type": "event_msg",
                        "payload": {"type": "user_message", "message": "Continue"},
                    },
                ],
            )
            lt = cac.analyze_transcript_for_limit(p, "thread-2")
            self.assertIsNone(lt)

    def test_distinguishes_weekly_limit_from_5h(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.jsonl"
            self._write_jsonl(
                p,
                [
                    {
                        "timestamp": "2026-12-23T10:49:26.774Z",
                        "ordinal": 1,
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "limit_id": "codex",
                                "primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": 1798037354},
                                "secondary": {"used_percent": 100.0, "window_minutes": 10080, "resets_at": 1798329878},
                            },
                        },
                    },
                    {
                        "timestamp": "2026-12-23T10:49:27.376Z",
                        "ordinal": 2,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "completed_at": 1798022967,
                            "error": {"message": "You've hit your usage limit.", "codex_error_info": "usage_limit_exceeded"},
                        },
                    },
                ],
            )
            lt = cac.analyze_transcript_for_limit(p, "thread-weekly")
            self.assertIsNotNone(lt)
            assert lt is not None
            self.assertFalse(lt.is_five_hour_limit)

    def test_handles_utf8_bom_and_crlf_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.jsonl"
            line1 = json.dumps(
                {
                    "timestamp": "2026-12-24T04:00:00Z",
                    "ordinal": 5,
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "completed_at": 1798084800,
                        "error": {
                            "message": "You\u2019re out of usage until 1:05 PM",
                            "codex_error_info": "usage_limit_exceeded",
                        },
                    },
                }
            )
            p.write_bytes(b"\xef\xbb\xbf" + (line1 + "\r\n").encode("utf-8"))
            lt = cac.analyze_transcript_for_limit(p, "thread-bom")
            self.assertIsNotNone(lt)


class TestRateLimitRecoveryLogic(unittest.TestCase):
    def test_limited_snapshot_is_not_recovered(self) -> None:
        snap = cac.RateLimitSnapshot(
            ok=True,
            fetched_at=time.time(),
            ordinary_usage_allowed=False,
            primary_used_percent=100,
            primary_window_mins=300,
            primary_resets_at=int(time.time()) + 3600,
            secondary_used_percent=59,
            rate_limit_reached_type="rate_limit_reached",
        )
        self.assertTrue(snap.is_five_hour_limited)
        self.assertFalse(snap.is_five_hour_recovered(recorded_resets_at=snap.primary_resets_at))

    def test_recovered_snapshot_triggers(self) -> None:
        old_reset = int(time.time()) - 10
        snap = cac.RateLimitSnapshot(
            ok=True,
            fetched_at=time.time(),
            ordinary_usage_allowed=True,
            primary_used_percent=0,
            primary_window_mins=300,
            primary_resets_at=old_reset + 18000,
            secondary_used_percent=59,
            rate_limit_reached_type=None,
        )
        self.assertFalse(snap.is_five_hour_limited)
        self.assertTrue(snap.is_five_hour_recovered(recorded_resets_at=old_reset))


class TestWindowsPrimitives(unittest.TestCase):
    def test_msix_version_parsing_sorts_newest_first(self) -> None:
        v1 = cac._parse_version_tuple("OpenAI.Codex_26.1204.27.0_x64__2p2nqsd0c76g0")
        v2 = cac._parse_version_tuple("OpenAI.Codex_26.1215.5372.0_x64__2p2nqsd0c76g0")
        v3 = cac._parse_version_tuple("OpenAI.Codex_26.1218.42203.0_x64__2p2nqsd0c76g0")
        self.assertLess(v1, v2)
        self.assertLess(v2, v3)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only lock test")
    def test_win32_exclusive_lock_and_thread_lock_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            codex_home = Path(td)
            locks_dir = codex_home / "thread-writer-locks"
            locks_dir.mkdir(parents=True)
            tid = "11111111-2222-3333-4444-555555555555"
            lock_file = locks_dir / f"{tid}.lock"
            lock_file.write_bytes(b"lock")

            self.assertFalse(cac.is_thread_locked(tid, codex_home=codex_home))

            holder = cac.ExclusiveFileLock(lock_file)
            self.assertTrue(holder.acquire())
            try:
                # Another non-blocking acquire must fail while held
                second = cac.ExclusiveFileLock(lock_file)
                self.assertFalse(second.acquire())
                # Thread lock detector must report True
                self.assertTrue(cac.is_thread_locked(tid, codex_home=codex_home))
            finally:
                holder.release()

            self.assertFalse(cac.is_thread_locked(tid, codex_home=codex_home))

    def test_win32_input_struct_size_and_ui_matching_helpers(self) -> None:
        # 64-bit Windows requires sizeof(INPUT) == 40; 32-bit requires 28
        expected_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(cui.INPUT), expected_size)

        self.assertEqual(cui.clean_composer_value("\u200B\n  \r\n"), "")
        self.assertEqual(cui.clean_composer_value("\u203AContinue\u00A0"), "Continue")
        self.assertTrue(cui.has_class_token("cursor-interaction size-token-button-composer rounded-full", "size-token-button-composer"))
        self.assertFalse(cui.has_class_token("min-h-token-button-composer", "size-token-button-composer"))
        self.assertTrue(cui.is_usage_limit_text("You\u2019re out of usage until 1:05 PM"))
        self.assertTrue(cui.is_usage_limit_text("You've hit your usage limit. Try again at 10:49 PM."))
        self.assertFalse(cui.is_usage_limit_text("Normal chat message"))


class TestWatcherEndToEndSimulated(unittest.TestCase):
    def test_simulated_recovery_triggers_send_and_verifies_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            rollout = td_path / "rollout.jsonl"
            state_path = td_path / "state.json"

            with open(rollout, "w", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "timestamp": "2026-12-23T10:49:26Z",
                            "ordinal": 100,
                            "type": "event_msg",
                            "payload": {
                                "type": "token_count",
                                "rate_limits": {
                                    "limit_id": "codex",
                                    "primary": {"used_percent": 100, "window_minutes": 300, "resets_at": int(time.time()) - 5},
                                    "secondary": {"used_percent": 59, "window_minutes": 10080, "resets_at": int(time.time()) + 100000},
                                },
                            },
                        }
                    )
                    + "\n"
                )
                f.write(
                    json.dumps(
                        {
                            "timestamp": "2026-12-23T10:49:27Z",
                            "ordinal": 101,
                            "type": "event_msg",
                            "payload": {
                                "type": "task_complete",
                                "completed_at": int(time.time()) - 300,
                                "error": {
                                    "message": "You\u2019ve hit your usage limit.",
                                    "codex_error_info": "usage_limit_exceeded",
                                },
                            },
                        }
                    )
                    + "\n"
                )

            lt = cac.analyze_transcript_for_limit(rollout, "sim-thread-1", title="Sim Chat")
            assert lt is not None

            def fake_deliver(thread_id, message, dry_run=False, force=False, nudge_refresh=False):
                with open(rollout, "a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "ordinal": 102,
                                "type": "event_msg",
                                "payload": {"type": "user_message", "message": message},
                            }
                        )
                        + "\n"
                    )
                return {"ok": True, "method": "uia-invoke", "submitted": True}

            recovered_rpc = cac.RateLimitSnapshot(
                ok=True,
                fetched_at=time.time(),
                ordinary_usage_allowed=True,
                primary_used_percent=0,
                primary_window_mins=300,
                primary_resets_at=int(time.time()) + 18000,
                secondary_used_percent=59,
                rate_limit_reached_type=None,
            )

            watcher = cac.AutoContinueWatcher(
                message="Continue",
                grace_seconds=0.1,
                state_path=state_path,
                log_path=None,
            )

            with mock.patch.object(cac, "is_chatgpt_app_running", return_value=True), \
                 mock.patch.object(cac, "find_limited_threads", return_value=[lt]), \
                 mock.patch.object(cac, "read_rate_limits_rpc", return_value=recovered_rpc), \
                 mock.patch.object(cac, "deliver_via_ui", side_effect=fake_deliver), \
                 mock.patch.object(cac, "send_windows_notification"):
                res = watcher.tick()
                self.assertEqual(res["status"], "triggered")
                self.assertTrue(res["results"]["sim-thread-1"])

                # Second tick must NOT double-send (idempotency check)
                res2 = watcher.tick()
                self.assertEqual(res2["status"], "watching_no_limited_threads")

    def test_optional_watch_active_ui_mode_recovers_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            reset_ts = int(time.time()) - 5

            limited_rpc = cac.RateLimitSnapshot(
                ok=True,
                fetched_at=time.time(),
                ordinary_usage_allowed=False,
                primary_used_percent=100,
                primary_window_mins=300,
                primary_resets_at=reset_ts,
                secondary_used_percent=76,
                rate_limit_reached_type="rate_limit_reached",
            )
            recovered_rpc = cac.RateLimitSnapshot(
                ok=True,
                fetched_at=time.time(),
                ordinary_usage_allowed=True,
                primary_used_percent=0,
                primary_window_mins=300,
                primary_resets_at=reset_ts + 18000,
                secondary_used_percent=76,
                rate_limit_reached_type=None,
            )

            watcher = cac.AutoContinueWatcher(
                message="Continue",
                grace_seconds=0.05,
                watch_active_ui=True,
                state_path=state_path,
                log_path=None,
            )

            with mock.patch.object(cac, "is_chatgpt_app_running", return_value=True), \
                 mock.patch.object(cac, "find_limited_threads", return_value=[]), \
                 mock.patch.object(cac, "read_rate_limits_rpc", return_value=limited_rpc), \
                 mock.patch.object(cac, "run_ui_inspect", return_value={"ok": True, "limitDetected": True, "documentTitle": "Cloud Chat"}), \
                 mock.patch.object(cac, "send_windows_notification"):
                r1 = watcher.tick()
                self.assertEqual(r1["status"], "watching_no_limited_threads")
                self.assertIsNotNone(watcher.active_ui_limit)

            # Force immediate RPC refresh and simulate recovery
            watcher.last_rpc_at = 0.0
            with mock.patch.object(cac, "is_chatgpt_app_running", return_value=True), \
                 mock.patch.object(cac, "find_limited_threads", return_value=[]), \
                 mock.patch.object(cac, "read_rate_limits_rpc", return_value=recovered_rpc), \
                 mock.patch.object(cac, "deliver_via_ui", return_value={"ok": True, "method": "uia-invoke", "submitted": True}) as mock_deliver, \
                 mock.patch.object(cac, "send_windows_notification"):
                r2 = watcher.tick()
                self.assertEqual(r2["status"], "triggered")
                self.assertTrue(r2["results"]["active-ui"])
                self.assertEqual(mock_deliver.call_count, 1)

                # Subsequent tick must not re-trigger for the same reset window
                watcher.last_rpc_at = 0.0
                r3 = watcher.tick()
                self.assertEqual(r3["status"], "watching_no_limited_threads")
                self.assertEqual(mock_deliver.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
