# J-Cloud Relay Port 443 Migration — Technical Report

**Prepared by:** Senior Network & Security Engineer  
**Date:** 2026-11-07  
**Status:** For Review — Do Not Deploy

---

## 1. Existing Transport Protocol

### 1.1 Relay Listener Protocol
- **Transport:** Raw TLS 1.2+ over TCP (no HTTP, no WebSocket)
- **Listener:** `asyncio.start_server(ssl=ctx)` in `relay/server.py`
- **Bind:** `RELAY_BIND_HOST` (default `0.0.0.0`) : `RELAY_BIND_PORT` (default **7700**)
- **TLS:** Server certificate loaded from `RELAY_TLS_CERT` / `RELAY_TLS_KEY` (or self-signed in test mode)
- **Protocol framing:** Custom binary frame format "JCR1" (spec §9, `relay/frame.py`)
  - 12-byte header: magic `JCR1` (4B) + version `0x01` (1B) + msg_type (1B) + reserved (2B) + payload_len (4B, big-endian)
  - Payload types: `MSG_AUTH(0x03)`, `MSG_HANDSHAKE(0x01)`, `MSG_TRANSPORT(0x02)`, `MSG_CLOSE(0x04)`, `MSG_REJECT(0x05)`

### 1.2 Client Connections
- **Phone (Flutter, `relay_service.dart`):** Connects via `SecurityContext(withTrustedRoots: true)`, validates cert with pinned fingerprint from backend (`relay_tls_fingerprint`)
- **Laptop (Python, `relay_client.py`):** Connects via `asyncio.open_connection(ssl=ctx)` with default CA trust; configurable `tls_insecure` for debugging only
- Both use **standard TLS client verification** (hostname + chain) with **fingerprint pinning fallback** for self-signed certs

### 1.3 Session Flow
1. Phone creates session via backend `POST /api/v1/relay/sessions` → gets `relay_session_id`, `relay_token`
2. Phone connects to relay, sends `MSG_AUTH {relay_token}`
3. Laptop polls backend for pending sessions, mints laptop token, connects to relay, sends `MSG_AUTH {relay_token}`
4. Relay validates both tokens via backend `POST /api/v1/relay/validate-session` (authenticated with `RELAY_SERVER_SECRET`)
5. Relay pairs phone + laptop by `relay_session_id` (30s window)
6. Backend notified via `POST /api/v1/relay/session-established`
7. **Data relay:** Bidirectional `MSG_TRANSPORT` frames carrying multiplexed HTTP streams (phone→laptop and laptop→phone)
8. **E2E encryption:** Every mux `DATA` payload is AES-256-GCM encrypted with per-session key from backend (relay cannot read/modify)

### 1.4 Health Endpoint
- Separate plaintext HTTP on `RELAY_HEALTH_HOST`:`RELAY_HEALTH_PORT` (default 127.0.0.1:7701)
- `/healthz` returns JSON with rate-limiter, slot, revocation, entitlement status

### 1.5 Backend Advertisement
- Backend reads `RELAY_PUBLIC_HOST` / `RELAY_PUBLIC_PORT` from env
- Returns them in session-creation response and pending-sessions poll response
- Current production: `jcloudrelay.duckdns.org:7700`

---

## 2. Can Port 443 Support the Existing Protocol Without Changes?

**Yes.** The relay speaks raw TLS over TCP. Port 443 is just a TCP port. The protocol does **not** require HTTP semantics.

**However:** Many restrictive networks (Airtel 4G, CGNAT carriers) perform **SNI inspection** and **TLS fingerprinting**. A raw TLS server on 443 with a non-standard certificate (or self-signed) may be blocked. A standard CA-issued cert with proper SNI matching the hostname (`jcloudrelay.duckdns.org`) is essential.

**Caddy's HTTP reverse_proxy does NOT support this protocol.** It only proxies HTTP/1.1, HTTP/2, h2c, and WebSocket. It cannot forward raw TLS/TCP.

---

## 3. Recommended Architecture

### Option A — Native Relay Listener on Port 443 (Recommended)
- Run the relay directly on port 443 with a valid Let's Encrypt certificate for `jcloudrelay.duckdns.org`
- **Changes:** `RELAY_BIND_PORT=443`, deploy cert/key, open port 443 in firewall/SG
- **Pros:** Zero protocol change, lowest latency, simplest ops, preserves all security properties
- **Cons:** Requires root/CAP_NET_BIND_SERVICE or authbind; cert renewal must not break pinned clients

### Option B — Layer 4 TLS Proxy (e.g., HAProxy, nginx stream, Caddy Layer 4)
- Proxy terminates nothing; passes TLS through to internal relay on 7700
- **Pros:** Relay unchanged, proxy handles privileged port
- **Cons:** Adds hop, cert still needed on proxy for SNI routing, more moving parts

### Option C — WebSocket over TLS on 443
- **Rejected.** Requires full protocol migration (new framing, client changes, relay changes). No justification — the existing protocol works over TLS/TCP. WebSocket adds overhead and complexity without solving the port-blocking problem (carriers also block WS on 443 if SNI/TLS fingerprint mismatches).

**Recommendation:** **Option A** — Native listener on 443 with Let's Encrypt cert. Smallest safe change.

---

## 4. Required Changes

### 4.1 Relay Server (`relay_r5/relay/`)
| Component | Change |
|-----------|--------|
| `config.py` | Default `RELAY_BIND_PORT` can stay 7700; deployment sets `RELAY_BIND_PORT=443` |
| `tls.py` | Load Let's Encrypt cert/key from `RELAY_TLS_CERT`/`RELAY_TLS_KEY` (already supported). Add SIGHUP reload for cert renewal (already implemented). |
| `server.py` | No code change. Ensure `bind_host=0.0.0.0` and port 443. |
| Deployment | Run with `CAP_NET_BIND_SERVICE` or `authbind`/`setcap`; open 443 in firewall. |

### 4.2 Laptop Client (`relay_client.py`)
| Component | Change |
|-----------|--------|
| Connection | No code change. Already uses `asyncio.open_connection(ssl=ctx)` with system CA trust. |
| Config | `RELAY_PUBLIC_PORT=443` from backend advertisement. |
| Cert validation | Works automatically with Let's Encrypt (standard CA). No pinning needed. |

### 4.3 Phone App (`relay_service.dart`, `relay_tls_trust.dart`)
| Component | Change |
|-----------|--------|
| Connection | No code change. Uses `SecurityContext(withTrustedRoots: true)`. |
| Fingerprint pinning | **Critical:** With CA-issued cert, standard validation passes → pinning is **not invoked** (per `relay_tls_trust.dart` logic). Rotation is seamless. |
| Config | Backend advertises port 443; app uses it. |

### 4.4 Online Backend (`online_backend.py`)
| Component | Change |
|-----------|--------|
| Env vars | Set `RELAY_PUBLIC_HOST=jcloudrelay.duckdns.org`, `RELAY_PUBLIC_PORT=443` |
| Session creation | Already returns `relay_host`/`relay_port` from env — no code change. |
| Pending poll | Already returns `relay_host`/`relay_port` — no code change. |

---

## 5. Certificate Management Strategy

### 5.1 Certificate Source
- **Let's Encrypt** (ACME) for `jcloudrelay.duckdns.org`
- Issue via `certbot` (standalone or DNS-01 challenge for duckdns)
- Auto-renewal via systemd timer / cron

### 5.2 Rotation & Pinning Safety
- **Current pinning logic (`relay_tls_trust.dart`):**
  1. Standard TLS validation (chain + hostname) runs first
  2. If it **passes** (CA-issued cert) → connection proceeds, pin **ignored**
  3. If it **fails** (self-signed) → pin checked (exact SHA-256 match + time validity)
- **Implication:** With a valid Let's Encrypt cert, **pinning is never used**. Rotation is transparent to clients. No client update needed.

### 5.3 Relay Reload on Renewal
- `TLSManager.reload()` on SIGHUP (already implemented in `tls.py`)
- Deploy a post-renewal hook: `systemctl reload relay` or `kill -HUP <pid>`
- Active TLS sessions continue on old cert; new connections use new cert

### 5.4 Test Mode
- `RELAY_ENV=test` keeps self-signed cert + fingerprint for CI/tests
- Production uses `RELAY_ENV=production` with file certs

---

## 6. Security Implications

| Property | Preserved? | Notes |
|----------|------------|-------|
| Backend-authoritative identity/subscription | ✅ | Unchanged — relay still calls `validate-session` |
| Device authorization/revocation | ✅ | Unchanged — `RevocationPoller` unchanged |
| Relay token separation | ✅ | Phone vs laptop tokens unchanged |
| TLS cert + hostname validation | ✅ | Stronger with CA-issued cert |
| E2E encryption (AES-256-GCM) | ✅ | Relay still cannot read payloads |
| Relay transport-only responsibility | ✅ | No HTTP semantics added |
| No plaintext at relay | ✅ | E2E encryption unchanged |
| No arbitrary cert acceptance | ✅ | `tls_insecure` only for debug, default OFF |
| No E2E disable for port 443 | ✅ | `RELAY_E2E_DISABLED` default OFF |

### 6.1 New Attack Surface
- Port 443 is more visible — ensure rate limiting (`RELAY_RATE_LIMIT`, `RELAY_RATE_BURST`) is tuned
- DDoS on 443: relay already has per-IP pending/session limits and token-bucket rate limiter
- Certificate transparency logs expose hostname — acceptable (duckdns is public)

### 6.2 SNI Considerations
- Relay currently **does not enforce SNI** (standard `SSLContext` accepts any SNI)
- With CA cert for `jcloudrelay.duckdns.org`, clients will send correct SNI
- Malicious SNI still gets valid cert (same cert) — no information leak
- Optional hardening: add SNI callback to reject unknown hostnames (low priority)

---

## 7. Migration & Rollback Plan

### 7.1 Phased Rollout
| Phase | Action | Duration |
|-------|--------|----------|
| **0** | Provision Let's Encrypt cert for `jcloudrelay.duckdns.org`; test on staging relay (port 7700) | 1 day |
| **1** | Deploy relay on **both** ports: 7700 (existing) + 443 (new). Use same cert. | 1 day |
| **2** | Update backend `RELAY_PUBLIC_PORT=443` for **new sessions only**. Existing 7700 sessions continue. | 1 week |
| **3** | Monitor: connection success rates, latency, errors on both ports. | 1–2 weeks |
| **4** | After stability confirmed: deprecate port 7700 (stop advertising, keep listener for stragglers) | 1 week |
| **5** | Remove port 7700 listener; close firewall port 7700 | — |

### 7.2 Backward Compatibility
- Relay listens on **both ports simultaneously** (two `asyncio.start_server` calls or two processes)
- Backend advertises 443 for new sessions; 7700 sessions work until expiry
- Clients on 7700 unaffected

### 7.3 Rollback Triggers
- >5% connection failure rate on 443 vs 7700 baseline
- Carrier-specific blocks detected (Airtel, Jio, etc.)
- Cert renewal breaks clients (should not happen with CA cert)

### 7.4 Rollback Procedure
1. Backend: `RELAY_PUBLIC_PORT=7700` (immediate, no deploy)
2. Relay: stop 443 listener, keep 7700
3. DNS: no change (same hostname)
4. Clients: next poll gets 7700, reconnect automatically

---

## 8. Acceptance Tests

### 8.1 Functional Tests (Automated)
| Test | Description |
|------|-------------|
| `test_relay_port443_basic` | Phone+laptop connect via 443, exchange data, verify E2E encryption |
| `test_relay_port443_cert_rotation` | Renew cert, SIGHUP relay, verify new connections use new cert, old sessions intact |
| `test_relay_dual_port` | Simultaneous sessions on 7700 and 443; both work |
| `test_relay_rollback` | Backend switches to 7700; new clients connect to 7700 |
| `test_relay_large_file_443` | Transfer 10 GB+ file over 443; verify continuity, no stall |
| `test_relay_reconnect_443` | Kill phone network, restore, verify reconnect on 443 without laptop restart |

### 8.2 Network Compatibility Tests (Manual/Staging)
| Test | Environment | Success Criteria |
|------|-------------|------------------|
| Airtel 4G (India) | Physical device + Airtel SIM | Session establishes, 1 GB transfer completes |
| Jio 4G (India) | Physical device + Jio SIM | Same |
| CGNAT ISP (e.g., Starlink, T-Mobile Home) | Physical device | Same |
| Corporate WiFi with TLS inspection | Enterprise network | Session establishes (SNI matches, cert valid) |
| IPv6-only network | IPv6-only APN | Dual-stack relay works |

### 8.3 Security Tests
| Test | Description |
|------|-------------|
| `test_relay_tls_validation` | Invalid cert → connection rejected (no pinning bypass) |
| `test_relay_fingerprint_pin_selfsigned` | Test mode: self-signed cert + correct pin → accept; wrong pin → reject |
| `test_relay_e2e_integrity` | Tamper MSG_TRANSPORT payload → stream aborts, session continues |
| `test_relay_revocation_mid_session` | Revoke device during transfer → relay closes session within poll interval |

### 8.4 Performance Tests
| Metric | Target (443 vs 7700) |
|--------|----------------------|
| Connection establishment latency | ≤ 1.2× |
| Throughput (10 GB file) | ≥ 95% of 7700 |
| Idle timeout resilience (30 min idle) | Session survives carrier keep-alive |
| Concurrent sessions (max config) | No degradation |

---

## 9. Summary

| Aspect | Decision |
|--------|----------|
| **Protocol change** | None — raw TLS/TCP on 443 |
| **Proxy** | None — native listener |
| **Certificate** | Let's Encrypt for `jcloudrelay.duckdns.org` |
| **Pinning impact** | Zero — CA cert bypasses pinning logic |
| **Backend changes** | Env vars only (`RELAY_PUBLIC_PORT=443`) |
| **Client changes** | None |
| **Relay changes** | Config + deployment (port 443, cert files, CAP_NET_BIND_SERVICE) |
| **Rollback** | Single env var flip, < 1 minute |
| **Risk** | Low — minimal surface change, preserves all security invariants |

**Recommendation:** Approve Phase 0–1 (cert provisioning + dual-port deployment) for staging validation. Do not remove port 7700 until Phase 3 acceptance tests pass on Airtel 4G and other target networks.