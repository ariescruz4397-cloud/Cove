<script lang="ts">
	export let open = false;
	export let url = '';
	export let title = 'Private preview';
	export let metaText = '';
	export let onRestart: (() => void) | null = null;
	export let onClose: () => void = () => {};

	let dialog: HTMLDialogElement | null = null;
	let reloadNonce = 0;
	let wasOpen = false;

	$: if (open && !wasOpen) {
		wasOpen = true;
		reloadNonce += 1;
	} else if (!open && wasOpen) {
		wasOpen = false;
	}

	$: if (dialog) {
		if (open && !dialog.open) dialog.showModal();
		else if (!open && dialog.open) dialog.close();
	}

	function restart() {
		if (onRestart) { onRestart(); return; }
		reloadNonce += 1;
	}

	function handleNativeClose() {
		open = false;
		onClose();
	}

	function closeDialog() {
		open = false;
		if (dialog?.open) dialog.close();
		onClose();
	}

	$: frameSrc = url ? `${url}${url.includes('?') ? '&' : '?'}t=${reloadNonce}` : 'about:blank';
</script>

<dialog bind:this={dialog} aria-label="Private preview" on:close={handleNativeClose}>
	<div class="dialog-head">
		<div>
			<strong>{title}</strong>
			<small class="muted">{metaText}</small>
		</div>
		<div class="row">
			<button class="btn quiet" type="button" on:click={restart}>
				<svg aria-hidden="true"><use href="#i-refresh"></use></svg>Restart
			</button>
			<button class="btn quiet" type="button" on:click={closeDialog}>Close</button>
		</div>
	</div>
	<iframe
		class="dialog-frame"
		title={title}
		sandbox="allow-scripts"
		referrerpolicy="no-referrer"
		src={open ? frameSrc : 'about:blank'}
	></iframe>
</dialog>
