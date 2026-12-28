# Cove Desktop

Cove Desktop opens the existing private Cove service in its own window. The Code engines, projects, conversations, quota policies and model routes stay on MacNAS. Internet access alone does not reach the private address.

## Windows x64

1. Verify the supplied ZIP checksum against the handoff. Extract **all eight files** together into a new folder you control. Keep the included license and notice files. Open `Cove.exe` from that folder. You may pin it to Start or the taskbar. No administrator rights, background service or listener are required.
2. Connect to the trusted private network. The toolbar should show `https://192.168.100.92:8445`. Use **Server** to change to a trusted private HTTPS IPv4 address and optional port. No paths, embedded credentials or queries. Changing the address reloads the page. Save drafts first.
3. Use the normal Cove sign-in page when prompted. Sign out inside Cove when finished on a shared PC. Closing the window does not revoke a session. Never copy tokens, Chrome profile files or certificates into the app.
4. Use Back, Forward, Home and Reload in the toolbar. If disconnected, check the network, the server address, the system clock and the server certificate. Try again after the problem is resolved. Do not bypass certificate or Windows security warnings.

Requires a supported Windows x64 system with .NET Framework 4.8 and the Microsoft Edge WebView2 Evergreen runtime. The portable QA build has no publisher signature or automatic updater. Keep Windows and the runtime updated. To update, extract a verified package into another clean folder and run it. To roll back, close the app and launch the previous verified copy. Removing the portable files leaves local profile data in place.

## Isolation and compatibility

The native shell stores only the selected origin in `%LOCALAPPDATA%\Cove Desktop\server.txt`. WebView2 handles each origin's sessions, site storage and cache in a separate subfolder of `Profiles`. Treat this directory as private. The app disables password saving, general autofill, native host objects, web messages, developer tools and permission requests. It checks origins and HTTPS certificates. There is no native command bridge. External HTTPS links to web domains require confirmation before they open in the default browser. Some cross-site sign-in, embedded resources, media, voice, notifications, downloads and permission-dependent features may be unavailable.

Chat, Code, Router and Quotas are served by Cove. Server-reported readings can appear in the desktop window. The Chrome profile is never imported. Windows can opt in to share sanitized quota snapshots from Chrome's Quota Companion 1.1.6 via the local bridge below; without sharing, use Chrome for Google and Cloudflare dashboard readings. Dashboard only, unknown and unsupported are not numeric balances. The client never calculates a quota from dollar credit fields.

## Rebuilding Windows

Use PowerShell from the repository root. The build script verifies the pinned Microsoft WebView2 SDK 1.0.3405.78 archive by SHA-256 and uses the Windows .NET Framework compiler. `-FetchSdk` is optional when the approved archive already exists at `qa-private/WebView2.zip`. Only the first command below can download the SDK from official NuGet.

```powershell
& ./desktop/windows/build.ps1 -FetchSdk
& ./desktop/windows/build.ps1 -Test
```

Release files appear under `qa-private/Cove` and `qa-private/Cove-windows-x64.zip`. The test build is separate. It uses an ephemeral profile and synthetic intercepted responses, including an HTTP 503. Never package the test client or profiles. New builds can have different hashes due to packaging timestamps and compiler identity. Verify the exact distributed binary. The icon renderer uses the geometry of Cove's existing `open-webui/static/cove-mark.svg`.

## macOS development target

The separate AppKit and WKWebView implementation targets macOS 14 or later with Xcode command line tools. From the source tree, run `bash desktop/macos/build.sh` on a Mac. Keep the included SVG at the path above. The script targets the local architecture and prepares an ad hoc signed sandboxed app under `qa-private`. It is development source only. Compilation, WebKit policy, authentication, download and attachment workflows, and packaging require validation on a real Mac. Distribution would require separate signing and notarization.

## Optional local quota sharing (Windows)

After verifying the release checksum and extracting all files together, open PowerShell in the extracted folder and run `./Register-QuotaBridge.ps1 -ExtensionId <exact ID shown in chrome://extensions>` to register only the existing unpacked companion for this Windows user; there is no network listener. The update requires Companion 1.1.6, installed by replacing the existing unpacked files and reloading the same extension. In its Options page explicitly enable desktop sharing and approve Chrome's optional Native Messaging permission. The desktop Quotas page on the exact existing private HTTPS origin shows shared dated snapshots after normal Cove authentication and current approved-model filtering. To refresh, use Chrome Companion; desktop sharing does not scrape the provider or copy browser cookies/credentials, URLs or project IDs. Only a sanitized projection is stored in the Windows user’s Cove Desktop directory. Sharing is for the same Windows user; do not enable on a shared account. Disable sharing in Chrome to clear the local snapshot; expired/missing bridge contacts after 20 minutes do not show readings. Run the same registration script with `-Unregister` to remove its exact registration and local snapshot. macOS bridge is not implemented. No changes to the Cove server, paid inference, host shell, or Chrome policy.
