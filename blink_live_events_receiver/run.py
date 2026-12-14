"""Home Assistant app entry point for the Blink Live Events receiver.

Runs the same receiver as the standalone container. The one-time Blink
sign-in that the standalone setup does with ``register-blink`` happens on a
small page served through Home Assistant Ingress instead, since an app has no
interactive terminal.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA_DIR = Path("/data")
OPTIONS_PATH = DATA_DIR / "options.json"
PAGE_PATH = Path(__file__).with_name("index.html")
# The FCM token this app last associated with the Blink session. The
# receiver's own state does not record it, and a new FCM identity is useless
# until Blink knows its token.
ASSOCIATED_TOKEN_PATH = DATA_DIR / "app-associated-fcm-token"
INGRESS_PORT = 8099
# Home Assistant's Ingress proxy; the page is not reachable any other way.
INGRESS_PEER = "172.30.32.2"
RECEIVER_UID = 1000
RECEIVER_GID = 1000
NOTIFICATION_ID = "blink_live_events_receiver"
CALLBACK_URL = re.compile(r"^https://applinks\.blink\.com/signin/callback\?\S+$")
RETRY_MIN_SECONDS = 30
RETRY_MAX_SECONDS = 30 * 60
# A listener that ran this long counts as healthy; the retry delay starts over.
HEALTHY_RUN_SECONDS = 10 * 60


def log(message: str) -> None:
    print(message, flush=True)


def read_options() -> dict:
    with OPTIONS_PATH.open(encoding="utf-8") as stream:
        return json.load(stream)


def drop_privileges() -> None:
    """Give /data to the receiver's user and stop running as root."""
    if os.getuid() != 0:
        return
    for root, dirs, files in os.walk(DATA_DIR):
        os.chown(root, RECEIVER_UID, RECEIVER_GID)
        for name in dirs + files:
            os.chown(os.path.join(root, name), RECEIVER_UID, RECEIVER_GID, follow_symlinks=False)
    os.setgroups([])
    os.setgid(RECEIVER_GID)
    os.setuid(RECEIVER_UID)


def app_page_path() -> str:
    # The Supervisor names the container's host after the app's slug.
    return "/app/" + os.environ.get("HOSTNAME", "").replace("-", "_")


def persistent_notification(service: str, data: dict) -> None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    request = urllib.request.Request(
        f"http://supervisor/core/api/services/persistent_notification/{service}",
        data=json.dumps(data).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=10).close()
    except OSError as error:
        log(f"Could not update the Home Assistant notification: {error}")


def notify(title: str, message: str) -> None:
    persistent_notification(
        "create",
        {
            "notification_id": NOTIFICATION_ID,
            "title": title,
            "message": (
                f"{message} [Open the receiver's page]({app_page_path()}) "
                "(Settings → Apps → Blink Live Events Receiver → Open Web UI)."
            ),
        },
    )


def read_state(name: str) -> dict:
    try:
        with (DATA_DIR / name).open(encoding="utf-8") as stream:
            value = json.load(stream)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def forget(*names: str) -> None:
    for name in names:
        (DATA_DIR / name).unlink(missing_ok=True)


def associated_token() -> str:
    try:
        return ASSOCIATED_TOKEN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def remember_associated_token(token: str) -> None:
    ASSOCIATED_TOKEN_PATH.write_text(token + "\n", encoding="utf-8")
    os.chmod(ASSOCIATED_TOKEN_PATH, 0o600)


def restore_default_signals() -> None:
    # listen() points SIGTERM/SIGINT at its own stop flag; once it has
    # returned, a stop request must end the process again.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)


class Receiver:
    """State shared between the receiver loop and the Ingress page."""

    def __init__(self, receiver) -> None:
        self.r = receiver
        self._lock = threading.Lock()
        self.signed_in = threading.Event()
        self.status = "starting"
        self.detail = ""

    def set_status(self, status: str, detail: str = "") -> None:
        self.status = status
        self.detail = detail

    def start_sign_in(self) -> tuple[str | None, str | None]:
        """Return (Blink sign-in URL, error message)."""
        with self._lock:
            if self.status != "sign_in_needed":
                return None, "No sign-in is needed right now."
            try:
                return self.r.start_sign_in(DATA_DIR), None
            except Exception as error:
                log(f"Could not start a Blink sign-in: {error}")
                return None, f"Could not start a Blink sign-in ({error}). Try again in a moment."

    def finish_sign_in(self, callback_url: str) -> str | None:
        """Finish the sign-in; return an error message, or None on success."""
        if not CALLBACK_URL.match(callback_url):
            return "That is not a Blink sign-in callback address."
        with self._lock:
            if self.status != "sign_in_needed":
                return None
            try:
                self.r.associate_fcm_token(DATA_DIR, callback_url=callback_url)
            except Exception as error:  # shown on the page; the user can retry
                log(f"Blink sign-in did not complete: {error}")
                return f"Blink did not accept the sign-in ({error}). Start again with Sign in to Blink."
            remember_associated_token(read_state(self.r.FCM_STATE_NAME).get("fcm_token", ""))
            self.set_status("starting")
            self.signed_in.set()
        return None

    def run_once(self) -> bool:
        """Get registered and signed in, then listen.

        Returns True once the listener stopped on request, False when the
        loop should go round again.
        """
        self.set_status("starting")
        if read_state(self.r.FCM_STATE_NAME).get("status") != "ready":
            log("Creating the receiver's FCM identity")
        # Returns at once when the identity is ready; otherwise creates,
        # resumes or renews it.
        self.r.register_fcm(None, DATA_DIR)
        fcm_token = read_state(self.r.FCM_STATE_NAME).get("fcm_token", "")

        auth = read_state(self.r.AUTH_STATE_NAME)
        if all(auth.get(key) for key in ("tier", "account_id", "client_id")):
            if fcm_token != associated_token():
                log("Pointing the Blink session at the receiver's current FCM identity")
                try:
                    self.r.associate_fcm_token(DATA_DIR, interactive=False)
                except self.r.BlinkAccountError as error:
                    if error.reason != "sign_in_required":
                        raise
                    forget(self.r.AUTH_STATE_NAME)
                    return False
                remember_associated_token(fcm_token)
        else:
            self.signed_in.clear()
            self.set_status("sign_in_needed")
            log("Blink sign-in needed: open this app's Web UI in Home Assistant")
            notify(
                "Blink Live Events needs a Blink sign-in",
                "Blink events are not reaching Home Assistant until you sign in to Blink again.",
            )
            self.signed_in.wait()
            log("Blink sign-in complete")

        self.set_status("running")
        persistent_notification("dismiss", {"notification_id": NOTIFICATION_ID})
        try:
            self.r.listen(DATA_DIR)
            return True
        except RuntimeError as error:
            # The receiver names the standalone command that would fix the
            # problem; do the equivalent here and go round again.
            message = str(error)
            if "register-fcm" in message:
                # A fresh identity; the next round points the Blink session at
                # it and asks for a sign-in only if Blink wants one.
                forget(self.r.FCM_STATE_NAME)
            elif "register-blink" in message or getattr(error, "reason", "") == "sign_in_required":
                # Also drop the identity: one renewed moments ago carries a
                # renewal deadline that a sign-in taken later would miss.
                forget(self.r.FCM_STATE_NAME, self.r.AUTH_STATE_NAME)
            else:
                raise
            log(f"Receiver stopped: {message}")
            self.set_status("starting", "Recovering…")
            return False
        finally:
            restore_default_signals()

    def run(self) -> int:
        delay = RETRY_MIN_SECONDS
        while True:
            started = time.monotonic()
            try:
                if self.run_once():
                    return 0
                delay = RETRY_MIN_SECONDS
            except Exception as error:  # keep trying; never leave the app stopped
                if time.monotonic() - started >= HEALTHY_RUN_SECONDS:
                    delay = RETRY_MIN_SECONDS
                log(f"Receiver error: {error}; retrying in {delay} s")
                self.set_status("error", f"{error}. Retrying in {delay // 60 or 1} min.")
                notify(
                    "Blink Live Events receiver error",
                    f"The receiver stopped ({error}) and retries in {delay} seconds.",
                )
                time.sleep(delay)
                delay = min(delay * 2, RETRY_MAX_SECONDS)


def serve_page(receiver: Receiver) -> ThreadingHTTPServer:
    page = PAGE_PATH.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, value: dict) -> None:
            self._send(status, json.dumps(value).encode("utf-8"), "application/json")

        def _allowed(self) -> bool:
            if self.client_address[0] == INGRESS_PEER:
                return True
            self._send(403, b"Forbidden\n", "text/plain")
            return False

        def do_GET(self) -> None:
            if not self._allowed():
                return
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send(200, page, "text/html; charset=utf-8")
            elif path == "/status":
                self._json(200, {"status": receiver.status, "detail": receiver.detail})
            else:
                self._send(404, b"Not found\n", "text/plain")

        def do_POST(self) -> None:
            if not self._allowed():
                return
            path = self.path.split("?", 1)[0]
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._json(415, {"error": "Expected JSON."})
                return
            try:
                length = max(0, min(int(self.headers.get("Content-Length", "0")), 16384))
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json(400, {"error": "Bad request."})
                return
            if path == "/sign-in":
                url, error = receiver.start_sign_in()
                if error:
                    self._json(409, {"error": error})
                else:
                    self._json(200, {"url": url})
            elif path == "/finish":
                error = receiver.finish_sign_in(str(body.get("callback_url", "")).strip())
                if error:
                    self._json(400, {"error": error})
                else:
                    self._json(200, {"status": receiver.status})
            else:
                self._send(404, b"Not found\n", "text/plain")

    server = ThreadingHTTPServer(("0.0.0.0", INGRESS_PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="ingress", daemon=True).start()
    return server


class ReceiverPackage:
    """The parts of the receiver package the app uses."""

    def __init__(self) -> None:
        from receiver.blink_live_events import blink_account, daemon, fcm_registration

        self.AUTH_STATE_NAME = blink_account.AUTH_STATE_NAME
        self.BlinkAccountError = blink_account.BlinkAccountError
        self.associate_fcm_token = blink_account.associate_fcm_token
        self.start_sign_in = blink_account.start_sign_in
        self.FCM_STATE_NAME = fcm_registration.STATE_NAME
        self.register_fcm = fcm_registration.register_fcm
        self.listen = daemon.listen


def main() -> int:
    webhook_url = (read_options().get("webhook_url") or "").strip()
    drop_privileges()

    from receiver.blink_live_events.ha_delivery import HomeAssistantWebhook

    try:
        HomeAssistantWebhook(webhook_url)
    except ValueError:
        log(
            "Set 'Receiver URL' to the private URL from the Blink Live Events "
            "integration (Configure → View receiver URL); it looks like "
            "http://homeassistant.local:8123/api/webhook/..."
        )
        return 1
    os.environ["BLINK_LIVE_EVENTS_HA_WEBHOOK_URL"] = webhook_url

    receiver = Receiver(ReceiverPackage())
    serve_page(receiver)
    return receiver.run()


if __name__ == "__main__":
    sys.exit(main())
