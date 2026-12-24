"""Bounded cloud status checks and the real header outage/recovery flow."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from textual.widgets import Static, TextArea

from ite.cloud import auth
from ite.cloud.auth import CloudAuthStatus, CloudEntitlementsResult, CloudSessionState
from ite.cloud.request_budget import (
    http_settings,
    run_status_request,
    run_status_request_async,
)
from ite.config.config import Config
from ite.ui.reup.app import ReupApp


class CloudStatusBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_cloud_sign_in_reopens_login_and_preserves_chat(self):
        with TemporaryDirectory() as directory:
            app = ReupApp(Config(cwd=Path(directory)))
            expired = CloudAuthStatus(state=CloudSessionState.INVALID, session=SimpleNamespace())
            plan = CloudEntitlementsResult(entitlements={}, auth=expired, metadata_available=False)

            async def status_request(key, *_args, **_kwargs):
                return plan if key == "plan" else expired

            with (
                patch.object(app, "_bootstrap_after_mount", AsyncMock()),
                patch.object(app, "_cloud_status_request", side_effect=status_request),
                patch.object(app, "_prefetch_cloud_caches"),
                patch.object(app, "ensure_agent", AsyncMock()),
                patch.object(app, "post_notice"),
                patch.object(app, "_queue_session_tabs_refresh"),
                patch("ite.ui.reup._cloud.ensure_cloud_auth") as sign_in,
            ):
                async with app.run_test(size=(80, 27)):
                    app._cloud_bootstrap_busy = False
                    app._set_startup_state(False)
                    await app.add_user_message("My existing chat")
                    await app._refresh_account_plan_badge()
                    self.assertIn("Sign in again", app._plan_badge_renderable().plain)
                    self.assertFalse(app._cloud_signed_out)
                    self.assertFalse(app._should_probe_cloud_network_recovery())
                    await app._post_no_model_selected_guidance()
                    feed = app.query_one("#conversation")
                    existing = tuple(feed.children)
                    await app._run_cloud_login_flow()
                    sign_in.assert_called_once_with(None, app.config)
                    self.assertFalse(app._cloud_reauth_required)
                    self.assertEqual(tuple(feed.children), existing)

    async def test_cancellation_prevents_worker_from_starting_another_http_request(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        outcomes = []

        def stalled():
            started.set()
            release.wait(3)
            try:
                http_settings(10, 10)
            except TimeoutError:
                outcomes.append("cancelled")
            finally:
                finished.set()

        task = asyncio.create_task(run_status_request_async(stalled))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        release.set()
        while not finished.is_set():
            await asyncio.sleep(0.01)
        self.assertEqual(outcomes, ["cancelled"])

    def test_process_exits_after_tui_closes_with_stalled_cloud_requests(self):
        script = textwrap.dedent('''
            import asyncio
            import threading
            from unittest.mock import patch
            from ite.config.config import Config
            from ite.ui.reup.app import ReupApp

            started = threading.Event()
            def stalled(*args, **kwargs):
                started.set()
                threading.Event().wait(60)

            async def run():
                app = ReupApp(Config())
                async def bootstrap():
                    app._cloud_bootstrap_busy = False
                    app._set_startup_state(False)
                with (
                    patch.object(app, "_bootstrap_after_mount", bootstrap),
                    patch("ite.ui.reup.settings.SettingsPanel.refresh_cloud_data"),
                    patch("ite.ui.reup._cloud.get_cloud_entitlements_result", stalled),
                    patch("ite.ui.reup._cloud.get_bundled_models_result", stalled),
                    patch("ite.ui.reup._cloud.get_activity", stalled),
                ):
                    async with app.run_test(size=(100, 30)) as pilot:
                        await pilot.pause()
                        app._prefetch_cloud_caches()
                        for _ in range(100):
                            if started.is_set():
                                break
                            await asyncio.sleep(0.01)
                        assert started.is_set()
                        app.exit()
                    assert app._cloud_status_closed
                    assert not app._cloud_status_tasks
                print("TERMINAL_RETURNED")

            asyncio.run(run())
        ''')
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("TERMINAL_RETURNED", result.stdout)

    def test_status_transport_budget_and_normal_retry_policy_are_unchanged(self):
        for function, args in (
            (auth._get_json, ("https://offline.example.test",)),
            (auth._post_json, ("https://offline.example.test", {})),
        ):
            with (
                patch(
                    "ite.cloud.auth._request_json",
                    side_effect=httpx.ConnectError("refused"),
                ) as request,
                patch("ite.cloud.auth.time.sleep") as sleep,
            ):
                with self.assertRaises(auth.CloudConnectionError):
                    run_status_request(function, *args)
                self.assertEqual(request.call_count, 2)
                self.assertTrue(
                    all(
                        call.kwargs["timeout"] <= 4.0
                        for call in request.call_args_list
                    )
                )
                sleep.assert_called_once()
                request.reset_mock()
                sleep.reset_mock()
                with self.assertRaises(auth.CloudConnectionError):
                    function(*args)
                self.assertEqual(request.call_count, 11)
                self.assertEqual(sleep.call_count, 10)
                self.assertEqual(http_settings(10, 10), (10, 10))

    def test_expired_request_budget_prevents_more_transport_calls(self):
        def fetch():
            with patch("ite.cloud.request_budget.time.monotonic", return_value=100):
                return http_settings(10, 10)

        with (
            patch("ite.cloud.request_budget.time.monotonic", return_value=0),
            self.assertRaises(TimeoutError),
        ):
            run_status_request(fetch)
        self.assertEqual(http_settings(10, 10), (10, 10))

    def test_badge_can_reject_cached_metadata_without_affecting_other_consumers(self):
        session = SimpleNamespace(
            api_url="https://offline.example.test", access_token="test"
        )
        valid = CloudAuthStatus(state=CloudSessionState.VALID, session=session)
        with (
            patch("ite.cloud.auth.get_cloud_auth_status", return_value=valid),
            patch(
                "ite.cloud.auth._load_cached_cloud_entitlements",
                return_value={"proAccess": True},
            ),
            patch(
                "ite.cloud.auth._get_json",
                side_effect=auth.CloudConnectionError("offline"),
            ),
        ):
            self.assertTrue(
                auth.get_cloud_entitlements_result(Config()).metadata_available
            )
            self.assertFalse(
                auth.get_cloud_entitlements_result(
                    Config(), allow_cached=False
                ).metadata_available
            )

    async def test_transient_plan_failures_preserve_badge_until_threshold(self):
        app = ReupApp(Config())
        self.assertTrue(app._should_probe_cloud_network_recovery())
        app._account_plan_is_pro = True
        network = CloudEntitlementsResult(
            entitlements={},
            auth=CloudAuthStatus(state=CloudSessionState.NETWORK_ERROR),
            metadata_available=False,
        )
        with (
            patch(
                "ite.ui.reup._cloud.get_cloud_entitlements_result", return_value=network
            ),
            patch.object(app, "refresh_header"),
            patch.object(app, "post_notice") as post_notice,
        ):
            await app._refresh_account_plan_badge()
            self.assertFalse(app._account_plan_unavailable)
            self.assertIn("Pro", app._plan_badge_renderable().plain)
            await app._refresh_account_plan_badge()
            self.assertFalse(app._account_plan_unavailable)
            self.assertIn("Pro", app._plan_badge_renderable().plain)
            post_notice.assert_not_called()
            await app._refresh_account_plan_badge()
        self.assertTrue(app._account_plan_unavailable)
        self.assertIn("Offline", app._plan_badge_renderable().plain)
        post_notice.assert_called_once()
        self.assertTrue(app._should_probe_cloud_network_recovery())

    async def test_transient_usage_failure_preserves_cached_summary(self):
        app = ReupApp(Config())
        summary = {
            "quotas": {"fiveHour": {"usedUsdCents": 20, "capUsdCents": 100}}
        }
        app._usage_summary_cache = summary
        app._usage_remaining_percent = 80
        failure = auth.CloudConnectionError("offline")
        with patch.object(app, "_cloud_status_request", side_effect=failure):
            self.assertEqual(await app._refresh_usage_summary_cache(), summary)
        self.assertIs(app._usage_summary_cache, summary)
        self.assertEqual(app._usage_remaining_percent, 80)
        with patch.object(app, "_cloud_status_request", side_effect=failure):
            await app._refresh_usage_meta()
        self.assertIs(app._usage_summary_cache, summary)
        self.assertEqual(app._usage_remaining_percent, 80)

    async def test_stalled_transport_deadline_and_single_flight(self):
        app = ReupApp(Config())
        gate = threading.Event()
        started = threading.Event()
        network = CloudEntitlementsResult(
            entitlements={},
            auth=CloudAuthStatus(state=CloudSessionState.NETWORK_ERROR),
            metadata_available=False,
        )

        def stalled(*args, **kwargs):
            started.set()
            gate.wait(2)
            return network

        try:
            with (
                patch("ite.ui.reup._cloud.CLOUD_STATUS_TIMEOUT_SEC", 0.03),
                patch(
                    "ite.ui.reup._cloud.get_cloud_entitlements_result",
                    side_effect=stalled,
                ) as fetch,
                patch.object(app, "refresh_header"),
                patch.object(app, "post_notice"),
            ):
                await app._refresh_account_plan_badge()
                self.assertTrue(started.is_set())
                self.assertTrue(app._account_plan_unavailable)
                self.assertIn("plan", app._cloud_status_tasks)
                await app._refresh_account_plan_badge()
                self.assertEqual(fetch.call_count, 1)
                pending = app._cloud_status_tasks["plan"]
                gate.set()
                await pending
                await asyncio.sleep(0)
                self.assertNotIn("plan", app._cloud_status_tasks)
                self.assertTrue(app._account_plan_unavailable)
        finally:
            gate.set()

    async def test_stale_stalled_task_is_replaced_for_future_requests(self):
        app = ReupApp(Config())
        gate = threading.Event()
        started = threading.Event()
        calls = 0
        network = CloudEntitlementsResult(
            entitlements={},
            auth=CloudAuthStatus(state=CloudSessionState.NETWORK_ERROR),
            metadata_available=False,
        )

        def stalled(*args, **kwargs):
            nonlocal calls
            calls += 1
            started.set()
            gate.wait(2)
            return network

        try:
            with (
                patch("ite.ui.reup._cloud.CLOUD_STATUS_TIMEOUT_SEC", 0.02),
                patch("ite.ui.reup._cloud.CLOUD_STATUS_TASK_MAX_AGE_SEC", 0.05),
                patch(
                    "ite.ui.reup._cloud.get_cloud_entitlements_result",
                    side_effect=stalled,
                ),
                patch.object(app, "refresh_header"),
                patch.object(app, "post_notice"),
            ):
                await app._refresh_account_plan_badge()
                self.assertTrue(started.is_set())
                first = app._cloud_status_tasks["plan"]
                self.assertEqual(calls, 1)
                await asyncio.sleep(0.06)
                await app._refresh_account_plan_badge()
                second = app._cloud_status_tasks["plan"]
                self.assertIsNot(second, first)
                self.assertTrue(first.cancelled())
                self.assertEqual(calls, 2)
                gate.set()
                await second
                await asyncio.sleep(0)
                self.assertNotIn("plan", app._cloud_status_tasks)
        finally:
            gate.set()

    async def test_stalled_probe_cannot_start_another_probe(self):
        app = ReupApp(Config())
        gate = threading.Event()

        def stalled(*args, **kwargs):
            gate.wait(2)
            return False

        try:
            with (
                patch("ite.ui.reup._cloud.CLOUD_STATUS_TIMEOUT_SEC", 0.03),
                patch("ite.ui.reup._cloud.is_cloud_api_reachable", side_effect=stalled),
                patch.object(app, "refresh_header"),
                patch.object(app, "post_notice"),
            ):
                await app._probe_cloud_network_recovery()
                self.assertTrue(app._account_plan_unavailable)
                self.assertFalse(app._should_probe_cloud_network_recovery())
                pending = app._cloud_status_tasks["probe"]
                gate.set()
                await pending
                await asyncio.sleep(0)
                self.assertTrue(app._should_probe_cloud_network_recovery())
        finally:
            gate.set()

    async def test_mounted_header_resolves_offline_and_recovers_to_pro(self):
        with TemporaryDirectory() as directory:
            app = ReupApp(Config(cwd=Path(directory)))
            network = CloudEntitlementsResult(
                entitlements={},
                auth=CloudAuthStatus(state=CloudSessionState.NETWORK_ERROR),
                metadata_available=False,
            )
            valid = CloudAuthStatus(
                state=CloudSessionState.VALID, session=SimpleNamespace()
            )
            online = CloudEntitlementsResult(
                entitlements={"proAccess": True}, auth=valid, metadata_available=True
            )

            async def bootstrap():
                app._cloud_bootstrap_busy = False
                app._cloud_auth_busy = False
                app._set_startup_state(False)
                app._set_loading_state("idle", busy=False)
                app.query_one("#prompt", TextArea).focus()

            with (
                patch("ite.ui.reup.settings.SettingsPanel.refresh_cloud_data"),
                patch.object(app, "_bootstrap_after_mount", bootstrap),
                patch.object(app, "_prefetch_cloud_caches") as prefetch,
                patch.object(app, "_apply_cloud_auth_status"),
                patch(
                    "ite.ui.reup._cloud.get_cloud_entitlements_result",
                    return_value=network,
                ) as fetch,
                patch("ite.ui.reup._cloud.get_cloud_auth_status", return_value=valid),
                patch("ite.ui.reup._cloud.is_cloud_api_reachable", return_value=False),
            ):
                async with app.run_test(size=(100, 30)) as pilot:
                    await pilot.pause()
                    await app._refresh_account_plan_badge()
                    await pilot.pause()
                    badge = app.query_one("#plan-badge", Static)
                    self.assertIn("Offline", str(badge.render()))
                    app.save_screenshot("cloud-offline.svg", path="/tmp")
                    await app._probe_cloud_network_recovery()
                    prefetch.assert_called_once()
                    fetch.return_value = online
                    await app._refresh_account_plan_badge()
                    await pilot.pause()
                    self.assertIn("Pro", str(badge.render()))
                    self.assertNotIn("Offline", str(badge.render()))
                    self.assertFalse(app._cloud_network_was_unreachable)
                    self.assertEqual(app._cloud_network_unreachable_probe_count, 0)
                    self.assertEqual(app._cloud_network_recovery_probe_interval(), 30.0)
