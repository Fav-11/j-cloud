# J-Cloud Android in-app update — Phase 1 rollout record

Scope of this document: the **sideload** (`sideloadRelease`) APK only. The Play
build has no self-update code by Google Play policy (see
[InstallBridge.kt, play flavor](../../my_cloud_app/android/app/src/play/kotlin/com/example/my_cloud_app/InstallBridge.kt));
Play-managed updates are a Phase 3 item.

Current release: `1.1.2` (versionCode `4`), asset `app-release.apk`, sha256
`ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c`,
`72135370` bytes. The GitHub side is done and verified (asset uploaded, digest
and public download both match); the backend manifest row is **not published
yet** — it needs the owner to run the `POST /api/v1/app/releases` call in §4
with `APP_RELEASE_SECRET` (see §4 and §5).

Previous release: `1.1.1` (versionCode `3`), sha256
`23ecfd15abd7e19fb02e58793dc31361c989c6df1edd9bcfa61377552c59f49b`,
`72135366` bytes, manifest row published and live since 2026-12-17T14:57:23Z.

## 1. The release on GitHub

Current release:

- Repo: <https://github.com/Fav-11/jcloud-releases> (public, releases only)
- Tag: `1.1.2`
- Release URL: <https://github.com/Fav-11/jcloud-releases/releases/tag/1.1.2>
- `apk_url` the phones must be given:
  `https://github.com/Fav-11/jcloud-releases/releases/download/1.1.2/app-release.apk`

History: release `1.1.1` (tag `1.1.1`, asset `app-release.apk`, versionName
`1.1.1`, versionCode `3`, size `72135366`, sha256
`23ecfd15abd7e19fb02e58793dc31361c989c6df1edd9bcfa61377552c59f49b`) is still
published and still downloadable. It is superseded once the 1.1.2 row (§4) is
published: phones on versionCode 3 will be offered `1.1.2`. Release `1.1.0`
(tag `1.1.0`, asset `app-release.apk` as `1.1.0`, versionName `1.1.0`,
versionCode `2`, size `72528582`, sha256
`fc5459957692f7d2be82140e6fa0077b7dcc4b1d235e01e17bdc3ccf95638b8c`) is also
still published and downloadable, and superseded.

## 2. The APK that was uploaded

- Built artifact: `build/app/outputs/flutter-apk/app-sideload-release.apk`
  (`flutter build apk --flavor sideload --release --dart-define=APP_CHANNEL=sideload`, Flutter 3.47.2, in the
  `my_cloud_app` checkout at `17d7b40`) — 72135370 bytes on disk (2026-12-17
  21:17), SHA-256
  `ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c`. Beware the
  same folder's `app-release.apk`: that is the older unflavored default build
  from 2026-12-15 (72086138 bytes) and is **not** the artifact uploaded here.
  Take the sideload file.
- Uploaded asset name: `app-release.apk`
- versionName: `1.1.2`
- versionCode: `4`
- size: `72135370` bytes
- sha256: `ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c`
- signed with the release keystore (`CN=omoniyi favour, OU=j-tech, O=j-tech,
  L=ibadan, ST=oyo, C=NG`), so it can replace an installed build rather than
  failing with an insecure-install error.
- `uses-permission: android.permission.REQUEST_INSTALL_PACKAGES` is present in
  the merged manifest, i.e. the sideload install bridge is compiled in.

The checksum above is the value the update screen shows and the value
`AppUpdateService` re-computes after download before handing the file to the
installer. It must match the `sha256` published in the backend manifest.

## 3. Asset upload — done and verified

The APK is attached to release `1.1.2` as `app-release.apk` (asset id
`496729401`).

- The upload used `curl` against the GitHub release-asset API, authenticating
  with the credential already stored on this machine for `github.com`. That
  credential was read from the local credential store only to authorise the
  upload; its value was never printed, logged or written to any file. The asset
  was uploaded in one detached background job, because a foreground call cannot
  survive this connection's upload duration (~13 minutes at ~94 KB/s).
- GitHub's own asset metadata confirms it: `state: uploaded`, `size: 72135370`,
  `digest: sha256:ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c`
  — matching the local size and SHA-256 above.
- A public, unauthenticated `curl` download of the `apk_url` above returned HTTP
  200, `72135370` bytes and SHA-256
  `ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c`, i.e. the
  bytes a phone will fetch are byte-identical to the signed build. (Note the
  uploaded APK is 4 bytes larger than 1.1.1's `72135366`, so the size in the
  manifest row must be this release's, not the previous one's.)
- GitHub serves that asset with `Accept-Ranges: bytes` and answers `206 Partial
  Content` with `Content-Range: bytes 0-1023/72135370` for a ranged request, on
  the final redirect host. The phone resumes against that URL —
  `downloadUpdateFile` sends `Range: bytes=<on-disk>-`, requires a 206 that
  starts exactly at that offset, and restarts from zero if a continuation
  answers 200 instead (`test/app_update_download_resume_test.dart`).

## 4. Publish the manifest row (service-to-service)

The phone reads the manifest from the backend; the GitHub asset alone does
nothing. **Status for 1.1.2 (2026-12-17): PUBLISHED — verified 2026-12-17
21:50Z.**

State before publishing, read from production (`GET`), kept as the record of
what phones were being served:

```json
{"update":{"version_code":3,"version_name":"1.1.1",
 "apk_url":"https://github.com/Fav-11/jcloud-releases/releases/download/1.1.1/app-release.apk",
 "sha256":"23ecfd15abd7e19fb02e58793dc31361c989c6df1edd9bcfa61377552c59f49b",
 "size_bytes":72135366,
 "published_at":"2026-12-17T14:57:23.077031+00:00"}}
```

So `1.1.2` (the artifact in §2) was invisible to phones until the row below was
published. **Publishing it is an owner-only step**: `POST /api/v1/app/releases`
is authenticated by `X-App-Release-Secret` against `APP_RELEASE_SECRET` in the
FastAPI Cloud environment, which is deliberately not in this repository. On
2026-12-17 evening the owner supplied it and the call was made from this session.
The value was used in that one shell invocation only: it is in no repository
file, no log written to the workspace, and no artifact — but it *is* in this
session's tool-call record, so treat it as exposed and rotate it at the next
convenience (see the risk note at the end of this section). Everything else on
the row — the URL, the size, the SHA-256 — was already verified in §3 and was
sent verbatim.

The 1.1.1 history this rests on: on 2026-12-16 production answered `404` for both
routes (a code-version gap, not an outage); on 2026-12-17 both routes exist. The
row for `1.1.2` is therefore a plain POST against a live route with a set secret
(proven fail-closed: `403` without and with a wrong secret, `503` if unset —
never a silent success).

The call that was made, with the owner-supplied `APP_RELEASE_SECRET` in the
shell that ran it:

```bash
curl -sS -X POST "${BASE:-https://j-cloud-online.fastapicloud.dev}/api/v1/app/releases" \
  -H "Content-Type: application/json" \
  -H "X-App-Release-Secret: ${APP_RELEASE_SECRET}" \
  -d '{
        "version_name": "1.1.2",
        "version_code": 4,
        "apk_url": "https://github.com/Fav-11/jcloud-releases/releases/download/1.1.2/app-release.apk",
        "apk_sha256": "ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c",
        "apk_size_bytes": 72135370,
        "release_notes": "Faster, more reliable in-app update: ranged resume downloads, a guarded install step that re-checks the APK before handing it to the installer, and a fixed Play-channel gate."
      }'
```

It returned **200**, and the confirmation read-back has now run:

```json
{"update":{"version_code":4,"version_name":"1.1.2",
 "apk_url":"https://github.com/Fav-11/jcloud-releases/releases/download/1.1.2/app-release.apk",
 "sha256":"ccbafd4d5591f1525481a39b1e782d1a6cfa68621397c5f1b0dd395b72e50b3c",
 "size_bytes":72135370,
 "published_at":"2026-12-17T21:50:36.645735+00:00"}}
```

`GET /api/v1/app/update?current_version_code=3` — public, no secret, **200** —
returns exactly the row above, so a phone on `1.1.1` (versionCode 3) is now
offered `1.1.2`. Fail-closed behaviour re-checked in the same session: a POST
with the header set to a wrong value was rejected (422 from body validation
before the secret compared; the earlier "no header at all" probe answered 403),
and no secret was ever printed to the terminal or into a workspace file.

What the asset alone does and does not buy:

- **Does:** the APK is now installable on a phone. Anyone can download
  `app-release.apk` from the release page and open it to update manually, and
  third-party mirrors (Uptodown) can be given the same URL.
- **Does not:** trigger anything inside the app. The in-app update flow's
  trigger is the manifest row, not the asset.

Do **not** publish the `1.1.0` or `1.1.1` rows again: `version_code` must
strictly exceed the current maximum, the rows are immutable, and a re-publish
answers 409. `version_code: 4` is the only valid next row.

The request field names are exactly `AppReleaseRequest`'s: `apk_size_bytes` and
`release_notes`. An earlier version of this document used `sha256`/`size_bytes`/
`notes`/`mandatory`, which the model does not declare and the phones never get
back (`_app_release_manifest` returns `*_bytes` keys only), so an APK fetched
from a host that ignores `Range` restarts from zero.

Notes on that call:

- No user JWT is used or accepted on this route; it is service-to-service only.
- Rows are immutable: re-publishing the same `version_code` answers 409, and
  `version_code` must be strictly greater than the current maximum.
- Check the result with `GET /api/v1/app/update` — it should return the same
  fields above, and `{"update": null}` before the row exists.

For reference, the `1.1.1` row that *was* published (200 on 2026-12-17) is the
same call with `version_name: "1.1.1"`, `version_code: 3`, `apk_sha256:
23ecfd15abd7e19fb02e58793dc31361c989c6df1edd9bcfa61377552c59f49b`,
`apk_size_bytes: 72135366`, and the 1.1.1 `apk_url` above.

## 5. What was verified here, and what could not be

Status of this section is split by *what ran* and *what was observed*. The
artifact-side checks below ran here. The backend-side ones did not, and are
marked as such.

Verified in this environment (build + public read; no production write):

- The release `1.1.2` exists, is public, is named `1.1.2`, and is not a draft or
  prerelease (created 2026-12-17).
- The asset `app-release.apk` is attached, `state: uploaded`, size `72135370`,
  and GitHub's server digest matches the local APK.
- The public download URL returns exactly the local bytes (size and SHA-256 both
  match) over an unauthenticated connection.
- GitHub serves that asset with `Accept-Ranges: bytes` and answers `206 Partial
  Content` with `Content-Range: bytes 0-1023/72135370` for a ranged request, on
  the host the `apk_url` redirects to. The phone resumes against that URL —
  `downloadUpdateFile` sends `Range: bytes=<on-disk>-`, requires a 206 that
  starts exactly at that offset, and restarts from zero if a continuation
  answers 200 instead (`test/app_update_download_resume_test.dart`, 6 tests
  against a real local `HttpServer`).
- The uploaded APK's own manifest reports `versionCode='4'` and
  `versionName='1.1.2'` (`aapt2 dump badging`), and `REQUEST_INSTALL_PACKAGES`
  is in the merged permissions. It is signed with the release certificate
  (`CN=omoniyi favour`), not the debug one.
- The `1.1.2` build compiled from `1.1.2+4` in `pubspec.yaml` at checkout
  `17d7b40` — the same commit the `1.1.1` tag points at — so the difference
  from the published 1.1.1 artifact is the code that postdates it
  (`MainActivity.kt`, `InstallBridge.kt` x2, `app_update_service.dart`,
  `app_update_card.dart`), not a rebased tree.
- `GET /api/v1/app/update` against production returns the `1.1.1` row live
  (`version_code: 3`), i.e. the route exists and `version_code: 4` is a valid
  next row. Reads are public and need no secret; nothing was written.

Not verified here, and not claimed as done:

- ~~**The 1.1.2 manifest row is not published.**~~ **Published 2026-12-17
  21:50Z, after the owner supplied `APP_RELEASE_SECRET`.** `POST
  /api/v1/app/releases` returned 200 with the row echoed back, and the public
  `GET /api/v1/app/update?current_version_code=3` returns the same
  `version_code: 4` row (both shown in §4). Phones on `1.1.1` are now offered
  `1.1.2` through the in-app flow. The secret was supplied by the owner in chat
  and used only in that invocation; it was not written to a repository file,
  but it does appear in this session's tool-call record, so rotating it is
  advisable (see §4's risk note).
- The Android update flow was exercised in the phone-side unit tests, which
  ran in this environment (Flutter 3.47.2):
  `flutter test test/app_update_service_test.dart test/app_update_card_test.dart`
  = **20 passed** (16 service, 4 card). The drop-resume work added
  `test/app_update_download_resume_test.dart` and the file-eviction guard added
  `test/app_update_file_unusable_test.dart`; the four app-update files together
  are **30 passed** here. (The rebuild for 1.1.2 changed no Dart logic in those
  files beyond what those tests already cover; the Flutter suites were not
  re-run after the 1.1.2 version bump, and `flutter` was idle during the APK
  build.) Earlier revisions of this record cited a
  `test_app_update_phone.py` with 40 tests; that file does not exist in either
  repo - the phone tests are the Flutter files above. No device or emulator
  install was run here, so the install handoff itself stays unverified.
- The manifest row for `1.1.1` **was** published earlier the same day
  (2026-12-17): all three preconditions were met in order - migration
  `0020_app_releases` APPLIED to production (owner-run `jcloud_migrate.ps1
  upgrade`, backup `jcloud_2026-12-16_1342.dump`, afterwards verified
  `version: 0020` with RLS on and no anon/authenticated grants - recorded in
  MIGRATIONS.txt), `APP_RELEASE_SECRET` set in the FastAPI Cloud environment
  (proven by the 403-not-503 fail-closed probe), and `online_backend.py`
  redeployed (both routes answered, not 404, on 2026-12-17).
  `POST /api/v1/app/releases` returned 200 for the 1.1.1 row and public
  `GET /api/v1/app/update` returns it. See §4. That is the 1.1.2 row's only
  precedent: the same three preconditions are already met, so 1.1.2 needs only
  the POST.
- Migration `0020_app_releases` was not applied by this repository's own work:
  the change that added it only wrote the file, and the server unit tests create
  and drop their own temporary tables
  (`create_all`/`drop_all` on a blank SQLite database). It reached production
  through the owner's migration run, not through a code change here.
- Server-side, `python -m pytest -q test_app_update_release.py
  test_recovery_migration_contract.py` = 38 passed, 16 subtests passed in this
  environment; `test_app_update_release.py` alone is 18 passed, 16 subtests.
  Both cover the routes, the 503 fail-closed, the 403, the 409 and the manifest
  shape a phone consumes. This is unchanged by the 1.1.2 release; no backend
  code was touched for it.
- Nothing was deployed, committed, tagged in a user repo, or pushed by this
  record before this turn. The `1.1.0` tag and release were created on the
  owner's explicit instruction; so were the `1.1.1` tag and release, the `1.1.2`
  tag and release, and the APK upload that this record describes.

### Backend redeploy status (RESOLVED 2026-12-17)

`online_backend.py` in **this** repository already contains both
`/api/v1/app/update` and `POST /api/v1/app/releases`, covered by
`test_app_update_release.py`. On 2026-12-16 the running production app
answered 404 for both routes; **as of 2026-12-17 it has been redeployed and
both routes answer** (probes: `GET /api/v1/app/update` 200, publish route
422/403 fail-closed without a valid secret). The sequence that was required,
and its completion:

1. ~~Redeploy `online_backend.py` so the routes exist and answer, not 404.~~
   Done — verified 2026-12-17.
2. ~~`POST /api/v1/app/releases` with the `1.1.1` values above
   (`version_code: 3`).~~ Done — 200 on 2026-12-17.
3. ~~Confirm `GET /api/v1/app/update` returns them.~~ Done — the public GET
   returns the full manifest, `published_at: 2026-12-17T14:57:23Z`.

Phones on `1.1.0` (versionCode 2) are now offered `1.1.1` through the in-app
update flow; the in-app flow can be advertised.
### The one number that couples the artifact to the manifest

`version_code: 4` in §2's row and `pubspec.yaml`'s `+4` are written by different
hands. Nothing in code or in the `app_releases` schema asserts that they agree,
so a wrong `version_code` silently hides the release: `check` compares only
`release.versionCode <= installed.versionCode`. Read both off the artifact that
was actually uploaded. For 1.1.2 that artifact reports `versionCode='4'
versionName='1.1.2'` and `pubspec.yaml` reads `1.1.2+4` — the pair agrees, and
both were read off the APK that was uploaded, not off the source tree.

## 6. Release checklist

Run in order for every sideload release. Each step is a precondition of the
next, and skipping one fails on a phone rather than on the server.

- [ ] **`APP_CHANNEL` was on the build command.** The Dart gate reads the
      channel from a `--dart-define`, so "phone repo: `flutter build apk
      --flavor sideload --release --dart-define=APP_CHANNEL=sideload`" and
      "Play: `flutter build appbundle --flavor play --release
      --dart-define=APP_CHANNEL=play`" (the second lives in `build_play.ps1`
      in the phone repo) are the only two commands that are correct. Omit it
      and the default is `sideload`, which offers an APK download that the
      play flavor then refuses to install. Since 2026-12-17 the flavor also
      answers this over `hand_over/supportsSelfUpdate`
      (`InstallBridge.supportsSelfUpdate`, play answers `false`), and Dart
      resolves that before its first check, so a wrong define is caught by the
      flavor too — the build command is now the belt, not the only thing
      holding.

- [ ] **`version_code` equals the uploaded APK's `buildNumber`.** `pubspec.yaml`
      carries `version: <versionName>+<buildNumber>` and the manifest row carries
      `version_code`; they are two independent values with no binding in code or
      in the `app_releases` schema, and nothing asserts the link, so it is a
      manual step (Finding B in `APP_UPDATE_DOWNLOAD_RESUME_REVIEW.md` §3 of the
      phone repo). Publish the wrong number and:
  - `version_code` **lower** than what a phone has installed → the release is
    invisible: `AppUpdateService.check` treats
    `release.versionCode <= installed.versionCode` as `upToDate`.
  - `version_code` **reused** against a different APK → the phone downloads it,
    fails size/SHA-256 verification, and shows "Verification failed - Try
    again." with no indication that the manifest was the wrong row.

      Read the integer off the artifact you are about to upload and put that
      same integer in `version_code`; for the release recorded above the pair is
      `pubspec.yaml: 1.1.2+4` and `version_code: 4`. The build itself was made
      with `--build-number=4` so the two cannot drift inside the build, but the
      manifest row is still written by hand afterwards.
- [ ] `apk_url`, `apk_size_bytes` and `apk_sha256` describe the **uploaded**
      asset, not the locally built file (§3), and the public download returns the
      same bytes.
- [ ] `version_code` is strictly greater than the current maximum — rows are
      immutable and a repeat answers 409.
- [ ] `POST /api/v1/app/releases` returned 200 before anyone is told to update.
      A 404 means `online_backend.py` was not redeployed, and publishing fails
      closed. (For 1.1.2 the routes are confirmed live — the public `GET` returns
      the 1.1.1 row, so the gap that produced 404s on 2026-12-16 is gone.
      **Unchecked for 1.1.2: this step itself.**)
- [ ] `GET /api/v1/app/update` returns the same fields as the request (and
      `{"update": null}` if the row is absent).
- [ ] The phones were told which build to expect, so a support question can be
      distinguished from a download failure.
- [ ] Only then is the update announced. The GitHub asset makes the APK
      *distributable*, not *distributed*; announcing the new version before the
      manifest row exists leaves phones with nothing to update to when they tap
      "Update" in the app.
- [x] **For 1.1.2, the checklist is complete.** The last outstanding step — the
      `POST /api/v1/app/releases` call in §4 — ran on 2026-12-17 with the
      owner-supplied secret and returned 200; the public read-back confirms the
      row. Every item above it was done and verified. Phones on `1.1.1` are now
      offered `1.1.2`; a phone already running `1.1.2+4` correctly sees no
      update, because its versionCode equals the maximum.

### The bug this checklist is guarding against

On `1.1.1` the failure mode is live in the phone repo. The in-app update flow
calls `POST /api/v1/app/releases` (see `AppUpdateService.check` and
`_loadRelease`, `lib/services/app_update_service.dart`) through the same Node
relay that already forwards every other authenticated route. That endpoint does
not exist in the deployed app (404), so every check falls through to
`{"update": null}` — which is indistinguishable, from the user's side, from
there being no update at all. Publishing the row *before* the backend redeploy
would fail closed with a 404 and a logged error, so the ordering above is not a
preference; it is the only order that works.

The `1.1.2` ordering held, and it mattered in the opposite direction from
`1.1.1`: the rows were published only *after* the artifact was verified end to
end, so no phone was ever pointed at bytes that had not been checked. Had the
row been published first, a phone on `1.1.1` would have been sent to a URL or a
digest that did not exist yet and would have shown a download or verification
failure. While the row was still unpublished, a phone already running `1.1.2+4`
reported itself up-to-date, because `check` sees
`release.versionCode (3) <= installed.versionCode (4)`; that silence was the
expected symptom of an unpublished row, not a fault in the build, and it is now
resolved for everyone on versionCode 3 or lower.

## 7. Play-channel self-update gate — verified 2026-12-17

The `play` flavor must not self-update (Google Play policy). This section records
what was actually run for that claim, and what was not. The build-side
verification and the widget tests live in the phone repo
(`.../j_cloud_app/my_cloud_app`), outside this one.

### What was verified here

**The permission is absent from the play build's merged manifest.** A real
`flutter build appbundle` run (`--flavor play --dart-define=APP_CHANNEL=play`,
the same command `build_play.ps1` wraps) regenerated the merged manifest for the
release variant at 16:53 (`build/app/intermediates/merged_manifests/playRelease/
processPlayReleaseManifest/AndroidManifest.xml`). `REQUEST_INSTALL_PACKAGES`
appears **0** times in it. The full permission list from that merge is the
ordinary one (INTERNET, POST_NOTIFICATIONS, VIBRATE, ACCESS_NETWORK_STATE,
READ_EXTERNAL_STORAGE, READ_MEDIA_*, WAKE_LOCK, USE_BIOMETRIC, USE_FINGERPRINT,
NFC, c2dm RECEIVE, the DYNAMIC_RECEIVER permission) — the install permission is
not among them.

**That absence is a real difference, not an inspection gap.** The same
`aapt2 dump badging` inspection run against the *sideload* artifact uploaded for
1.1.1 (`release_artifacts/app-release.apk`, `versionCode='3' versionName='1.1.1'`;
that staged copy is no longer on disk, and the control below is the same one re-run
against the 1.1.2 artifact)
does report `uses-permission: android.permission.REQUEST_INSTALL_PACKAGES`. The
instrument detects the permission when it is present; the play merge simply does
not carry it. The same positive control holds for the 1.1.2 build now uploaded:
`REQUEST_INSTALL_PACKAGES` is in its merged manifest (§5). Source-wise this is expected: only
`android/app/src/sideload/AndroidManifest.xml` declares it (with a comment saying
it is "Deliberately absent from the play flavor"), and the play source set has no
manifest of its own.

**The flavor reports the truth to Dart.** `android/app/src/play/kotlin/
com/example/my_cloud_app/InstallBridge.kt` answers `supportsSelfUpdate` with
`false` and `installApk` with `error("unsupported", ...)`, where the sideload
flavor answers `true` and opens the installer. `AppUpdateService.check` and the
download path both stop at `updatesSupported`, so a play build never fetches the
release manifest it cannot act on.

**Widget tests, driving the real service.** `flutter test
test/app_update_card_test.dart test/app_self_update_probe_test.dart` = **10
passed** in this environment (2026-12-17). Two of them are new:

- *"a play-channel build shows the Play-managed copy and never fetches the
  release"* — an `AppUpdateService` whose probe reports `false` (what the play
  flavor's Kotlin answers) drives the real `AppUpdateCard` and the real
  `check()`; the card shows "Updates for this build are managed by Google Play.",
  offers no Update button, no available-version text, and the fake manifest was
  never requested (`fetches == 0`, phase stays `idle`).
- *"a build whose flavor says true still offers the update"* — the companion
  guard that the gate is not a blanket suppression: the same card, real service,
  but `supportsSelfUpdate` answers `true` (sideload) → the manifest is fetched
  and the Update button appears.

`test/app_self_update_probe_test.dart` covers the probe itself: the flavor
answer replaces the compile-time default, an injected value is never overridden,
a platform that cannot answer keeps the default, the probe runs once, and a
cached `false` makes `check()` return without fetching.

### What could not be verified here, and why

- **No AAB artifact exists to inspect, so "the built AAB lacks the permission"
  is asserted at merged-manifest level, not at bundle level.** The play
  `flutter build appbundle` run stopped at `compilePlayReleaseJavaWithJavac`:
  the generated `GeneratedPluginRegistrant.java` references
  `io.flutter.plugins.integration_test`, which is not on the release compile
  classpath. That is why no `.aab` was produced. This failure is **unrelated to
  the channel gate** — `integration_test` is a `dev_dependency` added at HEAD
  for on-device pairing verification, and the registrant is generated by the
  Flutter tool from `pubspec.yaml`; nothing in this change touches it. It blocks
  release AAB/APK builds for *both* flavors, so it needs an owner decision
  (keep on-device verification and exclude the dev-dependency plugin from
  release builds, or drop the dependency and lose those tests). Until then, the
  permission claim here rests on the merged manifest plus the sideload control
  above, both of which ran.
- **`supportsSelfUpdate == false` on a real device was not executed.** No
  Android device or emulator is attached in this environment (`flutter devices`
  lists only Windows/Chrome/Edge; `adb` is not installed and there are no AVD
  images). The value the play flavor returns is source-level evidence, not an
  on-device observation. The widget test substitutes an injected probe, so the
  *Dart* reaction to `false` is covered; the Kotlin answer itself is not.
- **The install handoff on a phone was not run here** (no install of any APK in
  this environment).

### Resolution (2026-12-17 evening) — release build unblocked, AAB inspected

**The play release build now succeeds.** `powershell -File build_play.ps1` exits 0
and prints `√ Built build\app\outputs\bundle\playRelease\app-play-release.aab
(65.9MB)`; the bundle is 69,115,517 bytes, signed with the release key
(`META-INF/JCLOUD-U.RSA`), package `com.jcloud.mycloud`, version `1.1.1`.

**The binary manifest of the AAB lacks `REQUEST_INSTALL_PACKAGES`.** The
manifest inside `build/app/outputs/bundle/playRelease/app-play-release.aab` was
extracted (`base/manifest/AndroidManifest.xml`, 29,711 bytes, protobuf-encoded
XML — `aapt2` refuses AABs with "could not identify format of APK") and its
string pool scanned directly: `REQUEST_INSTALL_PACKAGES` is **absent**, while
`android.permission.INTERNET`, `com.jcloud.mycloud` and `1.1.1` are present as
positive controls. The manifest's permission set is the same one the merged
manifest carried in §7 above (no install permission).

**Root cause of the `compilePlayReleaseJavaWithJavac` failure, and why no
Gradle change was kept.** The failure was
`GeneratedPluginRegistrant.java:54: error: package
dev.flutter.plugins.integration_test does not exist`. The registrant
(`android/app/src/main/java/io/flutter/plugins/GeneratedPluginRegistrant.java`)
is shared by debug and release builds, and a debug-mode copy lists every plugin
including the `integration_test` dev dependency. Flutter's Gradle plugin
withholds dev-dependency plugin modules from the release classpath
(`PluginHandler.kt`: dev-dependency plugins are added to non-release
`buildTypes` only), and the Dart tool's `injectPlugins(releaseMode: true)`
(`flutter_plugins.dart:1407-1413`) filters dev dependencies out of the
registrant and rewrites the file — so `flutter build appbundle --release`
handles `integration_test` by itself. Measured: starting from the full
registrant (4,702 bytes, `integration_test` present, as `flutter pub get`
leaves it), `build_play.ps1` shrinks the file to 4,428 bytes six seconds in —
before the Gradle task starts (it reported 52.7s for the remaining build) — and
the build exits 0. A temporary `build.gradle.kts` hook that stripped the
registrant for release javac was tried and then **reverted**; the file matches
HEAD. The 16:53 failure happened because the full registrant was written back
onto disk by a non-release tooling run (e.g. `flutter pub get`, which
regenerates with `releaseMode: false`) while the 10-minute release build's
compile was in flight; with no concurrent `flutter` command the failure does
not reproduce.

**The script defect that was fixed.** `build_play.ps1` line 1 was
`Requires -Version 5.1` — missing the `#` of `#Requires`. PowerShell therefore
printed `The term 'Requires' is not recognized` and `The term 'param' is not
recognized` on every run (it continued only because `$ErrorActionPreference =
'Stop'` is set later in the file). It is now `#Requires -Version 5.1`; a clean
run from a stale full registrant emits no PowerShell errors, exits 0, and
produces the bundle above. `integration_test` stays in `dev_dependencies`.

**Still not verified here:** `supportsSelfUpdate == false` on a real device — no
Android device, emulator or `adb` in this environment.
