# Tunnel E2E (Cloudflare Quick Tunnel) — design review and corrected plan

Recorded 2026-12-05. Status: **the design as written was rejected; the corrected design was
approved by the owner and implemented the same day. See §10 for the as-built notes and the
two implementation deviations.**

The brief was: implement body-only end-to-end encryption for the Cloudflare Quick Tunnel
path, reusing the existing relay cipher, and verify first that the design cannot break the
network, relay or architecture. This document is that verification. Every claim below was
re-read from the working tree; the anchors are file:line as of this tree.

---

## 0. Verdict

The cipher and the key-derivation idea are sound and match an existing, proven pattern in
this repository. The **integration** is not: six defects would either leak the key to the
adversary the feature is meant to defend against, silently remove subscription enforcement,
or corrupt responses. Two more would break the phone at runtime. They are listed with
evidence, then a corrected design is given that keeps the same wire format and touches far
less code.

| # | Defect | Severity | Breaks |
|---|---|---|---|
| B1 | Key delivered to the phone **through the tunnel** | Critical | The entire threat model |
| B2 | Swapping to `Depends(require_tunnel_e2e)` deletes entitlement checks | Critical | Authorization |
| B3 | Whole-body AEAD applied to multipart upload / streamed download | High | Large transfers, memory safety |
| B4 | Response rewrite copies the plaintext `Content-Length` | High | Every encrypted response |
| B5 | Silent downgrade when `X-JCloud-E2E` is stripped | High | The guarantee itself |
| B6 | Gating on `is_remote_cloudflare_request`, which also matches relay traffic | Medium | Relay fallback |
| B7 | The phone has no `_request`/`fetch` chokepoint to modify | Medium | Phone implementation as written |
| B8 | Storing derived key material in the database | Low | Key hygiene |
| B9 | Key fetch placed where the tunnel URL is not chosen | Low | Epoch sync |

---

## 1. What the design gets right

- **Wire format.** `relay_client.py:297-327` defines `u8 version | 12B nonce | ct+tag` and
  `relay_e2e.dart` implements the identical layout (class `RelayE2e`, same constants, same
  `decodeKey` 32-byte check). Reusing it is correct and needs no new format.
- **Derivation shape.** `_derive_relay_session_key` (`online_backend.py:7949-7958`) is
  HKDF-SHA256-via-HMAC over `SECRET_KEY` (`online_backend.py:70`, the JWT secret) with the
  session id as salt and an info label. The proposed tunnel derivation copies that shape
  exactly, including the single-block expand. It is the right precedent.
- **Split of request vs response handling.** Request decryption must mutate the `Request`
  FastAPI passes to dependencies; response rewriting is naturally middleware. That split is
  correct for a reason the brief did not state (see §2, B7 note).
- **Availability.** `cryptography` is already in the frozen bundle
  (`dist/JCloudServer/_internal/cryptography`) via `relay_client.py:48-49`, so this adds no
  packaging risk. `server.py` already imports `relay_client` lazily at `11112` and `12357`.

---

## 2. Defects, with evidence

### B1 (Critical) — the key is handed out over the channel it is supposed to protect

Design §1.4 adds `tunnel_e2e_key` to the laptop's device list, and §3.3 has the phone read it
from `GET /api/v1/devices`. On this architecture that response travels
**phone ← Cloudflare ← cloudflared ← laptop**, so the operator reads the key in plaintext on
first use and can decrypt every "encrypted" body afterwards. The feature would be
decorative.

Evidence that the two device lists are different endpoints:

- Laptop: `server.py:8308` `list_devices` returns a bare list of
  `{id, device_name, is_active, paired_at}` — **no `device_type`**, so §3.3's
  `device['device_type'] == 'laptop'` would never match here anyway.
- Online backend: `online_backend.py:4984` selects
  `id, device_id, device_name, device_type, local_ip, tunnel_url, status, last_seen`.
- The phone already calls the **online** list in `_fetchRemoteAddress`
  (`api_service.dart:1033`, `_onlineGet('/api/v1/devices')`) and reads `data['devices']`.

The correct channel therefore already exists and is already used. The relay feature solves
the same problem the same way: the key is minted by the backend and both roles receive it
**from the backend** (`online_backend.py:8106`), never through the relay that is being
protected.

**Fix:** the key is returned only by the online backend (`register_device`,
`list_devices`). `server.py`'s `/api/v1/devices` never carries it and stays out of scope.

### B2 (Critical) — the dependency swap removes subscription enforcement

Design §2.6 says to change `Depends(require_auth)` to `Depends(require_tunnel_e2e)` on the
listed endpoints, and §2.4 defines `require_tunnel_e2e` with `Depends(require_auth)`. That
is not the dependency those endpoints use:

| Endpoint | Line | Real dependency |
|---|---|---|
| `GET /api/v1/files/browse` | `server.py:8673` | `require_subscription_access` |
| `GET /api/v1/files/download` | `9023` | `require_subscription_access` |
| `POST /api/v1/files/upload` | `9324` | `require_subscription_access` |
| `POST /api/v1/files/rename` | `9626` | `require_subscription_access` |
| `DELETE /api/v1/files/delete` | `9731` | `require_subscription_access` |
| `POST /api/v1/files/copy` | `9988` | `require_subscription_access` |
| `POST /api/v1/files/move` | `10087` | `require_subscription_access` |
| `POST /api/v1/folders/allow` | `8407` | `require_auth` |

`require_subscription_access` (`server.py:5213`) is not a thin wrapper: it enforces

- Premium for **remote** access with a forced, fail-closed online check
  (`server.py:5238-5260`), and
- an active Basic/Premium plan for file access (`5264-5280`).

Replacing it with a dependency that only chains `require_auth` would drop both gates on
exactly the path (remote tunnel) where they exist. That is a security regression, not a
refactor.

**Fix:** authentication dependencies are **not touched at all**. E2E body handling is an
additive dependency declared *alongside* the existing auth dependency.

### B3 (High) — upload, download and preview cannot use whole-body AEAD

`AESGCM.encrypt` needs the whole plaintext in memory. The endpoints the brief marks as E2E
do not have a whole body:

- `POST /api/v1/files/upload` takes `file: UploadFile = File(...)`
  (`server.py:9324-9329`); the phone sends `http.MultipartRequest`
  (`api_service.dart:4199`). §3.4 would `jsonEncode` that body — malformed by construction.
- `GET /api/v1/files/download` returns `FileResponse(..., application/octet-stream)`
  (`server.py:9071-9075`).
- Preview streams byte ranges (`server.py:9080+`).

Encrypting any of these means buffering the entire file on the phone *and* on the laptop.
That is the memory-exhaustion vector `UploadSizeLimitMiddleware` (`server.py:807-831`, the
F-2 fix) was added to prevent: it rejects on `Content-Length` *before the body is read*.

**Fix:** v1 covers JSON request/response endpoints only. Upload/download/preview keep their
current transport (TLS to Cloudflare) and are a separate streaming design if wanted later.

### B4 (High) — the response rewrite sends the wrong `Content-Length`

Design §2.5 rebuilds the response with
`headers=dict(response.headers) | {"X-JCloud-E2E": "v1"}`. That dict still contains the
**plaintext** `content-length`. Starlette's `Response.init_headers` only sets a length when
one is absent, so the encrypted body would be sent with the plaintext length — truncation or
a hung read on every encrypted response.

**Fix:** strip `content-length`, `content-encoding` and `transfer-encoding` before building
the encrypted response, and set `Cache-Control: no-store`.

### B5 (High) — no downgrade protection

The laptop encrypts only when the request carries `X-JCloud-E2E` (§2.5), and the phone
decrypts only when the response marks it, otherwise returning the raw body (§3.4). An
entity able to modify tunnel traffic — the stated adversary — can strip the request header,
receive plaintext JSON, and forward it; the phone accepts it. Confidentiality holds only if
the phone *refuses* plaintext, which the design does not do.

**Fix:** for E2E paths, the phone treats a missing marker as a hard failure, and the laptop
rejects plaintext for paths in an explicit `TUNNEL_E2E_REQUIRED` set. The set starts empty
and is filled only after the phone version that sends the marker has shipped.

### B6 (Medium) — `is_remote_cloudflare_request` is true for relay traffic too

`server.py:2413` includes `X-JCloud-Relay` in the remote test, and the relay bridge injects
that marker after the request line (`relay_client.py:18-21`). Gating decryption on this
function would demand HTTP E2E on relay requests, which the phone (gating on
`trycloudflare.com`) would not provide.

**Fix:** trigger on the explicit `X-JCloud-E2E: v1` header and exclude
`X-JCloud-Relay`, never on `is_remote_cloudflare_request`.

### B7 (Medium) — there is no phone-side `_request` method to modify

`api_service.dart` is 8,067 lines; `_pooled` (`HttpPool.client`) is used at 40+ sites, each
building its own request. §3.4's `_requestWithE2E` has nothing to attach to.

A client-level interceptor in `HttpPool` is the only true chokepoint, but the same pooled
client serves the **online backend** (`_onlineGet`, `api_service.dart:3387`), and
`/api/v1/devices` exists on both authorities. A path-based interceptor would encrypt the
very call that fetches the key. Any interceptor must be **host-scoped to the laptop base
URL**.

**Fix:** a small `_tunnelE2eSend` helper used explicitly by the ~12 E2E call sites, refusing
to run unless the request host equals `_baseUrl`'s host. No global interception.

### B8 (Low) — the derived key should not be stored

`online_backend.py:7940-7946` states the relay precedent plainly: "The key is DERIVED,
never stored … No schema change, no migration." Storing `tunnel_e2e_key` adds key material
at rest for no functional gain.

**Fix:** the migration adds `tunnel_e2e_epoch` only; the key is derived on every read.

### B9 (Low) — the key fetch is planned where the tunnel URL is not chosen

§3.3 puts `refreshTunnelE2EKey()` after `fetchSubscriptionStatus`. The tunnel URL is chosen
in `_fetchRemoteAddress` (`api_service.dart:1024-1097`), which tries the **relay first** and
returns early (`1079-1086`), falling back to `tunnel_url` only at `1090-1096`. Putting the
fetch elsewhere means it is skipped whenever the relay works and stale when it later fails.

**Fix:** capture key + epoch in the same response that supplies the tunnel URL, in that
fallback branch; clear them on the relay branch.

### Additional correction: the Dart golden-vector test already exists

`my_cloud_app/test/relay_e2e_cipher_test.dart` exists (4,206 bytes, 2025-10-31). §4.2 says
"create" it; that would produce a duplicate. It should be extended (or left alone) and the
Python side extended with tunnel vectors.

---

## 3. Corrected design

Same wire format (`relay_client.e2e_encrypt` / `e2e_decrypt`), same derivation shape, no
auth changes, no new crypto code.

### 3.1 Online backend (`online_backend.py`)

1. Next to `_derive_relay_session_key` (`:7949`), add
   `_TUNNEL_KEY_INFO = b"jcloud-tunnel-e2e-traffic-key-v1"` and
   `_derive_tunnel_e2e_key(device_id: str, epoch: int) -> str`, identical construction
   (salt `tunnel_{device_id}_{epoch}`), returning base64 of 32 bytes.
2. **Migration `0018_tunnel_e2e_epoch.py`** (owner-applied, **not applied here**):
   ```sql
   ALTER TABLE devices ADD COLUMN IF NOT EXISTS tunnel_e2e_epoch INTEGER NOT NULL DEFAULT 0;
   ```
   Downgrade drops the column. Head moves 0017 → 0018, so
   `verify_bundle_vs_head.py` will report a mismatch until the owner applies it.
3. `register_device` (`:4695`): for `device_type == 'laptop'`, set
   `tunnel_e2e_epoch = COALESCE(tunnel_e2e_epoch, 0) + 1` inside the existing upsert;
   extend the current return (`:4910-4914`) with `"tunnel_e2e_key"` (derived) and
   `"tunnel_e2e_epoch"`. Phone rows get `null` / `0`. Additive, so old laptops are
   unaffected.
4. `list_devices` (`:4984`): select `tunnel_e2e_epoch` and add the derived key for laptop
   rows. This is the phone's key source (B1).
5. No other endpoint changes.

### 3.2 Laptop (`server.py`)

1. **Reuse, don't duplicate**: `from relay_client import e2e_encrypt, e2e_decrypt` lazily
   inside the two helpers (relay_client is already bundled and already imported lazily at
   `11112`, `12357`). This makes wire-format identity structural, not a convention.
2. Module state: `_tunnel_e2e_key: bytes | None`, `_tunnel_e2e_epoch: int`,
   `_tunnel_e2e_lock: threading.Lock`.
3. `register_with_online_backend` (`:6104`), in the `res.status_code == 200` branch
   (`:6146`): parse `tunnel_e2e_key` / `tunnel_e2e_epoch`, store under the lock, log only the
   epoch. A missing key is logged and leaves the previous key intact.
4. **Request decryption — dependency, additive**: `tunnel_e2e_body(request: Request) -> None`
   reads the body only when `X-JCloud-E2E: v1` is present and `X-JCloud-Relay` is absent,
   decrypts, and assigns `request._body` (same `Request` instance FastAPI passes to
   dependencies; no header rewriting is needed — Starlette's `body()` ignores
   `Content-Length`). Tamper → 400 with `X-JCloud-Error: tunnel_e2e_decrypt_failed`; no key
   → 503. It is declared **alongside** the existing auth dependency on JSON-body endpoints,
   never instead of it (B2).
5. **Response encryption — middleware**: `@app.middleware("http")`, outer of
   `UploadSizeLimitMiddleware`, encrypting only when the request carried the marker and the
   response media type is `application/json`; strips `content-length` / `content-encoding` /
   `transfer-encoding`, sets `X-JCloud-E2E: v1` and `Cache-Control: no-store` (B4).
6. `_TUNNEL_E2E_REQUIRED: set[str]` (path → enforced), empty at first (B5). The dependency
   answers 403 `tunnel_e2e_required` for a listed path without the marker.

**Endpoints in v1 (JSON only):** `files/browse`, `files/rename`, `files/delete`,
`files/copy`, `files/move`, `folders/allow`, `folders/allowed`,
`folders/allowed/{id}`, `exports` (POST/GET), `exports/{id}`,
`exports/{id}/cancel`, `system/info`, `storage`, `system/restart`.

**Explicitly excluded:** `files/upload`, `files/download`, `files/preview` (B3);
`devices` (B1 — no key there); `system/status`, `system/tunnel-url`, `system/pair/*`,
`auth/local-renewal` (as the brief already said).

### 3.3 Phone (`my_cloud_app`)

1. `api_service.dart`: `Uint8List? _tunnelE2EKey; int _tunnelE2EEpoch = 0;`
2. In `_fetchRemoteAddress`: clear both on the relay branch; in the tunnel fallback, read
   `tunnel_e2e_key` / `tunnel_e2e_epoch` from the same device row that supplies `tunnel_url`
   (B9), via `RelayE2e.decodeKey`.
3. `_tunnelE2eSend(method, path, jsonBody)` helper: refuses unless the URI host equals the
   laptop base-URL host (B7); sends `X-JCloud-E2E: v1` and the ciphertext; on an E2E path
   **requires** `x-jcloud-e2e: v1` on the response and throws otherwise (B5); decrypts.
4. Epoch handling: on 400 `tunnel_e2e_decrypt_failed`, re-fetch the device list once,
   replace the key, retry once; a second failure surfaces to the caller.
5. `relay_e2e.dart`: **no changes** (as the brief required).

---

## 4. Why this does not weaken security

- Authentication and entitlement dependencies are untouched (B2), so the remote Premium
  gate and the active-plan gate keep running exactly as today.
- The key never crosses the tunnel (B1); it is delivered on the account-authenticated
  online-backend channel that already carries relay keys, and the laptop receives it on its
  own direct connection.
- Failure modes are closed: missing key → 503, tampered body → 400, missing response marker
  on an E2E path → client-side error, not plaintext.
- No key material at rest (B8).
- Relay, pairing, local-renewal, health/status/tunnel-url endpoints and the relay's mux E2E
  are untouched (B6).

## 5. Rejected alternatives

- **Derive from the pairing secret (no distribution at all).** Stronger in principle, but
  the pairing secret's lifecycle and storage are a separate contract
  (`PAIRING_COMPATIBILITY_ROLLOUT.md`, `laptop_trust.dart`); changing it is a larger design
  than this feature and would touch the pairing flow the brief forbids.
- **Symmetric key per request from the backend.** Adds a round trip to every request and a
  new backend dependency on the hot path.
- **Encrypt upload/download as whole bodies.** Rejected on B3 (memory, multipart, ranges).
- **TLS pinning instead of E2E.** Cloudflare terminates TLS, so pinning cannot help; it is
  already used for the LAN/8443 path.

## 6. Risk register (corrected)

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Cloudflare still sees the bearer token | Certain | Medium | By design (Option 7C); separate future step |
| Epoch rotation on tunnel restart | Medium | Low | Phone fetches key with the URL; one retry on decrypt failure |
| Laptop restart window with no key | Medium | Low | Fail closed 503; phone retries after re-fetch |
| Old phone build vs enforced path | Medium | Medium | `_TUNNEL_E2E_REQUIRED` starts empty; filled only after rollout |
| Migration not applied | Certain | Blocks deploy | Named as 0018; owner applies before backend deploy |

## 7. Verification plan

Runnable in this environment (no DB, no network, no FastAPI startup, per AGENTS.md §1.7):

- Extend `test_relay_e2e_cipher.py` with tunnel vectors proving `e2e_encrypt`/`e2e_decrypt`
  produce byte-identical output for the same key+nonce+plaintext (i.e. that the tunnel path
  is literally the relay format).
- New `test_tunnel_e2e.py` with Starlette `TestClient`: encrypted JSON body decrypts and the
  endpoint sees it; tampered ciphertext → 400; missing key → 503; response carries
  `X-JCloud-E2E` and a correct `Content-Length`; a relay-marked request is never decrypted;
  a required path without the marker → 403.
- `python -m py_compile server.py online_backend.py`.
- Existing suites that must stay green: `test_relay_e2e_cipher`, `test_trial_entitlement`,
  `test_pairing_identity`.

Cannot be run here, and will be recorded as such:

- `flutter test` (Dart parity) — no Flutter toolchain assumption made.
- Any PostgreSQL-backed registration/list path (no database).
- The migration (owner-applied; not applied here).
- End-to-end through a real Quick Tunnel and the deployed backend.

## 8. Rollout order (unchanged, but now safe)

1. Owner applies migration 0018.
2. Deploy `online_backend.py`; verify `register_device` and `list_devices` return the key
   and epoch for a laptop row.
3. Deploy `server.py`; encrypted requests are accepted, plaintext still passes (required
   set empty).
4. Ship the phone build.
5. Add paths to `_TUNNEL_E2E_REQUIRED` one at a time, starting with `files/browse` and
   `system/info`.

## 9. Approval gate

AGENTS.md §2 required the owner's go-ahead on this corrected design before implementation.
The owner approved it on 2026-12-05; §10 records what landed.

---

## 10. As built (2026-12-05)

### 10.1 What landed

| Area | Change |
|---|---|
| `online_backend.py` | `_TUNNEL_KEY_INFO` + `_derive_tunnel_e2e_key` after the relay derivation; `register_device` bumps `tunnel_e2e_epoch` inside the registration transaction and returns `tunnel_e2e_key`/`tunnel_e2e_epoch`; `list_devices` selects the epoch and returns the derived key for laptop rows only |
| `migrations/versions/0018_tunnel_e2e_epoch.py` | adds `devices.tunnel_e2e_epoch INTEGER NOT NULL DEFAULT 0`, guard + RLS re-assert, downgrade drops it. **Not applied here.** |
| `server.py` | `TunnelE2EMiddleware` (plain ASGI) + key state + `set_tunnel_e2e_key`; `register_with_online_backend` stores the key from the 200 response; `_TUNNEL_E2E_REQUIRED` is empty |
| `api_service.dart` | key/epoch/host state; capture in `_fetchRemoteAddress`; `_refreshTunnelE2eKey()`; host-scoped `_TunnelE2eClient` behind the existing `_pooled` getter |
| `test_tunnel_e2e.py` | 12 tests: KDF and middleware |
| `test/tunnel_e2e_client_test.dart` | 5 tests: round trip, authority scoping, multipart pass-through, downgrade refusal, error pass-through |

### 10.2 Deviations from §3.2, and why

1. **Request decryption is a plain-ASGI middleware, not a per-endpoint dependency.**
   `BaseHTTPMiddleware` cannot replay a rewritten body (the router builds its own `Request`),
   and a dependency would mean editing ~15 endpoint signatures that use three different
   auth dependencies — precisely the surface B2 warned about. The middleware sits in front
   of routing, rewrites `receive`, and leaves `require_auth`,
   `require_subscription_access` and `require_premium_access` completely untouched. The
   security properties in §4 are unchanged: the same paths, the same fail-closed
   behaviour, no auth gate bypassed.
2. **The phone integrates at the pooled client, not at each call site.** There is no
   `_request` to modify (B7), so `_TunnelE2eClient` wraps `HttpPool.client` and scopes every
   decision to `request.url.host == _tunnelE2eHost`. It refuses any non-`http.Request`
   (multipart upload) and any other authority, so the online-backend key fetch can never be
   encrypted. The epoch retry lives there too: one retry, only on 400 with
   `X-JCloud-Error: tunnel_e2e_decrypt_failed` and a changed key.

### 10.3 Verification actually run

- `python -m unittest test_tunnel_e2e test_relay_e2e_cipher test_trial_entitlement test_pairing_identity`
  — **74 tests, OK**.
- `dart analyze lib/services/api_service.dart test/tunnel_e2e_client_test.dart` — no issues.
- `flutter test test/tunnel_e2e_client_test.dart test/relay_e2e_cipher_test.dart` —
  **14 tests, all passed**.
- `python -m py_compile server.py online_backend.py migrations/versions/0018_tunnel_e2e_epoch.py`
  — OK.

### 10.4 Not done here, and why

- Migration 0018 is **not applied** (owner-applied by rule). The backend code that reads
  the column must not be deployed before it is.
- The backend is **not deployed**.
- The laptop build was **not rebuilt**; `dist/JCloudServer` and `JCloudServer-Setup.exe`
  (and the pins in `.tooling/install_build.py`) now describe `server.py` *before* this
  change. Rebuilding is a separate authorized step.
- No real Quick Tunnel end-to-end run, and no PostgreSQL-backed registration/list run.
- `_TUNNEL_E2E_REQUIRED` is still empty; enforcement begins only after the phone build
  ships (rollout step 5).
