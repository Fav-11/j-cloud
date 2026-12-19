"""Measure how relayed requests behave while the online backend is failing.

No database, no network: requests.get is patched.
"""

import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_probe_sub_")
os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR
os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "probe.db").replace("\\", "/")
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402

BACKEND_DELAY = 1.0


def failing_get(*_a, **_k):
    time.sleep(BACKEND_DELAY)
    raise server.requests.ConnectionError("backend unreachable (probe)")


def relay_request():
    return SimpleNamespace(
        url=SimpleNamespace(path="/api/v1/files/list"),
        headers={"X-JCloud-Relay": "1"},
        client=SimpleNamespace(host="127.0.0.1"),
        state=SimpleNamespace(),
    )


def run(n=5):
    server._online_user_token = "probe-token"
    server._online_refresh_token = ""
    # A verdict that is 301 s old: past the 300 s cache window.
    server._subscription_cache = {
        "plan": "PREMIUM",
        "status": "active",
        "checked_at": time.time() - 301,
    }
    server._subscription_last_fetch_ok = True
    calls = []

    def counted_get(*a, **k):
        calls.append(1)
        return failing_get(*a, **k)

    results = []

    def worker():
        try:
            server.require_subscription_access(
                relay_request(), current_user=SimpleNamespace(username="owner")
            )
            results.append("allowed")
        except Exception as exc:  # noqa: BLE001
            results.append(f"{type(exc).__name__}:{getattr(exc, 'status_code', '?')}")

    started = time.monotonic()
    with mock.patch.object(server.requests, "get", side_effect=counted_get):
        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
    elapsed = time.monotonic() - started

    print(f"requests        : {n}")
    print(f"backend fetches : {len(calls)}")
    print(f"wall clock      : {elapsed:.2f}s")
    print(f"results         : {sorted(set(results))}")


if __name__ == "__main__":
    run(int(sys.argv[1]) if len(sys.argv) > 1 else 5)
