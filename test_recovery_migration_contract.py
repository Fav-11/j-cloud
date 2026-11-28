"""SQL-contract tests for migration 0014 and the account recovery routes.

No PostgreSQL is used. Passing these tests does not prove lock behavior,
isolation, RLS enforcement, or migration execution.

Run with:
    venv\\Scripts\\python.exe -m unittest test_recovery_migration_contract -v
"""

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MIGRATION = ROOT / "migrations" / "versions" / "0014_recovery_attempts.py"
BACKEND = ROOT / "online_backend.py"


class RecoveryMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = MIGRATION.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.text)
        cls.backend = BACKEND.read_text(encoding="utf-8")

    def test_revision_chain_and_four_tables(self):
        self.assertIn('revision = "0014"', self.text)
        self.assertIn('down_revision = "0013"', self.text)
        for table in ("attempts", "attempt_steps", "step_keys", "resume_tickets"):
            self.assertIn(f"CREATE TABLE jcloud_recovery.{table}", self.text)

    def test_verifier_and_digest_columns_never_store_raw_values(self):
        self.assertIn("phone_secret_hash", self.text)
        self.assertIn("ticket_hash", self.text)
        self.assertIn("work_token_hash", self.text)
        self.assertIn("initial_work_token_hash", self.text)
        lowered = self.text.lower()
        for forbidden in ("refresh_token ", "phone_secret ", "account_token "):
            self.assertNotIn(forbidden, lowered)

    def test_rls_and_revokes_cover_every_table(self):
        self.assertIn("for table in (\"attempts\", \"attempt_steps\", \"step_keys\", \"resume_tickets\")", self.text)
        self.assertIn("ENABLE ROW LEVEL SECURITY", self.text)
        self.assertIn("REVOKE ALL ON TABLE jcloud_recovery", self.text)

    def test_uniqueness_and_expiry_guards(self):
        self.assertIn("UNIQUE (laptop_device_id,pairing_session_id)", self.text)
        self.assertIn("recovery_one_pending_laptop", self.text)
        self.assertIn("WHERE state='pending'", self.text)
        self.assertIn("CHECK ((state='pending')=(ended_at IS NULL))", self.text)
        self.assertIn("CHECK (expires_at > created_at)", self.text)

    def test_downgrade_is_guarded_and_ordered(self):
        downgrade = self.text.split("def downgrade():", 1)[1]
        positions = [
            downgrade.index('"resume_tickets"'),
            downgrade.index('"step_keys"'),
            downgrade.index('"attempt_steps"'),
            downgrade.index('"attempts"'),
            downgrade.index("DROP SCHEMA jcloud_recovery"),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("unexpected object in jcloud_recovery", downgrade)
        self.assertIn("expected 0014 recovery tables are missing", downgrade)
        self.assertIn("recovery table identity does not match 0014", downgrade)
        self.assertNotIn("public.users", downgrade)
        self.assertNotIn("refresh_tokens", downgrade)


class RecoveryRouteContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = BACKEND.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.text)

    def test_every_approved_route_exists_once(self):
        routes = re.findall(r'@app\.(?:post|get)\("(/api/v1/recovery/[^"]+)"', self.text)
        expected = [
            "/api/v1/recovery/attempts",
            "/api/v1/recovery/attempts/current",
            "/api/v1/recovery/attempts/{attempt_id}/resume",
            "/api/v1/recovery/attempts/{attempt_id}/claim",
            "/api/v1/recovery/attempts/{attempt_id}/steps/{step}/intent",
            "/api/v1/recovery/attempts/{attempt_id}/steps/{step}/perform",
            "/api/v1/recovery/attempts/{attempt_id}/steps/{step}/complete",
            "/api/v1/recovery/attempts/{attempt_id}/steps/{step}/verify",
            "/api/v1/recovery/attempts/{attempt_id}/cancel",
            "/api/v1/recovery/attempts/{attempt_id}/summary",
        ]
        self.assertEqual(sorted(routes), sorted(expected))
        for route in expected:
            self.assertEqual(routes.count(route), 1, route)

    def test_verification_handler_is_read_only(self):
        source = self.text.split("def recovery_step_verify(", 1)[1]
        source = source.split("\n@app.", 1)[0]
        self.assertIn("SET TRANSACTION READ ONLY", source)
        for statement in ("INSERT ", "UPDATE ", "DELETE ", "create_refresh_token("):
            self.assertNotIn(statement, source)

    def test_perform_uses_exact_ids_and_stops_on_outside_rows(self):
        source = self.text.split("def recovery_step_perform(", 1)[1]
        source = source.split("\n@app.", 1)[0]
        self.assertIn("id = ANY(%s::bigint[])", source)
        self.assertIn("recovery_superseded", source)
        self.assertNotIn("CREATE TEMP", source)
        self.assertNotIn("revoked_at", source)

    def test_device_lock_precedes_attempt_lock_in_recovery_handlers(self):
        for handler in (
            "def recovery_step_intent(",
            "def recovery_step_perform(",
            "def recovery_step_complete(",
        ):
            source = self.text.split(handler, 1)[1].split("\n@app.", 1)[0]
            device_lock = source.index("_lock_device_for_mutation(")
            attempt_lock = source.index("_recovery_attempt_row(cursor, attempt_id, user_id, True)")
            self.assertLess(device_lock, attempt_lock, handler)
            self.assertIn("_recovery_attempt_identity(cursor, attempt_id, user_id)", source, handler)

    def test_state_changing_handlers_use_bounded_lock_timeout(self):
        for handler in (
            "def create_recovery_attempt(",
            "def resume_recovery_attempt(",
            "def claim_recovery_ticket(",
            "def recovery_step_intent(",
            "def recovery_step_perform(",
            "def recovery_step_complete(",
            "def cancel_recovery_attempt(",
        ):
            source = self.text.split(handler, 1)[1].split("\n@app.", 1)[0]
            self.assertIn("_recovery_apply_lock_timeout(cursor)", source, handler)
            self.assertIn("_lock_user_key_share(cursor, user_id)", source, handler)
            self.assertIn("conn.rollback()", source, handler)

    def test_lock_timeout_is_set_without_a_bind_parameter(self):
        # Measured on the staging project 2026-11-28: `SET LOCAL
        # lock_timeout = %s` is a syntax error at or near "$1", so every
        # recovery handler returned 503. `set_config` is the parameterisable
        # equivalent of SET LOCAL.
        source = self.text.split("def _recovery_apply_lock_timeout(", 1)[1]
        source = source.split("\ndef ", 1)[0]
        self.assertIn("set_config('lock_timeout'", source)
        self.assertNotIn("SET LOCAL lock_timeout = %s", source)

    def test_contention_and_database_errors_never_report_success(self):
        self.assertIn("def _recovery_raise_contention(", self.text)
        self.assertIn("recovery_unknown", self.text)
        self.assertIn("psycopg.errors.LockNotAvailable", self.text)
        self.assertIn("psycopg.errors.DeadlockDetected", self.text)

    def test_secret_and_ticket_are_hashed_with_distinct_labels(self):
        for label in ('_recovery_digest("secret"', '_recovery_digest("ticket"', '_recovery_digest("work"'):
            self.assertIn(label, self.text)
        self.assertIn("hmac.compare_digest", self.text)

    def test_no_recovery_body_is_logged(self):
        for handler in (
            "def create_recovery_attempt(",
            "def resume_recovery_attempt(",
            "def claim_recovery_ticket(",
        ):
            source = self.text.split(handler, 1)[1].split("\n@app.", 1)[0]
            self.assertNotIn("logger.info", source)
            self.assertNotIn("logger.warning", source)
            self.assertNotIn("logger.error", source)


class RecoveryLaptopContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = (ROOT / "server.py").read_text(encoding="utf-8")
        cls.module = (ROOT / "jcloud_pairing_recovery.py").read_text(encoding="utf-8")

    def _pair_body(self):
        return self.server.split("def pair_device(", 1)[1].split("def pair_resume(", 1)[0]

    def test_resume_route_is_lan_only_and_accepts_no_pairing_code(self):
        source = self.server.split("def pair_resume(", 1)[1].split("\n# ===", 1)[0]
        self.assertIn("@app.post(\"/api/v1/system/pair/resume\")", self.server)
        self.assertIn("is_remote_cloudflare_request(request)", source)
        self.assertIn("X-JCloud-Relay", source)
        for forbidden in ("/pair/start", "/pair/reveal", "/api/v1/system/pair\""):
            self.assertNotIn(forbidden, source)

    def test_pair_creates_attempt_before_registration_and_checks_unsupported(self):
        body = self._pair_body()
        self.assertLess(body.index("PairingRecovery.begin("), body.index("STEP_DEVICE"))
        self.assertIn("recovery_request = pairing_recovery.parse_pairing_recovery", body)
        self.assertIn("RecoveryUnsupported", self.module)
        self.assertIn("recovery_unknown", self.server)

    def test_pair_records_steps_in_the_approved_order(self):
        body = self._pair_body()
        order = [
            "STEP_DEVICE",
            "STEP_LOCAL_USER",
            "STEP_OLD_SESSIONS",
            "STEP_PAIRING_RECORD",
            "STEP_REFRESH_SESSION",
            "STEP_REFRESH_STORED",
            "STEP_OWNERSHIP",
            "STEP_PHONE_SESSION",
            "recovery.finish()",
        ]
        positions = [body.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))

    def test_refresh_save_is_checked_before_step_six_completion(self):
        self.assertIn("def save_online_refresh_token(token: str) -> bool:", self.server)
        body = self._pair_body()
        store = body.index("STEP_REFRESH_STORED")
        complete = body.index("STEP_REFRESH_STORED", store + 1)
        self.assertIn("save_online_refresh_token(refresh_token)", body[store:complete])
        self.assertIn("secrets.compare_digest", body[store:complete])

    def test_secret_is_not_logged_or_persisted(self):
        for marker in ("logger.info", "logger.warning", "logger.error"):
            for line in self.server.splitlines():
                if "attempt_secret" in line and marker in line:
                    self.fail("recovery secret may be logged: " + line)
        self.assertNotIn("attempt_secret", self.module.split("class AccountRecoveryClient", 1)[1].split("def _call", 1)[1])
        state_source = self.server.split("def _save_recovery_local(", 1)[1].split("def load_recovery_local(", 1)[0]
        self.assertNotIn("attempt_secret", state_source)
        self.assertNotIn("ticket", state_source)

    def test_display_copy_is_not_read_for_authorization(self):
        source = self.server.split("def refresh_recovery_display_on_startup(", 1)[1].split("def _current_check_code_text(", 1)[0]
        self.assertIn("client.summary", source)
        self.assertNotIn("client.claim", source)
        self.assertNotIn("client.perform", source)
        self.assertNotIn("client.resume", source)


if __name__ == "__main__":
    unittest.main()
