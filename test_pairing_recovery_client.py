"""Local tests for the laptop recovery client and request validation.

These tests mock HTTP. They do not prove a real backend, TLS pinning,
PostgreSQL behavior, or a physical phone/laptop resume.

Run with:
    venv\\Scripts\\python.exe -m unittest test_pairing_recovery_client -v
"""

import unittest
from unittest import mock

import jcloud_pairing_recovery as recovery


def _response(status=200, body=None):
    response = mock.Mock()
    response.status_code = status
    response.json.return_value = body if body is not None else {}
    return response


class PairingRecoveryPayloadTests(unittest.TestCase):
    def test_missing_object_is_legacy_pairing(self):
        self.assertIsNone(recovery.parse_pairing_recovery(None))

    def test_valid_object_is_trimmed_and_bounded(self):
        parsed = recovery.parse_pairing_recovery(
            {
                "attempt_secret": "s" * 43,
                "phone_device_id": "phone-1",
                "client_version": "1.2.3",
            }
        )
        self.assertEqual(parsed["phone_device_id"], "phone-1")
        self.assertEqual(parsed["client_version"], "1.2.3")

    def test_short_or_missing_secret_is_refused(self):
        for payload in (
            {},
            {"attempt_secret": "short", "phone_device_id": "phone-1"},
            {"attempt_secret": "s" * 43},
            {"attempt_secret": 123, "phone_device_id": "phone-1"},
            "not-an-object",
        ):
            with self.assertRaises(ValueError):
                recovery.parse_pairing_recovery(payload)

    def test_step_catalogue_matches_the_approved_order(self):
        self.assertEqual(recovery.STEPS[0], "online_device_registered")
        self.assertEqual(recovery.STEPS[4], "online_refresh_session_created")
        self.assertEqual(recovery.STEPS[-1], "attempt_completed")
        self.assertEqual(len(recovery.STEPS), 9)


class AccountRecoveryClientTests(unittest.TestCase):
    def setUp(self):
        self.client = recovery.AccountRecoveryClient(
            "https://account.example/", "account-token"
        )

    def test_creation_404_and_501_mean_unsupported(self):
        for status in (404, 501):
            with mock.patch.object(
                recovery.requests, "request", return_value=_response(status, {})
            ):
                with self.assertRaises(recovery.RecoveryUnsupported):
                    self.client.create_attempt(
                        "laptop-1", "pair-1", "phone-1", "s" * 43
                    )

    def test_creation_500_is_unknown_and_not_downgraded(self):
        with mock.patch.object(
            recovery.requests, "request", return_value=_response(500, {})
        ):
            with self.assertRaises(recovery.RecoveryError) as raised:
                self.client.create_attempt(
                    "laptop-1", "pair-1", "phone-1", "s" * 43
                )
        self.assertTrue(raised.exception.unknown)
        self.assertNotIsInstance(raised.exception, recovery.RecoveryUnsupported)

    def test_connection_error_is_unknown_and_makes_one_attempt(self):
        with mock.patch.object(
            recovery.requests,
            "request",
            side_effect=recovery.requests.ConnectionError("offline"),
        ) as call:
            with self.assertRaises(recovery.RecoveryError) as raised:
                self.client.resume("attempt-1", "phone-1", "s" * 43)
        self.assertTrue(raised.exception.unknown)
        self.assertEqual(call.call_count, 1)

    def test_work_authorization_is_sent_only_as_a_header(self):
        with mock.patch.object(
            recovery.requests,
            "request",
            return_value=_response(200, {"state": "intent"}),
        ) as call:
            self.client.intent(
                "attempt-1", recovery.STEP_LOCAL_USER, "key-1", {}, "work-value"
            )
        _, kwargs = call.call_args
        self.assertEqual(kwargs["headers"]["X-Recovery-Work"], "work-value")
        self.assertNotIn("work-value", str(kwargs.get("json")))

    def test_backend_detail_code_is_preserved(self):
        with mock.patch.object(
            recovery.requests,
            "request",
            return_value=_response(
                409, {"detail": {"code": "recovery_superseded"}}
            ),
        ):
            with self.assertRaises(recovery.RecoveryError) as raised:
                self.client.perform("attempt-1", recovery.STEP_REFRESH_SESSION, "k")
        self.assertEqual(raised.exception.code, "recovery_superseded")
        self.assertFalse(raised.exception.unknown)

    def test_client_never_repeats_a_state_changing_call(self):
        for method in ("create_attempt", "claim", "intent", "perform", "complete", "cancel"):
            self.assertFalse(
                hasattr(getattr(self.client, method), "__wrapped__"), method
            )
        source = recovery.__file__
        with open(source, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("for attempt in", text)
        self.assertNotIn("while True", text)


if __name__ == "__main__":
    unittest.main()
