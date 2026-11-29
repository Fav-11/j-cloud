# J-Cloud Windows Installer — Unsigned Installer Limitations

## Overview

This document describes the known limitations of distributing the J-Cloud laptop server as an **unsigned** Windows installer. These limitations exist because Authenticode code signing has been postponed to a future release.

---

## Windows SmartScreen Behavior

### What Users Will See

When running the unsigned installer (`JCloudServer-Setup.exe`) or the unsigned executable (`JCloudServer.exe`), Windows SmartScreen will display a warning dialog:

> **Windows protected your PC**
> 
> Windows SmartScreen prevented an unrecognized app from starting. Running this app might put your PC at risk.
> 
> [Run anyway] [Don't run]

### Why This Happens

- **No Authenticode signature**: The installer and executable lack a trusted digital signature from a recognized Certificate Authority (CA).
- **No reputation**: SmartScreen uses reputation-based heuristics. New, unsigned binaries have zero reputation.
- **First-run penalty**: The first few thousand users will see the strongest warnings.

### Mitigations Implemented

1. **SHA-256 checksums published**: Every release includes `.sha256` files for both the installer and the executable. Users and administrators can verify integrity.
2. **Transparent installation**: The installer requests only standard user privileges (no UAC elevation), installs to `%LOCALAPPDATA%\Programs\J-Cloud`, and creates no system-wide changes.
3. **No hidden behavior**: The application does not run hidden processes, modify system settings without consent, or install background services without explicit user action.
4. **Clear firewall prompts**: The application explains exactly which ports are needed and requests permission before creating firewall rules.

### What We Cannot Fix Without Signing

- The SmartScreen "Run anyway" prompt **will appear** for most users on first run.
- The publisher will show as **"Unknown publisher"** in UAC prompts (if any) and file properties.
- Windows Defender may flag the file heuristically (though our clean build process minimizes this).
- Enterprise environments with AppLocker/WDAC policies blocking unsigned code **will block** the installer unless an exception is added.

---

## Windows Defender / Antivirus Heuristics

### Possible False Positives

| Heuristic | Likelihood | Notes |
|-----------|------------|-------|
| `Trojan:Win32/Wacatac` or similar generic ML detection | Low–Medium | Common for PyInstaller bundles; usually resolves after submission |
| `PUA:Win32/Packaged` (Potentially Unwanted App) | Low | Triggered by bundled `cloudflared.exe` |
| `Behavior:Win32/Suspicious` | Very Low | Only if the app exhibits unusual runtime behavior |

### Mitigations Implemented

1. **UPX disabled**: `upx=False` in `JCloudServer.spec` prevents UPX packing, which is a major AV trigger.
2. **Clean dependency set**: Only required runtime dependencies are bundled.
3. **No obfuscation**: The build is a standard PyInstaller freeze with no custom loaders or encryption.
4. **cloudflared.exe is upstream**: The bundled `cloudflared.exe` is the official Cloudflare binary, not a modified version.

### What Users Can Do

- **Submit to Microsoft**: Users can submit the file to Microsoft for analysis at <https://www.microsoft.com/en-us/wdsi/filesubmission>. This accelerates reputation building.
- **Add exclusion**: In managed environments, add a path or hash exclusion for `JCloudServer.exe`.
- **Verify checksum**: Compare the published SHA-256 with the downloaded file.

---

## Firewall Prompts

### What Users Will See

When the application first needs to create a Windows Firewall rule (for LAN connectivity), a standard Windows Firewall prompt appears:

> **Windows Security Alert**
> 
> Windows Firewall has blocked some features of this app.
> 
> Name: J-Cloud Server
> Publisher: Unknown
> 
> [Allow access] [Cancel]

### Mitigations Implemented

- The application **requests permission before** creating rules (user must click "Grant Firewall Permission" in the tray menu).
- Only **Private network profile** rules are created (not Public).
- Only the **minimum necessary ports** (TCP 8000 for HTTP, TCP 8443 for HTTPS if configured) are opened.
- Users can **decline** and the server continues to run (LAN-only features may be limited).

---

## Installation Without Administrator Privileges

### What Works

- ✅ Installation to `%LOCALAPPDATA%\Programs\J-Cloud` (per-user, no UAC)
- ✅ Uninstallation via `Uninstall.exe` (per-user)
- ✅ Auto-start via per-user Scheduled Task (no admin needed)
- ✅ Application data, logs, database, credentials in `%LOCALAPPDATA%\J-Cloud`
- ✅ Firewall rules for **Private** profile (user can approve)

### What Requires Administrator (Not Done)

- ❌ Installation to `C:\Program Files\J-Cloud` (would require UAC)
- ❌ Firewall rules for **Public** profile (not created)
- ❌ System-wide scheduled task (per-user task used instead)
- ❌ Service installation (not used; runs as user process)

---

## Auto-Start Behavior

### Current Implementation

- Uses a **per-user Scheduled Task** (`AtLogon`, `RunLevel=Limited`; no elevation).
- The installed app's task runs `JCloudServer.exe` directly, with the install
  directory as its working directory. No PowerShell or helper script is needed.
- A source checkout's task runs `run_server_background.ps1`, which supplies the
  venv Python used by `python server.py`.
- A second launch exits immediately (named mutex), so the sign-in task cannot
  race a manual launch into two servers.
- Task Scheduler restarts a crashed installed server up to 3 times, one minute
  apart. A tray Quit exits with code 0 and is not restarted.
- User controls via tray menu: **Enable Auto-start** / **Disable Auto-start**.

### Limitation

- The scheduled task runs at **user sign-in**, not at system boot. This is standard for per-user apps.
- If the user has "Fast Startup" enabled, the task may not run on a hybrid boot. This is a Windows limitation, not an app bug.

---

## Uninstaller Behavior

### What Is Removed

- Application files in `%LOCALAPPDATA%\Programs\J-Cloud`
- Start Menu shortcuts
- Scheduled task for auto-start
- Firewall rules created by the app (on Private profile)
- Uninstaller itself (`Uninstall.exe`)

### What Is NOT Removed (By Design)

| Location | Content | Reason |
|----------|---------|--------|
| `%LOCALAPPDATA%\J-Cloud\` | Database, logs, credentials, config, sandbox root | User data must survive uninstall/reinstall |
| `%LOCALAPPDATA%\J-Cloud\logs\` | Log files | Forensic/debugging value |
| Firewall rules (if manually added by user) | Any rules not created by the app | We only remove what we created |

### User-Initiated Full Cleanup

If the user wants to remove **all** traces:

1. Run the uninstaller normally.
2. Manually delete `%LOCALAPPDATA%\J-Cloud\` (this deletes all data, credentials, and configuration).
3. Check Windows Firewall → Advanced Settings → Inbound Rules for any remaining "J-Cloud" rules.

---

## Migration from Previous Versions

### Existing Installations (Admin/Per-Machine)

If a user previously installed a version that used admin elevation:

1. The new installer **detects** the old location and offers to migrate.
2. User data (database, credentials) is **copied** from the old location to `%LOCALAPPDATA%\J-Cloud\`.
3. The old installation is uninstalled (requires admin if it was per-machine).
4. The new per-user installation proceeds.

### Credential Files Migrated

- `.online_user_token` → `%LOCALAPPDATA%\J-Cloud\.online_user_token`
- `.online_refresh_token` → `%LOCALAPPDATA%\J-Cloud\.online_refresh_token`
- `.device_id` → `%LOCALAPPDATA%\J-Cloud\.device_id`
- `.pairing_state` → `%LOCALAPPDATA%\J-Cloud\.pairing_state`
- `.quick_tunnel_mode` → `%LOCALAPPDATA%\J-Cloud\.quick_tunnel_mode`
- `.auto_start` → `%LOCALAPPDATA%\J-Cloud\.auto_start`
- `.firewall_permission` → `%LOCALAPPDATA%\J-Cloud\.firewall_permission`
- `j_cloud.db` → `%LOCALAPPDATA%\J-Cloud\j_cloud.db`
- `sandbox_root.txt` → `%LOCALAPPDATA%\J-Cloud\sandbox_root.txt`
- `logs/` → `%LOCALAPPDATA%\J-Cloud\logs\`

---

## Future: Authenticode Signing

When code signing is implemented:

1. **Purchase EV Code Signing Certificate** from a trusted CA (Sectigo, DigiCert, GlobalSign, etc.).
2. **Sign the installer** (`makensis` with `SignTool`).
3. **Sign the executable** (`SignTool sign /fd sha256 /tr <timestamp> /td sha256 JCloudServer.exe`).
4. **Sign the uninstaller** (generated by NSIS).
5. **Submit to Microsoft** for SmartScreen reputation building (optional but recommended).
6. **Update this document** to reflect signed status.

### Expected Changes After Signing

| Aspect | Unsigned | Signed (EV) |
|--------|----------|-------------|
| SmartScreen prompt | "Run anyway" required | Usually silent (reputation-dependent) |
| Publisher in UAC | "Unknown publisher" | "J-Cloud" (verified legal entity) |
| File Properties → Digital Signatures | None | Valid signature tab |
| Enterprise AppLocker/WDAC | Blocked by default | Allowed by publisher rule |
| Defender heuristics | Higher false positive rate | Lower false positive rate |

---

## Verification Checklist for Users

Before running the installer, users can verify:

1. **Download source**: Only download from the official J-Cloud website or GitHub releases.
2. **SHA-256 checksum**: Compare the downloaded file's hash with the published `.sha256` file.
   ```powershell
   Get-FileHash -Path JCloudServer-Setup.exe -Algorithm SHA256
   ```
3. **VirusTotal**: Upload to <https://www.virustotal.com> for multi-engine scan.
4. **Digital Signature**: Right-click → Properties → Digital Signatures (will be empty until signed).

---

## Summary

| Limitation | User Impact | Workaround |
|------------|-------------|------------|
| SmartScreen "Run anyway" | One-time click per machine | Verify checksum, click "Run anyway" |
| "Unknown publisher" | Cosmetic / trust signal | Verify checksum, check official source |
| Possible AV false positive | Rare; may quarantine | Submit to Microsoft, add exclusion |
| No system-wide install | Per-user only (by design) | Acceptable for laptop server |
| No Public firewall rules | LAN-only on public networks | Use Relay/Quick Tunnel for remote |

**These limitations are inherent to unsigned distribution and will be resolved when Authenticode signing is implemented.**