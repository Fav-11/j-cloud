# J-Cloud — User Manual

J-Cloud lets you browse your laptop's files, check its system status, wake it remotely, and manage your account from your phone. This guide walks you through the app screen by screen and explains what each button does.

---

## 1. First Launch

When you open the app:

1. **Splash screen** — loads your saved sign-in and connection state.
2. **Connection screen** — the app checks your online account, then finds your paired laptop.
   - If your laptop is reachable and paired, you enter the app's main screen (Root Shell).
   - If your laptop is offline or unreachable, you see **"Could not connect to your laptop"** with **Try Again** and **Pair anyway** buttons.
   - If this phone is not yet paired with a laptop, you see **"Pair your laptop"** with **Pair now** and **Continue without pairing**.

**Try Again** — Re-runs the connection check (online account + laptop discovery). Use it after you've turned your laptop back on or rejoined the network.

**Pair anyway / Pair now** — Opens the pairing screen to discover and pair your laptop. Pairing works even on a different network, so it can find a laptop that LAN discovery missed.

**Continue without pairing** — Enters the app without a paired laptop. You can still view your account and subscription, but cannot access files until you pair.

---

## 2. Main Navigation

After connecting, the app opens to the **Root Shell**, which has four tabs in the bottom navigation bar:

| Tab | Icon | What it shows |
|-----|------|---------------|
| **Home** | Grid | Dashboard: connection status, storage, system info, quick-access file categories, recent files |
| **Files** | Folder | Browse allowed folders on your laptop |
| **Transfers** | Arrows | File transfer history and cloud saves |
| **Settings** | Gear | Account, subscription, laptop settings |

Tap a tab to switch. You can also swipe left/right between tabs.

---

## 3. Home Tab

The dashboard gives you an at-a-glance view of your laptop.

### Header

- **J-Cloud logo and name** — app branding.
- **Connection status pill** — colored dot with text:
  - **Green — Connected / Online**: laptop is reachable.
  - **Yellow — Action needed**: laptop is reachable but something needs attention (for example, it was removed from your account).
  - **Red — Offline / Unreachable**: laptop cannot be reached.
  - **White — Checking…**: the app is still probing the laptop.

### Greeting

Shows "Good morning / afternoon / evening, \<username>" based on the time of day and your account name.

### Connection Card

Shows your paired laptop's name and connection details:

- **Laptop name** — the name your laptop reports.
- **Connection type** — how the phone is talking to the laptop:
  - **LAN** — same local Wi-Fi network (fastest).
  - **Relay** — through the cloud relay when LAN isn't available.
  - **Quick Tunnel** — through a Cloudflare tunnel.
- **Status dot** — connected (green) or disconnected (red).
- **Latency** — round-trip time in milliseconds (shown when connected).
- **Wake laptop** button — appears when the laptop is offline. Sends a wake signal so you can connect again. After tapping, the app refreshes automatically 30 seconds later.

### Connect via

Three tiles showing the available ways to connect: **LAN**, **Relay**, and **Quick Tunnel**. Tap one to see details or switch connection methods.

### Storage

Shows used and total disk space on your laptop (GB), reported by the laptop. If the laptop is offline, no figures are shown.

### System Information

Three expandable cards:

- **CPU** — model, usage % (with progress bar), physical cores, logical threads.
- **RAM** — total, used, available, usage % (with progress bar).
- **Windows** — version, build, edition, device name.

System info refreshes every 45 seconds while connected and whenever you return to the app.

### Quick Access

Four category cards you can tap to jump straight into that folder in Files:

- **Documents**
- **Pictures**
- **Videos**
- **Other files**

Each card has a **View all** link above the grid that opens the full file browser.

### Recent Files

A list of your most recently modified files across all allowed folders, newest first. Tap **View all** to open the full file browser. If there are no recent files, the screen shows "No recent files."

**Pull down to refresh** — the whole Home tab refreshes (storage, files, system info) when you pull down on the list.

---

## 4. Files Tab

Browse the folders on your laptop that you have allowed the app to access. Tap a folder to open it, tap a file to view or download it. The tab refreshes its contents each time you open it.

---

## 5. Transfers Tab

Shows your file transfer history and restores any cloud saves the laptop was working on while the app was closed. Open this tab to check on pending or completed transfers.

---

## 6. Settings Tab

Manage your account, subscription, and laptop connection.

### Profile & Subscription Card

At the top of Settings:

- **Username and email** — your account details.
- **Plan badge** — your current subscription plan (for example, "Locked", "Premium (Trial)").

Buttons in this card:

| Button | What it does |
|--------|--------------|
| **Log In / Register** | Opens a dialog to sign in with email+password, or create a new account. Shown when you are not signed in. |
| **Log Out** | Signs you out of your online account. Shown when you are signed in. |
| **Manage Plan** | Opens the subscription screen to view or change your plan. |
| **Delete Account** | Opens a confirmation dialog. If confirmed, permanently deletes your account. |

### Email Verification

- **Verify email address** — shown if your email isn't confirmed yet. Uses a fresh Google sign-in to prove you control the email. Once verified, it shows "Email verified."

### Set a Password

Shown for accounts that sign in with Google only. Lets you add an email+password sign-in method:
1. Enter a new password (8–128 characters).
2. Confirm it.
3. Confirm your Google account.
Afterward you can sign in with email and password too.

### Reactivate this laptop

Shown only if your laptop was removed from your account and refuses to reconnect. Tap **Reactivate this laptop** to restore access.

### Local Server Connection

- **Local Server Address** — shows the current laptop address the app is using (LAN IP or remote endpoint). This updates automatically when the laptop is rediscovered.

### Other Settings Rows

| Row | What it does |
|-----|--------------|
| **Allowed Folders** | Choose which folders on your laptop the app can access. Opens the allowed-folder browser. |
| **Download location** | Choose where finished downloads are saved on your phone. By default they stay in the app; tap to pick a folder. |
| **Devices** | View and revoke laptops registered to your account. |
| **Connected accounts** | Manage Google Drive and OneDrive connections for cloud saves. |
| **Pair a Device** | Open the pairing screen to pair or re-pair a laptop. |
| **Terms of Service & Privacy Policy** | Opens the J-Cloud website in your browser. |
| **Download Windows Server** | Opens the laptop server download page in your browser. |

### Laptop Power Section

Configure what happens when you close your laptop's lid:

- **Windows default** — closing the lid behaves as Windows normally would.
- **Keep running when plugged in** — the laptop stays awake while charging; on battery, Windows decides.
- **Keep running always** — the laptop stays awake even on battery (uses more power; don't put it in a bag while on).

Pick an option from the dropdown, and it is saved to the laptop.

### Restart Laptop Server

Restarts the J-Cloud server process running on your laptop. Useful if the laptop side seems stuck.

---

## 7. Pairing Screen

If you need to pair (or re-pair) your phone with a laptop:

1. Tap **Pair now** (from the connection screen) or **Pair a Device** (from Settings).
2. The app discovers your laptop on the network or through pairing codes.
3. Follow the on-screen prompts to complete pairing. Once paired, the laptop appears in the app and you can access its files.

---

## 8. Notifications

From Settings, tap **Notifications** to configure transfer-completion alerts and laptop-connection alerts.

---

## Quick Button Reference

| Screen | Button | Purpose |
|--------|--------|---------|
| Connection | Try Again | Re-check online account and laptop connection |
| Connection | Pair anyway | Open pairing screen to find your laptop |
| Connection | Continue without pairing | Enter app without paired laptop (limited features) |
| Home | Wake laptop | Send wake signal to an offline laptop |
| Home | View all | Open full file browser |
| Home | Documents / Pictures / Videos / Other files | Jump to that file category |
| Settings | Log In / Register | Sign in or create an account |
| Settings | Log Out | Sign out of your account |
| Settings | Manage Plan | View/change your subscription |
| Settings | Delete Account | Permanently delete your account |
| Settings | Verify email address | Confirm your email via Google |
| Settings | Set a password | Add email+password sign-in to a Google account |
| Settings | Reactivate this laptop | Restore a removed laptop's access |
| Settings | Allowed Folders | Pick laptop folders the app can access |
| Settings | Download location | Choose where downloads are saved |
| Settings | Devices | Manage registered laptops |
| Settings | Connected accounts | Manage Google Drive / OneDrive |
| Settings | Pair a Device | Pair or re-pair a laptop |
| Settings | Terms of Service & Privacy Policy | Open legal documents in browser |
| Settings | Download Windows Server | Open laptop server download page |
| Settings | Restart Laptop Server | Restart the server on your laptop |

---

## Tips

- If the laptop shows **Offline**, make sure it is turned on and on the same network, then tap **Wake laptop** or **Try Again**.
- Pull down on the Home tab to refresh storage, files, and system info.
- Your subscription and account screens stay reachable even when the laptop is offline; only file access needs the laptop.
- Build artifacts (the Windows installer `JCloudServer-Setup.exe`) are not part of the phone app and are handled separately.
