<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { user } from '$lib/stores';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import { coveApi, filterModels, extractCoveErrorMessage, displayModelName, displayProviderName, friendlyCoveText } from '$lib/cove/api';
	import { showCoveToast } from '$lib/cove/stores';

	let routing: any = null;
	let status: any = null;
	let query = '';
	let testBusyId = '';
	let loading = true;
	let error = '';
	let pollTimer: ReturnType<typeof setTimeout> | null = null;

	$: rows = filterModels(routing?.models || [], query);
	$: combos = routing?.combos || [];

	async function loadRouting() {
		const [rt, st] = await Promise.all([coveApi('/routing'), coveApi('/status')]);
		routing = rt;
		status = st;
	}

	async function runModelTest(m: any, capability: string) {
		testBusyId = `${m.id}:${capability}`;
		error = '';
		try {
			await coveApi('/testing/run', {
				method: 'POST',
				body: { kind: 'model', id: m.id, capability }
			});
			showCoveToast(`Test started for ${displayModelName(m.model)} (${capability}). Running through a verified free route.`);
			schedulePoll();
		} catch (err) {
			error = extractCoveErrorMessage(err);
		} finally {
			testBusyId = '';
		}
	}

	function schedulePoll() {
		if (pollTimer) clearTimeout(pollTimer);
		pollTimer = setTimeout(async () => {
			try {
				await loadRouting();
			} catch {
				// keep last known data
			}
		}, 2000);
	}

	function testState(m: any, cap: string): string {
		return m.tests?.[cap]?.status || m.tests?.[cap]?.state || 'untested';
	}

	function testTone(s: string): string {
		if (s === 'passed') return 'ok';
		if (s === 'failed') return 'crit';
		return '';
	}

	onMount(async () => {
		try {
			await loadRouting();
		} catch (err) {
			error = extractCoveErrorMessage(err);
		} finally {
			loading = false;
		}
	});

	onDestroy(() => {
		if (pollTimer) clearTimeout(pollTimer);
	});
</script>

<CoveShell
	title="Model Catalog"
	subtitle="Verified free models only, capabilities, readiness and per-capability tests"
	selectedLabel={status?.selected?.profile || ''}
	routerReady={status?.routerReady ?? null}
	providerMode={status?.providerMode || ''}
	userRole={$user?.role || ''}
>
	{#if loading}
		<section class="card"><h2>Loading Model Catalog</h2><p class="muted">Reading free model profiles…</p></section>
	{:else}
		{#if error}
			<div class="callout crit" role="alert">{error}</div>
		{/if}

		<section class="card">
			<div class="card-head">
				<h2>Free model profiles</h2>
				<div class="row">
					<input
						type="search"
						placeholder="Filter models or providers"
						aria-label="Filter models"
						bind:value={query}
						style="max-width:280px"
					/>
					<span class="badge ok">Free models only</span>
					<span class="badge info">{rows.length} shown</span>
				</div>
			</div>
			<div class="cove-table-wrap">
				<table>
					<thead>
						<tr>
							<th scope="col">Model</th>
							<th scope="col">Provider</th>
							<th scope="col">Capabilities</th>
							<th scope="col">Readiness</th>
							<th scope="col">Capability probes (not CLI build tests)</th>
						</tr>
					</thead>
					<tbody>
						{#each rows as m (m.id)}
							<tr>
								<td>
									<strong>{displayModelName(m.model || m.name)}</strong>
								</td>
								<td>{displayProviderName(m.provider, (routing?.connections || []).find((p: any) => p.provider === m.provider)?.name)}</td>
								<td>
									<span class="badge ok">Free</span>
									{#if m.code}<span class="badge accent">Tool candidate</span>{:else}<span class="badge">Chat only</span>{/if}
									{#if m.capabilities?.image}<span class="badge info">Vision candidate</span>{/if}
									{#if m.capabilities?.file}<span class="badge info">File candidate</span>{/if}
								</td>
								<td>
									<span class="badge {m.ready && status?.providerMode === 'live' ? 'ok' : 'warn'}">{m.cooldownSeconds ? 'Cooling' : m.ready ? (status?.providerMode === 'live' ? 'Eligible' : 'Fixture only') : m.state}</span>
									{#if m.reason}<br /><small class="muted">{friendlyCoveText(m.reason)}</small>{/if}
								</td>
								<td>
									<div class="row">
										{#each ['chat', 'code', 'image', 'file'] as cap (cap)}
											<button
												class="btn quiet"
												type="button"
												style="padding:2px 6px;font-size:11px"
												disabled={!m.testable || !!testBusyId}
												title={[m.tests?.[cap]?.source || 'untested', m.tests?.[cap]?.tested_at, friendlyCoveText(m.tests?.[cap]?.detail || m.tests?.[cap]?.category), cap === 'code' ? 'Function-call probe; not a CLI build' : 'Synthetic capability fixture'].filter(Boolean).join(' · ')}
												on:click={() => runModelTest(m, cap)}
											>
												{cap === 'code' ? 'Tool call' : cap}: <span class="badge {testTone(testState(m, cap))}">{m.tests?.[cap]?.source === 'fixture' ? 'Fixture · ' : ''}{testState(m, cap)}</span>
											</button>
										{/each}
									</div>
								</td>
							</tr>
						{/each}
						{#if !rows.length}
							<tr><td colspan="5" class="muted">No free models match this filter. Connect a free provider or add profiles from Provider Routing.</td></tr>
						{/if}
					</tbody>
				</table>
			</div>
		</section>

		<section class="card">
			<h2>Combos and pools</h2>
			<div class="cove-table-wrap">
				<table>
					<thead>
						<tr>
							<th scope="col">Combo</th>
							<th scope="col">Strategy</th>
							<th scope="col">Targets</th>
						</tr>
					</thead>
					<tbody>
						{#each combos as c (c.id)}
							<tr>
								<td><strong>{c.name}</strong></td>
								<td>{c.strategy || 'priority'} · {c.fallback ? 'fallback on' : 'fallback off'}</td>
								<td>
									<div class="row">
										{#each c.targets || [] as t}
											<span class="badge {t.state === 'ready' ? 'ok' : 'warn'}">{displayModelName(t.model)} · {t.state}</span>
										{/each}
										{#if !c.targets?.length}<span class="badge warn">no targets</span>{/if}
									</div>
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		</section>
	{/if}
</CoveShell>
