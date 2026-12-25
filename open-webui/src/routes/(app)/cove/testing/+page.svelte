<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { goto } from '$app/navigation';
	import { user } from '$lib/stores';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import { coveApi, extractCoveErrorMessage, failureKindLabel, displayModelName, displayProviderName, friendlyCoveText } from '$lib/cove/api';
	import { showCoveToast } from '$lib/cove/stores';

	let routing: any = null;
	let activity: any = null;
	let status: any = null;
	let targets: { value: string; label: string; kind: string; id: string }[] = [];
	let selectedTarget = '';
	let capability = 'chat';
	let cliTesting = false;
	let cliEngine: 'claude' | 'codex' | 'opencode' | 'antigravity' = 'claude';
	$: cliTarget = targets.find(t => t.value === selectedTarget && t.kind === 'model');
	let testBusy = false;
	let testError = '';
	let testNotice = '';
	let loading = true;
	let pollTimer: ReturnType<typeof setTimeout> | null = null;

	$: test = activity?.test;
	$: resultEntries = test?.results ? Object.entries(test.results) : [];
	$: isPending = !!test?.pending || testBusy;

	async function loadAll() {
		const [rt, ac, st] = await Promise.all([coveApi('/routing'), coveApi('/activity'), coveApi('/status')]);
		routing = rt;
		activity = ac;
		status = st;
		targets = [
			...(rt?.combos || []).map((c: any) => ({
				value: `combo:${c.id}`,
				label: `Combo · ${c.name}`,
				kind: 'combo',
				id: c.id
			})),
			...(rt?.models || [])
				.filter((m: any) => m.ready)
				.map((m: any) => ({
					value: `model:${m.id}`,
					label: `Model · ${displayModelName(m.model)} · ${displayProviderName(m.provider,m.providerLabel)}`,
					kind: 'model',
					id: m.id
				})),
			...(rt?.connections || [])
				.filter((p: any) => p.configured)
				.map((p: any) => ({
					value: `provider:${p.provider}`,
					label: `Provider · ${displayProviderName(p.provider,p.name)}`,
					kind: 'provider',
					id: p.provider
				}))
		];
		if (!selectedTarget && targets.length) selectedTarget = targets[0].value;
	}

	async function refreshActivityOnly() {
		try {
			activity = await coveApi('/activity');
		} catch {
			// ignore transient poll failure
		}
	}

	function schedulePoll() {
		if (pollTimer) clearTimeout(pollTimer);
		pollTimer = setTimeout(async () => {
			await refreshActivityOnly();
			if (activity?.test?.pending) schedulePoll();
			else {
				testBusy = false;
				try {
					await loadAll();
				} catch {
					// ignore
				}
			}
		}, 1000);
	}

	async function runSelfTest() {
		const target = targets.find((t) => t.value === selectedTarget);
		testError = '';
		testNotice = '';
		if (!target) {
			testError = 'Select a combo, ready model or configured provider target first.';
			return;
		}
		testBusy = true;
		try {
			const body: any = { kind: target.kind, id: target.id, capability };
			// Synthetic probes use fixed, non-personal fixtures on the gateway.
			await coveApi('/testing/run', { method: 'POST', body });
			testNotice = `Test job accepted for ${target.label} (${capability}). Waiting for free-route results…`;
			await refreshActivityOnly();
			schedulePoll();
		} catch (err) {
			testBusy = false;
			testError = extractCoveErrorMessage(err);
		}
	}

	async function runCliVerification() {
		if (!cliTarget || cliTesting || status?.engines?.[cliEngine]?.available !== true) return;
		if ((cliEngine === 'opencode' || cliEngine === 'antigravity') && !status.engines[cliEngine].allowedProfiles?.includes('model:' + cliTarget.id)) { return; }
		cliTesting = true;
		testError = '';
		try {
			const out = await coveApi('/code/send', {method:'POST', body:{
				engine: cliEngine, profile: 'model:' + cliTarget.id,
				text: 'Cove CLI verification: create only cove-cli-check.txt with exactly COVE-CLI-OK. Read it back, then finish. Do not modify other files or make network requests.',
				operation_id: crypto.randomUUID()
			}});
			await goto('/?coveEngine=' + cliEngine + '&coveProject=' + encodeURIComponent(out.chat.id));
		} catch(err) {
			testError = extractCoveErrorMessage(err);
		} finally { cliTesting = false; }
	}

	function categoryLabel(cat: string | undefined | null): string {
		if (!cat) return '';
		const map: Record<string, string> = {
			quota: 'Quota / rate limit (transient)',
			rate_limit: 'Quota / rate limit (transient)',
			transport: 'Transport failure',
			auth: 'Authentication / credential issue',
			eligibility: 'Route eligibility (not a model defect)',
			model_defect: 'Model capability/response defect',
			ok: 'Passed'
		};
		return map[cat] || cat;
	}

	onMount(async () => {
		try {
			await loadAll();
		} catch (err) {
			testError = extractCoveErrorMessage(err);
		} finally {
			loading = false;
		}
	});

	onDestroy(() => {
		if (pollTimer) clearTimeout(pollTimer);
	});
</script>

<CoveShell
	title="Testing & Activity"
	subtitle="Capability tests, failure categories, recent requests and runtime health"
	selectedLabel={status?.selected?.profile || ''}
	routerReady={status?.routerReady ?? null}
	providerMode={activity?.providerMode || status?.providerMode || ''}
	userRole={$user?.role || ''}
>
	{#if loading}
		<section class="card"><h2>Loading Testing &amp; Activity</h2><p class="muted">Reading tests and activity from Cove Router…</p></section>
	{:else}
		<div class="grid cols-2">
			<section class="card">
				<h2>Free route capability test</h2>
				<p class="muted">
					Synthetic chat, tool-call, image and file probes run through Cove Router. A tool-call pass is not proof of a Claude Code or Codex file build. Live and fixture results are labeled separately.
				</p>
				<div class="grid cols-2">
					<div class="stack">
						<label class="muted" for="testTargetSelect">Target</label>
						<select id="testTargetSelect" bind:value={selectedTarget} aria-label="Test target">
							{#each targets as t (t.value)}
								<option value={t.value}>{t.label}</option>
							{/each}
							{#if !targets.length}<option value="">No targets available yet</option>{/if}
						</select>
					</div>
					<div class="stack">
						<label class="muted" for="testCapSelect">Capability</label>
						<select id="testCapSelect" bind:value={capability} aria-label="Capability">
							<option value="chat">Chat</option>
							<option value="code">Tool-call probe</option>
							<option value="image">Image</option>
							<option value="file">File</option>
						</select>
					</div>
				</div>
				<div class="callout">Probes use fixed synthetic input, not your conversations.</div>
				<details class="cove-disclosure">
					<summary>Verify a real coding engine</summary>
					<p class="muted">Select one free model above. A verification creates a tiny isolated project, writes a known marker file, and checks official CLI provenance and actual file contents. It consumes that model's free quota.</p>
					<div class="row">
						<select aria-label="Engine to verify" bind:value={cliEngine}>
							<option value="claude">Claude Code</option>
							<option value="codex">Codex</option>
							<option value="opencode" disabled={status?.engines?.opencode?.available !== true}>OpenCode</option>
							<option value="antigravity" disabled={status?.engines?.antigravity?.available !== true}>Antigravity</option>
						</select>
						<button class="btn quiet" type="button" disabled={!cliTarget || cliTesting || status?.engines?.[cliEngine]?.available !== true || ((cliEngine === 'opencode' || cliEngine === 'antigravity') && !status?.engines?.[cliEngine]?.allowedProfiles?.includes('model:' + cliTarget?.id))} on:click={runCliVerification}>
							{cliTesting ? 'Starting…' : 'Verify selected model with engine'}
						</button>
					</div>
				</details>

				{#if testError}
					<div class="callout crit" role="alert">{testError}</div>
				{/if}
				{#if testNotice}
					<div class="callout" role="status">{testNotice}</div>
				{/if}

				<div class="row">
					<button class="btn" type="button" disabled={isPending || !selectedTarget} on:click={runSelfTest}>
						<svg aria-hidden="true"><use href="#i-play"></use></svg>
						{isPending ? 'Test running…' : 'Run free test'}
					</button>
				</div>

				{#if test}
					{#if test.pending}
						<p class="muted">Waiting for the free route…</p>
					{:else}
						<div class="row">
							<span class="badge {test.ok ? 'ok' : 'crit'}">{test.ok ? 'Passed' : 'Failed'}</span>
							{#if test.model}<span class="badge info">{test.ok ? "served by" : "attempted"} {displayModelName(test.model)}</span>{/if}
							{#if test.status}<span class="badge">HTTP {test.status}</span>{/if}
							{#if test.source}<span class="badge {test.source === 'live' ? 'accent' : 'warn'}">source: {test.source}</span>{/if}
							{#if test.attempts?.length}<span class="badge">{test.attempts.length} attempt(s)</span>{/if}
						</div>
						{#if test.reply}
							<pre class="mono">{test.reply}</pre>
						{:else if test.message}
							<p class="muted">{friendlyCoveText(test.message)}{test.category ? ' · ' + categoryLabel(test.category) : ''}</p>
						{/if}
					{/if}

					{#if resultEntries.length}
						<h3>Per-target capability results</h3>
						<div class="cove-table-wrap">
							<table>
								<thead>
									<tr>
										<th scope="col">Target</th>
										<th scope="col">Result</th>
										<th scope="col">Category</th>
										<th scope="col">Detail</th>
									</tr>
								</thead>
								<tbody>
									{#each resultEntries as [key, r] (key)}
										<tr>
											<td>{displayModelName(key)}</td>
											<td>
												<span class="badge {r.passed ? 'ok' : 'crit'}">{r.passed ? 'passed' : 'failed'}</span>
												{#if r.http_status}<small class="mono muted"> HTTP {r.http_status}</small>{/if}
											</td>
											<td>{categoryLabel(r.category) || '—'}</td>
											<td class="muted">{friendlyCoveText(r.detail || displayModelName(r.model) || '—')}<br /><small>{r.source || 'source unknown'} · {r.tested_at || 'time unknown'}</small></td>
										</tr>
									{/each}
								</tbody>
							</table>
						</div>
						<p class="muted">
							Transport and quota failures are reported separately from model capability defects. Retrying a rate-limited free route is a routing/failover matter, not evidence that the model is defective.
						</p>
					{/if}
				{:else}
					<p class="muted">No self-test has been recorded yet.</p>
				{/if}
			</section>

			<section class="card">
				<h2>Runtime health</h2>
				<div class="row">
					<span class="badge {activity?.runtime?.router ? 'ok' : 'crit'}">Cove Router {activity?.runtime?.router ? 'ready' : 'unavailable'}</span>
					<span class="badge ok">Open WebUI active</span>
					<span class="badge warn">Chromium verifier not configured</span>
					<span class="badge {activity?.providerMode === 'live' ? 'accent' : 'warn'}">Provider mode {activity?.providerMode || 'unknown'}</span>
				</div>
				<small class="muted">{activity?.provider?.label || 'Provider status unknown.'}</small>
				<div class="row">
					<span class="badge {status?.engines?.chat?.available ? 'ok' : 'crit'}">Ordinary Chat {status?.engines?.chat?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {activity?.engines?.claude?.available ? 'ok' : 'warn'}">Claude engine {activity?.engines?.claude?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {activity?.engines?.codex?.available ? 'ok' : 'warn'}">Codex engine {activity?.engines?.codex?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {status?.engines?.opencode?.available ? 'ok' : 'warn'}">OpenCode {status?.engines?.opencode?.available ? 'ready' : 'unavailable'}</span>
					<span class="badge {status?.engines?.antigravity?.available ? 'ok' : 'warn'}">Antigravity {status?.engines?.antigravity?.available ? 'ready' : 'unavailable'}</span>
				</div>
				{#if !activity?.engines?.claude?.available}
					<small class="muted">Claude: {activity?.engines?.claude?.reason || 'No ready tool-capable free model configured.'}</small>
				{/if}
				{#if !activity?.engines?.codex?.available}
					<small class="muted">Codex: {activity?.engines?.codex?.reason || 'No ready tool-capable free model configured.'}</small>
				{/if}
				<div class="callout">
					Browser interaction on previews is labelled <code>unverified_no_browser</code> unless a real headless browser run is performed. Offline preview checks verify entry and local asset paths only.
				</div>
			</section>
		</div>

		<section class="card">
			<h2>Recent requests</h2>
			{#if activity?.recent?.length}
				<div class="cove-table-wrap">
					<table>
						<thead>
							<tr>
								<th scope="col">Time</th>
								<th scope="col">Profile</th>
								<th scope="col">Status</th>
								<th scope="col">Served model</th>
								<th scope="col">Engine</th>
								<th scope="col">Duration / source</th>
								<th scope="col">Reason</th>
							</tr>
						</thead>
						<tbody>
							{#each activity.recent as x, i (i)}
								<tr>
									<td class="mono">{x.time || '—'}</td>
									<td class="mono">{displayModelName(x.profile)}</td>
									<td><span class="badge {x.status === 200 ? 'ok' : x.status === 429 ? 'warn' : 'crit'}">HTTP {x.status}</span></td>
									<td class="mono">{displayModelName(x.model)}</td>
									<td>{x.engine || '—'}</td>
									<td class="muted">{x.duration_ms != null ? x.duration_ms + ' ms' : '—'} · {x.source || '—'}</td>
									<td class="muted">{x.reason || '—'}{x.attempts > 1 ? ` (${x.attempts} attempts)` : ''}</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<p class="muted">No provider requests recorded yet.</p>
			{/if}
			<p class="muted">Status and fixed categories only. No prompts, replies or provider keys are shown in recent requests.</p>
		</section>
	{/if}
</CoveShell>
