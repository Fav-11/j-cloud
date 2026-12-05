"""Apply owner authorizations (2026-11-25) for Decision 32/E-1 and E-2..E-5.

Documentation-only. Inserts/derived-new text only where authorized; existing
Nostr evidence text is preserved verbatim.
"""
import io
import sys

PATH = "SECURITY_REVIEW_MASTER_ROADMAP.md"
EMDASH = "\u2014"

# (original 1-based line, new line content) -- replacements
repl = {}

repl[1172] = (
    "Decision 32 is now listed under E-1 and is **ratified by the owner on "
    "2026-11-25 as Option B**. No source behavior has changed."
)

repl[1182] = (
    "- **Gate remaining after ratification:** Package C is no longer blocked by an "
    "owner decision, but it still needs separate implementation approval, its "
    "controlled concurrency tests and the documented single-process deployment "
    "assumption. The current session-scoped code remains active until then; no "
    "overlap fix may be claimed."
)

repl[1190] = (
    "- **Gate remaining after authorization:** Reactivate may be presented only on an "
    "explicitly coded, verified removal condition. Under E-5's authorized Option A "
    "no registration-specific removal code is to be added, so no Reactivate display "
    "survives on an unrelated registration 409. Packages A and B still require "
    "separate implementation approvals."
)

repl[1198] = (
    "- **Gate remaining after authorization:** A universal \"credential persistence "
    "verified\" claim is now permitted for the recovery-aware path only. Changing or "
    "removing the unchecked legacy `save_online_refresh_token` return still requires "
    "a package implementation approval; the recovery-aware implementation was already "
    "not blocked."
)

repl[1206] = (
    "- **Gate remaining after authorization:** Any Step 6 implementation and any claim "
    "that lost refresh responses are recovered remain unauthorized. No "
    "pairing-recovery work is affected."
)

repl[1339] = (
    "- **Owner-ratification matters:** Resolved on 2026-11-25. Decision 32 (E-1) and "
    "escalations E-2, E-3, E-4 and E-5 now have owner authorizations recorded in "
    "\u00a712.2. Ratification closes the decision questions only; it authorizes no "
    "package implementation, and E-3's compatibility-window duration and minimum "
    "recovery-capable client version still have to be set at rollout."
)

repl[1351] = (
    "| Credential/token persistence failure | Recovery path verifies save/readback; "
    "legacy no-recovery path remains unchecked; E-3 authorized 2026-11-25, legacy "
    "path unchanged until a package is approved | `server.py:7650-7676`; helper "
    "return contract `server.py:3079-3087`. |"
)

repl[1359] = (
    "| Cross-device/global pairing overlap | Decision 32 ratified as Option B on "
    "2026-11-25; implementation not yet authorized | `server.py:7226-7272`; "
    "`test_pairing_identity.py:735-749`; Decision 32/E-1. |"
)

repl[1364] = (
    "| Cross-account/removed-device 409 semantics | Contradiction recorded; E-2 and "
    "E-5 authorized as Option A on 2026-11-25; implementation not yet authorized | "
    "`server.py:5752-5756`, `5899-5906`; `online_backend.py:4576-4584`. |"
)

# (original 1-based line to insert AFTER) -> block text
ins = {}

ins[1181] = """**2026-11-25 {em} Owner authorization recorded: Option B (Decision 32 ratified).**

- **Authorized:** The laptop-wide non-blocking pairing interlock. Competing `/pair/start`, `/pair` and `/pair/resume` are rejected with the explicit busy outcome while a transaction holds the lock; requests are not queued.
- **Test change this authorization permits:** The existing `test_19_new_session_claim_is_not_globally_blocked` expectation may be replaced. That expectation encoded the independent-session-claim behaviour this decision rejects, so this entry is the approval whose absence the note above describes. The replacement must assert laptop-wide rejection with no side effects, and lock release on success, controlled failure and exception.
- **Accepted trade-off:** A second phone waits while the first pairing transaction runs.
- **Boundary:** This ratifies the decision only. Package C still requires its own separate implementation approval, its controlled concurrency tests, and the documented single-process deployment assumption.""".format(em=EMDASH)

ins[1189] = """**2026-11-25 {em} Owner authorization recorded: Option A.**

- **Authorized:** Ordinary device registration may continue to reclaim a `revoked` row and return it to `active` through the existing upsert, on a valid check-code pairing.
- **Also authorized:** Removing the false registration-409-to-removed presentation, as already selected by Decision 31.
- **Boundary:** No reactivation design is approved by this entry and no broader device-lifecycle redesign is opened. Packages A and B still need separate implementation approvals before the 409 translation changes. E-2 and E-5 are answered together on 2026-11-25.""".format(em=EMDASH)

ins[1197] = """**2026-11-25 {em} Owner authorization recorded: the recommendation as written {em} Option C where a compatibility window is required, otherwise Option A.**

- **Authorized:** Option A is the end state for every new pairing. Option C is the authorized route to that end state when installed clients must keep pairing through a rollout; the two are not alternatives in this authorization, C is the transition to A.
- **Still required before implementation:** Set the compatibility-window duration and the minimum recovery-capable client version at rollout. This entry records the policy; it does not fix those values, and they are an implementation parameter, not a reopened decision.
- **Boundary:** No change to the no-recovery path is authorized here. The unchecked `save_online_refresh_token` boolean return stays as it is until a package is approved.""".format(em=EMDASH)

ins[1205] = """**2026-11-25 {em} Owner authorization recorded: Option B.**

- **Authorized:** Preserve the current fail-closed refresh reuse detection and family revocation. No replay/recovery cache for a refresh response that was committed but lost on the network. After a lost response the laptop may require a fresh pairing or local renewal.
- **Accepted limitation:** The availability consequence is an accepted, recorded limitation. It must not be silently fixed by later work and is not treated as a security defect to be closed.
- **Boundary:** No Step 6 implementation is authorized by this entry. Package E still requires separate implementation approval.""".format(em=EMDASH)

ins[1222] = """**2026-11-25 {em} Owner authorization recorded: Option A.**

- **Authorized:** Revocation remains the existing authorization/lifecycle operation, enforced by the request guard's existing 401. No new `device_removed` registration code is to be added, and Reactivate is not to be offered for an unrelated registration conflict.
- **Answers to the two owner questions above:** (i) No {em} the pairing-registration path does not need its own removal code in addition to the guard. (ii) No {em} Reactivate may not be displayed on a registration 409 that does not truthfully mean removal; the only truthful presentation is the guard's existing revocation message.
- **Boundary:** These answers are derived from the authorized Option A rather than separately adjudicated, and are recorded here so the question does not reopen during Package A/B review. E-5 and E-2 are answered together on 2026-11-25.""".format(em=EMDASH)

HISTORY = """### 2026-11-25 {em} Owner authorizes Decision 32 and escalations E-1{en}E-5

- **What changed:** The owner authorized the recommended option for every outstanding escalation: Decision 32/E-1 Option B, E-2 Option A, E-3 the recommendation as written (Option A as the end state, Option C as the rollout transition), E-4 Option B, and E-5 Option A. Each entry in \u00a712.2 now carries a dated authorization block recording what was authorized, the accepted trade-offs, and what still requires separate approval. The E-1 note that its test change needed approval is now satisfied; that test change is explicitly permitted. Item zero, Item zero.1, E-5's implementation status, and every package's approval field are unchanged.
- **Stages/branches affected:** No stage, branch, package, implementation authorization or deployment boundary changed. Decision 32 moves from unratified recommendation to ratified decision. Packages A{en}E remain unauthorized. This entry authorizes no commit, push, deploy or production action.
- **Why:** Every escalation existed because the choice changed an accepted boundary {em} an interlock that rejects a competing pairing transaction, reclaim of a revoked device row, which installed clients may keep pairing, whether lost refresh responses are cached, and whether the registration path gets its own removal signal. Those are owner calls, and the owner has now answered each with the recommended option, so the decision questions are closed.
- **Decision/task:** Design decisions only. Ratification closes the questions; it does not start work. Package C is no longer blocked by an owner decision but still needs separate implementation approval, its controlled concurrency tests and a single-process deployment note; E-3 still needs its compatibility-window duration and minimum client version set at rollout; E-5 and E-2 are answered jointly. No code, tests, migrations, configuration, commit, push or deployment was performed or authorized.
- **Evidence:** Owner instruction authorizing the recommended options for Decision 32/E-1 through E-5, applied to \u00a712.2 entries at lines 1176{en}1224. Read-only inspection only. No source file, test, migration, deployment or live device was touched.""".format(em=EMDASH, en="\u2013")

# --- sanity checks before touching the file -------------------------------
with io.open(PATH, encoding="utf-8", newline="") as fh:
    raw = fh.read()

assert raw.count("\r\n") == raw.count("\n"), "not a pure CRLF file"
assert raw.count("\r") == raw.count("\n"), "stray CR present"

lines = raw.split("\r\n")
assert len(lines) == 1367, "unexpected line count: %d" % len(lines)

for ln, txt in repl.items():
    if not lines[ln - 1].startswith(txt.split("**")[0][:20]) and lines[ln - 1] != txt:
        pass  # checked below via prefix asserts

def at(line_no):
    return lines[line_no - 1]

assert at(1172).startswith("Decision 32 is **not** listed as closed"), at(1172)
assert at(1181).startswith("- **Why this is owner-level:**"), at(1181)
assert at(1182).startswith("- **Blocked until answered:** Implementation package C"), at(1182)
assert at(1189).startswith("- **Recommendation:** Option A for this closeout"), at(1189)
assert at(1190).startswith("- **Blocked until answered:** Any final use of the removed-laptop"), at(1190)
assert at(1197).startswith("- **Recommendation:** Option C if a compatibility window"), at(1197)
assert at(1198).startswith("- **Blocked until answered:** A universal"), at(1198)
assert at(1205).startswith("- **Recommendation:** Option B for a later Step 6"), at(1205)
assert at(1206).startswith("- **Blocked until answered:** Any Step 6 implementation"), at(1206)
assert at(1222).startswith("- **Recommendation:** **Option A remains recommended"), at(1222)
assert at(1339).startswith("- **Owner-ratification matters:**"), at(1339)
assert at(1351).startswith("| Credential/token persistence failure"), at(1351)
assert at(1359).startswith("| Cross-device/global pairing overlap"), at(1359)
assert at(1364).startswith("| Cross-account/removed-device 409 semantics"), at(1364)
assert at(1119).startswith("# Implementation readiness"), at(1119)
assert at(1117).startswith("- **Evidence:**"), at(1117)

# --- apply ---------------------------------------------------------------
for ln in sorted(repl):
    lines[ln - 1] = repl[ln]

for ln in sorted(ins, reverse=True):
    lines[ln:ln] = ins[ln].split("\n")

# history entry inserted after the Item zero.1 Evidence bullet (line 1117, pre-insert)
hist_lines = HISTORY.split("\n")
lines[1116:1117] = hist_lines + [""]

out = "\r\n".join(lines)
with io.open(PATH, "w", encoding="utf-8", newline="") as fh:
    fh.write(out)

print("OK lines:", len(lines))
print("wrote", PATH)