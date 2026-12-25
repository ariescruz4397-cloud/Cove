<script lang="ts">
	import '$lib/cove/cove.css';
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { showSidebar, mobile } from '$lib/stores';
	import CoveSprite from './CoveSprite.svelte';
	import { COVE_NAV } from '$lib/cove/stores';
	import { coveApi } from '$lib/cove/api';
	let routerReady: boolean | null = null;
	let routerOpen = false;
	const routerItems = COVE_NAV.filter((i) => ['routing','catalog','quotas','testing','settings'].includes(i.id));
	const projects = COVE_NAV.find((i) => i.id === 'projects')!;
	$: if (routerItems.some((i) => $page.url.pathname === i.href)) routerOpen = true;
	function handleClick() { if ($mobile) showSidebar.set(false); }
	onMount(async () => {
		try { routerReady = !!(await coveApi('/status'))?.routerReady; }
		catch { routerReady = false; }
	});
</script>
<div class="cove-side-scope px-1 pt-1 pb-0.5">
	<CoveSprite />
	<nav class="cove-side-list" aria-label="Cove workspace">
		<a class="cove-side-item" href={projects.href} aria-current={$page.url.pathname === projects.href ? 'page' : undefined} on:click={handleClick}>
			<svg class="cove-icon" aria-hidden="true"><use href="#i-folder"></use></svg><span>Projects</span>
		</a>
		<a class="cove-side-item" href="/?coveEngine=claude" on:click={handleClick}>
			<svg class="cove-icon" aria-hidden="true"><use href="#i-code"></use></svg><span>New code build</span>
		</a>
		<button class="cove-side-item cove-router-toggle" type="button" aria-expanded={routerOpen} on:click={() => routerOpen = !routerOpen}>
			<svg class="cove-icon" aria-hidden="true"><use href="#i-route"></use></svg><span>Cove Router</span>
			<span class="cove-side-dot {routerReady === true ? 'ok' : routerReady === false ? 'warn' : ''}" title={routerReady === null ? 'Checking' : routerReady ? 'Free routes ready' : 'Unavailable'}></span>
			<span aria-hidden="true">{routerOpen ? '▾' : '▸'}</span>
		</button>
		{#if routerOpen}
			<div class="cove-router-links">
				{#each routerItems as item (item.id)}
					<a class="cove-side-item" href={item.href} aria-current={$page.url.pathname === item.href ? 'page' : undefined} on:click={handleClick}>
						<svg class="cove-icon" aria-hidden="true"><use href="#i-{item.icon}"></use></svg><span>{item.label}</span>
					</a>
				{/each}
			</div>
		{/if}
	</nav>
</div>
