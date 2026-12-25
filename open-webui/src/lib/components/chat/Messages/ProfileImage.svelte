<script lang="ts">
	import { WEBUI_BASE_URL, COVE_PRIVATE_BRANDING } from '$lib/constants';
	import { safeImageUrl } from '$lib/utils/safeImageUrl';

	export let className = 'size-8';
	// LICENSE covers this Open WebUI fallback logo.
	// Do not alter, remove, obscure, or replace it except as LICENSE permits:
	// https://docs.openwebui.com/license.
	const FALLBACK_SRC = COVE_PRIVATE_BRANDING ? "/cove-mark.svg" : `${WEBUI_BASE_URL}/static/favicon.png`;

	export let src = FALLBACK_SRC;
	export let allowExternal = false;
</script>

<img
	aria-hidden="true"
	src={COVE_PRIVATE_BRANDING && (/\/favicon\.png(?:\?|$)/.test(src) || /\/models\/model\/profile\/image\?/.test(src)) ? FALLBACK_SRC : safeImageUrl(src, allowExternal)}
	class=" {className} object-cover rounded-2xl"
	alt="profile"
	draggable="false"
	on:error={(e) => {
		if (!e.currentTarget.src.endsWith(FALLBACK_SRC)) {
			e.currentTarget.src = FALLBACK_SRC;
		}
	}}
/>
