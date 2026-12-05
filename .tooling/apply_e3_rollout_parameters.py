"""Record E-3's two rollout parameters in SECURITY_REVIEW_MASTER_ROADMAP.md.

Documentation-only edit. Fail-closed: every anchor is asserted before any write.
CRLF-safe: reads with newline='' and rejoins on '\r\n'.
"""

import io
import sys

PATH = "SECURITY_REVIEW_MASTER_ROADMAP.md"

OLD_STILL_REQUIRED = (
    "- **Still required before implementation:** Set the compatibility-window "
    "duration and the minimum recovery-capable client version at rollout. This "
    "entry records the policy; it does not fix those values, and they are an "
    "implementation parameter, not a reopened decision."
)

NEW_STILL_REQUIRED = """- **Parameter recorded 2026-11-25 \u2014 minimum recovery-capable client version: NOT DETERMINABLE from current source, and `1.0.0+1` does not qualify.**
  - The gate needs a version in the request. `server.py:1483` already forwards `recovery.get("client_version")`, but the Flutter pairing payload sends only `attempt_secret`, `phone_device_id` and optionally `replace_attempt_id` (`my_cloud_app/lib/services/api_service.dart:4740-4745`). A case-insensitive search of the whole Flutter repository for `client_version`/`clientVersion` returns **zero** matches. Without the field the laptop compares against `None` for every client, so no gate can tell a capable client from a legacy one.
  - The app has one version source only: `pubspec.yaml` `version: 1.0.0+1`, propagated to Android through `flutter.versionName`/`flutter.versionCode` (`my_cloud_app/android/app/build.gradle.kts:59-60`). There is no separate client-version constant.
  - `1.0.0+1` does **not** qualify because the recovery-capable flow is unreleased: Flutter HEAD is `8f2b772` (2026-11-14); `lib/services/pairing_recovery.dart`, `lib/services/network_prefix_service.dart`, `lib/models/recovery_models.dart` and `test/pairing_recovery_test.dart` are **untracked** (`git ls-files --error-unmatch` reports "did not match any file(s) known to git"); `lib/services/api_service.dart` and `lib/main.dart` are modified. No released build is recovery-capable.
  - **Determination rule:** the minimum version is the first `pubspec.yaml` `version:` value whose build sends `client_version` in the `recovery` object of `/api/v1/system/pair`, recorded when that release is cut. Recording a minimum version before then would name a version whose payload no implementation can identify.
  - `client_version` is parsed, optional and forwarded but never compared: `payload.get("client_version")`, `(version or "")[:64] or None`, `client_version: str | None = None`, `if client_version: body["client_version"] = client_version` (`jcloud_pairing_recovery.py:83`, `94`, `145`, `154-155`); account side `client_version: Optional[str] = None` (`online_backend.py:7951`). No floor comparison exists in either repository.

- **Parameter recorded 2026-11-25 \u2014 compatibility-window start and duration: start is fixed, duration is not set.**
  - **Start:** the release of the first recovery-capable build, **not** the deployment of migration 0014. Anchoring the window to schema deployment would start the clock with zero recovery-capable clients in the field.
  - **Duration:** not set. It needs an update-propagation input this audit does not have \u2014 how fast installed clients move to a new release, and whether a back-port release will be shipped to the existing base. The window therefore runs from the first recovery-capable release until that build reaches an install share the owner accepts; the numeric duration is set by the owner at that release from actual install data.
  - Consequence of the authorized Option C: because no released build is recovery-capable, a window measured from schema deployment would have to cover 100% of installed clients. Enabling a hard gate at migration-0014 deployment time is not a compatibility window but a forced migration with no capable build to move to.
  - Implementable sequence under the authorized Option C: (1) deploy migration 0014 and the laptop recovery-aware path with the legacy no-recovery path still accepted; (2) ship the recovery-capable client that sends `client_version`; (3) only then enable the gate. Gate-enable is a separate, later step. The window is the interval inside step 3, and no interval exists before step 2 has shipped."""

OLD_GATE = (
    "- **Gate remaining after authorization:** A universal \"credential "
    "persistence verified\" claim is now permitted for the recovery-aware path "
    "only. Changing or removing the unchecked legacy "
    "`save_online_refresh_token` return still requires a package implementation "
    "approval; the recovery-aware implementation was already not blocked."
)

NEW_GATE = (
    "- **Gate remaining after authorization:** A universal \"credential "
    "persistence verified\" claim is now permitted for the recovery-aware path "
    "only. Changing or removing the unchecked legacy "
    "`save_online_refresh_token` return still requires a package implementation "
    "approval; the recovery-aware implementation was already not blocked. The "
    "Option C minimum-version comparison is itself unbuilt: no code in either "
    "repository compares `client_version` to a floor, so building it is package "
    "implementation work and is not authorized by this ratification."
)

OLD_125 = (
    "- **Owner-ratification matters:** Resolved on 2026-11-25. Decision 32 (E-1) "
    "and escalations E-2, E-3, E-4 and E-5 now have owner authorizations recorded "
    "in \u00a712.2. Ratification closes the decision questions only; it authorizes "
    "no package implementation, and E-3's compatibility-window duration and "
    "minimum recovery-capable client version still have to be set at rollout."
)

NEW_125 = (
    "- **Owner-ratification matters:** Resolved on 2026-11-25. Decision 32 (E-1) "
    "and escalations E-2, E-3, E-4 and E-5 now have owner authorizations recorded "
    "in \u00a712.2. Ratification closes the decision questions only; it authorizes "
    "no package implementation. E-3's two rollout parameters are recorded in "
    "\u00a712.2 as determination rules rather than numbers: the minimum client "
    "version cannot be named until a build ships `client_version`, and the window "
    "duration is set by the owner when the first recovery-capable release reaches "
    "an accepted install share."
)

OLD_EVIDENCE_LINE = (
    "- **Evidence:** Owner instruction authorizing the recommended options for "
    "Decision 32/E-1 through E-5, applied to \u00a712.2 entries at lines "
    "1176\u20131224. Read-only inspection only. No source file, test, migration, "
    "deployment or live device was touched."
)

NEW_HISTORY_ENTRY = """

### 2026-11-25 \u2014 E-3 rollout parameters recorded; minimum client version not yet determinable

- **What changed:** E-3's two rollout parameters are now recorded in \u00a712.2 as determination rules instead of open placeholders. The minimum recovery-capable client version is recorded as not determinable from current source, with `1.0.0+1` explicitly disqualified and the rule that determines it. The compatibility window is recorded as starting at the release of the first recovery-capable build rather than at migration 0014 deployment, with its duration left to the owner at that release. No decision, escalation, package or authorization boundary changed.
- **Stages/branches affected:** No stage, branch, package, implementation authorization or deployment boundary changed. E-3's authorized Option C is unchanged and is still a transition to Option A. Packages A\u2013E remain unauthorized. This entry authorizes no commit, push, deploy or production action.
- **Why:** Both values had been left as "set at rollout" without recording what determines them. Setting them by inspection shows they cannot both be numbers today: the gate needs a `client_version` field the Flutter client never sends, and because the recovery-capable flow is untracked and unreleased, no released build qualifies \u2014 so a window anchored to schema deployment would reject every installed phone. Recording the rules stops a future implementer from writing a minimum version that no request can satisfy.
- **Decision/task:** Documentation-only. The parameters are recorded as rules plus evidence; the numeric duration remains an owner input at the first recovery-capable release. No source file, test, migration, configuration, commit, push or deployment was performed or authorized.
- **Evidence:** Read-only inspection of the Flutter repository at `my_cloud_app`: `pubspec.yaml:19` `version: 1.0.0+1`; `android/app/build.gradle.kts:59-60` (`flutter.versionName`/`flutter.versionCode`); `lib/services/api_service.dart:4740-4745` recovery payload with no `client_version`; zero `client_version`/`clientVersion` matches repository-wide; `git log -1` `8f2b772` 2026-11-14; the four recovery files untracked per `git ls-files --error-unmatch`; `api_service.dart` and `main.dart` modified per `git status --porcelain`. Laptop/account side: `jcloud_pairing_recovery.py:83`, `94`, `145`, `154-155`; `server.py:1483`; `online_backend.py:7951`; `test_pairing_recovery_client.py:32-36`. No runtime reachability, install share, release cadence or live device behavior is claimed."""


def main() -> int:
    raw = io.open(PATH, encoding="utf-8", newline="").read()
    lines = raw.split("\r\n")

    anchors = {
        "OLD_STILL_REQUIRED": OLD_STILL_REQUIRED,
        "OLD_GATE": OLD_GATE,
        "OLD_125": OLD_125,
        "OLD_EVIDENCE_LINE": OLD_EVIDENCE_LINE,
    }
    for name, value in anchors.items():
        if value not in lines:
            print("ANCHOR NOT FOUND: %s" % name)
            return 1
    if lines.count(OLD_STILL_REQUIRED) != 1:
        print("AMBIGUOUS ANCHOR: OLD_STILL_REQUIRED")
        return 1

    out = []
    for line in lines:
        if line == OLD_STILL_REQUIRED:
            out.extend(NEW_STILL_REQUIRED.split("\n"))
        elif line == OLD_GATE:
            out.append(NEW_GATE)
        elif line == OLD_125:
            out.append(NEW_125)
        elif line == OLD_EVIDENCE_LINE:
            out.append(OLD_EVIDENCE_LINE)
            out.extend(NEW_HISTORY_ENTRY.strip("\n").split("\n"))
        else:
            out.append(line)

    new_raw = "\r\n".join(out)
    if new_raw.count("\r\n") != new_raw.count("\n"):
        print("REFUSING: mixed line endings would be written")
        return 1
    if len(out) <= len(lines):
        print("REFUSING: expected net line growth, got %d -> %d"
              % (len(lines), len(out)))
        return 1

    with open(PATH, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_raw)
    print("WROTE OK: %d -> %d lines" % (len(lines), len(out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())