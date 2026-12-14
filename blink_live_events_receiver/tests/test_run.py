"""Tests for the Home Assistant app's entry point (run.py).

The receiver package is the real one; only the calls that would reach Google,
Blink or the Supervisor are replaced.
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from receiver.blink_live_events.blink_account import AUTH_STATE_NAME, BlinkAccountError
from receiver.blink_live_events.fcm_registration import STATE_NAME as FCM_STATE_NAME

RUN_PY = Path(__file__).resolve().parents[1] / "run.py"
_spec = importlib.util.spec_from_file_location("blink_live_events_app_run", RUN_PY)
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

CALLBACK = "https://applinks.blink.com/signin/callback?code=abc&state=xyz"
AUTH = {"tier": "u011", "account_id": 1, "client_id": 2}


class AppTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, value in (
            ("DATA_DIR", self.data_dir),
            ("OPTIONS_PATH", self.data_dir / "options.json"),
            ("ASSOCIATED_TOKEN_PATH", self.data_dir / "app-associated-fcm-token"),
            ("RETRY_MIN_SECONDS", 0),
        ):
            self.enterContext(patch.object(run, name, value))
        self.notifications: list[tuple[str, dict]] = []
        self.enterContext(
            patch.object(run, "persistent_notification", lambda service, data: self.notifications.append((service, data)))
        )
        # run_once runs on a worker thread in some tests; signals can only be
        # touched from the main thread.
        self.enterContext(patch.object(run, "restore_default_signals", lambda: None))
        self.enterContext(redirect_stdout(StringIO()))

        self.fcm_tokens = iter(f"token-{n}" for n in range(1, 100))
        self.package = run.ReceiverPackage()
        self.package.register_fcm = Mock(side_effect=self._register_fcm)
        self.package.start_sign_in = Mock(return_value="https://api.oauth.blink.com/oauth/v2/authorize?x=1")
        self.package.associate_fcm_token = Mock(side_effect=self._associate)
        self.package.listen = Mock()
        self.receiver = run.Receiver(self.package)

    def _register_fcm(self, _config, data_dir: Path) -> Path:
        path = data_dir / FCM_STATE_NAME
        if not path.exists():
            path.write_text(json.dumps({"status": "ready", "fcm_token": next(self.fcm_tokens)}))
        return path

    def _associate(self, data_dir: Path, callback_url=None, interactive=True) -> Path:
        path = data_dir / AUTH_STATE_NAME
        path.write_text(json.dumps(AUTH))
        return path

    def write_state(self, name: str, value: dict) -> None:
        (self.data_dir / name).write_text(json.dumps(value))

    def signed_in(self, token: str = "token-0") -> None:
        self.write_state(FCM_STATE_NAME, {"status": "ready", "fcm_token": token})
        self.write_state(AUTH_STATE_NAME, AUTH)
        run.remember_associated_token(token)

    def run_once_in_thread(self) -> tuple[threading.Thread, list]:
        result: list = []
        thread = threading.Thread(target=lambda: result.append(self.receiver.run_once()), daemon=True)
        thread.start()
        for _ in range(200):
            if self.receiver.status == "sign_in_needed":
                break
            thread.join(0.01)
        return thread, result


class SignInTests(AppTestCase):
    def test_first_start_asks_for_sign_in_and_listens_after_it(self) -> None:
        thread, result = self.run_once_in_thread()
        self.assertEqual(self.receiver.status, "sign_in_needed")
        self.assertEqual(self.notifications[-1][0], "create")
        self.package.listen.assert_not_called()

        self.assertIsNone(self.receiver.finish_sign_in(CALLBACK))
        thread.join(2)

        self.assertEqual(result, [True])
        self.package.associate_fcm_token.assert_called_once_with(run.DATA_DIR, callback_url=CALLBACK)
        self.package.listen.assert_called_once_with(run.DATA_DIR)
        self.assertEqual(run.associated_token(), "token-1")
        self.assertEqual(self.notifications[-1][0], "dismiss")

    def test_rejects_an_address_that_is_not_the_callback(self) -> None:
        thread, _ = self.run_once_in_thread()
        error = self.receiver.finish_sign_in("https://example.com/signin/callback?code=abc")
        self.assertIn("not a Blink sign-in callback", error)
        self.package.associate_fcm_token.assert_not_called()
        self.receiver.finish_sign_in(CALLBACK)
        thread.join(2)

    def test_a_rejected_callback_keeps_waiting_for_sign_in(self) -> None:
        thread, result = self.run_once_in_thread()
        self.package.associate_fcm_token.side_effect = BlinkAccountError("oauth", "invalid_grant")
        error = self.receiver.finish_sign_in(CALLBACK)
        self.assertIn("did not accept", error)
        self.assertEqual(self.receiver.status, "sign_in_needed")
        self.assertEqual(result, [])

        self.package.associate_fcm_token.side_effect = self._associate
        self.assertIsNone(self.receiver.finish_sign_in(CALLBACK))
        thread.join(2)
        self.assertEqual(result, [True])

    def test_sign_in_is_refused_when_not_needed(self) -> None:
        self.receiver.set_status("running")
        url, error = self.receiver.start_sign_in()
        self.assertIsNone(url)
        self.assertIn("No sign-in", error)
        self.package.start_sign_in.assert_not_called()


class RecoveryTests(AppTestCase):
    def test_restart_with_the_same_identity_just_listens(self) -> None:
        self.signed_in()
        self.assertTrue(self.receiver.run_once())
        self.package.associate_fcm_token.assert_not_called()
        self.package.listen.assert_called_once()

    def test_a_new_fcm_identity_is_associated_without_a_sign_in(self) -> None:
        self.signed_in("old-token")
        (self.data_dir / FCM_STATE_NAME).unlink()

        self.assertTrue(self.receiver.run_once())

        self.package.associate_fcm_token.assert_called_once_with(run.DATA_DIR, interactive=False)
        self.assertEqual(run.associated_token(), "token-1")

    def test_association_that_needs_a_sign_in_drops_the_session(self) -> None:
        self.signed_in("old-token")
        (self.data_dir / FCM_STATE_NAME).unlink()
        self.package.associate_fcm_token.side_effect = BlinkAccountError("oauth", "sign_in_required")

        self.assertFalse(self.receiver.run_once())

        self.assertFalse((self.data_dir / AUTH_STATE_NAME).exists())
        self.package.listen.assert_not_called()

    def test_fcm_failure_replaces_only_the_identity(self) -> None:
        self.signed_in()
        self.package.listen.side_effect = RuntimeError(
            "FCM login still fails after automatic renewal; run register-fcm and register-blink"
        )

        self.assertFalse(self.receiver.run_once())

        self.assertFalse((self.data_dir / FCM_STATE_NAME).exists())
        self.assertTrue((self.data_dir / AUTH_STATE_NAME).exists())

    def test_blink_sign_in_failure_drops_identity_and_session(self) -> None:
        self.signed_in()
        self.package.listen.side_effect = RuntimeError(
            "FCM transport login rejected and the receiver's FCM identity was renewed, "
            "but Blink needs a new sign-in to use it; run register-blink"
        )

        self.assertFalse(self.receiver.run_once())

        self.assertFalse((self.data_dir / FCM_STATE_NAME).exists())
        self.assertFalse((self.data_dir / AUTH_STATE_NAME).exists())

    def test_other_errors_are_retried_and_reported(self) -> None:
        self.signed_in()
        failures = iter([RuntimeError("gcm_register: network")])

        def register_fcm(config, data_dir):
            error = next(failures, None)
            if error:
                raise error
            return self._register_fcm(config, data_dir)

        self.package.register_fcm.side_effect = register_fcm
        self.package.listen.side_effect = [RuntimeError("something unexpected"), None]

        with patch.object(run.time, "sleep") as sleep:
            self.assertEqual(self.receiver.run(), 0)

        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(self.package.listen.call_count, 2)
        created = [data["title"] for service, data in self.notifications if service == "create"]
        self.assertEqual(created, ["Blink Live Events receiver error"] * 2)


class PageTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(run, "INGRESS_PORT", 0))
        self.enterContext(patch.object(run, "INGRESS_PEER", "127.0.0.1"))
        self.server = run.serve_page(self.receiver)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def request(self, path: str, body: dict | None = None, content_type: str = "application/json"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_serves_the_page_and_status(self) -> None:
        status, body = self.request("")
        self.assertEqual(status, 200)
        self.assertIn(b"Blink Live Events Receiver", body)
        self.receiver.set_status("running")
        self.assertEqual(json.loads(self.request("status")[1])["status"], "running")

    def test_sign_in_returns_the_blink_url(self) -> None:
        self.receiver.set_status("sign_in_needed")
        status, body = self.request("sign-in", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["url"].startswith("https://api.oauth.blink.com/"))

    def test_finish_needs_json(self) -> None:
        self.receiver.set_status("sign_in_needed")
        self.assertEqual(self.request("finish", {"callback_url": CALLBACK}, "text/plain")[0], 415)
        self.package.associate_fcm_token.assert_not_called()

    def test_only_the_ingress_proxy_is_served(self) -> None:
        with patch.object(run, "INGRESS_PEER", "172.30.32.2"):
            self.assertEqual(self.request("status")[0], 403)


class StartupTests(AppTestCase):
    def test_refuses_a_receiver_url_that_is_not_a_webhook(self) -> None:
        run.OPTIONS_PATH.write_text(json.dumps({"webhook_url": "http://homeassistant:8123/"}))
        with patch.object(run, "drop_privileges"):
            self.assertEqual(run.main(), 1)


if __name__ == "__main__":
    unittest.main()
