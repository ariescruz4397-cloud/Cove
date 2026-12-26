<script lang="ts">
	import type { CoveMode } from '$lib/cove/stores';
	export let mode: CoveMode = 'chat';
	export let disabled = false;
	export let onSelect: (mode: CoveMode) => void;
	</script>
<div role="group" aria-label="Workspace" class="mode">
    <button type="button" {disabled} aria-pressed={mode === 'chat'} on:click={() => onSelect('chat')}>Chat</button>
    <button type="button" {disabled} aria-pressed={mode !== 'chat'} on:click={() => onSelect(mode === 'chat' ? 'claude' : mode)}>Code</button>
</div>
<style>
    .mode {display:flex;gap:3px;width:fit-content;margin:8px 16px;padding:3px;border-radius:12px;background:color-mix(in srgb,currentColor 7%,transparent)}
    button {font:inherit;font-size:14px;font-weight:500;padding:6px 18px;border:0;border-radius:9px;cursor:pointer;background:transparent;color:inherit}
    button[aria-pressed=true]{background:var(--color-base-50,#fff);color:#202931;box-shadow:0 1px 4px #0002}
    :global(.dark) button[aria-pressed=true]{background:#39414a;color:white}
    button:disabled{opacity:.6;cursor:default}
    @media (max-width: 767px) {
        /* Native mobile navigation overlays the top of the chat pane. */
        :global(#chat-pane) .mode {
            margin: calc(48px + env(safe-area-inset-top)) auto 6px;
            flex: none;
        }
    }
</style>
