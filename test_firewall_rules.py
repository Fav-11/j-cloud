"""Focused tests for Windows Firewall rule validation and repair.

Covers the defect where a rule was trusted because its NAME existed, even
though it pointed at an executable path from a previous install directory.

Every netsh call is mocked. These tests never read or change the real
Windows Firewall.

Run with:
    python -m unittest test_firewall_rules -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_firewall_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402

EXE = r"C:\Users\tester\AppData\Local\Programs\J-Cloud\JCloudServer.exe"

OLD_EXE = r"C:\Program Files\J-Cloud\JCloudServer.exe"

HTTPS_SPEC = {"label": "HTTPS", "port": 8443, "protocol": "TCP"}
HTTP_SPEC = {"label": "HTTP", "port": 8000, "protocol": "TCP"}


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError("Credentials escaped the test temp dir.")


def setUpModule():
    _assert_isolated_test_data()


def netsh_rule(
    name,
    port=8443,
    program=EXE,
    profiles="Private,Public",
    enabled="Yes",
    direction="In",
    action="Allow",
    protocol="TCP",
    remoteip="LocalSubnet",
):
    """One rule exactly as `netsh ... show rule ... verbose` prints it."""

    return (
        "\r\n"
        f"Rule Name:                            {name}\r\n"
        "----------------------------------------------------------------------\r\n"
        f"Enabled:                              {enabled}\r\n"
        f"Direction:                            {direction}\r\n"
        f"Profiles:                             {profiles}\r\n"
        "Grouping:                             \r\n"
        "LocalIP:                              Any\r\n"
        f"RemoteIP:                             {remoteip}\r\n"
        f"Protocol:                             {protocol}\r\n"
        f"LocalPort:                            {port}\r\n"
        "RemotePort:                           Any\r\n"
        "Edge traversal:                       No\r\n"
        f"Program:                              {program}\r\n"
        "InterfaceTypes:                       Any\r\n"
        "Security:                             NotRequired\r\n"
        "Rule source:                          Local Setting\r\n"
        f"Action:                               {action}\r\n"
        "Ok.\r\n"
        "\r\n"
    )


def parse_single(name, **kwargs):
    rules = server._parse_netsh_rules(netsh_rule(name, **kwargs))

    if len(rules) != 1:
        raise AssertionError(f"expected one parsed rule, got {rules}")

    return rules[0]


def expected(spec=HTTPS_SPEC, profiles=("private", "public"), exe=EXE):
    return server._firewall_expected_rule(spec, exe, list(profiles))


class RuleParsingTest(unittest.TestCase):
    def test_netsh_output_is_parsed_into_fields(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)")

        self.assertEqual(rule["name"], "J-Cloud Server HTTPS (8443)")
        self.assertEqual(rule["enabled"], "Yes")
        self.assertEqual(rule["direction"], "In")
        self.assertEqual(rule["profiles"], "Private,Public")
        self.assertEqual(rule["protocol"], "TCP")
        self.assertEqual(rule["localport"], "8443")
        self.assertEqual(rule["program"], EXE)
        self.assertEqual(rule["remoteip"], "LocalSubnet")
        self.assertEqual(rule["action"], "Allow")

    def test_ok_sentinel_is_not_a_field(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)")

        self.assertNotIn("ok.", rule.keys())
        self.assertNotIn("", rule.keys())

    def test_missing_rule_output_parses_to_nothing(self):
        output = "\r\nNo rules match the specified criteria.\r\n\r\n"

        self.assertEqual(server._parse_netsh_rules(output), [])


class ActiveProfileTest(unittest.TestCase):
    CURRENT_PROFILE_OUTPUT = (
        "\r\nPrivate Profile Settings: \r\n"
        "----------------------------------------------------------------------\r\n"
        "State                                 ON\r\n"
        "\r\n\r\nPublic Profile Settings: \r\n"
        "----------------------------------------------------------------------\r\n"
        "State                                 ON\r\n"
    )

    def test_public_network_profile_is_detected(self):
        with mock.patch.object(
            server, "_run_netsh", return_value=(0, self.CURRENT_PROFILE_OUTPUT, "")
        ):
            profiles, detail = server._active_firewall_profiles()

        self.assertEqual(profiles, ["private", "public"])
        self.assertEqual(detail, "")

    def test_domain_profile_is_detected(self):
        output = "Domain Profile Settings: \r\nState ON\r\n"

        with mock.patch.object(server, "_run_netsh", return_value=(0, output, "")):
            profiles, _ = server._active_firewall_profiles()

        self.assertEqual(profiles, ["domain"])

    def test_unreadable_profile_returns_empty_list(self):
        with mock.patch.object(server, "_run_netsh", return_value=(1, "", "denied")):
            profiles, detail = server._active_firewall_profiles()

        self.assertEqual(profiles, [])
        self.assertIn("denied", detail)


class RuleValidationTest(unittest.TestCase):
    """A rule is only accepted when every required property matches."""

    def test_correct_rule_is_accepted(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)")

        self.assertEqual(server._firewall_rule_mismatches(rule, expected()), [])

    def test_missing_rule_is_reported(self):
        self.assertEqual(
            server._firewall_rule_mismatches(None, expected()), ["rule is missing"]
        )

    def test_incorrect_executable_path_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", program=OLD_EXE)

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertTrue(any("program is" in p for p in problems), problems)

    def test_incorrect_port_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", port=9000)

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertTrue(any("local port is 9000" in p for p in problems), problems)

    def test_disabled_rule_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", enabled="No")

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertIn("rule is disabled", problems)

    def test_incorrect_protocol_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", protocol="UDP")

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertTrue(any("protocol is UDP" in p for p in problems), problems)

    def test_incorrect_direction_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", direction="Out")

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertIn("direction is not inbound", problems)

    def test_block_action_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", action="Block")

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertIn("action is not allow", problems)

    def test_wide_remote_scope_is_detected(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", remoteip="Any")

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertTrue(any("remote scope" in p for p in problems), problems)

    def test_public_profile_is_accepted_when_active(self):
        rule = parse_single(
            "J-Cloud Server HTTPS (8443)", profiles="Domain,Private,Public"
        )

        self.assertEqual(server._firewall_rule_mismatches(rule, expected()), [])

    def test_private_only_rule_does_not_cover_a_public_network(self):
        rule = parse_single("J-Cloud Server HTTPS (8443)", profiles="Private")

        problems = server._firewall_rule_mismatches(rule, expected())

        self.assertTrue(any("profiles missing public" in p for p in problems), problems)

    def test_program_path_comparison_ignores_case_and_separators(self):
        rule = parse_single(
            "J-Cloud Server HTTPS (8443)", program=EXE.replace("\\", "/").upper()
        )

        self.assertEqual(server._firewall_rule_mismatches(rule, expected()), [])


class FirewallCommandPlanTest(unittest.TestCase):
    """Only J-Cloud-owned rules may ever be created or deleted."""

    def _plan(self, rules_by_name, profiles=("private", "public")):
        def reader(name):
            return rules_by_name.get(name)

        with mock.patch.object(server, "_read_firewall_rule", side_effect=reader):
            return server._firewall_commands(EXE, list(profiles))

    def test_nothing_to_do_when_both_rules_match(self):
        commands, actions, _ = self._plan(
            {
                "J-Cloud Server HTTPS (8443)": parse_single(
                    "J-Cloud Server HTTPS (8443)"
                ),
                "J-Cloud Server HTTP (8000)": parse_single(
                    "J-Cloud Server HTTP (8000)", port=8000
                ),
            }
        )

        self.assertEqual(commands, [])
        self.assertEqual(actions, [])

    def test_missing_rules_are_created(self):
        commands, actions, expected_rules = self._plan({})

        self.assertEqual(len(expected_rules), 2)
        self.assertEqual(len(commands), 2)
        self.assertTrue(all("add" in c for c in commands))
        self.assertEqual(len(actions), 2)

    def test_stale_install_rule_is_removed(self):
        commands, actions, _ = self._plan(
            {
                "J-Cloud Server J-Cloud HTTPS (8443)": parse_single(
                    "J-Cloud Server J-Cloud HTTPS (8443)", program=OLD_EXE
                ),
                "J-Cloud Server HTTPS (8443)": parse_single(
                    "J-Cloud Server HTTPS (8443)"
                ),
                "J-Cloud Server HTTP (8000)": parse_single(
                    "J-Cloud Server HTTP (8000)", port=8000
                ),
            }
        )

        self.assertEqual(
            commands,
            [
                [
                    "advfirewall",
                    "firewall",
                    "delete",
                    "rule",
                    "name=J-Cloud Server J-Cloud HTTPS (8443)",
                ]
            ],
        )
        self.assertIn("stale rule", actions[0])

    def test_wrong_program_is_replaced_not_kept(self):
        commands, actions, _ = self._plan(
            {
                "J-Cloud Server HTTPS (8443)": parse_single(
                    "J-Cloud Server HTTPS (8443)", program=OLD_EXE
                ),
                "J-Cloud Server HTTP (8000)": parse_single(
                    "J-Cloud Server HTTP (8000)", port=8000
                ),
            }
        )

        self.assertEqual(len(commands), 2)
        self.assertIn("delete", commands[0])
        self.assertIn("add", commands[1])
        self.assertIn("replace rule", actions[0])
        self.assertIn("program is", actions[0])

    def test_unrelated_rules_are_never_touched(self):
        commands, _, _ = self._plan({})

        touched = [
            part
            for command in commands
            for part in command
            if part.startswith("name=")
        ]

        self.assertTrue(touched)
        for name in touched:
            self.assertTrue(
                name.startswith("name=J-Cloud Server "),
                f"planner touched an unrelated rule: {name}",
            )
            self.assertNotIn("Flask", name)
            self.assertNotIn("Python", name)

    def test_public_profile_is_written_into_new_rules(self):
        commands, _, _ = self._plan({}, profiles=("private", "public"))

        add_commands = [c for c in commands if "add" in c]

        self.assertTrue(add_commands)
        for command in add_commands:
            self.assertIn("profile=private,public", command)

    def test_local_subnet_scope_is_written_into_new_rules(self):
        commands, _, _ = self._plan({})

        add_commands = [c for c in commands if "add" in c]

        self.assertTrue(add_commands)
        for command in add_commands:
            self.assertIn("remoteip=LocalSubnet", command)

    def test_new_rules_use_the_current_executable(self):
        commands, _, _ = self._plan({})

        add_commands = [c for c in commands if "add" in c]

        for command in add_commands:
            self.assertIn(f"program={EXE}", command)


class NetshExecutionTest(unittest.TestCase):
    def test_nonzero_exit_code_is_returned(self):
        completed = mock.Mock(returncode=5, stdout="", stderr="Access is denied.")

        with mock.patch.object(server.subprocess, "run", return_value=completed):
            rc, out, err = server._run_netsh(["advfirewall", "show", "currentprofile"])

        self.assertEqual(rc, 5)
        self.assertIn("Access is denied", err)

    def test_missing_netsh_is_reported_not_raised(self):
        with mock.patch.object(
            server.subprocess, "run", side_effect=FileNotFoundError("netsh")
        ):
            rc, _, err = server._run_netsh(["advfirewall", "show", "currentprofile"])

        self.assertEqual(rc, 127)
        self.assertIn("netsh", err)

    def test_timeout_is_reported_not_raised(self):
        with mock.patch.object(
            server.subprocess,
            "run",
            side_effect=server.subprocess.TimeoutExpired("netsh", 20),
        ):
            rc, _, err = server._run_netsh(["advfirewall", "show", "currentprofile"])

        self.assertEqual(rc, 124)
        self.assertIn("20s", err)

    def test_os_error_is_reported_not_raised(self):
        with mock.patch.object(
            server.subprocess, "run", side_effect=OSError("boom")
        ):
            rc, _, err = server._run_netsh(["advfirewall", "show", "currentprofile"])

        self.assertEqual(rc, 1)
        self.assertIn("boom", err)

    def test_missing_rule_returns_none(self):
        completed = mock.Mock(
            returncode=1,
            stdout="\r\nNo rules match the specified criteria.\r\n",
            stderr="",
        )

        with mock.patch.object(server.subprocess, "run", return_value=completed):
            self.assertIsNone(server._read_firewall_rule("J-Cloud Server HTTPS (8443)"))

    def test_duplicate_rule_names_are_flagged(self):
        name = "J-Cloud Server HTTPS (8443)"
        output = netsh_rule(name) + netsh_rule(name, program=OLD_EXE)
        completed = mock.Mock(returncode=0, stdout=output, stderr="")

        with mock.patch.object(server.subprocess, "run", return_value=completed):
            rule = server._read_firewall_rule(name)

        self.assertIsNotNone(rule)
        self.assertEqual(rule.get("duplicates"), "2")
        self.assertIn(
            "duplicate rules share this name",
            server._firewall_rule_mismatches(rule, expected()),
        )


class TrayGrantTest(unittest.TestCase):
    def test_failed_grant_does_not_leave_lan_access_marked_enabled(self):
        saved = []

        with mock.patch.object(
            server, "_save_firewall_permission",
            side_effect=lambda value: saved.append(value) or True,
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=False
        ), mock.patch.object(server, "_notify_tray") as notify, mock.patch.object(
            server, "_refresh_tray_menu"
        ):
            server._on_tray_grant_firewall_permission(None, None)

        self.assertEqual(saved, [True, False])
        notify.assert_called_once()

    def test_verified_grant_keeps_permission_enabled(self):
        saved = []

        with mock.patch.object(
            server, "_save_firewall_permission",
            side_effect=lambda value: saved.append(value) or True,
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=True
        ), mock.patch.object(server, "_notify_tray"), mock.patch.object(
            server, "_refresh_tray_menu"
        ):
            server._on_tray_grant_firewall_permission(None, None)

        self.assertEqual(saved, [True])


class EnsureRulesTest(unittest.TestCase):
    """`_ensure_windows_firewall_rules` must never claim false success."""

    def _run(self, *, allow_elevation, elevated=False, elevated_result=None,
             rules_after=None, netsh_result=(0, "", "")):
        expected_rules = [
            server._firewall_expected_rule(HTTPS_SPEC, EXE, ["private", "public"])
        ]

        def read(name):
            return (rules_after or {}).get(name)

        with mock.patch.object(server, "_load_firewall_permission", return_value=True), \
             mock.patch.object(
                 server, "_active_firewall_profiles",
                 return_value=(["private", "public"], ""),
             ), \
             mock.patch.object(
                 server, "_firewall_commands",
                 return_value=([["advfirewall", "firewall", "add", "rule"]],
                               ["create rule"], expected_rules),
             ), \
             mock.patch.object(server, "_is_elevated", return_value=elevated), \
             mock.patch.object(server, "_run_netsh", return_value=netsh_result), \
             mock.patch.object(
                 server, "_run_netsh_elevated",
                 return_value=elevated_result or (False, 1223, "declined"),
             ), \
             mock.patch.object(server, "_read_firewall_rule", side_effect=read):
            return server._ensure_windows_firewall_rules(
                allow_elevation=allow_elevation
            )

    def test_standard_user_does_not_attempt_administration(self):
        with mock.patch.object(
            server, "_run_netsh"
        ) as run, mock.patch.object(server, "_run_netsh_elevated") as elevated:
            # Re-run the same scenario while keeping the mocks observable.
            with mock.patch.object(server, "_load_firewall_permission", return_value=True), \
                 mock.patch.object(
                     server, "_active_firewall_profiles",
                     return_value=(["private", "public"], ""),
                 ), \
                 mock.patch.object(
                     server, "_firewall_commands",
                     return_value=([["advfirewall", "firewall", "add", "rule"]],
                                   ["create rule"],
                                   [server._firewall_expected_rule(
                                       HTTPS_SPEC, EXE, ["private", "public"])]),
                 ), \
                 mock.patch.object(server, "_is_elevated", return_value=False), \
                 mock.patch.object(server, "_read_firewall_rule", return_value=None):
                result = server._ensure_windows_firewall_rules(allow_elevation=False)

        self.assertFalse(result)
        run.assert_not_called()
        elevated.assert_not_called()

    def test_elevation_declined_returns_false_and_logs(self):
        with self.assertLogs("j_cloud", level="ERROR") as logs:
            result = self._run(
                allow_elevation=True,
                elevated=False,
                elevated_result=(False, 1223, "elevation was declined by the user"),
            )

        self.assertFalse(result)
        joined = "\n".join(logs.output)
        self.assertIn("not applied", joined)
        self.assertNotIn("ready for LAN pairing", joined)

    def test_verified_rule_after_repair_returns_true(self):
        matching = parse_single("J-Cloud Server HTTPS (8443)")

        with self.assertLogs("j_cloud", level="INFO") as logs:
            result = self._run(
                allow_elevation=True,
                elevated=True,
                elevated_result=(True, 0, ""),
                rules_after={"J-Cloud Server HTTPS (8443)": matching},
            )

        self.assertTrue(result)
        self.assertIn("Windows Firewall is ready for LAN pairing.", "\n".join(logs.output))

    def test_rule_still_wrong_after_repair_returns_false(self):
        still_wrong = parse_single("J-Cloud Server HTTPS (8443)", program=OLD_EXE)

        with self.assertLogs("j_cloud", level="ERROR") as logs:
            result = self._run(
                allow_elevation=True,
                elevated=True,
                elevated_result=(True, 0, ""),
                rules_after={"J-Cloud Server HTTPS (8443)": still_wrong},
            )

        self.assertFalse(result)
        self.assertIn("still not usable", "\n".join(logs.output))

    def test_failed_command_with_missing_rule_returns_false(self):
        with self.assertLogs("j_cloud", level="ERROR") as logs:
            result = self._run(
                allow_elevation=True,
                elevated=True,
                elevated_result=(True, 5, ""),
                rules_after={},
                netsh_result=(5, "", "Access is denied."),
            )

        self.assertFalse(result)
        self.assertIn("not usable", "\n".join(logs.output))


class ElevationRenderTest(unittest.TestCase):
    def test_rule_values_with_spaces_are_quoted_for_cmd(self):
        spaced = r"C:\Users\John Smith\AppData\Local\Programs\J-Cloud\JCloudServer.exe"

        rendered = server._netsh_for_cmd(
            [
                "advfirewall",
                "firewall",
                "add",
                "rule",
                "name=J-Cloud Server HTTPS (8443)",
                f"program={spaced}",
                "profile=private,public",
            ]
        )

        self.assertIn('name="J-Cloud Server HTTPS (8443)"', rendered)
        self.assertIn(f'program="{spaced}"', rendered)
        self.assertTrue(rendered.startswith("netsh "))

    def test_values_without_spaces_are_not_quoted(self):
        rendered = server._netsh_for_cmd(
            ["advfirewall", "firewall", "add", "rule", f"program={EXE}"]
        )

        self.assertIn(f"program={EXE}", rendered)
        self.assertNotIn('program="', rendered)

    def test_elevation_is_not_possible_off_windows(self):
        with mock.patch.object(server.os, "name", "posix"):
            granted, code, detail = server._run_netsh_elevated([["x"]])

        self.assertFalse(granted)
        self.assertEqual(code, -1)
        self.assertIn("not Windows", detail)


class FirewallMenuStateTest(unittest.TestCase):
    """The tray menu must report verified state, never the preference alone."""

    def setUp(self):
        server._firewall_state = server.FIREWALL_STATE_UNKNOWN

    def tearDown(self):
        server._firewall_state = server.FIREWALL_STATE_UNKNOWN

    def _items(self, granted, state):
        server._firewall_state = state
        with mock.patch.object(
            server, "_load_firewall_permission", return_value=granted
        ):
            return server._firewall_menu_items()

    def test_granted_but_rules_wrong_offers_repair(self):
        items = self._items(True, server.FIREWALL_STATE_REPAIR)

        self.assertEqual(items[0].text, "Firewall: Repair required")
        self.assertFalse(items[0].enabled)
        self.assertEqual([item.text for item in items[1:]], ["Repair firewall rules"])
        self.assertEqual(
            items[1]._action.__name__, "_on_tray_repair_firewall_rules"
        )

    def test_granted_and_verified_shows_enabled(self):
        items = self._items(True, server.FIREWALL_STATE_ENABLED)

        self.assertEqual(
            [item.text for item in items],
            ["Firewall: LAN access enabled", "Revoke firewall permission"],
        )
        self.assertEqual(
            items[1]._action.__name__, "_on_tray_deny_firewall_permission"
        )

    def test_no_permission_offers_grant(self):
        items = self._items(False, server.FIREWALL_STATE_ENABLED)

        self.assertEqual(
            [item.text for item in items],
            [
                "Firewall: Permission required",
                "Grant firewall permission (enables LAN pairing)",
            ],
        )
        self.assertEqual(
            items[1]._action.__name__, "_on_tray_grant_firewall_permission"
        )

    def test_unknown_state_never_claims_access(self):
        items = self._items(True, server.FIREWALL_STATE_UNKNOWN)

        texts = [item.text for item in items]
        self.assertEqual(texts[0], "Firewall: Status unknown")
        self.assertNotIn("Firewall: LAN access enabled", texts)
        self.assertEqual(texts[1], "Repair firewall rules")

    def test_missing_permission_wins_over_stale_enabled_state(self):
        items = self._items(False, server.FIREWALL_STATE_ENABLED)

        self.assertEqual(items[0].text, "Firewall: Permission required")

    def test_failed_verification_is_never_reported_as_enabled(self):
        items = self._items(True, server.FIREWALL_STATE_UNKNOWN)

        self.assertNotIn(
            "Firewall: LAN access enabled", [item.text for item in items]
        )


class StartupFirewallStateTest(unittest.TestCase):
    """Startup verification must feed the menu without ever elevating."""

    def setUp(self):
        server._firewall_state = server.FIREWALL_STATE_UNKNOWN

    def tearDown(self):
        server._firewall_state = server.FIREWALL_STATE_UNKNOWN

    def test_matching_rules_record_enabled(self):
        with mock.patch.object(
            server, "_load_firewall_permission", return_value=True
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=True
        ) as ensure, mock.patch.object(
            server, "_refresh_tray_menu"
        ) as refresh, mock.patch.object(
            server, "_notify_tray"
        ) as notify:
            server._startup_firewall_check()

        ensure.assert_called_once_with(allow_elevation=False)
        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_ENABLED)
        refresh.assert_called_once()
        notify.assert_not_called()

    def test_broken_rules_record_repair_and_offer_action(self):
        with mock.patch.object(
            server, "_load_firewall_permission", return_value=True
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=False
        ), mock.patch.object(
            server, "_refresh_tray_menu"
        ), mock.patch.object(
            server, "_notify_tray"
        ) as notify:
            server._startup_firewall_check()

        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_REPAIR)
        notify.assert_called_once()

        with mock.patch.object(
            server, "_load_firewall_permission", return_value=True
        ):
            items = server._firewall_menu_items()

        self.assertEqual(items[0].text, "Firewall: Repair required")
        self.assertEqual(items[1].text, "Repair firewall rules")

    def test_startup_never_requests_elevation(self):
        with mock.patch.object(
            server, "_load_firewall_permission", return_value=True
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=False
        ), mock.patch.object(
            server, "_run_netsh_elevated"
        ) as elevated, mock.patch.object(
            server, "_refresh_tray_menu"
        ), mock.patch.object(
            server, "_notify_tray"
        ):
            server._startup_firewall_check()

        elevated.assert_not_called()

    def test_no_permission_records_permission_state(self):
        with mock.patch.object(
            server, "_load_firewall_permission", return_value=False
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules"
        ) as ensure, mock.patch.object(
            server, "_refresh_tray_menu"
        ):
            server._startup_firewall_check()

        ensure.assert_not_called()
        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_PERMISSION)


class TrayRepairTest(unittest.TestCase):
    """Repair must never require revoking permission first."""

    def setUp(self):
        server._firewall_state = server.FIREWALL_STATE_UNKNOWN

    def tearDown(self):
        server._firewall_state = server.FIREWALL_STATE_UNKNOWN

    def test_repaired_rules_switch_menu_to_enabled(self):
        with mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=True
        ) as ensure, mock.patch.object(
            server, "_notify_tray"
        ), mock.patch.object(
            server, "_refresh_tray_menu"
        ) as refresh:
            server._on_tray_repair_firewall_rules(None, None)

        ensure.assert_called_once_with(allow_elevation=True)
        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_ENABLED)
        refresh.assert_called_once()

        with mock.patch.object(
            server, "_load_firewall_permission", return_value=True
        ):
            items = server._firewall_menu_items()

        self.assertEqual(items[0].text, "Firewall: LAN access enabled")

    def test_failed_repair_keeps_permission_and_repair_action(self):
        saved = []
        with mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=False
        ), mock.patch.object(
            server, "_load_firewall_permission", return_value=True
        ), mock.patch.object(
            server,
            "_save_firewall_permission",
            side_effect=lambda value: saved.append(value) or True,
        ), mock.patch.object(
            server, "_notify_tray"
        ) as notify, mock.patch.object(
            server, "_refresh_tray_menu"
        ):
            server._on_tray_repair_firewall_rules(None, None)

        self.assertEqual(saved, [], "repair must not revoke the user's permission")
        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_REPAIR)
        notify.assert_called_once()

    def test_cancelled_uac_reports_no_success(self):
        with self.assertLogs("j_cloud", level="ERROR") as logs:
            with mock.patch.object(
                server, "_ensure_windows_firewall_rules", return_value=False
            ), mock.patch.object(
                server, "_load_firewall_permission", return_value=True
            ), mock.patch.object(
                server, "_notify_tray"
            ), mock.patch.object(
                server, "_refresh_tray_menu"
            ):
                server._on_tray_repair_firewall_rules(None, None)

        joined = "\n".join(logs.output)
        self.assertIn("did not complete", joined)
        self.assertNotIn("LAN rules verified", joined)
        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_REPAIR)

    def test_revoke_moves_menu_to_grant(self):
        with mock.patch.object(
            server, "_save_firewall_permission", return_value=True
        ), mock.patch.object(
            server, "_refresh_tray_menu"
        ):
            server._on_tray_deny_firewall_permission(None, None)

        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_PERMISSION)

        with mock.patch.object(
            server, "_load_firewall_permission", return_value=False
        ):
            items = server._firewall_menu_items()

        self.assertEqual(items[0].text, "Firewall: Permission required")
        self.assertEqual(
            items[1].text, "Grant firewall permission (enables LAN pairing)"
        )

    def test_verified_grant_records_enabled_state(self):
        with mock.patch.object(
            server, "_save_firewall_permission", return_value=True
        ), mock.patch.object(
            server, "_ensure_windows_firewall_rules", return_value=True
        ), mock.patch.object(
            server, "_notify_tray"
        ), mock.patch.object(
            server, "_refresh_tray_menu"
        ):
            server._on_tray_grant_firewall_permission(None, None)

        self.assertEqual(server._firewall_state, server.FIREWALL_STATE_ENABLED)


if __name__ == "__main__":
    unittest.main()
