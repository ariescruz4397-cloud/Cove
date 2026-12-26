<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { accountQuotaStatus } from '$lib/cove/quotaStatus';
	import { user } from '$lib/stores';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import {
		coveApi,
		statusLabel,
		extractCoveErrorMessage,
		displayModelName,
		displayProviderName,
		friendlyCoveText
	} from '$lib/cove/api';
	import { showCoveToast } from '$lib/cove/stores';

	const PROVIDER_OPTIONS = [
		{ value: 'open_router', label: 'OpenRouter (free models)' },
		{ value: 'google', label: 'Google AI Studio (Gemini free tier)' },
		{ value: 'cloudflare', label: 'Cloudflare Workers AI (free neurons)' },
		{ value: 'groq', label: 'GroqCloud (free plan)' },
		{ value: 'sambanova', label: 'SambaNova (developer evaluation)' },
		{ value: 'kilo', label: 'Kilo Gateway (free models)' },
		{ value: 'routeway', label: 'Routeway (free models)' },
		{ value: 'clod', label: 'CLōD ($0 sandbox only)' },
		{ value: 'modelscope', label: 'ModelScope (first-party free)' },
		{ value: 'nvidia_nim', label: 'NVIDIA NIM (developer evaluation)' },
		{ value: 'cohere', label: 'Cohere (free trial evaluation)' },
		{ value: 'ollama', label: 'Ollama (private loopback)' },
		{ value: 'lmstudio', label: 'LM Studio (private loopback)' },
		{ value: 'llamacpp', label: 'llama.cpp (private loopback)' }
	];

	let status: any = null;
	let routing: any = null;
	let connections: any[] = [];
	let researchProviders: any[] = [];
	let providerMutationBusy = false;
	let pendingDelete: any = null;
	let noPaidFallbackConfirmed = false;
	let freeCredentialConfirmed = false;
	let quotaRows: any[] = [];
	let loading = true;
	let error = '';

	// Provider connect state
	let connectProvider = 'open_router';
	let connectKey = '';
    function clearProviderKey() {
        connectKey = '';
        const input = document.getElementById('providerKeyInput') as HTMLInputElement | null;
        if (input) input.value = '';
    }
	let connectAccount = '';
	let connectNickname = '';
	let subscription: any = null;
	let subscriptionBusy=false;
	let subscriptionError='';
	let subscriptionTimer: ReturnType<typeof setTimeout> | null = null;
	let confirmDisconnect = false;
	let disposed = false;

	function selectProvider(value: string) {
		clearProviderKey();
		connectProvider = value;
		connectError = connectMessage = connectNickname = companionProvider = connectAccount = '';
		verifyConnection = existingCloudflareAccount = noPaidFallbackConfirmed = freeCredentialConfirmed = freeConfirmed = false;
		confirmDisconnect = false;
		connectBaseUrl = localDefaultUrl(value);
	}

	async function loadSubscription() {
		await subscriptionAction('status');
	}

	async function subscriptionAction(action: 'status' | 'connect' | 'cancel' | 'disconnect') {
		if (disposed || !isAdmin || subscriptionBusy) return;
		if (action !== 'status' && (!subscriptionSelected || subscription?.enabled !== true)) return;
		if (action === 'disconnect' && (!confirmDisconnect || subscription.connected !== true)) return;
		if (subscriptionTimer) clearTimeout(subscriptionTimer);
		subscriptionBusy = true;
		subscriptionError = '';
		const wasConnected = subscription?.connected === true;
		try {
			const result = action === 'status'
				? await coveApi('/subscription')
				: await coveApi('/subscription/' + action, { method: 'POST', body: {} });
			if (disposed) return;
			subscription = result;
			confirmDisconnect = false;
			if (result?.enabled === true && result.state === 'connecting') {
				subscriptionTimer = setTimeout(loadSubscription, 3000);
			}
			if (wasConnected !== (result?.connected === true)) await loadRoutingData();
		} catch (err) {
			if (action === 'status') subscription = null;
			subscriptionError = extractCoveErrorMessage(err);
		} finally {
			subscriptionBusy = false;
		}
	}
	let showAddProvider = false;
	let existingCloudflareAccount = false;
	let verifyConnection = false;
	let connectBaseUrl = '';
	let freeConfirmed = false;
	let connectBusy = false;
	let connectError = '';
	let connectMessage = '';
	let companionProvider = '';

	// Route selection state
	let selectMode: 'chat' | 'code' = 'chat';

	// Combo editor state
	let comboName = '';
	let comboStrategy = 'priority';
	let comboFallback = true;
	let comboTargets: string[] = [];
	let comboError = '';
	let comboSaving = false;

	// Catalog state
	let catalogConnection = '';
	let catalogRequest = 0;
	let catalogSearch = '';
	let catalogPage: any = null;
	let catalogError = '';
	let catalogBusy = false;
	let catalogTimer: ReturnType<typeof setTimeout> | null = null;

	$: isAdmin = $user?.role === 'admin';
	// Loopback providers have default URLs even before the user saves a connection.
	$: visibleConnections = connections.filter(p => !p.deleted && (
		p.configured || p.localEnabled || p.onboardedAccount || p.canReconnect ||
		p.state === 'restart_required' || (p.credentialPresent && !isLocalProvider(p.provider) && !p.local)
	));
	$: catalogOptions = visibleConnections.filter(p => p.configured && !p.disconnected);
	$: managedConnections = connections.some(p => !p.deleted && String(p.provider).startsWith('custom_'));
	$: remoteProvider = !isLocalProvider(connectProvider);
	$: batchProvider = ['clod','modelscope','nvidia_nim','cohere'].includes(connectProvider);
	$: extraProvider = ['groq','sambanova','kilo','routeway'].includes(connectProvider) || batchProvider;
	$: providerNotice = connections.find(p => p.provider === connectProvider);
	$: selectedResearch = researchProviders.find(p => connectProvider === 'research:' + p.name);
	$: subscriptionSelected = connectProvider === 'auth:chatgpt';
	$: readyModels = (routing?.models || []).filter((m: any) =>
		m.ready && m.free === true && !m.subscription && m.provider !== 'openai_subscription'
	);
	$: selectedProfile = selectMode === 'chat' ? status?.selectedByMode?.chat : status?.selectedByMode?.code;

	function localDefaultUrl(p: string): string {
		if (p === 'ollama') return 'http://localhost:11434';
		if (p === 'lmstudio') return 'http://localhost:1234/v1';
		if (p === 'llamacpp') return 'http://localhost:8080/v1';
		return '';
	}

	function isLocalProvider(p: string): boolean {
		return p === 'ollama' || p === 'lmstudio' || p === 'llamacpp';
	}

	async function loadRoutingData() {
		const [st, rt, pr, quota] = await Promise.all([
			coveApi('/status'),
			coveApi('/routing'),
			coveApi('/providers'),
			coveApi('/quotas').catch(() => null)
		]);
		status = st;
		routing = rt;
		quotaRows = quota?.quotas || (Array.isArray(quota) ? quota : []);
		connections = pr?.providers || pr?.connections || rt?.connections || [];
		researchProviders = pr?.researchProviders || [];
		const connected = connections.filter(p => p.configured && !p.deleted && !p.disconnected);
		if (!connected.some(p => p.provider === catalogConnection)) {
			catalogConnection = connected[0]?.provider || '';
			catalogPage = null;
			catalogSearch = '';
		}
	}

	async function selectRoute(profile: string) {
		error = '';
		try {
			await coveApi('/routing/select', { method: 'POST', body: { profile, mode: selectMode } });
			await loadRoutingData();
			showCoveToast(`Selected free route for ${selectMode}: ${displayModelName(profile)}`);
		} catch (err) {
			error = extractCoveErrorMessage(err);
		}
	}

	async function submitConnect() {
		if (!isAdmin || connectBusy || providerMutationBusy || (extraProvider && !noPaidFallbackConfirmed) || (batchProvider && (!freeCredentialConfirmed || !providerNotice?.freeCredentialKind)) || !PROVIDER_OPTIONS.some(p => p.value === connectProvider) || (managedConnections && !['open_router', 'google', 'cloudflare'].includes(connectProvider))) return;
		companionProvider = '';
		connectError = '';
		connectMessage = '';
		const keyInput = document.getElementById('providerKeyInput') as HTMLInputElement | null;
		const key = (keyInput?.value || connectKey).trim();
		// Never keep secret material in component state or DOM longer than needed.
		if (keyInput) keyInput.value = '';
		connectKey = '';

		if (remoteProvider && !freeConfirmed) {
			connectError = 'Confirm this is a free-tier account with billing disabled before connecting.';
			return;
		}
		connectBusy = true;
		try {
			const body: any = managedConnections ? { provider: connectProvider, key, freeConfirmed, guardedAccount: true, accountLabel: connectNickname.trim(), verifyConnection, ...(connectProvider === 'cloudflare' ? {existingCloudflareAccount} : {}) } : { provider: connectProvider, key, freeConfirmed };
			if (extraProvider) body.noPaidFallbackConfirmed = noPaidFallbackConfirmed;
			if (batchProvider && freeCredentialConfirmed) body.freeCredentialKind = providerNotice?.freeCredentialKind;
			if (!managedConnections && connectProvider === 'cloudflare') body.account = connectAccount.trim();
			if (!managedConnections && !remoteProvider) body.base_url = (connectBaseUrl || localDefaultUrl(connectProvider)).trim();
			const out = await coveApi('/providers/connect', { method: 'POST', body });
			if (!out.restartRequired && ['google','cloudflare'].includes(body.provider)) companionProvider = body.provider;
			const parts = [
				`Saved ${out.name || out.provider} configuration.`,
				`Free models visible to Cove Router: ${out.total}.`,
				out.verified ? `Verification: ${out.verified}.` : ''
			].filter(Boolean);
			if (out.restartRequired) {
				connectMessage =
					parts.join(' ') +
					' The gateway requires a restart for credential environment changes to take effect (restartRequired=true). ' +
					(out.restartNote || '');
				connectError = '';
				showCoveToast('Saved to gateway configuration — restart Cove Router to apply credential change.');
			} else {
				connectMessage = parts.join(' ');
			}
			await loadRoutingData();
			if (connections.some(p => p.provider === out.connection && p.configured && !p.deleted && !p.disconnected))
				catalogConnection = out.connection;
			await loadCatalog(true);
			connectNickname = ''; freeConfirmed = false; noPaidFallbackConfirmed = false; freeCredentialConfirmed = false; verifyConnection = false; existingCloudflareAccount = false;
		} catch (err) {
			connectError = extractCoveErrorMessage(err);
		} finally {
			connectBusy = false;
		}
	}

	async function reconnect(p: any) {
		if (!isAdmin || providerMutationBusy) return;
		providerMutationBusy = true; error = '';
		try {
			await coveApi('/providers/reconnect', {method:'POST', body:{provider:p.provider}});
			await loadRoutingData(); await loadCatalog(true);
			showCoveToast('Provider reconnected.');
		} catch (err) { error = extractCoveErrorMessage(err); }
		finally { providerMutationBusy = false; }
	}
	async function deleteProvider(p: any) {
		if (!isAdmin || providerMutationBusy || pendingDelete?.provider !== p.provider) return;
		providerMutationBusy = true; error = '';
		try {
			const out = await coveApi('/providers/delete', {method:'POST', body:{provider:p.provider, confirmDelete:true}});
			pendingDelete = null;
            clearProviderKey();
            if (p.provider === connectProvider) connectAccount = '';
            comboTargets = comboTargets.filter(t => !t.startsWith(p.fccProvider + '/'));
			await loadRoutingData(); await loadCatalog(true);
			showCoveToast(out.restartRequired ? 'Deleted saved connection; router restart required to clear active credentials.' : 'Deleted provider connection and model approvals.');
		} catch (err) { error = extractCoveErrorMessage(err); }
		finally { providerMutationBusy = false; }
	}
	async function disconnect(p: any) {
        if (!isAdmin || providerMutationBusy || connectBusy) return;
        pendingDelete = null;
        providerMutationBusy = true;
		error = '';
		try {
			await coveApi('/providers/disconnect', { method: 'POST', body: { provider: p.provider } });
			showCoveToast(`Disconnected ${displayProviderName(p.provider,p.name)}.`);
			await loadRoutingData(); await loadCatalog(true);
		} catch (err) {
			error = extractCoveErrorMessage(err);
		} finally { providerMutationBusy = false; }
	}

	function toggleTarget(ref: string) {
		if (comboTargets.includes(ref)) comboTargets = comboTargets.filter((t) => t !== ref);
		else comboTargets = [...comboTargets, ref];
	}

	async function saveCombo() {
		comboError = '';
		if (!comboName.trim()) {
			comboError = 'Give the combo a name.';
			return;
		}
		if (!comboTargets.length) {
			comboError = 'Select at least one ready free model target.';
			return;
		}
		comboSaving = true;
		try {
			await coveApi('/routing/combos', {
				method: 'POST',
				body: {
					name: comboName.trim(),
					strategy: comboStrategy,
					fallback: comboFallback,
					targets: comboTargets
				}
			});
			comboName = '';
			comboTargets = [];
			await loadRoutingData();
			showCoveToast('Combo saved. Paid targets are always rejected.');
		} catch (err) {
			comboError = extractCoveErrorMessage(err);
		} finally {
			comboSaving = false;
		}
	}

	async function deleteCombo(c: any) {
		comboError = '';
		try {
			await coveApi(`/routing/combos/${encodeURIComponent(c.id)}`, { method: 'DELETE' });
			await loadRoutingData();
			showCoveToast(`Deleted combo ${c.name}.`);
		} catch (err) {
			comboError = extractCoveErrorMessage(err);
		}
	}

	async function loadCatalog(silent = false) {
		const request = ++catalogRequest;
		if (catalogTimer) clearTimeout(catalogTimer);
		catalogBusy = !silent;
		catalogError = '';
		if (!silent) catalogPage = null;
		if (!catalogConnection) {
			catalogBusy = false;
			catalogPage = null;
			return;
		}
		const connection = catalogConnection;
		try {
			const qs = new URLSearchParams({ connection });
			if (catalogSearch.trim()) qs.set('search', catalogSearch.trim());
			const page = await coveApi(`/routing/catalog?${qs.toString()}`);
			if (disposed || request !== catalogRequest || connection !== catalogConnection) return;
			catalogPage = page;
			if (catalogPage?.scan?.running) scheduleCatalogPoll();
		} catch (err) {
			if (request === catalogRequest) {
				catalogPage = null;
				catalogError = extractCoveErrorMessage(err);
			}
		} finally {
			if (request === catalogRequest) catalogBusy = false;
		}
	}

	function scheduleCatalogPoll() {
		if (catalogTimer) clearTimeout(catalogTimer);
		catalogTimer = setTimeout(() => loadCatalog(true), 1500);
	}

	async function scanCatalog() {
		catalogError = '';
		try {
			await coveApi('/routing/catalog/scan', { method: 'POST', body: { connection: catalogConnection, capability: 'chat' } });
			showCoveToast('Provider test started in Cove Router. Results appear below and on Testing & Activity.');
			await loadCatalog(true);
			scheduleCatalogPoll();
		} catch (err) {
			catalogError = extractCoveErrorMessage(err);
		}
	}

	async function addCatalogModel(m: any) {
		catalogError = '';
		try {
			await coveApi('/routing/catalog/add', {
				method: 'POST',
				body: { connection: catalogConnection, model: m.id }
			});
			showCoveToast(`Added free route for ${displayModelName(m.id)}.`);
			await Promise.all([loadCatalog(true), loadRoutingData()]);
		} catch (err) {
			catalogError = extractCoveErrorMessage(err);
		}
	}

	function statusBadgeClass(s: string): string {
		return s === 'ready' ? 'ok' : s === 'unconfigured' ? '' : 'warn';
	}

	function testBadgeClass(s: string | undefined): string {
		if (s === 'passed' || s === 'tested') return 'ok';
		if (s === 'failed') return 'crit';
		return '';
	}

	onMount(async () => {
		loadSubscription().catch(()=>{});
		try {
			await loadRoutingData();
			await loadCatalog(true);
		} catch (err) {
			error = extractCoveErrorMessage(err);
		} finally {
			loading = false;
		}
	});

	onDestroy(() => {
		disposed = true;
		if (subscriptionTimer) clearTimeout(subscriptionTimer);
		if (catalogTimer) clearTimeout(catalogTimer);
	});
</script>

<CoveShell
	title="Cove Router"
	subtitle="Manage free providers, routing order and model pools"
	selectedLabel={selectedProfile || ''}
	routerReady={status?.routerReady ?? null}
	providerMode={status?.providerMode || ''}
	userRole={$user?.role || ''}
>
	{#if loading}
		<section class="card"><h2>Loading Provider Routing</h2><p class="muted">Reading free-only routing state…</p></section>
	{:else}
		{#if error}
			<div class="callout crit" role="alert">{error}</div>
		{/if}

		{#if subscription?.enabled === true && subscription.connected === true}
			<section class="card">
				<div class="spread"><h2>Connected accounts - ChatGPT</h2><span class="badge info">Subscription - manual selection only</span></div>
				<p class="muted">{subscription.models?.length || 0} discovered subscription models. Never included in the free-model pool.</p>
				{#if isAdmin}
					<button class="btn" type="button" disabled={connectBusy || providerMutationBusy || subscriptionBusy} on:click={() => { selectProvider('auth:chatgpt'); showAddProvider = true; setTimeout(() => document.getElementById('providerSelect')?.scrollIntoView({block:'center'}), 0); }}>Manage account</button>
				{/if}
			</section>
		{/if}

		<div class="grid cols-3">
			{#each visibleConnections as p (p.provider)}
				{@const quotaState = accountQuotaStatus(quotaRows, p.provider)}
				{@const stateLabel = p.state === 'restart_required' ? 'Restart required' : p.disconnected ? 'Disconnected' : quotaState || statusLabel(p)}
				<section class="card">
					<div class="spread">
						<strong>{displayProviderName(p.provider, p.name)}</strong>
						<span class="row">
							<span class="dot {p.state === 'ready' && !quotaState ? 'ok' : 'warn'}" aria-hidden="true"></span>
							<span class="badge {quotaState ? 'warn' : statusBadgeClass(p.state)}">{stateLabel}</span>
						</span>
					</div>
					
					<p class="muted">{quotaState ? 'Connection configured. See Quotas for the latest reading.' : friendlyCoveText(p.reason || (p.ready ? 'Free route ready.' : 'Unavailable.'))}</p>
					<div class="row">
						<span class="badge">{p.freeModels} free models</span>
						<span class="badge {quotaState ? 'warn' : 'ok'}">{quotaState ? 'Quota limited' : `${p.readyModels} ready`}</span>
					</div>
					{#if p.baseUrl && isLocalProvider(p.provider)}
						<small class="muted mono">loopback: {p.baseUrl}</small>
					{/if}
					<div class="row">
						{#if p.onboardedAccount && isAdmin && p.configured}<button class="btn danger" type="button" disabled={providerMutationBusy || connectBusy} on:click={() => disconnect(p)}>Disconnect</button>{:else if p.configured && String(p.provider).startsWith('custom_')}<span class="badge info">Managed connection</span>{:else if isAdmin && p.configured}
							<button class="btn danger" type="button" disabled={providerMutationBusy || connectBusy} on:click={() => disconnect(p)}>Disconnect</button>
						{/if}
						{#if isAdmin && p.canReconnect}<button class="btn" type="button" disabled={providerMutationBusy || connectBusy} on:click={() => reconnect(p)}>Reconnect</button>{/if}
						{#if isAdmin && p.canDelete && pendingDelete?.provider !== p.provider}<button class="btn danger" type="button" disabled={providerMutationBusy || connectBusy} on:click={() => (pendingDelete = p)}>Delete</button>{/if}
						<span class="badge">keys never shown</span>
					</div>
					{#if pendingDelete?.provider === p.provider}
						<div class="callout crit" role="alert">
							<strong>Delete {p.name} from Cove?</strong>
                            <p>This removes its saved credentials and model approvals. Your chats and external provider account stay intact. The API key remains valid at the provider.</p>
                            {#if p.deleteImpact}
                                <p>{p.deleteImpact.profiles} saved models · {p.deleteImpact.combos} affected combos · {p.deleteImpact.disabledCombos} left empty and disabled</p>
                            {/if}
                            <p>Adding this connection again requires new model tests.</p>
							<div class="row"><button class="btn danger" type="button" disabled={providerMutationBusy} on:click={() => deleteProvider(p)}>Confirm permanent delete</button><button class="btn quiet" type="button" disabled={providerMutationBusy} on:click={() => (pendingDelete = null)}>Cancel</button></div>
						</div>
					{/if}
				</section>
			{:else}
				<p class="muted">No provider connections added yet. Choose a provider below to connect.</p>
			{/each}
		</div>

		<section class="card">
			<div class="card-head">
				<h2>Combos and fallback order</h2>
				<div class="row">
					<span class="muted">Apply route choice to:</span>
					<div class="seg" role="group" aria-label="Route selection mode">
						<button type="button" aria-pressed={selectMode === 'chat'} on:click={() => (selectMode = 'chat')}>Chat</button>
						<button type="button" aria-pressed={selectMode === 'code'} on:click={() => (selectMode = 'code')}>Code</button>
					</div>
				</div>
			</div>
			<p class="muted">
				Free-only model pools. Priority combos try targets in order; round-robin rotates among ready targets. Only verified free targets are accepted.
			</p>
			{#each routing?.combos || [] as c (c.id)}
				<div class="stack card">
					<div class="spread">
						<strong>{c.name}</strong>
						<div class="row">
							<span class="badge">{c.strategy || 'priority'}</span>
							<span class="badge {c.fallback ? 'ok' : 'warn'}">{c.fallback ? 'Fallback on' : 'Fallback off'}</span>
							{#if c.profile === selectedProfile}
								<span class="badge accent">Selected for {selectMode}</span>
							{/if}
						</div>
					</div>
					<ol class="steps">
						{#each c.targets || [] as t, i (i)}
							<li>
								<span class="mark">{t.state === 'ready' ? '●' : '○'}</span>
								<span class="mono">{displayModelName(t.model)}{t.provider ? ' · ' + displayProviderName(t.provider) : ''}</span>
								<span class="badge {t.state === 'ready' ? 'ok' : 'warn'}">{t.state}</span>
							</li>
						{/each}
					</ol>
					<div class="row">
						<button
							class="btn quiet"
							type="button"
							disabled={c.profile === selectedProfile}
							on:click={() => selectRoute(c.profile)}
						>
							{c.profile === selectedProfile ? `Active ${selectMode} route` : `Use for ${selectMode}`}
						</button>
						
						{#if isAdmin && !c.virtual}
							<button class="btn danger" type="button" on:click={() => deleteCombo(c)}>Delete</button>
						{/if}
					</div>
				</div>
			{/each}
			<div class="callout">
				Selecting a route only changes your per-user preference; the next request uses it. Individual model profiles can be chosen from Model Catalog or the composer. No paid route can be selected.
			</div>
		</section>

		<div class="grid cols-2">
			<section class="card">
				<div class="spread"><h2>{managedConnections ? "Provider accounts" : "Connect a provider"}</h2>{#if managedConnections && isAdmin}<button class="btn" type="button" disabled={connectBusy || providerMutationBusy || subscriptionBusy} on:click={() => {selectProvider('open_router'); showAddProvider = !showAddProvider;}}>{showAddProvider ? "Close" : "+ Add Provider"}</button>{/if}</div>
				{#if managedConnections}
					<p class="muted">Add separate named accounts using the existing guarded free relays. Account keys stay in native FCC credential storage. Other providers require a reviewed free-only relay.</p>

				{/if}
				{#if !managedConnections || showAddProvider}
					{#if !subscriptionSelected && !selectedResearch && isAdmin}
						<p class="muted">Cove stores credentials on the server. Only add accounts with billing disabled.</p>
					{/if}
				{#if !isAdmin}
					<div class="callout warn">Connecting or disconnecting shared provider credentials is admin-only. Ask a Cove administrator to manage provider keys.</div>
				{/if}
				<div class="grid cols-2">
					<div class="stack">
						<label class="muted" for="providerSelect">Provider</label>
						<select
							id="providerSelect" disabled={connectBusy || providerMutationBusy}
							value={connectProvider}
							aria-label="Free provider"
							on:change={(event) => selectProvider(event.currentTarget.value)}
						>
							<optgroup label="Available providers (API key or local endpoint)">
							{#each (managedConnections ? PROVIDER_OPTIONS.filter(p => ["open_router","google","cloudflare"].includes(p.value)) : PROVIDER_OPTIONS) as opt (opt.value)}
								<option value={opt.value}>{opt.label}</option>
							{/each}
							</optgroup>
							<optgroup label="Account sign-in">
								<option value="auth:chatgpt">ChatGPT / Codex (device sign-in{subscription?.enabled ? '' : ' - unavailable'})</option>
							</optgroup>
							{#if researchProviders.length}
								<optgroup label="Integration pending (information only)">
									{#each researchProviders as p (p.name)}
										<option value={'research:' + p.name}>{p.name} (Integration pending)</option>
									{/each}
								</optgroup>
							{/if}
						</select>
					</div>
					{#if isAdmin && !connectProvider.startsWith('research:') && !subscriptionSelected}
					<div class="stack">
						<label class="muted" for="providerKeyInput">{remoteProvider ? 'API key or token' : 'Local API key (optional for loopback)'}</label>
						<input
							id="providerKeyInput"
							type="password"
							autocomplete="off"
							placeholder={remoteProvider ? 'Paste free-provider key (never stored in page)' : 'Optional local key'}
						/>
					</div>
					{/if}
				</div>
				{#if subscriptionSelected}
					<div class="stack">
						<div class="spread"><strong>ChatGPT / Codex account sign-in</strong><span class="badge info">Subscription - manual selection only</span></div>
						<p class="muted">Uses FCC’s native ChatGPT / Codex device sign-in. Your existing ChatGPT plan limits apply. No Platform API key or paid API fallback. It is never included in the free-model pool.</p>
						{#if subscriptionError}<div class="callout crit" role="alert">{subscriptionError}</div>{/if}
						{#if !isAdmin}<p class="muted">A Cove administrator manages the connected subscription account.</p>
						{:else if subscription?.enabled === true}
							<div class="row"><span class="badge {subscription.connected?'ok':'warn'}">{subscription.connected?'Connected':subscription.state === 'connecting'?'Waiting for authorization':'Not connected'}</span>
								{#if !subscription.connected && subscription.state !== 'connecting'}<button class="btn" type="button" disabled={subscriptionBusy} on:click={()=>subscriptionAction('connect')}>Connect ChatGPT</button>{/if}
								<button class="btn quiet" type="button" disabled={subscriptionBusy} on:click={loadSubscription}>Check connection</button>
								{#if subscription.state==='connecting'}<button class="btn quiet" type="button" disabled={subscriptionBusy} on:click={()=>subscriptionAction('cancel')}>Cancel sign-in</button>{/if}
								{#if subscription.connected && !confirmDisconnect}<button class="btn danger" type="button" on:click={()=>confirmDisconnect=true}>Disconnect</button>{/if}
								{#if subscription.connected && confirmDisconnect}<button class="btn danger" type="button" disabled={subscriptionBusy} on:click={()=>subscriptionAction('disconnect')}>Confirm disconnect</button><button class="btn quiet" type="button" on:click={()=>confirmDisconnect=false}>Keep connected</button>{/if}
							</div>
							{#if subscription.state === 'connecting' && subscription.verificationUrl === 'https://auth.openai.com/codex/device' && subscription.userCode}
							<div class="callout"><p>Open OpenAI's device authorization page yourself and enter this one-time code:</p><strong class="big mono">{subscription.userCode}</strong><a class="btn" target="_blank" rel="noopener noreferrer" href={subscription.verificationUrl}>Open OpenAI sign-in</a><small class="muted">Sign in to your chosen ChatGPT account. Cove never asks for your password.</small></div>
							{/if}
							{#if subscription.message}<p class="muted">{subscription.message}</p>{/if}
							{#if subscription.connected}<p class="muted">{subscription.models?.length || 0} discovered subscription models. Select a model marked ChatGPT subscription in Chat or Code. It will stay pinned to that model.</p>{/if}
						{:else}
							<p class="muted">Subscription relay not enabled or status unavailable.</p>
							<button class="btn quiet" type="button" disabled={subscriptionBusy} on:click={loadSubscription}>Check connection</button>
						{/if}
					</div>
				{:else if connectProvider.startsWith('research:')}
					<div class="callout warn">
						<strong>{selectedResearch?.name || 'Provider'} - Integration pending</strong>
						<p>{selectedResearch?.reason || 'Provider information is temporarily unavailable.'}</p>
						<p>This provider cannot receive API keys or route requests until its free-only integration is verified.</p>
						{#if selectedResearch?.url?.startsWith('https://')}<a class="btn quiet" href={selectedResearch.url} target="_blank" rel="noopener noreferrer">Official docs</a>{/if}
					</div>
				{:else if isAdmin}

				{#if managedConnections}<div class="stack"><label for="providerNickname">Account nickname</label><input id="providerNickname" bind:value={connectNickname} maxlength="40" placeholder="e.g. Home Lab / second account" /><small class="muted">Use a short name, not your email or API key.</small></div>{/if}
				{#if managedConnections && connectProvider === "cloudflare"}<label class="row"><input type="checkbox" bind:checked={existingCloudflareAccount}/><span>This token belongs to the existing guarded Workers AI account. A different account ID requires a separate guard.</span></label>{/if}
				{#if !managedConnections && connectProvider === 'cloudflare'}
					<div class="stack">
						<label class="muted" for="providerAccountInput">Workers AI Account ID (32 hex characters)</label>
						<input id="providerAccountInput" type="text" bind:value={connectAccount} placeholder="32-character account id" />
					</div>
				{/if}

				{#if !remoteProvider && !managedConnections}
					<div class="stack">
						<label class="muted" for="providerBaseUrlInput">Loopback OpenAI-compatible base URL</label>
						<input
							id="providerBaseUrlInput"
							type="text"
							bind:value={connectBaseUrl}
							placeholder={localDefaultUrl(connectProvider)}
							on:blur={() => (connectBaseUrl = connectBaseUrl || localDefaultUrl(connectProvider))}
						/>
						<small class="muted">Loopback only (localhost, 127.0.0.1 or [::1]). Default: {localDefaultUrl(connectProvider)}. LAN or public URLs are rejected by FCC policy.</small>
					</div>
				{/if}

				{#if remoteProvider}
					<label class="row">
						<input type="checkbox" bind:checked={freeConfirmed} />
						<span>I confirm this is a free-tier account with billing disabled.</span>
					</label>
				{/if}

				{#if extraProvider && !managedConnections}
					<p class="muted">{providerNotice?.connectionNotice || 'Confirm a billing-disabled free account.'} {#if providerNotice?.providerDocs}<a href={providerNotice.providerDocs} target="_blank" rel="noopener noreferrer">Official provider limits</a>{/if}</p>
					<label class="row"><input type="checkbox" bind:checked={noPaidFallbackConfirmed}/><span>No paid balance, payment method, BYOK or auto top-up; I understand the free service limitations.</span></label>
					{#if batchProvider}
						{#if providerNotice?.freeCredentialRequirement}
							<label class="row"><input type="checkbox" bind:checked={freeCredentialConfirmed}/><span>{providerNotice.freeCredentialRequirement}</span></label>
							<small class="muted">Confirm the credential type in the provider dashboard. Cove does not claim to have verified your account or quota until live evidence becomes available.</small>
						{:else}
							<p class="muted">Provider-specific free credential requirements unavailable. Connection blocked.</p>
						{/if}
					{/if}
				{/if}
				{#if managedConnections}<label class="row"><input type="checkbox" bind:checked={verifyConnection}/><span>Run one small free-only connection test before saving this account.</span></label>{/if}
				{#if connectError}
					<div class="callout crit" role="alert">{connectError}</div>
				{/if}
				{#if connectMessage}
					<div class="callout {connectMessage.includes('restartRequired=true') ? 'warn' : 'ok'}" role="status">{connectMessage}</div>
				{/if}
				{#if companionProvider}<a class="btn quiet" href="/cove/quotas">Configure dashboard readings in Quotas</a>{/if}

				<div class="row">
					<button class="btn" type="button" disabled={!isAdmin || connectBusy || providerMutationBusy || (extraProvider && !noPaidFallbackConfirmed) || (batchProvider && (!freeCredentialConfirmed || !providerNotice?.freeCredentialKind)) || (managedConnections && (!connectNickname.trim() || !verifyConnection || !freeConfirmed))} on:click={submitConnect}>
						<svg aria-hidden="true"><use href="#i-check"></use></svg>
						{connectBusy ? 'Testing and saving…' : managedConnections ? 'Test & add account' : 'Save provider connection'}
					</button>
				</div>
				{/if}
				{/if}
			</section>

			<section class="card">
				<h2>Create a free-only combo</h2>
				{#if !isAdmin}
					<p class="muted">Combo creation and deletion are admin-only.</p>
				{/if}
				<div class="grid cols-2">
					<div class="stack">
						<label class="muted" for="comboNameInput">Combo name</label>
						<input id="comboNameInput" type="text" bind:value={comboName} placeholder="e.g. Free coding pool" />
					</div>
					<div class="stack">
						<label class="muted" for="comboStrategySelect">Strategy</label>
						<select id="comboStrategySelect" bind:value={comboStrategy}>
							<option value="priority">priority (ordered fallback)</option>
							<option value="round_robin">round_robin (rotate ready targets)</option>
						</select>
					</div>
				</div>
				<label class="row">
					<input type="checkbox" bind:checked={comboFallback} />
					<span>Automatic failover to remaining free targets on quota / transient failures</span>
				</label>
				<p class="muted">Select targets in priority order ({comboTargets.length} selected):</p>
				<ul class="list">
					{#each readyModels as m (m.id)}
						<li>
							<label class="row" style="flex:1">
								<input type="checkbox" checked={comboTargets.includes(m.id)} on:change={() => toggleTarget(m.id)} />
								<span><strong>{displayModelName(m.model)}</strong> <small class="muted">· {displayProviderName(m.provider,m.providerLabel)}</small></span>
							</label>
							<span class="badge {m.code ? 'accent' : ''}">{m.code ? 'Code/tool' : 'Chat'}</span>
						</li>
					{/each}
					{#if !readyModels.length}
						<li class="muted">No ready free models yet. Connect a free provider above (with live check or fixture configuration).</li>
					{/if}
				</ul>
				{#if comboError}
					<div class="callout crit" role="alert">{comboError}</div>
				{/if}
				<button class="btn" type="button" disabled={!isAdmin || comboSaving} on:click={saveCombo}>
					{comboSaving ? 'Saving…' : 'Save combo'}
				</button>
			</section>
		</div>

		{#if catalogOptions.length}
		<section class="card">
			<h2>Free model catalog {catalogPage ? `· ${displayProviderName(catalogPage.connection)}` : ''}</h2>
			<div class="row">
				<select bind:value={catalogConnection} aria-label="Catalog provider" on:change={() => loadCatalog()} style="max-width:260px">
					{#each catalogOptions as p (p.provider)}<option value={p.provider}>{displayProviderName(p.provider,p.name)}</option>{/each}
				</select>
				<input
					type="search"
					placeholder="Search free models"
					aria-label="Search free models"
					bind:value={catalogSearch}
					style="max-width:260px"
				/>
				<button class="btn quiet" type="button" on:click={() => loadCatalog()} disabled={catalogBusy}>
					{catalogBusy ? 'Loading…' : 'Search catalog'}
				</button>
				<button class="btn quiet" type="button" on:click={scanCatalog} disabled={catalogPage?.scan?.running}>Test all free models</button>
			</div>
			{#if catalogPage}
				<div class="row">
					<span class="badge ok">{catalogPage.models?.length || 0} free models</span>
					<span class="badge info">{catalogPage.excludedNonFree || 0} ineligible models excluded</span>
					<span class="badge">source: {catalogPage.source}</span>
				</div>
				{#if catalogPage.scan}
					<p class="muted">
						Last provider test: done {catalogPage.scan.done} / {catalogPage.scan.total}
						{catalogPage.scan.running ? ' · running' : ' · finished'}{catalogPage.scan.reason ? ' · ' + catalogPage.scan.reason : ''}
						— see Testing &amp; Activity for per-capability results.
					</p>
				{/if}
			{/if}
			{#if catalogError}
				<div class="callout crit" role="alert">{catalogError}</div>
			{/if}
			{#if catalogPage?.models?.length}
				<div class="cove-table-wrap">
					<table>
						<thead>
							<tr>
								<th scope="col">Free model</th>
								<th scope="col">Capabilities</th>
								<th scope="col">Readiness</th>
								<th scope="col">Chat test</th>
								<th scope="col"></th>
							</tr>
						</thead>
						<tbody>
							{#each catalogPage.models as m (m.id)}
								<tr>
									<td><strong>{displayModelName(m.model || m.name)}</strong></td>
									<td>
										{#if m.free}<span class="badge ok">Free</span>{/if}
										{#if m.code}<span class="badge accent">Code</span>{/if}
										{#if m.capabilities?.image}<span class="badge info">Vision</span>{/if}
									</td>
									<td><span class="badge {m.ready ? 'ok' : 'warn'}">{m.ready ? 'ready' : m.state}</span></td>
									<td><span class="badge {testBadgeClass(m.status)}">{m.status || 'untested'}</span></td>
									<td>
										<button
											class="btn quiet"
											type="button"
											disabled={!isAdmin || !m.canAdd}
											on:click={() => addCatalogModel(m)}
										>
											{m.registered ? 'Added to profiles' : m.canAdd ? 'Add passed model' : 'Pass live test first'}
										</button>
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{:else}
				<p class="muted">{catalogBusy ? 'Loading free catalog…' : 'No free models match this search, or provider has no configured models yet.'}</p>
			{/if}
		</section>
		{/if}
	{/if}
</CoveShell>

<style>
	:global(#cove-main[aria-label="Cove Router"] > .cqc-panel) { display: none !important; }
</style>
