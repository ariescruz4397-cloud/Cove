<script lang="ts">
	import '$lib/cove/cove.css';
	import { onMount } from 'svelte';
	import { theme, showSidebar } from '$lib/stores';
	import { setTheme } from '$lib/utils/theme';
	import CoveSprite from './CoveSprite.svelte';
	import { coveToastMessage } from '$lib/cove/stores';

	export let embeddedMode = false;
	export let title = 'Cove';
	export let subtitle = 'Free-only routing';
	export let selectedLabel = '';
	export let routerReady: boolean | null = null;
	export let providerMode = '';
	export let userRole = '';

	$: isDark =
		$theme === 'dark' ||
		($theme === 'system' &&
			typeof window !== 'undefined' &&
			typeof window.matchMedia === 'function' &&
			window.matchMedia('(prefers-color-scheme: dark)').matches);

	function toggleTheme() {
		setTheme(isDark ? 'light' : 'dark');
	}

	onMount(() => {
		// Sync html data-theme attribute with native Open WebUI theme store for scoped tokens.
		const applyAttr = () => {
			const dark =
				$theme === 'dark' ||
				($theme === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
			document.documentElement.dataset.theme = dark ? 'dark' : 'light';
		};
		applyAttr();
		const unsub = theme.subscribe(() => applyAttr());
		return () => {
			unsub();
			delete document.documentElement.dataset.theme;
		};
	});
</script>

<CoveSprite />
<div class="cove-shell" class:cove-embedded={embeddedMode} class:cove-sidebar-open={!embeddedMode && $showSidebar} data-theme={isDark ? 'dark' : 'light'}>
	{#if !embeddedMode}
	<a class="cove-skip" href="#cove-main">Skip to content</a>
	<header class="cove-topbar">
		<div class="cove-page-head">
			<h1>{title}</h1>
			<p>{subtitle}</p>
		</div>
		<div class="cove-top-meta">
			<span class="chip" title="Cove Router status">
				<span class="dot {routerReady ? 'ok' : 'warn'}"></span>
				{routerReady === null ? 'Checking' : routerReady ? 'Free routes ready' : 'Router unavailable'}
			</span>
			{#if providerMode && providerMode !== 'live'}<span class="chip muted">{providerMode} mode</span>{/if}
			<button
				class="icon-btn"
				type="button"
				aria-label={isDark ? 'Switch to light theme' : 'Switch to dark theme'}
				title={isDark ? 'Switch to light theme' : 'Switch to dark theme'}
				on:click={toggleTheme}
			>
				<svg aria-hidden="true"><use href="#i-{isDark ? 'sun' : 'moon'}"></use></svg>
			</button>
		</div>
	</header>
	{/if}

	<div class="cove-main" id="cove-main" tabindex="-1" role="region" aria-label={title}>
		<slot />
	</div>

	{#if !embeddedMode}
		<footer class="cove-foot-note">Cove · private free-only workspace. <details class="cove-attribution"><summary>About &amp; licenses</summary>Built on <a href="https://github.com/open-webui/open-webui" target="_blank" rel="noopener noreferrer">Open WebUI</a> and Free Claude Code. <a href="/THIRD_PARTY_LICENSES.txt" target="_blank" rel="noopener noreferrer">License notices</a>.</details></footer>
	{/if}

	{#if $coveToastMessage}
		<div class="cove-toast" role="status" aria-live="polite">{$coveToastMessage}</div>
	{/if}
</div>
