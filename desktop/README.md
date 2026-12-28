# Cove Desktop

Cove Desktop opens the existing private Cove service in its own window. The Code engines, projects, conversations, quota policies and model routes stay on MacNAS. Internet access alone does not reach the private address.

## Windows x64

1. Verify the supplied ZIP checksum against the handoff. Extract **all eight files** together into a new folder you control. Keep the included license and notice files. Open `Cove.exe` from that folder. You may pin it to Start or the taskbar. No administrator rights, background service or listener are required.
2. Connect to the trusted private network. The toolbar should show `https://192.168.100.92:8445`. Use **Server** to change to a trusted private HTTPS IPv4 address and optional port. No paths, embedded credentials or queries. Changing the address reloads the page. Save drafts first.
3. Use the normal Cove sign-in page when prompted. Sign out inside Cove when finished on a shared PC. Closing the window does not revoke a session. Never copy tokens, Chrome profile files or certificates into the app.
4. Use Back, Forward, Home and Reload in the toolbar. If disconnected, check the network, the server address, the system clock and the server certificate. Try again after the problem is resolved. Do not bypass certificate or Windows security warnings.

Requires a supported Windows x64 system with .NET Framework 4.8 and the Microsoft Edge WebView2 Evergreen runtime. The portable QA build has no publisher signature or automatic updater. Keep Windows and the runtime updated. To update, extract a verified package into another clean folder and run it. To roll back, close the app and launch the previous verified copy. Removing the portable files leaves local profile data in place.

## Code actions on this PC (Windows only)

Use a private, local folder with a UTF-8 `index.html` up to 256 KiB. If a project exists only on MacNAS, first obtain a trusted local copy through your normal export workflow. This feature never downloads or deploys it.

In Desktop, use the trusted default server. Open Code from the home workspace. Type one of the requests below in **Code request** and click **This PC** in the native toolbar. **Send** and Ctrl+Enter still target MacNAS. The local action leaves the draft in place. Clear it before pressing Send if you don't intend to submit it.

| Request | Local result |
| --- | --- |
| open the project | Open the selected folder's index.html in Cove's read-only source window. |
| open the generated app | Show a static layout of the HTML body in a separate private preview. Only simple text and layout elements survive. Scripts, styles, links, inputs and assets do not run or load. |
| run the tests here | Run four local HTML marker checks with Windows FIND and see bounded output and exit codes. Cancel stops the active check and skips remaining checks. |

Choose a folder each time. Selecting it lets Cove validate the path and metadata and take a read lock. Inspect the absolute file and action in the native dialog and choose **Approve once** within 60 seconds. Reject anything unexpected. Cove reads file contents only after approval and sends no local paths, contents or results back to the server. No local result sharing API is available. Use only a folder intended for this purpose. This is a Windows-login feature and the local user controls the approval.

The folder must be an ordinary fixed-drive path with simple names (ASCII letters, numbers, spaces, underscores, parentheses, periods and hyphens). Avoid cloud sync, links, reserved paths and active writers. Only the root index.html is used. The source viewer is read-only. The preview is a structural approximation. The checks count lines containing opening and closing title and body markers, including possible matches in comments. They cannot establish HTML validity, working gameplay or success of a project's own tests. No npm, Python, user code, shell or external applications are launched.

Checks require Windows x64 AppContainer, low-privilege policy and job support. Each process gets the approved bytes over stdin and only the system working directory. No project directory is mounted or granted. Each command gets a temporary OS sandbox profile and a 3-second execution budget. Unsupported isolation stops the check. No unrestricted retry exists. See `desktop/windows/LocalCheck.cs`. The current macOS target has no local action support.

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

1. Use a local, user-controlled folder outside cloud sync. Verify both release checksums, extract all eight Windows files, and close Cove Desktop before updating. Back up the existing unpacked Companion files. Replace their contents in the same extension folder with 1.1.6. Reload the same entry in `chrome://extensions`. Keep the installed ID and Chrome profile to preserve mappings.
2. With owner consent, open PowerShell in the extracted app folder and run `./Register-QuotaBridge.ps1 -ExtensionId YOUR_EXTENSION_ID` with that exact 32-letter ID. The script writes a manifest beside the host and registers it for this Windows user. There is no listener. Keep this folder in place.
3. In Companion Options, enable desktop sharing and grant the optional Native Messaging permission. Open Cove Desktop, sign in normally at `https://192.168.100.92:8445`, and open Quotas. Refresh readings from Chrome. The desktop requires an authenticated current free/ready catalog and shows Google rows only for matching models. Cloudflare is an account allocation. Mapping numbers follow the order within each provider. Nicknames and project identifiers stay in Chrome.
4. Only use this feature on a private Windows login. One Chrome profile at a time can share. The data belongs to that Windows login, not to one Cove identity. Anyone using the same login with access to the eligible Cove page can see the shared readings. Contact refreshes can reuse an older reading. Check the reading date and stale or paused labels. Losing permission or closing Chrome can leave data visible for up to 20 minutes after last contact. Expiry hides the readings and does not erase the file.
5. To disconnect, turn off sharing in Companion Options first. A successful revoke replaces the readings with a disabled record. Then run `./Register-QuotaBridge.ps1 -Unregister` from the original registered folder to remove its registration, manifest and local snapshot. Revoke Chrome's optional permission if desired. For rollback restore the previous unpacked files in place, reload and reopen the previous Desktop copy. No macOS bridge is included.

For offline integration QA use `./desktop/windows/build.ps1 -BridgeQA` with the pinned SDK, local playwright-core (`PLAYWRIGHT_PATH`), and local Chromium (`PLAYWRIGHT_BROWSERS_PATH` and `COVE_BROWSER=chromium`). Run both Node tests under `quota-companion`. The browser fixture uses simulated extension APIs and a real framed test host with isolated output. WebView2 serves synthetic requests in a temporary profile. Registration and the actual Chrome permission prompt require a separate authorized acceptance check.
