# STAGE6 Option A′ — phone half: findings and evidence

Recorded 2026-12-10. Companion to
[STAGE6_RESET_IN_APP_PROOF_PHONE_HALF_FIX_DESIGN.md](STAGE6_RESET_IN_APP_PROOF_PHONE_HALF_FIX_DESIGN.md).
This file records what the phone working copy actually did, what broke,
and what was verified *here*. It is not a claim about the server.

## 0. The mechanism, confirmed against the source

Re-read before implementing (not from memory):

- `j_cloud_server/online_backend/routers/password_reset.py` — the
  `/api/v1/auth/password-reset/request` endpoint, `RESET_CODE_LENGTH`,
  `RESET_CODE_TTL_S`, and the in-body proof fields `phone_refresh_token`,
  `registration_id`, `guard`, resolved against the account
  `get_optional_current_user` derives from the bearer.

Confirmed contract as implemented on the phone:

- Proof travels in the **JSON body** (`phone_refresh_token`,
  `registration_id`, `guard`) **plus** an optional
  `Authorization: Bearer <access token>` header. It is *not* custom proof
  headers. (`ResetPhoneProof.toBodyFields()` / `toHeaders()`.)
- The endpoint answers one constant body whether or not the address owns
  an account, and returns `reset_code` only for a caller that proved the
  same account's live session.
- Confirm (`/api/v1/auth/password-reset/confirm`) is unchanged: no proof.

An earlier draft of the design doc claimed custom headers; that was
corrected to the body-field form before any code was written.

## 1. Files changed in the phone repo
(C:\Users\FAV-11\Documents\j_cloud_app\my_cloud_app)

- **`lib/services/reset_phone_proof.dart` (new).** Leaf module: parses the
  stored B1 push registration (`jcloud_push_registration_v1`) for a
  confirmed registration with opaque `id`/`guard` (43-char base64url, the
  same rule `PushNotificationPolicy.opaque` enforces), and joins those with
  the keystore's `online_auth_token` and `phone_refresh_token` into a
  `ResetPhoneProof`. Returns null when any half is missing or malformed, so
  a partial proof is never sent.
- **`lib/services/api_service.dart`.** `requestPasswordResetResult` reads the
  proof (`_readResetPhoneProof`) and attaches it; `_passwordResetPost` takes
  `extraHeaders` and parses `reset_code` into `PasswordResetResult.resetCode`.
  The reset endpoints deliberately stay off `_authRequest`, so a reset call
  never writes a session.
- **`lib/services/push_notification_service.dart`.** Its private storage key
  is re-pointed at `pushRegistrationStorageKey` (line 23) so the reset proof
  and the push service cannot drift on where the registration lives.
- **`lib/screens/login_screen.dart`.** `_resetCodeDeliveredInApp` and the
  reset-code wiring: on success the returned code is prefilled into the code
  field and the flag is passed to the screen.
- **`lib/screens/auth/forgot_password_screen.dart`.** Presentation only: when
  `codeDeliveredInApp`, the step-2 subtitle says the code was sent "in this
  app" and the status panel says "Code delivered in this app". For a
  signed-out caller the original email wording is untouched.
- **`test/auth_screens_probe_test.dart`.** Two probe tests plus the
  constants and scripted-client helpers they need.

## 2. The bug the tests caught, and the fix

The signed-in probe failed on its first proof assertion
(`body['phone_refresh_token']` was `null`, and no `authorization`
header was sent) while the storage probe showed all three halves present
in the fake keystore. Cause: `buildResetPhoneProof` handed the stored
**String** straight to `resetRegistrationFrom`, which requires a `Map`,
so the registration half always read as "none". A probe that passed an
already-decoded map worked — which is exactly how the mistake hid: the
unit-level shape passed, the real call shape did not.

Fix: `resetRegistrationFrom` now accepts the stored JSON text as well as
an already-decoded map, decoding the text itself and treating malformed
JSON as "no registration" (the signed-out answer) rather than throwing.
That is the whole change; nothing was weakened and no field was dropped
from the proof to make the assertion pass.

## 3. Checks actually run in this environment

All on the phone working copy, no database, no network, no server, no
device. Commands and outcomes:

| Command | Result |
| --- | --- |
| `flutter analyze lib/services/reset_phone_proof.dart lib/services/api_service.dart test/auth_screens_probe_test.dart` | No issues found |
| `flutter test test/auth_screens_probe_test.dart` | all tests passed, both Option A′ probes green |
| `flutter test` (whole suite) | all tests passed |

Both probes failed before the fix (see §2) and passed after it. A temporary
diagnostic probe (`test/tmp_*_probe_test.dart`) was used to isolate the
cause and has been deleted. One intermediate attempt at the fix broke
compilation (decoding into a new local but still indexing the original
`raw`); `flutter analyze` caught it and it was corrected before any test
was trusted.

1. *A signed-in phone attaches its proof and shows the in-app code* —
   body carries `email`, `phone_refresh_token`, `registration_id`, `guard`;
   the header carries `Bearer access-token-abc`; the returned `42424` is on
   screen; "in this app" is present and "from your email" is gone.
2. *A reset request with no stored proof carries only the email* — no
   `authorization` header, body keys are exactly `{email}`, and the email
   wording is unchanged.

Both passed after the fix; #1 failed before it (see §2). A temporary
diagnostic probe (`test/tmp_*_probe_test.dart`) was used to isolate the
cause and has been deleted.

## 4. What this working copy cannot do

- **The server was never exercised.** These tests script an HTTP client
  and call the Flutter layer. Nothing here proves `password_reset.py`
  accepts these body fields or returns `reset_code`; that is the
  server-side STAGE6 verification, which does not belong to this repo.
- The app was not run on a device: no Firebase, no relay, no production
  account, no real sign-in.
- No migration, deploy, commit, push or tag was performed.

## 5. Rejected alternative

Sending the proof as custom headers (e.g. `X-JCloud-Reset-Proof`, or a
signed proof blob) was rejected: the endpoint as written reads the fields
from the JSON body and resolves the account off the bearer. Custom
headers would have meant a server contract change for no gain, and a
signed blob would have minted and persisted a new credential the phone
does not need — every half of the proof is already in the keystore for a
signed-in phone.