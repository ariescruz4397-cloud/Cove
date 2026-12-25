<script lang="ts">
	import { displayModelName } from '$lib/cove/api';
	import { onMount } from 'svelte';
	import { user, theme } from '$lib/stores';
	import { setTheme } from '$lib/utils/theme';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import { coveApi, extractCoveErrorMessage } from '$lib/cove/api';

	let st: any = null;
	let s: any = null;
	let sessionInfo: any = null;
	let error = '';
	let loading = true;

	function setPreference(pref: string) {
		setTheme(pref);
	}

	onMount(async () => {
		try {
			[st, s, sessionInfo] = await Promise.all([
				coveApi('/status'),
				coveApi('/settings'),
				coveApi('/session')
			]);
		} catch (err) {
			error = extractCoveErrorMessage(err);
		} finally {
			loading = false;
		}
	});
</script>

<CoveShell
	title="Settings"
	subtitle="Theme preference, native session scope, blockers, limits and rollback"
	selectedLabel={st?.selected?.profile || ''}
	routerReady={st?.routerReady ?? null}
	providerMode={st?.providerMode || ''}
	userRole={$user?.role || ''}
>
	{#if loading}
		<section class="card"><h2>Loading settings</h2><p class="muted">Reading Cove settings…</p></section>
	{:else if error}
		<section class="card">
			<h2>Settings unavailable</h2>
			<div class="callout crit" role="alert">{error}</div>
		</section>
	{:else}
		<div class="grid cols-2">
			<section class="card">
				<h2>Appearance</h2>
				<div class="seg" role="group" aria-label="Theme preference">
					<button type="button" aria-pressed={$theme === 'light'} on:click={() => setPreference('light')}>Light</button>
					<button type="button" aria-pressed={$theme === 'dark'} on:click={() => setPreference('dark')}>Dark</button>
					<button type="button" aria-pressed={$theme === 'system'} on:click={() => setPreference('system')}>System</button>
				</div>
				<p class="muted">
					Uses Cove's shared theme and applies across the whole interface. Light and dark Cove surfaces share the staging tokens: surfaces, text, accent, status colors, spacing, radii and focus rings.
				</p>
			</section>

			<section class="card">
				<h2>Session &amp; mode</h2>
				<div class="row">
					<span class="badge ok">Authenticated (native)</span>
					<span class="badge ok">Free-only</span>
					<span class="badge {st?.providerMode === 'live' ? 'accent' : 'warn'}">
						{st?.providerMode === 'live' ? 'Live provider mode' : 'Fixture / offline provider mode'}
					</span>
				</div>
				<p class="muted">
					Cove uses authenticated private sessions. Provider keys are stored only by Cove Router's managed configuration, never in browser storage or returned in API payloads. Sign out from Cove's profile menu.
				</p>
				<dl class="stack" style="margin:0">
					<div class="spread"><dt class="muted">Auth mode</dt><dd class="mono" style="margin:0">{sessionInfo?.authMode || 'open-webui-native-session'}</dd></div>
					<div class="spread"><dt class="muted">Mode</dt><dd class="mono" style="margin:0">{st?.mode}</dd></div>
					<div class="spread"><dt class="muted">Scope</dt><dd class="mono" style="margin:0">{st?.scope}</dd></div>
					<div class="spread"><dt class="muted">Provider mode</dt><dd class="mono" style="margin:0">{st?.providerMode}</dd></div>
					<div class="spread"><dt class="muted">Selected route</dt><dd class="mono" style="margin:0">{st?.selected?.profile ? displayModelName(st.selected.profile) : 'None'}</dd></div>
				</dl>
				<p class="muted">{st?.workspaceIsolation}</p>
				<small class="muted">{st?.branding}</small>
			</section>

			<section class="card">
				<h2>Blockers and runtime</h2>
				{#if st?.blockers?.length}
					<ul class="list">
						{#each st.blockers as b, i (i)}
							<li>
								<span><strong>{b.title}</strong><br /><small class="muted">{b.detail}</small></span>
								<span class="badge {b.severity === 'block' ? 'crit' : b.severity === 'warn' ? 'warn' : 'info'}">
									{b.severity === 'block' ? 'blocker' : b.severity === 'warn' ? 'warning' : 'info'}
								</span>
							</li>
						{/each}
					</ul>
				{:else}
					<p class="muted">No blockers reported.</p>
				{/if}
				<div class="row">
					<span class="badge {st?.routerReady ? 'ok' : 'crit'}">Cove Router {st?.routerReady ? 'ready' : 'unavailable'}</span>
					<span class="badge ok">Cove ready</span>
					<span class="badge warn">Browser verifier unavailable</span>
				</div>
				<div class="row">
					<span class="badge {st?.engines?.claude?.available ? 'ok' : 'warn'}">Claude {st?.engines?.claude?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {st?.engines?.codex?.available ? 'ok' : 'warn'}">Codex {st?.engines?.codex?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {st?.engines?.opencode?.available ? 'ok' : 'warn'}">OpenCode {st?.engines?.opencode?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {st?.engines?.antigravity?.available ? 'ok' : 'warn'}">Antigravity {st?.engines?.antigravity?.available ? 'ready' : 'unavailable'}</span>
				</div>
				{#if st?.engines?.claude && !st.engines.claude.available}
					<small class="muted">Claude: {st.engines.claude.reason}</small>
				{/if}
				{#if st?.engines?.codex && !st.engines.codex.available}
					<small class="muted">Codex: {st.engines.codex.reason}</small>
				{/if}
				<small class="muted">{st?.provider?.label || ''}</small>
			</section>

			<section class="card">
				<h2>Official CLI engine runtime</h2>
				<p class="muted">
					Claude Code and Codex run only via the official pinned CLI binaries inside a genuine Linux bubblewrap OS sandbox
					(--unshare-net, private loopback relay to a per-job Unix gateway broker, read-only system/CLI mounts, CapEff=0, NoNewPrivs=1).
					Custom HTTP tool loops are retired and never impersonate CLIs.
				</p>
				<ul class="list">
					<li>
						<span><strong>Claude Code</strong> <small class="mono muted">pinned {st?.cliEngines?.claude?.pinnedVersion || '2.1.358'}</small></span>
						<span class="badge {st?.engines?.claude?.available ? 'ok' : 'warn'}">{st?.engines?.claude?.available ? 'available' : 'disabled'}</span>
					</li>
					<li>
						<span><strong>Codex</strong> <small class="mono muted">pinned {st?.cliEngines?.codex?.pinnedVersion || '0.180.0'}</small></span>
						<span class="badge {st?.engines?.codex?.available ? 'ok' : 'warn'}">{st?.engines?.codex?.available ? 'available' : 'disabled'}</span>
					</li>
				</ul>
				{#if st?.cliEngines?.claude && !st.cliEngines.claude.available}
					<small class="muted">Claude Code: {st.cliEngines.claude.reason}</small>
				{/if}
				{#if st?.cliEngines?.codex && !st.cliEngines.codex.available}
					<small class="muted">Codex: {st.cliEngines.codex.reason}</small>
				{/if}
				<small class="mono muted">Sandbox backend check: {st?.cliEngines?.claude?.checks?.osSandbox?.available ? 'bwrap verified' : (st?.cliEngines?.claude?.checks?.osSandbox?.reason || 'bwrap unavailable')}</small>
			</section>

			<section class="card">
				<h2>Rollback and limits</h2>
				<p>{s?.rollback}</p>
				<dl class="stack" style="margin:0">
					<div class="spread"><dt class="muted">Prompt character limit</dt><dd class="mono" style="margin:0">{s?.limits?.chatChars}</dd></div>
					<div class="spread"><dt class="muted">Request body bytes</dt><dd class="mono" style="margin:0">{s?.limits?.bodyBytes}</dd></div>
					<div class="spread"><dt class="muted">Attachments per request</dt><dd class="mono" style="margin:0">{s?.limits?.uploads}</dd></div>
					<div class="spread"><dt class="muted">Sandbox timeout</dt><dd class="mono" style="margin:0">{s?.limits?.sandboxTimeoutSec}s</dd></div>
					<div class="spread"><dt class="muted">Workspace metadata encrypted</dt><dd class="mono" style="margin:0">{String(s?.store?.encrypted)}</dd></div>
				</dl>
				<p class="muted">{s?.store?.location}</p>
			</section>
		</div>
	{/if}
</CoveShell>
