<script lang="ts">
	import { onMount } from 'svelte';
	import { coveApi } from '$lib/cove/api';
	import type { CoveMode } from '$lib/cove/stores';
	export let mode: CoveMode = 'chat';
	export let disabled = false;
	export let onSelect: (mode: CoveMode) => void;
	let status: any = null;
	let statusFailed = false;
	const options: { id: CoveMode; label: string }[] = [
		{ id: 'chat', label: 'Chat' }, { id: 'claude', label: 'Claude Code' }, { id: 'codex', label: 'Codex' }, { id: 'opencode', label: 'OpenCode' }, { id: 'antigravity', label: 'Antigravity' }
	];
	onMount(async () => {
		try { status = await coveApi('/status'); } catch { statusFailed = true; }
	});
	function available(id: CoveMode, engineStatus: any, failed: boolean) {
		return id === 'chat' || (!failed && engineStatus?.engines?.[id]?.available === true);
	}
</script>
<div class="flex min-w-0 flex-wrap items-center gap-2 px-3 py-2 sm:px-5 border-b border-base-100 dark:border-base-800" aria-label="Cove conversation engine">
	<div class="inline-flex flex-wrap gap-0.5 rounded-xl bg-base-100 dark:bg-base-800 p-1" role="group" aria-label="Execution engine">
		{#each options as option}
			<button type="button" aria-pressed={mode === option.id}
				disabled={disabled || (!available(option.id, status, statusFailed) && mode !== option.id)}
				title={option.id !== 'chat' ? status?.engines?.[option.id]?.reason || 'Run in an isolated project' : 'Native chat'}
				class="rounded-lg px-3 py-1.5 text-sm font-medium transition disabled:opacity-50 {mode === option.id ? 'bg-white dark:bg-base-700 shadow-sm text-base-900 dark:text-white' : 'text-base-600 dark:text-base-300 hover:bg-white/60 dark:hover:bg-base-700/60'}"
				on:click={() => onSelect(option.id)}>{option.label}</button>
		{/each}
	</div>
	<span class="ml-auto max-w-full text-xs text-base-500 dark:text-base-400">{mode === 'chat' ? 'Free routes · subscription by choice' : 'Private project · pinned model'}</span>
	{#if statusFailed}<span role="status" class="text-xs text-amber-700 dark:text-amber-300">Engine availability could not be checked.</span>{/if}
</div>
