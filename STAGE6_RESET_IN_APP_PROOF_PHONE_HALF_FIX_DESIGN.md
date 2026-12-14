# STAGE6 Option A′ — phone half: attach the proof, show the code

Companion to `STAGE6_RESET_IN_APP_DELIVERY_FIX_DESIGN.md` §1. The server half
of Option A′ is implemented (see that doc and `online_backend.py`
`password_reset_request` / `_reset_phone_proof_confirms`). This document is the
phone half, recorded before implementation per AGENTS.md §2, and updated with
verification results at the end.

## 1. What this changes, and the mechanism named correctly

The finding this implements: `ApiService.requestPasswordResetResult` sends only
`{email}`, so the proof fields the server already accepts
(`phone_refresh_token`, `registration_id`, `guard`, plus the `Authorization`
bearer access token) are never sent, and a returned `reset_code` is discarded.
File:line evidence of the current state:

- [api_service.dart](../j_cloud_app/my_cloud_app/lib/services/api_service.dart)
  `requestPasswordResetResult` (~2839): body is `{'email': email}` only.
- `_passwordResetPost` (~2895): headers are `{'Content-Type': ...}` only, and
  the parsed answer never reads `reset_code`.
- [STAGE6_RESET_IN_APP_DELIVERY_FIX_DESIGN.md](STAGE6_RESET_IN_APP_DELIVERY_FIX_DESIGN.md)
  lists this Dart half as "not done here".

## 2. Who calls this, and what breaks if it changes

- `requestPasswordResetResult` has exactly one caller: `_LoginScreenState
  ._requestResetCode()` in [login_screen.dart](../j_cloud_app/my_cloud_app/lib/screens/login_screen.dart).
- `_passwordResetPost` has two callers: the reset request and the reset confirm
  (grep both, plus tests, before editing).
- No test constructs `PasswordResetResult` outside `auth_screens_probe_test.dart`
  (the probe drives the flow through the widget, not the class).
- `PushNotificationService`'s private `_pushKey` gains a public source of truth
  in a new leaf module; its own usages are re-pointed at it, value unchanged.

## 3. Trust domain

The reset-request endpoint is the *unauthenticated* boundary
(`Depends(get_optional_current_user)`). The phone attaches credentials it
already holds in the keystore. This change moves no check between domains: the
client's proof is a claim only; the server still re-validates the session row,
the family and the guard (`_reset_phone_proof_confirms`) and still answers the
single generic body when the claim fails. The client never learns whether an
account exists — the response message is unchanged in every case.

## 4. Smallest change that removes the harm

- Attach the proof from storage at request time; surface `reset_code` in the
  typed result; prefill the code step and say the code arrived in the app.
  Rejected alternative: mint the code only through the already-signed-in
  change-password endpoint (STAGE6 §2) — it cannot serve a caller who cannot
  sign in at all, which is the case this flow exists for.

## 5. Does it work end to end?

SEND CODE → ApiService reads keystore (`online_auth_token`,
`phone_refresh_token`, `jcloud_push_registration_v1`) → if all four proof
pieces are present, POSTs them in the body and sends
`Authorization: Bearer <access>` → server resolves the email to an account,
checks `user["user_id"] == account["id"]`, then validates the live phone
session + active registration → returns `reset_code` + `expires_in` → the
client pre-fills the 5-digit field and shows the in-app delivery line → the
user types a new password → confirm revokes sessions as before.

## 6. What this working copy cannot do

No phone, no emulator, no live backend with a real B1 registration; FCM
delivery and the real guard/session rows cannot be produced here. Verification
is the scripted-client widget probe plus `flutter analyze` on the changed files,
which proves the request shape and the UI reaction, not the server's
`owns_registration` outcome (that is covered by the Python suites).

## 7. Seams under test

Agreed seams (TDD skill: confirm before writing tests):

- **Seam 1 — `ApiService.requestPasswordResetResult`**: what the request body
  and headers contain. Catches a missing/extra proof field and an
  accidentally-dropped bare request; misses server-side validation.
- **Seam 2 — login-screen reaction to the answer**: prefill and the in-app
  line. Catches the code being parsed but never shown, or the email-only copy
  staying on an in-app code; misses layout on a real device.

## 8. Verification plan

`flutter test test/auth_screens_probe_test.dart` in the phone app (needs no
network, no device) plus `flutter analyze lib test` there. Server suites
(`test_password_reset.py` etc.) are unchanged by this phone-side change.

## 9. Hosted deployment record (online_backend.py half)

Deployed 2026-12-10/11 via the repo's real deploy path, not the manual CLI.

- **Mechanism**: a push to `main` triggers FastAPI Cloud through the GitHub
  app installed on this repository (check run "FastAPI Cloud -
  j-cloud-online"). There is no in-repo `.github/workflows`.
- **Deployed sha**: `b2168b6` (contains the hosted-half commit `95784db`,
  which includes Option A′: `delivered_in_app = False`, the
  `answer["reset_code"] = code` in-app branch and the phone-proof check).
- **Platform evidence**: deployment `a4ca7b60` for sha `b2168b6` created
  2026-12-10T23:18:26Z, check run `foreman-clone-github-app-run-149596941999`
  finished 2026-12-10T23:18:44Z with conclusion **success** (deployment
  details URL is the FastAPI Cloud build for `j-cloud-online`).
- **Live evidence**: `GET /api/v1/health` on
  `https://j-cloud-online.fastapicloud.dev` answers 200 `status: ok`,
  `database: ok`, `relay: configured` from that build.
- **Marker caveat**: the health block `password_reset_delivery` predates
  Option A′ (introduced by `dedfa68`), so live `/health` alone does not prove
  the in-app `reset_code` branch is deployed; the proof is the GitHub
  deployment for sha `b2168b6` plus the markers verified inside that sha's
  tree (`git show b2168b6:online_backend.py` shows both markers).
- **What could not be verified here**: the positive end-to-end proof — a real
  phone with a live B1 registration calling
  `/api/v1/auth/password-reset/request` with a valid `phone_refresh_token`
  and receiving `reset_code` in-app. No changing probe exists that
  distinguishes the pre-A′ build from this one (the generic answer for an
  unknown email is identical on both, and the code is reachable only with a
  proven phone session), so that remains an on-device check.
- **Closed path**: a manual `fastapi cloud` deploy (`staging/_deploy_prod.py`)
  **failed closed** — "x The specified token is not valid. Run fastapi cloud
  login" — before uploading anything. Production was untouched at that point,
  and no retry was needed because the authorized push had already triggered
  the deployment itself.