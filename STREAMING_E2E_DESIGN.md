# Streaming E2E for file transfer — design

Recorded 2026-12-05. Status: **implemented in this working copy, not yet called by any
client.** The frame layer is `stream_e2e.py` and the three routes are wired in
`server.py`; see §6 for the checks that were actually executed here. This is the
follow-on to `TUNNEL_E2E_DESIGN_REVIEW.md`, which deliberately excluded upload,
download and preview.

---

## 0. Why the tunnel layer stops at JSON

The tunnel E2E layer encrypts whole bodies with AES-256-GCM, which needs the entire
plaintext in memory. The three file endpoints do not have a whole small body:

- `POST /api/v1/files/upload` takes `file: UploadFile = File(...)` (`server.py:9324`) and
  the phone sends `http.MultipartRequest` (`api_service.dart:4199`).
- `GET /api/v1/files/download` returns `FileResponse(..., application/octet-stream)`
  (`server.py:9071`).
- Preview streams byte ranges (`server.py:9080+`).

Encrypting them as one message buffers whole files on both sides — the memory-exhaustion
path `UploadSizeLimitMiddleware` (`server.py:807`, F-2) exists to close. So v1 keeps them
on TLS-to-Cloudflare and this document designs the streaming replacement.

## 1. Goals and non-goals

**Goals**

- Constant memory on both sides: two chunks, independent of file size.
- Confidentiality and integrity against the Cloudflare tunnel operator.
- Truncation, reordering, duplication and cross-endpoint splicing are all detectable.
- Range/preview support for video seeking.
- Reuse the existing tunnel key and epoch; no new key distribution and no new auth
  dependency.
- Old endpoints unchanged, so an older app keeps working.

**Non-goals**

- Hiding file sizes or timing (padding is a separate trade-off).
- Compression (it would leak plaintext structure).
- Resumable uploads across sessions (chunk indices make it possible later, not now).
- Changing relay, pairing, or `relay_client.py`.

## 2. Approach: chunked AEAD frames over a raw body

Three **new** versioned routes, leaving the current three untouched:

| New route | Purpose |
|---|---|
| `POST /api/v1/files/upload/e2e` | chunked encrypted upload |
| `GET /api/v1/files/download/e2e` | chunked encrypted download |
| `GET /api/v1/files/preview/e2e` | chunked encrypted preview with ranges |

Each composes the same dependency as its plaintext twin (`require_subscription_access`),
so no entitlement check is duplicated or dropped.

### 2.1 Frame format

```
u8   version        0x02  (stream E2E; 0x01 stays the single-message format)
u32  chunk_index    big-endian, starts at 0, strictly sequential
u8   flags          0x01 = metadata, 0x02 = final, 0x00 = data
u32  plaintext_len  big-endian, <= CHUNK_BYTES
12B  nonce          random per chunk (secrets / Random.secure)
ct+tag              AES-256-GCM ciphertext, 16-byte tag appended
```

`CHUNK_BYTES = 64 * 1024` (one 64 KiB read; below the relay's 60 000-byte mux limit for
symmetry with existing buffers — either value works because HTTP bodies are not mux frames).

**AAD** (not transmitted; both sides reconstruct it):

```
b"jcloud-stream-v2" || direction_byte || chunk_index_be || flags || plaintext_len_be || path
```

`direction_byte` is `'u'` for upload, `'d'` for download/preview; `path` is the request path
without query. Binding the path and direction means a frame from one endpoint cannot be
replayed into another.

### 2.2 Metadata frame (upload only)

The first frame has `flags=0x01` and its plaintext is JSON:

```json
{"filename": "report.pdf", "destination_directory": "C:\\Users\\me\\Docs", "size": 12345678}
```

The filename stays encrypted: it is as sensitive as the file listing. The server validates
it with the same `_canonical_path` / `is_path_allowed` / reserved-name checks as the
plaintext upload before creating any file.

### 2.3 Final frame

`flags=0x02`, `plaintext_len=0`, ciphertext of the empty string. Its tag proves the sender
held the key and reached the end. A receiver that reaches EOF without it rejects the
transfer — this is what makes "drop the last N chunks" detectable. It is authentic, so an
attacker cannot synthesize it.

### 2.4 Upload

1. Phone reads `CHUNK_BYTES`, encrypts a frame, writes it to an `http.StreamedRequest`
   body. Memory holds one chunk plus the socket buffer.
2. Server reads `request.stream()`, parses one frame at a time, decrypts in place and
   writes plaintext to `<target>.part` — never to the final name.
3. On the final frame: flush, `os.replace` to the target, then answer JSON.
4. On any failure: unlink `.part`, answer 400 if headers are unsent.

Size enforcement is a running plaintext byte counter against `MAX_UPLOAD_BYTES`, because a
chunked upload has no trustworthy `Content-Length`.

### 2.5 Download and preview

1. Server opens the range, reads `CHUNK_BYTES`, encrypts one frame, yields it from a
   `StreamingResponse` with `media_type="application/x-jcloud-e2e-stream"`.
2. Phone consumes `response.stream`, decrypts frame by frame, writes to the target and
   tracks progress from decrypted bytes (no separate progress channel needed).
3. **Ranges**: `?start_chunk=N` is the canonical form. A standard `Range: bytes=a-b` is
   accepted by mapping `floor(a / CHUNK_BYTES)` to a chunk and slicing the decrypted chunk,
   which is exact for chunk-aligned reads and off by at most one chunk for others. Video
   seeking is chunk-aligned by nature.
4. Preview type sniffing happens on the decrypted head bytes, never on the ciphertext.

### 2.6 Receiver rules (both directions)

- `chunk_index` must equal the expected next index → reorder and replay are refused.
- `plaintext_len <= CHUNK_BYTES` and the frame length must match it exactly → no polyglot
  frames.
- No trailing bytes after the final frame.
- Any GCM failure aborts the transfer and deletes the partial file.

Memory ceiling is two chunks plus framing, on both sides, at any file size.

## 3. Why this does not weaken security

- Same key, same derivation, same epoch as the v1 tunnel layer — no new secret to
  distribute, and no key ever crosses the tunnel.
- AAD binds index, flags, length, direction and path, so an active tunnel operator cannot
  reorder, splice or cross-endpoint replay frames.
- The final frame makes truncation detectable, which whole-body GCM got for free.
- Metadata (filename) is encrypted.
- New routes compose the existing auth dependencies; nothing is loosened. The plaintext
  routes remain for compatibility, exactly as today.
- Relay traffic is untouched: it already encrypts at the mux layer.

## 4. Rejected alternatives

| Alternative | Why rejected |
|---|---|
| Whole-body GCM on upload/download (v1 style) | Buffers whole files; defeats the F-2 guard |
| Encrypt only the multipart file part | `python-multipart` spools ciphertext to disk first (2× disk), and the `UploadFile` contract would have to become crypto-aware |
| HTTP `Content-Range` with one AEAD message per range | Overlapping ranges break nonce discipline and invite replay; chunk-index framing is simpler and stricter |
| Split into many JSON requests | Per-request overhead, poor throughput, and JSON base64 inflates payloads 33% |
| TLS pinning instead of E2E | Cloudflare terminates TLS in front of the tunnel |
| Padding every chunk to hide sizes | Costs bandwidth; a separate decision, not required for confidentiality |

## 5. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Nonce reuse under one key | Low | High | Random 96-bit per chunk; epoch rotation on re-registration; 2³²-chunk bound is 256 TiB |
| Partial file left behind | Medium | Low | `.part` + unlink on any failure |
| Server-side CPU cost | Low | Medium | AES-NI AES-GCM ≈ GB/s; framing is a memcpy |
| Range semantics mismatch | Medium | Low | Canonical `start_chunk`; byte ranges map down to the chunk |
| Old client hits the new route | Low | Low | New routes only; the app falls back on 404 |
| Enforcement before the app ships | Low | High | Do not add these paths to `_TUNNEL_E2E_REQUIRED` until the phone build is out |

## 6. Verification

Implemented tests, all runnable in this repository with no database and no network:

- Frame layer (`test_stream_e2e.py`, 31 tests): golden vector, fixed per-frame size,
  reorder, duplicate, missing final frame, oversize `plaintext_len`, wrong key, wrong
  AAD/path/direction, trailing garbage, bounded reader buffer, and the metadata
  validator (including a non-string `destination_directory`).
- Routes (`test_stream_e2e_routes.py`, 21 tests) through FastAPI's `TestClient` against a
  throwaway SQLite file and a temp sandbox root: upload round trip across chunk
  boundaries and empty file; 400 on truncation and on a tampered tag; 400 on a body
  sealed for another endpoint; 400 on a reserved name; basename handling of a traversal
  name; 409 on overwrite; 413 on a declared size over the limit and on a body that lies
  about its size; 403 outside the allowed root; 503 with no session key; download round
  trip and `start_chunk` seek, 416 past the end, 403 outside the root; preview round
  trip, exact `Range` slicing, HEAD, 415 for an unrenderable type, 404 for a directory.
- Entitlement is not re-tested here: the routes use the same
  `require_subscription_access` dependency as their plaintext twins, and the route
  suite overrides it, so plan-based 403/402 behaviour is still the existing suites'
  contract.

Executed here on 2026-12-05: `test_stream_e2e_routes` + `test_sandbox_root` +
`test_require_auth_failures` → 50 passed; `pytest test_stream_e2e.py` → 31 passed;
`pytest test_tunnel_e2e.py` → 12 passed; `py_compile` clean on `server.py` and
`stream_e2e.py`.

Still cannot be established in this copy:

- A 1 GiB RSS ceiling measurement on a real transfer.
- End-to-end through an actual Quick Tunnel, or from the phone (`flutter test` streaming
  upload/download). No client calls these routes yet, so there is no integration test.
- A real-device auth/permission run. The route tests override the entitlement
  dependency, so they prove the file-path checks, not the login path around them.

## 7. Rollout

1. Land the frame library and the new routes. They are inert: no client calls them.
2. Ship the phone build that uses them for files above a threshold, falling back to the
   plaintext route on 404/timeout.
3. Watch failure rates and memory before raising the threshold.
4. Only after every supported app version has the feature, consider adding the new paths
   to `_TUNNEL_E2E_REQUIRED`.

Nothing in this design requires a migration: the key and epoch already exist from
`0018_tunnel_e2e_epoch.py`.
