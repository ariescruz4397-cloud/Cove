Cove Quota Companion (private review edition)
1. Download and extract this ZIP into a permanent folder on your computer.
2. Chrome: open chrome://extensions. Enable Developer mode only if you choose to use the private unpacked extension. Click Load unpacked and select the extracted folder containing manifest.json. Review the permission prompts.
3. Click Cove Quota Companion / configure from the Cove Quotas page (http://127.0.0.1:4174/cove/quotas or http://127.0.0.1:4274/cove/quotas or https://192.168.100.92:8445/cove/quotas).
4. Add a nickname matching the connected Cove account. Open the relevant official quota dashboard and paste its URL. For Google, enter the exact selected project name to prevent cross-project mixing. Select auto refresh only if desired. Grant only the selected provider's dashboard permission.
5. Click Refresh now once. The optional ten-minute job runs only while Chrome is open and the mapping is enabled, pauses after an unverified read and can be resumed in settings. No inference calls, credentials, cookies or passwords are collected. Local-only snapshots. Google 1-day peaks are not live remaining balances. Cloudflare is a dated snapshot and may be rounded.
6. You can switch auto off, remove mappings, or disable/remove the extension via chrome://extensions.
The Chrome Web Store is not involved in this private free edition. No browser policies are modified.

Version 1.1.0: select a provider, Open official dashboard, choose the account or project and the Usage/Rate limits page, return to settings and select Use selected dashboard. Approve its read-only permission; then save. Existing mappings are retained.

Version 1.1.5: adds the exact MacNAS private HTTPS origin, preserves loopback ports, existing browser-local account mappings and read-only behavior. For an installed unpacked companion, back up and replace the files in the SAME folder, reload the existing extension from chrome://extensions, review the new MacNAS site permission if prompted, then refresh Cove. Do not remove the extension or create a second copy, which can lose access to existing mappings. Other ports, HTTP on MacNAS and unrelated sites are rejected by runtime checks.

Version 1.1.4: Google quota rows follow the current Cove free-only ready model catalog. Cloudflare remains a shared account allocation. Catalog reads use the browser's existing same-origin session and never collect authentication data. If the catalog cannot be verified, quota rows are hidden.

Version 1.1.6: optional local Windows Desktop quota sharing using the verified native bridge. No browser profile, cookies, tokens, provider URLs or project IDs are shared. Chrome settings require an explicit permission and opt-in. Shared projection expires after 20 minutes without bridge contact.

Use the paired Windows package. Back up the unpacked extension and replace its files in the same folder, then reload the same ID at chrome://extensions. Follow the desktop README to register the host for that ID. Use Companion Options to opt in and grant the optional Native Messaging permission. Keep the same Windows login and use only one sharing Chrome profile. Mapping numbers follow each provider's order. Nicknames stay in Chrome. The shared data is available to that Windows login across eligible Cove sessions. Do not use sharing on a shared login.

Turn off sharing before revoking the permission or unregistering. Expiry hides readings without deleting the local file. The desktop registration script with -Unregister removes its registration and snapshot. Use Chrome to refresh dashboard readings. The desktop uses its own Cove session to check model eligibility.
