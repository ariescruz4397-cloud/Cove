<script lang="ts">
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { goto } from '$app/navigation';
	import { isCodeEngine } from '$lib/cove/stores';
	onMount(() => {
		const requested = $page.url.searchParams.get('engine');
		const q = new URLSearchParams({ coveEngine: isCodeEngine(requested) ? requested : 'claude' });
		const id = $page.url.searchParams.get('id');
		if (id) q.set('coveProject', id);
		goto('/?' + q.toString(), { replaceState: true });
	});
</script>
<p class="p-4 text-sm">Opening Cove workspace…</p>
