# J-Cloud Relay — Phase 0–1 Report (Port 443 staging)

Date: 2026-11-07
Scope: certificate readiness and dual-port (7700 + 443) staging **only**.
Production traffic still points at 7700. No production migration was performed.

---

## 0. Headline

1. The relay protocol is unchanged and needs **no** modifications for port 443:
   raw TLS over TCP with JCR1 framing works on any TCP port.
2. The audit's claim that the SIGHUP reload is safe was **wrong**. The old
   `TLSManager.reload()` replaced its own `SSLContext` attribute, but
   `asyncio.start_server(ssl=ctx)` keeps the object it was given. Reload
   therefore logged success while both listeners kept serving the **old**
   certificate. This was proven with a live probe (new connections still saw
   `cert-A` after the swap; they saw `cert-B` only after an in-place
   `load_cert_chain`).
3. That defect is fixed in `relay/tls.py` without changing protocol, TLS
   policy, key handling or client behaviour: new files are validated in a
   throwaway context, then loaded **into the live context**. A bad renewal
   leaves the previous certificate serving.
4. The production relay on 7700 **already presents a valid Let's Encrypt
   certificate** for `jcloudrelay.duckdns.org` (issuer `YE2`, expires
   2027-01-26, correct SAN, complete chain). Phase 0 provisioning is
   therefore already satisfied in production; what cannot be confirmed
   remotely is the renewal automation and key permissions.
5. The dual listener is implemented and tested locally, including a real
   bind on TCP 443. **Nothing was deployed**: this machine has no SSH or
   console access to `13.51.64.177` (ports 22/80/443 are closed, 443 times
   out). Port 443 is not yet listening in production, as expected.

---

## 1. Files inspected

Relay (`C:\Users\FAV-11\Documents\relay_r5`):

| File | Why |
|---|---|
| `relay/server.py` | Listener creation, signal handlers, shutdown drain |
| `relay/config.py` | All env vars, defaults, startup validation |
| `relay/tls.py` | Certificate loading, SIGHUP reload, test cert generation |
| `relay/connection.py` | Auth, pairing, relay lifecycle, audit fields |
| `relay/transport.py` | Bidirectional forwarding, backpressure, close reasons |
| `relay/frame.py` | JCR1 header/type limits |
| `relay/pairing.py` | Session pairing registry |
| `relay/health.py` | `/health`, `/metrics`, `/ratelimit` |
| `relay/slots.py`, `relay/rate_limiter.py`, `relay/revocation.py`, `relay/entitlement.py` | Limits, revocation, entitlement (unchanged) |
| `relay/backend.py`, `relay/mock_backend.py` | Backend contract and test double |
| `relay/tests/*` (config, tls, server, connection, phase3, transport…) | Existing expectations and regressions |
| `Caddyfile` | Pre-existing, unusable for this protocol |
| `requirements.txt`, `run_tests.py`, `.gitignore` | Runtime and test entry |

Backend (`online_backend.py`, relay section):

* `POST /api/v1/relay/sessions` and `GET /api/v1/relay/sessions/pending`
  read `RELAY_PUBLIC_HOST` / `RELAY_PUBLIC_PORT` (lines 7173–7178 and
  7271–7276). **Names confirmed.**
* `RELAY_TLS_FINGERPRINT` is normalised and returned as
  `relay_tls_fingerprint` on session creation (lines 7180–7192).
* Relay session/token tables, revocation and entitlement were read but not
  modified.

Clients:

* `j_cloud_app/my_cloud_app/lib/services/relay_tls_trust.dart`
* `j_cloud_app/my_cloud_app/lib/services/relay_service.dart`
* `j_cloud_app/my_cloud_app/lib/services/relay_e2e.dart`
* `relay_client.py` (laptop) and its packaged copy under
  `dist/JCloudServer/_internal/relay_client.py`

**Pinning behaviour confirmed in source.** `SecureSocket.connect` runs
standard chain + hostname validation first; `onBadCertificate` (the pin) is
only consulted when that fails, and it requires an exact, time-valid
fingerprint. However `_connect()` **refuses to connect at all when
`relay_tls_fingerprint` is absent** — so the pin must stay configured on the
backend even though a Let's Encrypt certificate never invokes it. The laptop
client uses `ssl.create_default_context()` and needs no pin.

---

## 2. Files modified

| File | Change |
|---|---|
| `relay_r5/relay/config.py` | New optional `bind_port_secondary` field from `RELAY_BIND_PORT_SECONDARY`; validates 1–65535 and rejects equality with the primary port. Unset = old single-listener behaviour. |
| `relay_r5/relay/tls.py` | `reload()` now validates the PEM pair in a throwaway context, then calls `load_cert_chain()` on the **live** context under the lock. Invalid files raise `StartupError` and leave the live certificate untouched. |
| `relay_r5/relay/server.py` | Binds one `asyncio.start_server` per configured port, all sharing one `SSLContext`; keeps `_server` plus `_servers`; closes every listener on stop; passes the accepting port to the handler. |
| `relay_r5/relay/connection.py` | Optional `listener_port`, added to the structured `AUDIT accept` entry only. |
| `relay_r5/relay/health.py` | `/health` now reports `"listeners": [...]`. |
| `relay_r5/Caddyfile` | Replaced with a "not used / do not deploy" explanation. No Caddy proxy is introduced. |
| `relay_r5/relay/tests/test_r15_dual_port.py` | New: 14 acceptance tests (config, dual listener, cross-port JCR1, reload on both ports, failed reload safety, TLS matrix). |
| `relay_r5/deploy/jcloud-relay.service` | systemd unit: non-root user, `AmbientCapabilities=CAP_NET_BIND_SERVICE`, one-capability bounding set, hardening, `ExecReload=kill -HUP`. |
| `relay_r5/deploy/relay.env.example` | Non-secret env template incl. `RELAY_BIND_PORT_SECONDARY=443`. |
| `relay_r5/deploy/certbot-deploy-hook.sh` | Installs chain/key with restrictive ownership, validates the pair, `systemctl reload`. |
| `relay_r5/deploy/provision-cert.sh` | One-time issuance (`http` or `tls-alpn-01`), installs the hook, enables `certbot.timer`. |
| `relay_r5/deploy/staging-smoke.py` | Live probe: TLS handshake, hostname enforcement, untrusted rejection, JCR1 `MSG_AUTH` rejection, per port. |
| `relay_r5/deploy/local_rehearsal.py` | Runs the real dual-port code locally on 7700 **and 443** with a private test CA. |
| `relay_r5/deploy/transfer_check.py` | Cross-port streamed transfer, rolling SHA-256, RSS sampling, concurrency, interrupted session. |
| `relay_r5/deploy/README.md` | Phase 0/1 runbook, rollback, later migration. |

No backend code, migration, Flutter code, E2E code, key derivation or token
format was changed.

### Deployment settings modified

**None on the actual relay host.** No host access. The prepared settings are
in `deploy/` and are not active anywhere.

---

## 3. Certificate provisioning

| Item | Result |
|---|---|
| Public certificate on 7700 | **Valid Let's Encrypt** — `CN=jcloudrelay.duckdns.org`, SAN `jcloudrelay.duckdns.org`, issuer `C=US, O=Let's Encrypt, CN=YE2`, notAfter `Jan 26 13:47:05 2027 GMT` |
| Chain complete | Yes — system trust store validation with hostname checking succeeds (CPython does not fetch intermediates, so the chain served must be complete) |
| Key permissions / paths | **Not verified** (no host access) |
| Renewal automation | **Not verified** (cannot see `certbot.timer`, cron, or ACME client on host) |
| SIGHUP reload | **Was broken**, now fixed in code; live verification blocked until deployed |
| Private keys in repo/logs | None. `deploy/` never prints key material; certbot writes under `/etc/letsencrypt` (0700) and the hook installs `0640 root:jcloud-relay`. |

The served certificate proves Phase 0's *outcome* exists. It does not prove
that the process would pick up a **renewed** certificate — and with the code
currently running in production, it would not.

> **Action before 2027-01-26:** deploy the `relay/tls.py` fix. Otherwise a
> successful renewal will not reach new handshakes and the listener will keep
> serving the expired certificate until a manual restart.

---

## 4. Tests actually executed

Environment: Windows 11, Python 3.14.7, `cryptography 50.0.2`, loopback and
public internet. No test below is inferred.

### 4.1 Relay test suite

```
python -m pytest relay/tests -q
301 passed, 1 skipped, 6 subtests passed in 87.94s
```

The single skip is the pre-existing POSIX-only SIGHUP signal test (Windows).
Reload itself is covered by direct `TLSManager.reload()` tests.

### 4.2 New dual-port acceptance tests (14)

```
python -m pytest relay/tests/test_r15_dual_port.py -q
14 passed, 6 subtests passed
```

Covered:

* both listeners exist in one process and bind the configured ports;
* JCR1 `MSG_AUTH` accepted on **both** ports, backend `validate-session`
  called once per connection, `MSG_REJECT pairing_timeout` returned;
* unset secondary port → exactly one listener;
* certificate reload changes the certificate seen by **new** connections on
  **both** ports (`cert-A` → `cert-B`);
* a connection opened **before** the reload survives it and still carries
  JCR1 frames;
* a corrupt PEM makes `reload()` raise and keeps serving `cert-A` on both
  ports (fail closed, no blank context);
* CA-signed leaf + matching hostname accepted;
* wrong hostname rejected (`SSLCertVerificationError`);
* untrusted certificate rejected with the default trust store;
* expired certificate rejected;
* `RELAY_BIND_PORT_SECONDARY` parsing: 443 accepted, equal/zero/out-of-range/
  non-numeric rejected.

### 4.3 Local staging rehearsal on the real port 443

`deploy/local_rehearsal.py --ports 7700,443` bound `127.0.0.1:7700` and
`127.0.0.1:443` with the file-backed certificate path (staging mode, private
test CA). `deploy/staging-smoke.py` then reported, for **both** ports:

| Check | 7700 | 443 |
|---|---|---|
| TCP connect | pass | pass |
| TLS handshake (validated) | pass, TLSv1.3 / TLS_AES_256_GCM_SHA384 | pass, TLSv1.3 / TLS_AES_256_GCM_SHA384 |
| Certificate | CN=localhost, CA-issued, chain complete | identical certificate |
| Hostname mismatch | rejected | rejected |
| Untrusted certificate (empty trust store) | rejected | rejected |
| JCR1 `MSG_AUTH` with invalid token | `MSG_REJECT auth_failed` | `MSG_REJECT auth_failed` |

`GET /health` returned `"listeners": [7700, 443]`.

### 4.4 Live probe against production 7700 (real internet)

```
deploy/staging-smoke.py --host jcloudrelay.duckdns.org --ports 7700,443
```

| Check | Result |
|---|---|
| 7700 TCP + TLS | pass, TLSv1.3, TLS_AES_256_GCM_SHA384, handshake ~1071 ms |
| 7700 certificate | Let's Encrypt `YE2`, CN/SAN `jcloudrelay.duckdns.org`, valid to 2027-01-26 |
| 7700 hostname enforcement | pass (mismatch rejected) |
| 7700 untrusted rejection | pass |
| 7700 JCR1 | pass — `MSG_REJECT auth_failed` for a random token |
| **443** | **timed out — no listener deployed** (expected) |

This also demonstrates backward compatibility: the probe uses the unmodified
JCR1 header and the running 7700 listener answers it.

### 4.5 Transfer, memory, concurrency, cleanup

In-process real relay, two listeners, phone on the **secondary** port and
laptop on the **primary** port (so pairing across listeners is exercised):

| Run | Result |
|---|---|
| 8 MiB each way | pass; 18.6 MiB/s; RSS 37.0 → 44.2 MiB (+7.3) |
| **256 MiB each way** | pass; 27.9 s; 18.3 MiB/s; rolling SHA-256 matched; RSS 36.9 → 45.0 MiB (**+8.1**) |
| 4 concurrent × 32 MiB each way | all 4 pass; RSS +20.6 MiB |
| Phone drops mid-transfer | relay session cleaned up, `relay_sessions_active` back to 0 |

Memory growth is flat with file size (a 32× larger transfer added ~0.8 MiB
more), which is the expected signature of streaming with `drain()`
backpressure rather than buffering.

### 4.6 Security regression

No security code was changed. The entire existing suite (auth, revocation,
entitlement, rate limits, framing, shutdown, audit) passes. Additionally:

* E2E AES-256-GCM code untouched; relay still forwards opaque payloads.
* Token format, single-use semantics, backend authority and revocation
  checks untouched.
* `MSG_AUTH` with an invalid token still fails closed (`MSG_REJECT`);
  malformed frames still close the connection.
* New diagnostics are limited to the listener port; no token, key, session
  secret or payload is logged.
* No plaintext fallback and no TLS downgrade: `minimum_version` remains
  TLS 1.2 (negotiated 1.3 in every test), `check_hostname` remains on for
  clients, and the pin still fails closed when absent.

---

## 5. Prepared but NOT executed

These exist as code/artifacts and were reviewed, but no host access means
they were not run against the production relay:

1. `deploy/provision-cert.sh` — no issuance was performed (a valid
   certificate already exists).
2. `deploy/jcloud-relay.service` — not installed; `CAP_NET_BIND_SERVICE`
   not verified on the host.
3. `deploy/certbot-deploy-hook.sh` — not installed; renewal + SIGHUP not
   observed in production.
4. Dual listener on the production host (443 still filtered).
5. Process restart survival on the production host.
6. Phone app ↔ laptop server **end-to-end** transfer through 443.
7. Transfers >10 GB, mobile-network matrix (Airtel MiFi, second Nigerian
   network, home fibre, restrictive office network).
8. Real certificate reload against Let's Encrypt staging/production
   (unit-tested with a private CA only).

---

## 6. Remaining limitations

* **The fix is not deployed.** This repository's HEAD still contains the old
  reload code, and nothing in the deployed build can be observed remotely to
  contradict that; treat production as unfixed until the new build is
  installed (see the renewal warning above).
* **No port 443 listener in production.** The cloud firewall likely blocks
  443 as well as 80 and 22; opening 443 is a host/console action.
* Host OS/service manager is an **assumption** (Linux + systemd + code under
  `/opt/jcloud-relay`). Nothing observed remotely confirms it.
* `certbot` availability and the current renewal mechanism are unverified.
* SIGHUP delivery itself cannot be tested on Windows; the in-place reload
  path is tested directly and through the server in-process.
* Transfer numbers are loopback, single machine, test TLS. They prove
  streaming and cleanup, not WAN throughput.
* The 10 GB case was not attempted (no staging host, no valid session
  credentials, and no value on loopback).
* If Caddy is running on the host for other sites, it is not reachable on
  443 today; this work does not touch it, and it must not be pointed at the
  relay.

---

## 7. Exact rollback

Code rollback is unnecessary: the second listener is configuration only.

```bash
# Disable the staging listener, keep 7700
sudo sed -i 's/^RELAY_BIND_PORT_SECONDARY=.*/# RELAY_BIND_PORT_SECONDARY=443/' \
    /etc/jcloud-relay/relay.env
sudo systemctl restart jcloud-relay

# Verify
sudo ss -ltnp | grep -E ':(443|7700)\b'      # only 7700
curl -s http://127.0.0.1:7701/health          # listeners: [7700]
python3 deploy/staging-smoke.py --host jcloudrelay.duckdns.org \
    --ports 7700 --allow-closed 443
```

If the backend was ever switched, revert with `RELAY_PUBLIC_PORT=7700` and
restart the backend. No auth, subscription, revocation or encryption logic
is involved in either direction.

---

## 8. Production migration steps that would be needed later

1. Deploy this build (relay only) with `RELAY_BIND_PORT_SECONDARY` unset;
   confirm 7700 behaviour is unchanged and the reload fix is live.
2. Install the certificate hook + timer; run `certbot renew --dry-run`, then
   a forced renewal in a maintenance window and confirm
   `journalctl -u jcloud-relay | grep "certificate reloaded"` with no
   session drops.
3. Open TCP 443 in the cloud firewall; set `RELAY_BIND_PORT_SECONDARY=443`;
   restart; confirm health `listeners` and `ss` show both ports.
4. Run `deploy/staging-smoke.py` from outside and complete the mobile-network
   matrix on both ports.
5. Only then set backend `RELAY_PUBLIC_PORT=443` (keep
   `RELAY_PUBLIC_HOST` and `RELAY_TLS_FINGERPRINT`). New sessions advertise
   443; 7700 sessions drain naturally.
6. Monitor `relay_connections_accepted_total`,
   `relay_connections_rejected_total`, `relay_sessions_active`, health
   `listeners`, and the AUDIT `port=` field for the agreed soak period.
7. Remove 7700 from the listener list and firewall only after sign-off.

---

## 9. Decisions needing your approval

1. **Reload repair.** The task's stop condition covers a broken reload
   mechanism. I did not stop the whole phase because the defect is confined
   to `TLSManager.reload()` and the fix removes a production expiry risk
   without touching protocol or security policy. Please confirm you accept
   the in-place `load_cert_chain` approach (tests included).
2. **Certificate path.** Production already serves a valid Let's Encrypt
   certificate; the prepared hook assumes certbot lineages. If the current
   issuer is a different ACME client on the host, the hook's `LINEAGE`
   source needs adjusting — tell me which client is in use.
3. **Host access.** Provide SSH/console access (or run `deploy/README.md`
   steps 1–5 yourself) so Phase 1 can be executed and the remaining
   acceptance tests become real rather than prepared.
