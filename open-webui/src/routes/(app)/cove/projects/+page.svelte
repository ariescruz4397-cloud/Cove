<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { user } from '$lib/stores';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import PreviewDialog from '$lib/components/cove/PreviewDialog.svelte';
	import {
		coveApi,
		coveApiText,
		extractCoveErrorMessage,
		downloadCoveArtifact
	} from '$lib/cove/api';
	import { showCoveToast, isCodeEngine } from '$lib/cove/stores';

	let status: any = null;
	let chats: any[] = [];
	let chat: any = null;
	let files: any[] = [];
	let preview: any = null;
	let projectId: string | null = null;
	let fileView: { name: string; content?: string; error?: string } | null = null;
	let previewFrameUrl = '';
	let dialogOpen = false;
	let dialogUrl = '';
	let error = '';
	let deleting = false;
	let deleteTarget: { id: string; title: string } | null = null;
	let pollTimer: ReturnType<typeof setTimeout> | null = null;

	$: htmlFiles = files.filter((f) => /\.(html?)$/i.test(f.name));

    async function deleteProject() {
        if (!deleteTarget || chat?.busy || deleting) return;
        deleting = true;
        const id = deleteTarget.id;
        try {
            const out = await coveApi('/projects/' + encodeURIComponent(id), { method: 'DELETE' });
            if (!out.deleted) throw new Error('Project was not deleted.');
            deleteTarget = null;
            if (pollTimer) clearTimeout(pollTimer);
            projectId = null;
            chat = null; fileView = null; preview = null; previewFrameUrl = ''; dialogOpen = false; dialogUrl = '';
            await loadProjects();
            showCoveToast('Project deleted.');
        } catch (err) {
            showCoveToast(extractCoveErrorMessage(err));
        } finally { deleting = false; }
    }

	async function loadProjects(id?: string | null) {
		try {
			const qs = id ? `?chat=${encodeURIComponent(id)}` : '';
			const out = await coveApi(`/projects${qs}`);
			chats = out.chats || [];
			chat = out.chat;
			files = out.files || [];
			preview = out.preview;
			projectId = out.chat?.id || null;
			if (fileView && !files.some((f) => f.name === fileView?.name)) fileView = null;
			error = '';
			if (chat?.busy) schedulePoll();
			else if (preview && !previewFrameUrl) await refreshPreviewFrame();
		} catch (err) {
			error = extractCoveErrorMessage(err);
		}
	}

	function schedulePoll() {
		if (pollTimer) clearTimeout(pollTimer);
		pollTimer = setTimeout(() => loadProjects(projectId), 1000);
	}

	async function refreshPreviewFrame() {
		if (!projectId || !preview) return;
		try {
			const out = await coveApi(`/projects/${encodeURIComponent(projectId)}/preview-ticket`, {
				method: 'POST',
				body: { rev: preview.rev }
			});
			previewFrameUrl = out.url;
		} catch {
			previewFrameUrl = '';
		}
	}

	async function showFile(name: string) {
		if (!projectId) return;
		try {
			const content = await coveApiText(`/projects/file?chat=${encodeURIComponent(projectId)}&name=${encodeURIComponent(name)}`);
			fileView = { name, content };
		} catch (err) {
			fileView = { name, error: extractCoveErrorMessage(err) };
		}
	}

	async function chooseEntry(entry: string) {
		if (!projectId) return;
		try {
			await coveApi(`/projects/${encodeURIComponent(projectId)}/entry`, { method: 'POST', body: { entry } });
			previewFrameUrl = '';
			await loadProjects(projectId);
			showCoveToast(`Preview entry set to ${entry}.`);
		} catch (err) {
			showCoveToast(extractCoveErrorMessage(err));
		}
	}

	async function openLargePreview() {
		if (!projectId) return;
		try {
			if (!previewFrameUrl) await refreshPreviewFrame();
			if (previewFrameUrl) {
				dialogUrl = previewFrameUrl;
				dialogOpen = true;
			}
		} catch (err) {
			showCoveToast(extractCoveErrorMessage(err));
		}
	}

	async function download(kind: 'zip' | 'checkpoint' | 'file', name?: string) {
		if (!projectId) return;
		try {
			const rev = chat?.handoff?.rev || chat?.checkpoints?.[chat.checkpoints.length - 1]?.rev;
			await downloadCoveArtifact(
				projectId,
				kind,
				kind === 'file' ? { name } : kind === 'checkpoint' && rev ? { checkpoint: rev } : {}
			);
		} catch (err) {
			showCoveToast(extractCoveErrorMessage(err));
		}
	}

	onMount(async () => {
		status = await coveApi('/status').catch(() => null);
		await loadProjects();
	});

	onDestroy(() => {
		if (pollTimer) clearTimeout(pollTimer);
	});
</script>

<CoveShell
	title="Projects"
	subtitle="Saved workspace files, checkpoints and private /deploy previews"
	selectedLabel={status?.selected?.profile || ''}
	routerReady={status?.routerReady ?? null}
	providerMode={status?.providerMode || ''}
	userRole={$user?.role || ''}
>
	{#if error}
		<section class="card">
			<h2>Projects unavailable</h2>
			<p class="muted">{error}</p>
			<button class="btn" type="button" on:click={() => loadProjects(projectId)}>Retry</button>
		</section>
	{:else if !chats.length}
		<section class="card">
			<h2>Projects</h2>
			<p class="muted">No Code builds yet. Choose Claude Code or Codex in your Cove conversation to create a project.</p>
			<a class="btn" href="/?coveEngine=claude">New build</a>
		</section>
	{:else}
		<div class="grid cols-2">
			<section class="card">
				<h2>Workspace files</h2>
				{#if projectId}
					<a class="btn" href={'/?coveProject=' + encodeURIComponent(projectId) + '&coveEngine=' + (isCodeEngine(chat?.engine) ? chat.engine : 'claude')}>Open in Cove</a>
                    <button class="btn quiet" type="button" style="color:#ef8888" disabled={chat?.busy || deleting} on:click={() => deleteTarget = { id: projectId!, title: chat?.title || 'Untitled project' }}>Delete project</button>
                    {#if deleteTarget}
                        <div class="callout crit" role="alert">Delete <strong>{deleteTarget.title}</strong> and its saved files and checkpoints? A private recovery copy stays on MacNAS.</div>
                        <div class="row"><button class="btn quiet" type="button" disabled={deleting} on:click={() => deleteTarget = null}>Cancel</button><button class="btn" style="background:#a73333;color:white" type="button" disabled={deleting || chat?.busy} on:click={deleteProject}>{deleting ? 'Deleting…' : 'Confirm delete'}</button></div>
                    {/if}
				{/if}
				<div class="row">
					{#each chats as item (item.id)}
						<button
							class="btn quiet"
							type="button"
							aria-pressed={item.id === projectId}
							disabled={deleting || !!deleteTarget}
							on:click={() => {
								fileView = null;
								previewFrameUrl = '';
								loadProjects(item.id);
							}}>{item.title || item.id.slice(0, 8)}</button
						>
					{/each}
				</div>
				{#if files.length}
					<ul class="list">
						{#each files as f (f.name)}
							<li>
								<span><strong>{f.name}</strong><br /><small class="mono muted">{f.size} bytes</small></span>
								<div class="row">
									<span class="badge ok">isolated</span>
									<button class="btn quiet" type="button" on:click={() => showFile(f.name)}>View</button>
									<button class="btn quiet" type="button" on:click={() => download('file', f.name)}>Download</button>
								</div>
							</li>
						{/each}
					</ul>
				{:else}
					<p class="muted">{chat?.busy ? 'Files are being saved…' : 'This build has no saved workspace files.'}</p>
				{/if}
				<div class="row">
					<button class="btn quiet" type="button" on:click={() => download('zip')}>Download zip</button>
					{#if chat?.handoff || chat?.checkpoints?.length}
						<button class="btn quiet" type="button" on:click={() => download('checkpoint')}>Download checkpoint</button>
					{/if}
				</div>
				<p class="muted">
					Files are read through the authenticated Open WebUI Cove API from your own confined per-project directory. Path traversal, symlinks and cross-user access are rejected.
				</p>
			</section>

			{#if fileView}
				<section class="card">
					<div class="card-head">
						<h2>File · {fileView.name}</h2>
						<button class="btn quiet" type="button" on:click={() => (fileView = null)}>Close file</button>
					</div>
					{#if fileView.error}
						<p class="muted">Unavailable: {fileView.error}</p>
					{:else}
						<pre class="mono">{fileView.content}</pre>
					{/if}
				</section>
			{:else}
				<section class="card">
					<div class="card-head">
						<h2>Private preview</h2>
					</div>
					<div class="row">
						{#if preview}
							<span class="badge info">rev {preview.rev}</span>
							<span class="badge {preview.tested ? 'ok' : 'warn'}">{preview.tested ? 'Startup tested' : 'Startup not tested'}</span>
							<span class="badge warn">Interaction {preview.interaction}</span>
							<span class="badge">entry {preview.entry}</span>
						{:else}
							<span class="badge">Not ready</span>
						{/if}
						<span class="badge">sandbox allow-scripts</span>
					</div>

					{#if htmlFiles.length}
						<div class="row">
							<label class="muted" for="projectEntrySelect">HTML entry</label>
							<select id="projectEntrySelect" value={preview?.entry || ''} on:change={(e) => chooseEntry((e.currentTarget as HTMLSelectElement).value)}>
								{#each htmlFiles as hf (hf.name)}
									<option value={hf.name}>{hf.name}</option>
								{/each}
							</select>
						</div>
					{/if}

					{#if chat?.busy}
						<p class="muted">Build is still running. The preview appears after files are saved.</p>
					{:else if preview && htmlFiles.length}
						<div class="preview-box">
							<iframe
								title="Private preview of the saved project"
								sandbox="allow-scripts"
								referrerpolicy="no-referrer"
								src={previewFrameUrl || 'about:blank'}
							></iframe>
						</div>
					{:else}
						<p class="muted">No HTML preview is available for this build yet.</p>
					{/if}

					<p class="muted">
						Preview pages are served from immutable checkpoint snapshots with relative CSS/JS resolved relative to the entry file, scripts sandboxed, and CSP <code>connect-src 'none'</code>.
					</p>
					{#if preview && chat}
						<button class="btn quiet" type="button" on:click={openLargePreview}>Open larger preview</button>
					{/if}
				</section>
			{/if}
		</div>

		{#if fileView}
			<section class="card">
				<h2>Preview for {chat?.title}</h2>
				<div class="preview-box">
					<iframe
						title="Private project preview"
						sandbox="allow-scripts"
						referrerpolicy="no-referrer"
						src={previewFrameUrl || 'about:blank'}
					></iframe>
				</div>
			</section>
		{/if}
	{/if}

	<PreviewDialog
		bind:open={dialogOpen}
		url={dialogUrl}
		title={chat?.title || 'Private preview'}
		metaText={preview ? `rev ${preview.rev} · startup ${preview.startup} · sandbox allow-scripts` : ''}
	/>
</CoveShell>
