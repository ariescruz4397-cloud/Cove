<script lang="ts">
	import { onMount } from 'svelte';
	import QuotaCompanionSetup from '$lib/components/cove/QuotaCompanionSetup.svelte';
	import { user } from '$lib/stores';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import { coveApi, quotaPercent, quotaTone, extractCoveErrorMessage, displayProviderName, displayModelName, friendlyCoveText } from '$lib/cove/api';

	let data: any = null;
	let status: any = null;
	let loading = true;
	let refreshing = false;
	let error = '';
	let companionSlot: HTMLDivElement;
	// Keep a single provider view. Only suppress a dashboard-only placeholder when
	// the installed read-only companion actually renders that provider's reading,
	// and there is just one matching account/meter family.
	function duplicateClass(q: any, rows: any[]): string {
		if (q.kind !== 'dashboard' || q.used != null || q.limit != null) return '';
		const name = displayProviderName(q.provider, q.label);
		if (rows.filter(r => displayProviderName(r.provider,r.label) === name).length !== 1) return '';
		return name === 'Google AI Studio' ? 'cove-duplicate-google'
			: name === 'Cloudflare Workers AI' ? 'cove-duplicate-cloudflare' : '';
	}

	$: items = (data?.quotas || (Array.isArray(data) ? data : [])).filter((q:any) => q.kind !== 'disconnected');

	const KIND_LABELS: Record<string, string> = {
		disconnected: 'Disconnected',
		dashboard: 'Dashboard only',
		unsupported: 'Unsupported meter',
		unavailable: 'No meter available',
		rate_headers: 'Rate headers',
		openrouter: 'Free requests / day',
		provider_meter: 'Provider reported', dashboard_snapshot: 'Dashboard snapshot'
	};

	function bigLabel(q: any, pct: number | null): string {
		if (q.remaining != null && Number.isFinite(q.remaining)) return `${Number(q.remaining).toLocaleString()} left`;
		if (q.used != null && q.limit != null && Number.isFinite(q.limit-q.used)) return `${Math.max(0,q.limit-q.used).toLocaleString()} left`;
		if (pct !== null) return q.limit ? `${Math.round(pct)}%` : 'Observed';
		const map: Record<string, string> = {
			dashboard: 'Dashboard',
			unavailable: 'No meter',
			disconnected: 'Offline',
			unsupported: 'Unsupported',
			rate_headers: 'Observed',
			openrouter: 'Unknown'
		};
		return map[q.kind] || 'Unknown';
	}

	async function loadQuotas(refresh = false) {
		if (refresh) refreshing = true;
		try {
			if (refresh) data = await coveApi('/quotas/refresh', { method: 'POST', body: {} });
			else data = await coveApi('/quotas');
			error = '';
		} catch (err) {
			data = null;
			error = extractCoveErrorMessage(err);
		} finally {
			loading = false;
			refreshing = false;
		}
	}

	onMount(() => {
		// The existing companion prepends its panel to the page. Move only that
		// identified panel into the dedicated slot, without reading private data.
		const root = companionSlot?.closest('#cove-main');
		const place = () => {
			const panel = root?.querySelector(':scope > .cqc-panel[data-path="/cove/quotas"]');
			if (panel && companionSlot?.isConnected) companionSlot.append(panel);
		};
		const observer = new MutationObserver(place);
		if (root) observer.observe(root, {childList:true});
		place();
		void (async () => {
			status = await coveApi('/status').catch(() => null);
			await loadQuotas(true);
		})();
		return () => observer.disconnect();
	});
</script>

<CoveShell
	title="Quotas"
	subtitle="Honest quota states from FCC — never estimated or faked"
	selectedLabel={status?.selected?.profile || ''}
	routerReady={status?.routerReady ?? null}
	providerMode={data?.source || status?.providerMode || ''}
	userRole={$user?.role || ''}
>
	<section class="card">
		<div class="card-head">
			<div class="row">
				<span class="badge info">Direct meters · {data?.source || data?.providerMode || 'Cove Router'}</span>
				
			</div>
			<button class="btn quiet" type="button" disabled={refreshing} on:click={() => loadQuotas(true)}>
				<svg aria-hidden="true"><use href="#i-refresh"></use></svg>{refreshing ? 'Refreshing…' : 'Refresh direct meters'}
			</button>
		</div>
		{#if error}
			<div class="callout crit" role="alert">{error}</div>
		{/if}
	</section>


	{#if loading}
		<section class="card"><h2>Reading quota meters</h2><p class="muted">Loading from Cove Router…</p></section>
	{:else}
		{#if !items.length}<section class="card"><p class="muted">No connected provider quota meters yet. Connect a provider in Providers &amp; routing.</p></section>{/if}
		<div class="grid direct-meters">
			{#each items as q, i (i)}
				{@const pct = quotaPercent(q.used, q.limit)}
				{@const tone = quotaTone(q.used, q.limit)}
				<section class="card {duplicateClass(q, items)}">
					<div class="spread">
						<strong>{displayProviderName(q.provider,q.label)}</strong>
						<span class="badge {q.kind === 'openrouter' || q.kind === 'rate_headers' ? tone || 'info' : ''}">
							{KIND_LABELS[q.kind] || q.kind}
						</span>
					</div>
					<small class="muted">{q.model ? displayModelName(q.model) : ''}</small>
					<p class="big">{q.stale ? 'Last reading' : bigLabel(q, pct)}</p>
					{#if pct !== null}
						<progress class="bar {tone}" max="100" value={Math.round(pct)} aria-label="{Math.round(pct)}% used"></progress>
					{/if}
					<small class="muted">
						{#if q.used != null && q.limit != null}
							{q.used.toLocaleString()} used of {q.limit.toLocaleString()} {q.unit || ''}
						{:else}
							{friendlyCoveText(q.detail || 'No numeric quota balance reported by this provider.')}
						{/if}
					</small>
					{#if q.scope}<small class="muted">{q.scope}</small>{/if}
                    {#if q.stale}<span class="badge warn">Stale snapshot · refresh to check</span>{/if}
                    {#if q.kind === 'openrouter' && !q.resetAt}<small class="muted">Daily reset time unavailable</small>{/if}
					{#if q.resetAt}<small class="muted">Resets {new Date(q.resetAt).toLocaleString()}</small>{/if}
					<small class="muted mono">
						source: {q.source || 'none'} · fetched: {q.fetchedAt || q.observedAt || 'never'}
					</small>
					{#if q.dashboardUrl}<a class="btn quiet" href={q.dashboardUrl} target="_blank" rel="noopener noreferrer">Open provider dashboard</a>{/if}
					{#if q.cooldownSeconds}<span class="badge warn">Local retry cooldown · {q.cooldownSeconds}s at refresh</span>{/if}
					{#if q.availability}
						<span class="badge">availability: {q.availability}</span>
					{/if}
					{#if q.counters && Object.keys(q.counters).some((k) => q.counters[k] !== null && q.counters[k] !== undefined)}
						<small class="muted mono">{#each Object.entries(q.counters).filter(([k,v]) => v != null && (k.endsWith('_remaining') || k.endsWith('_limit'))) as [name,value]}<span class="badge">{name.replaceAll('_',' ')}: {value}</span> {/each}</small>
					{/if}
				</section>
			{/each}
		</div>
	{/if}
	<div id="cove-quota-companion-slot" bind:this={companionSlot}></div>
	<QuotaCompanionSetup hideWhenInstalled={true} />
	{#if !loading}
		<section class="card">
			<details><summary>How these meters work</summary>
			<p class="muted">
				Meters are built by Cove Router from provider configuration, OpenRouter's <code>/api/v1/key</code> report, observed rate-limit response headers, or explicit unavailability markers. Providers without a readable numeric meter are labelled Disconnected, Dashboard only, Unsupported, or No meter — Cove never estimates balances or shows fake percentages. Rate-header snapshots reflect recent response headers, not a running daily balance.
			</p></details>
		</section>
	{/if}

</CoveShell>

<style>
	.direct-meters { grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr)); }
	#cove-quota-companion-slot:empty { display: none; }
	:global(#cove-main[aria-label="Quotas"]:has(.cqc-panel .cqc-account table) .cove-duplicate-google),
	:global(#cove-main[aria-label="Quotas"]:has(.cqc-panel .cqc-account progress) .cove-duplicate-cloudflare) {
		display: none !important;
	}
</style>
