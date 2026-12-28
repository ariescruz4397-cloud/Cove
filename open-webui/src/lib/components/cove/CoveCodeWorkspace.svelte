<script lang="ts">
	import { onMount, onDestroy } from 'svelte';
	import { page } from '$app/stores';
	import { user } from '$lib/stores';
	import CoveShell from '$lib/components/cove/CoveShell.svelte';
	import PreviewDialog from '$lib/components/cove/PreviewDialog.svelte';
	import Markdown from '$lib/components/chat/Messages/Markdown.svelte';
	import {
		coveApi,
		coveApiText,
		displayModelName,
		friendlyCoveText,
		coveFailureSummary,
		routeProfiles,
		extractCoveErrorMessage,
		failureKindLabel,
		engineLabel,
		downloadCoveArtifact,
		readCoveUploads,
		type CoveRouteOption
	} from '$lib/cove/api';
	import { showCoveToast, isCodeEngine, COVE_CODE_ENGINES, type CoveCodeEngine } from '$lib/cove/stores';

	let status: any = null;
	let routing: any = null;
	let profiles: CoveRouteOption[] = [];
	export let engine: CoveCodeEngine = 'claude';
	export let onBusyChange: (busy: boolean) => void = () => {};
	export let onEngineChange: (value: CoveCodeEngine) => void = () => {};
    function preferenceKey(eng: CoveCodeEngine, project = current?.id || '') {
        return 'cove.route.v2:' + JSON.stringify([$user?.id, project, eng]);
    }
    function preference(key: string) {
        try { return $user?.id ? localStorage.getItem(key) : null; } catch { return null; }
    }
    function rememberRoute(value: string) {
        if (!$user?.id || !matchingProfile(value)) return;
        try {
            localStorage.setItem(preferenceKey(engine), value);
            localStorage.setItem(preferenceKey(engine, ''), value);
        } catch { /* Keep working in memory. */ }
    }
    function chooseEngine(value: string) {
        if (!isCodeEngine(value) || busy || projectOpening || !status?.engines?.[value]?.available) return;
        engine = value;
        try { if ($user?.id) localStorage.setItem('cove.engine.v2:' + $user.id, value); } catch {}
        onEngineChange(value);
        selectRoutes(value, preference(preferenceKey(value)) ?? preference(preferenceKey(value, '')) ?? profile);
    }
    function selectRoutes(value: CoveCodeEngine, requested?: string) {
        profiles = optionsForEngine(routing, status, value);
        // A stale explicit pin must never become an automatic combo.
        profile = requested ? matchingProfile(requested) :
            matchingProfile(status?.selectedByMode?.code) || profiles.find(p => p.provider === 'Automatic routing')?.profile || profiles[0]?.profile || '';
    }
	export let embeddedMode = false;
	export let initialProject = '';
	export let onProjectChange: (project: string) => void = () => {};
	let profile = '';
	export let text = '';
	let sending = false;
	let pendingOperation: { key: string; id: string } | null = null;
	export let uploads: { name: string; data: string }[] = [];
	let current: any = null;
	let cliVerification = "";
	let verifyProject = "";
	let chats: any[] = [];
	let previewMeta: any = null;
	let previewFrameUrl = '';
	let dialogOpen = false;
	let dialogUrl = '';
	let dialogMeta = '';
	let actionError = '';

	// A complete test-only request bypasses the model picker and Code transport.
	$: testIntent = /^(?:please\s+)?(?:run\s+(?:the\s+)?(?:project\s+)?tests?(?:\s+(?:here|on macnas|for this project))?|test (?:this|the) project|test (?:and|&) build(?: this project)?)[.!?]?$/i.test(text.trim());
	let check: any = null;
	let checkOpen = false, checking = false, checkError = '';
	let checkVersion = 0, checkTimer: ReturnType<typeof setTimeout> | null = null;
	function resetCheck() {
		checkVersion++;
		if (checkTimer) clearTimeout(checkTimer);
		check = null; checkOpen = false; checking = false; checkError = '';
	}
	async function testBuild(action: 'review' | 'approve' | 'cancel' | 'status') {
		const id = current?.id;
		if (!id || !canManage) {
			actionError = 'Select a saved Code project as its administrator to test on MacNAS. No model request was sent.';
			showCoveToast(actionError);
			return;
		}
		if (checking || (action !== 'status' && action !== 'cancel' && manageLocked)) return;
		const version = ++checkVersion;
		if (checkTimer) clearTimeout(checkTimer);
		const post = action !== 'status';
		const record = check;
		if (post) { checkOpen = true; checking = true; }
		if (action === 'review') check = null;
		checkError = '';
		try {
			const result = await coveApi('/projects/' + encodeURIComponent(id) + '/test-build/' + action,
				post ? {method:'POST', body: action === 'review' ? {} :
					{mode:'test-build', digest:record.digest, requestId:record.requestId}} : {});
			if (destroyed || current?.id !== id || version !== checkVersion || !canManage) return;
			check = result.check;
			if (check?.status === 'building') checkTimer = setTimeout(() => testBuild('status'), 1800);
		} catch (e) {
			if (version !== checkVersion || destroyed) return;
			checkError = extractCoveErrorMessage(e);
			if (post) check = null;
		} finally {
			if (version === checkVersion) checking = false;
		}
	}

	let deploymentAction = false;
	let deploymentView: any = null;
	let reviewError = '';
	let managed: any = null;
	let managedProject = '';
	let managedTimer: ReturnType<typeof setTimeout> | null = null;
	let managedVersion = 0;
	$: canManage = !!current?.id && $user?.role === 'admin';
	$: if (!canManage || deploymentView?.projectId !== current?.id) deploymentView = null;
	$: manageLocked = busy || projectOpening || !!deletingProject || deploymentAction;
	$: releaseStatus = current?.deploymentReview?.status;
	$: if (canManage && current.id !== managedProject) {
		managedProject = current.id;
		resetCheck(); void testBuild('status');
		managed = null;
		void refreshManaged(current.id);
	}
	$: if (!canManage && managedProject) {
		managedProject = '';
		resetCheck();
		managed = null;
		managedVersion++;
		if (managedTimer) clearTimeout(managedTimer);
	}
	async function refreshManaged(id: string) {
		const version = ++managedVersion;
		if (managedTimer) clearTimeout(managedTimer);
		try {
			const result = await coveApi('/projects/' + encodeURIComponent(id) + '/deployment/status');
			if (destroyed || current?.id !== id || $user?.role !== 'admin' || version !== managedVersion) return;
			managed = result.managed;
			if (['building', 'validating', 'published'].includes(managed?.status)) {
				managedTimer = setTimeout(() => refreshManaged(id), managed.status === 'published' ? 12000 : 2200);
			}
		} catch {
			if (current?.id === id && version === managedVersion) managed = null;
		}
	}
	async function runManagedAgain() {
		const id = current?.id, record = deploymentView;
		if (!canManage || manageLocked || !record || record.status !== 'approved-awaiting-deployer' ||
			!managed?.available || ['building','validating','published'].includes(managed?.status)) return;
		if (!window.confirm('Run the approved checkpoint in isolation and publish it privately if its checks pass?')) return;
		deploymentAction = true;
		try {
			const result = await coveApi('/projects/' + encodeURIComponent(id) + '/deployment/start',
				{method:'POST',body:{digest:record.digest,requestId:record.requestId}});
			if (!destroyed && current?.id === id) { managed = result.managed; void refreshManaged(id); }
		} catch(e) { if (current?.id === id) reviewError = extractCoveErrorMessage(e); }
		finally { deploymentAction = false; }
	}
	async function openManagedApp() {
		const id = current?.id;
		if (!canManage || manageLocked || managed?.status !== 'published') return;
		deploymentAction = true;
		try {
			const result = await coveApi('/projects/' + encodeURIComponent(id) + '/deployment/session',{method:'POST',body:{}});
			if (destroyed || current?.id !== id || !canManage || managed?.status !== 'published') return;
			if (!/^\/api\/v1\/cove\/managed-app\/[A-Za-z0-9_-]{43}\/$/.test(result.url)) throw new Error('Unexpected app session URL');
			deploymentView = null;
			dialogUrl = result.url;
			dialogMeta = 'Managed private app · 10-minute session · reopen to renew';
			dialogOpen = true;
		} catch(e) { if (current?.id === id) {
			if (deploymentView) reviewError = extractCoveErrorMessage(e);
			else actionError = extractCoveErrorMessage(e);
			void refreshManaged(id);
		} }
		finally { deploymentAction = false; }
	}

	async function hostDiagnosticsPreference() {
		if (!canManage || manageLocked) return;
		const id = current.id, enabled = !current.hostDiagnosticsEnabled;
		if (enabled && !window.confirm('Allow read-only MacNAS diagnostics for this project? Each coding round can share fresh host readings with the selected model until you turn this off. This grants no host writes, network access or deployment.')) return;
		deploymentAction = true;
		actionError = '';
		try {
			await coveApi('/projects/' + encodeURIComponent(id) + '/host-diagnostics', { method: 'PUT', body: { enabled } });
			if (current?.id === id) { await refreshBuild(id); await refreshManaged(id); }
		} catch (e) {
			if (current?.id === id) actionError = extractCoveErrorMessage(e);
		} finally { deploymentAction = false; }
	}

	async function deploymentDecision(action: 'review' | 'approve' | 'cancel') {
		if (!canManage || manageLocked) return;
		const id = current.id, record = deploymentView;
		if (action !== 'review' && (!record || record.projectId !== id || !record.requestId)) return;
		if (action === 'approve' && (record.status !== 'pending-review' ||
			!window.confirm('Approve checkpoint ' + record.revision + (managed?.available ? ' for isolated dependency installation, build, tests and private publication? The worker uses fixed recipes, not host shell commands.' : ' for operator review? A trusted operator must still verify and publish the app.')))) return;
		deploymentAction = true;
		actionError = reviewError = '';
		try {
			const result = await coveApi('/projects/' + encodeURIComponent(id) + '/deployment/' + action, {
				method: 'POST', body: action === 'review' ? {} : { digest: record.digest, requestId: record.requestId,
					...(action === 'approve' && managed?.available === true ? { managed: true } : {}) }
			});
			if (current?.id !== id || destroyed) return;
			if (result.review?.projectId !== id) throw new Error('Reload the project and review it again.');
			deploymentView = result.review;
			current = { ...current, deploymentReview: result.review };
			if (result.managed) {
				managed = result.managed;
				++managedVersion;
				if (managedTimer) clearTimeout(managedTimer);
				if (['building','validating','published'].includes(managed.status)) managedTimer = setTimeout(() => refreshManaged(id), 2000);
			}
		} catch (e) {
			if (current?.id !== id) return;
			if (record) reviewError = extractCoveErrorMessage(e);
			else actionError = extractCoveErrorMessage(e);
		} finally { deploymentAction = false; }
	}
	let loading = true;
	let pollTimer: ReturnType<typeof setTimeout> | null = null;
	let buildRequestVersion = 0;
	let destroyed = false;
	let projectOpening = false;
	let deletingProject = '';
	let deletionTarget: any = null;
	let panelOpen = false;
	let activePanel: 'preview' | 'files' | 'changes' | 'activity' = 'preview';
	let fileSearch = '';
	let fileName = '';
	let fileContent = '';
	let fileError = '';
	let fileLoading = false;
	let fileVersion = 0;
	let diffRevision = '';
	let diffText = '';
	let diffError = '';
	let diffLoading = false;
	let diffVersion = 0;
	let previewLoading = false;
	let previewVersion = 0;
	let entryChoice = '';
	let composer: HTMLTextAreaElement;
	let messagesPane: HTMLDivElement;
	let followOutput = true;
	let previousMessageCount = 0;
	$: filteredFiles = (current?.files || []).filter((f: any) =>
		f.name.toLowerCase().includes(fileSearch.toLowerCase()));
	$: if (current?.messages?.length !== previousMessageCount) {
		previousMessageCount = current?.messages?.length || 0;
		if (followOutput && messagesPane) requestAnimationFrame(() => {
			if (messagesPane) messagesPane.scrollTop = messagesPane.scrollHeight;
		});
	}
	$: checkpoints = [...(current?.checkpoints || [])].reverse();
	$: if (diffRevision && !checkpoints.some((cp: any) => cp.rev === diffRevision)) diffRevision = '';
	$: if (!diffRevision && checkpoints.length >= 2) diffRevision = checkpoints[1].rev;
	$: if (entryChoice && !htmlFiles.some((f: any) => f.name === entryChoice)) entryChoice = '';
	$: if (!entryChoice && htmlFiles.length) entryChoice =
		htmlFiles.find((f: any) => f.name === current?.entry)?.name ||
		htmlFiles.find((f: any) => f.name === 'index.html')?.name || htmlFiles[0].name;


	$: last = current?.messages?.length ? current.messages[current.messages.length - 1] : null;
	$: lastAssistant = [...(current?.messages || [])].reverse().find((m: any) => m.role === 'assistant') || last;
	$: busy = !!current?.busy || sending;
	$: onBusyChange(busy);
	$: profileLabel = profiles.find((p) => p.profile === profile)?.label || 'Choose a route';
	$: htmlFiles = (current?.files || []).filter((f: any) => /\.(html?)$/i.test(f.name));
	$: engineInfo = status?.engines?.[engine] || {};
	$: engineAvailable = engineInfo.available === true;
	$: engineDisabledReason = engineInfo.reason || `${engineLabel(engine)} requires its verified runtime and sandbox.`;
	$: validation = lastAssistant?.validation;
	$: toolRows = busy ? (current?.live?.tools || []) : (lastAssistant?.tools || current?.live?.tools || []);
	$: statusBadge = !current
		? { text: 'New build', tone: '' }
		: busy
			? { text: 'Building…', tone: 'accent' }
			: lastAssistant?.error
				? { text: 'Failed', tone: 'crit' }
				: lastAssistant?.codeStatus === 'saved'
					? { text: 'Saved', tone: 'ok' }
					: { text: lastAssistant?.codeStatus === 'no_files' ? 'No files saved' : lastAssistant?.codeStatus === 'saved_no_html' ? 'Saved · no web entry' : lastAssistant?.codeStatus || 'Idle', tone: '' };

	function matchingProfile(value: unknown): string {
        const flat = String(value || '').replace(/^cove:/, '');
        return profiles.find(p => p.profile === value || p.profile.replace(/^cove:/, '') === flat)?.profile || '';
    }
    function optionsForEngine(rt: any, st: any, eng: CoveCodeEngine): CoveRouteOption[] {
        const allowed = st?.engines?.[eng]?.allowedProfiles;
        if (!Array.isArray(allowed)) return [];
        const keys = new Set(allowed.map(x => String(x).replace(/^cove:/, '')));
        return routeProfiles(rt, 'code').filter(p => /^(cove:)?(model|combo):/.test(p.profile)
            && keys.has(p.profile.replace(/^cove:/, '')));
    }

    async function loadCore() {
		const [st, rt, ch] = await Promise.all([coveApi('/status'), coveApi('/routing'), coveApi('/chats?mode=code')]);
		status = st;
		routing = rt;
		chats = ch?.chats || [];
        selectRoutes(engine, preference(preferenceKey(engine)) || '');
    }

    async function refreshBuild(id: string) {
		const version = ++buildRequestVersion;
		const out = await coveApi(`/build?id=${encodeURIComponent(id)}`);
		if (destroyed || version !== buildRequestVersion) return false;
		current = out.chat;
		chats = out.chats || chats;
		if (current?.busy) schedulePoll();
		else await checkCliVerification(current);
		return true;
	}

	async function checkCliVerification(project: any) {
		const first = project?.messages?.find((m: any) => m.role === 'user');
		if (status?.providerMode !== 'live' || !first?.text?.startsWith('Cove CLI verification:')) { cliVerification = ''; verifyProject = ''; return; }
		const assistant = [...(project.messages || [])].reverse().find((m: any) => m.role === 'assistant');
		if (!assistant) return;
		const id = project.id;
		if (verifyProject === id + ':' + project.lastJobId && cliVerification && project.lastJobId) return;
		verifyProject = id + ':' + project.lastJobId;
		const clone = assistant.engine === 'claude' && assistant.executionMode === 'cc-clone';
		if (assistant.error || (!clone && assistant.executionMode !== 'official-cli') || assistant.fixture !== false || !assistant.cliVersion || !assistant.model || !['saved','saved_no_html'].includes(assistant.codeStatus)) {
			cliVerification = 'Not verified: no completed engine run with an observed serving model.';
			return;
		}
		try {
			const marker = await coveApiText('/projects/file?chat=' + encodeURIComponent(id) + '&name=cove-cli-check.txt');
			if (current?.id !== id) return;
			cliVerification = marker === 'COVE-CLI-OK' || marker === 'COVE-CLI-OK\n'
				? `Verified: ${clone ? 'cc-clone' : 'official CLI'}, observed serving model and exact saved marker file.`
				: 'Not verified: the saved marker does not match.';
		} catch { if (current?.id === id) cliVerification = 'Not verified: marker file could not be read.'; }
	}

	function schedulePoll() {
		if (pollTimer) clearTimeout(pollTimer);
		pollTimer = setTimeout(async () => {
			pollTimer = null;
			if (current?.id && current?.busy) {
				try {
					await refreshBuild(current.id);
				} catch {
					schedulePoll();
				}
			}
		}, 850);
	}

	async function openBuild(id: string) {
		actionError = '';
		projectOpening = true;
		try {
			if (!(await refreshBuild(id))) return;
			if (isCodeEngine(current.engine) && (current.busy || !embeddedMode || id !== initialProject)) {
                engine = current.engine;
                onEngineChange(engine);
            }
            onProjectChange(current.id);
            selectRoutes(engine, (current.busy ? null : preference(preferenceKey(engine))) ?? current.profile);
            resetPanel();
			panelOpen = true;
			activePanel = current?.busy ? 'activity' : 'preview';
		} catch (err) {
			actionError = extractCoveErrorMessage(err);
		} finally { projectOpening = false; }
	}

	async function sendCode() {
		if (busy || projectOpening || deletingProject || deletionTarget) return;
		actionError = '';
		if (testIntent) {
			if (uploads.length) { showCoveToast('Testing uses only saved files. Remove attachments or save a new checkpoint first.'); return; }
			await testBuild('review');
			return;
		}
		if (!engineAvailable) {
			actionError = engineDisabledReason;
			return;
		}
		if (!text.trim()) {
			showCoveToast('Describe what Code should build, or attach files and instructions.');
			return;
		}
		if (!profile || !profiles.some(p => p.profile === profile)) {
			showCoveToast('No Code model route is available. Connect a free provider or a subscription account first.');
			return;
		}
		sending = true;
		try {
			const key = JSON.stringify([current?.id || '', profile, engine, text.trim(), uploads]);
			if (pendingOperation?.key !== key) pendingOperation = { key, id: crypto.randomUUID() };
			const body: any = {
				profile,
				engine,
				text: text.trim(),
				operation_id: pendingOperation.id
			};
			if (current?.id) body.id = current.id;
			if (uploads.length) body.uploads = uploads;
			const out = await coveApi('/code/send', { method: 'POST', body });
			current = out.chat;
			rememberRoute(profile);
			onProjectChange(current.id);
			pendingOperation = null;
			text = '';
			uploads = [];
			resetPanel();
			panelOpen = true;
			activePanel = 'activity';
			await loadChatsOnly();
			schedulePoll();
		} catch (err) {
			actionError = extractCoveErrorMessage(err);
		} finally { sending = false; }
	}

	async function loadChatsOnly() {
		try {
			const ch = await coveApi('/chats?mode=code');
			chats = ch?.chats || chats;
		} catch {
			// non-fatal
		}
	}

	async function stopBuild() {
		if (!current?.id) return;
		try {
			await coveApi('/code/stop', { method: 'POST', body: { id: current.id } });
			showCoveToast('Stop requested. Partial workspace files will be kept in a checkpoint.');
			schedulePoll();
		} catch (err) {
			actionError = extractCoveErrorMessage(err);
		}
	}

	async function retryBuild() {
		if (busy || projectOpening || !engineAvailable || !current?.id || !current.retryKey || !profiles.some(p => p.profile === profile)) return;
		actionError = '';
		try {
			sending = true;
			const out = await coveApi('/code/retry', {
				method: 'POST',
				body: { id: current.id, retryKey: current.retryKey, profile, engine }
			});
			current = out.chat;
			rememberRoute(profile);
			resetPanel();
			activePanel = 'activity';
			schedulePoll();
		} catch (err) {
			actionError = extractCoveErrorMessage(err);
		} finally { sending = false; }
	}

	async function mintTicketUrl(rev?: string | null): Promise<string> {
		const out = await coveApi(`/projects/${encodeURIComponent(current.id)}/preview-ticket`, {
			method: 'POST',
			body: rev ? { rev } : {}
		});
		return out.url;
	}

	function resetPanel() {
		fileVersion++; diffVersion++; previewVersion++;
		fileName = ''; fileContent = ''; fileError = ''; fileLoading = false;
		diffRevision = ''; diffText = ''; diffError = ''; diffLoading = false;
		previewMeta = null; previewFrameUrl = ''; previewLoading = false; entryChoice = '';
		fileSearch = ''; activePanel = 'preview'; followOutput = true;
	}

	async function checkPreview() {
		if (!current?.id || busy || previewLoading || !htmlFiles.length) return;
		const id = current.id;
		const version = ++previewVersion;
		actionError = ''; previewLoading = true; panelOpen = true; activePanel = 'preview';
		previewFrameUrl = ''; previewMeta = null;
		try {
			if (entryChoice && entryChoice !== current.entry) {
				await coveApi(`/projects/${encodeURIComponent(id)}/entry`, {
					method: 'POST', body: { entry: entryChoice }
				});
			}
			if (destroyed || current?.id !== id || version !== previewVersion) return;
			const out = await coveApi('/code/preview', { method: 'POST', body: { id } });
			if (destroyed || current?.id !== id || version !== previewVersion) return;
			const url = await mintTicketUrl(out.preview.rev);
			if (destroyed || current?.id !== id || version !== previewVersion) return;
			previewMeta = out.preview;
			previewFrameUrl = url;
			await refreshBuild(id);
		} catch (err) {
			if (current?.id === id && version === previewVersion) actionError = extractCoveErrorMessage(err);
		} finally { if (version === previewVersion) previewLoading = false; }
	}

	async function openLargePreview() {
		if (!current?.id || busy || !previewMeta?.rev) return;
		const id = current.id;
		try {
			const url = await mintTicketUrl(previewMeta.rev);
			if (current?.id !== id || destroyed) return;
			dialogUrl = url;
			dialogMeta = 'Private snapshot · sandboxed scripts · network blocked';
			dialogOpen = true;
		} catch (err) {
			if (current?.id === id) actionError = extractCoveErrorMessage(err);
		}
	}

	async function showFile(name: string) {
		if (!current?.id || !current.files?.some((f: any) => f.name === name)) return;
		const id = current.id;
		const version = ++fileVersion;
		diffVersion++; diffText = ''; diffError = ''; diffLoading = false;
		fileName = name; fileContent = ''; fileError = ''; fileLoading = true;
		try {
			const content = await coveApiText('/projects/file?chat=' + encodeURIComponent(id) + '&name=' + encodeURIComponent(name));
			if (version !== fileVersion || current?.id !== id || destroyed) return;
			fileContent = content;
		} catch (err) {
			if (version === fileVersion && current?.id === id) fileError = extractCoveErrorMessage(err);
		} finally { if (version === fileVersion) fileLoading = false; }
	}

	async function compareFile() {
		if (!current?.id || !fileName || !diffRevision || fileLoading || busy || diffLoading) return;
		const id = current.id, name = fileName, rev = diffRevision;
		const version = ++diffVersion;
		diffLoading = true; diffText = ''; diffError = '';
		try {
			const file = current.files.find((f: any) => f.name === name);
			if (!file || file.size > 200000) throw new Error('Diff is limited to text files up to 200 KB.');
			const qsBefore = new URLSearchParams({ chat: id, checkpoint: rev, name });
			const qsAfter = new URLSearchParams({ chat: id, name });
			const [{ createTwoFilesPatch }, before, after] = await Promise.all([
				import('diff'),
				coveApiText('/projects/checkpoint-file?' + qsBefore.toString()),
				coveApiText('/projects/file?' + qsAfter.toString())
			]);
			if (version !== diffVersion || current?.id !== id || destroyed || name !== fileName || rev !== diffRevision) return;
			if (before.includes('\0') || after.includes('\0')) throw new Error('Binary files cannot be compared as text.');
			diffText = before === after ? 'No text changes since this checkpoint.' : createTwoFilesPatch(name + ' (checkpoint)', name + ' (current)', before, after, '', '', { context: 3 });
		} catch (err) {
			if (version === diffVersion && current?.id === id) diffError = extractCoveErrorMessage(err);
		} finally { if (version === diffVersion) diffLoading = false; }
	}

	async function deleteBuild() {
        const target = deletionTarget;
        if (!target?.id || busy || deletingProject || projectOpening || target.busy) return;
        deletingProject = target.id;
        buildRequestVersion++;
        actionError = '';
        try {
            const out = await coveApi('/projects/' + encodeURIComponent(target.id), { method: 'DELETE' });
            if (!out.deleted) throw new Error('Project was not deleted.');
            chats = out.chats || chats.filter(p => p.id !== target.id);
            if (current?.id === target.id) {
                newBuild();
                panelOpen = true;
                activePanel = 'activity';
                dialogOpen = false;
                dialogUrl = '';
            }
            deletionTarget = null;
            showCoveToast('Project deleted. Other saved builds are unchanged.');
        } catch (err) {
            actionError = extractCoveErrorMessage(err);
            deletionTarget = null;
        } finally { deletingProject = ''; }
    }

    function openDeleteDialog(node: HTMLDialogElement) {
        node.showModal();
        return { destroy() { node.close(); } };
    }

    function selectProject(value: string) {
		if (busy || projectOpening || deletingProject || deletionTarget || value === (current?.id || '')) return;
		if (!value) newBuild();
		else openBuild(value);
	}

	function promptForWeb() {
		if (busy) return;
		const request = 'Convert this existing project into a self-contained browser app with an index.html entry point and local assets. Preserve the existing functionality and test it. Do not deploy to external services.';
		text = text.trim() ? text + '\n\n' + request : request;
		composer?.focus();
	}
	function submitShortcut(event: KeyboardEvent) {
		if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
			event.preventDefault();
			if (text.trim()) sendCode();
		}
	}

	async function handleUploadInput(e: Event) {
		const input = e.currentTarget as HTMLInputElement;
		try {
			const added = await readCoveUploads(input.files, uploads.map((u) => u.name));
			uploads = [...uploads, ...added];
		} catch (err) {
			actionError = extractCoveErrorMessage(err);
		} finally {
			input.value = '';
		}
	}

	async function download(kind: 'zip' | 'original' | 'checkpoint') {
		if (!current?.id) return;
		try {
			const rev = current?.handoff?.rev || current?.checkpoints?.[current.checkpoints.length - 1]?.rev;
			await downloadCoveArtifact(current.id, kind, kind === 'checkpoint' && rev ? { checkpoint: rev } : {});
			showCoveToast('Download started.');
		} catch (err) {
			showCoveToast(extractCoveErrorMessage(err));
		}
	}

	function newBuild() {
		buildRequestVersion++;
		if (pollTimer) clearTimeout(pollTimer);
		current = null;
		cliVerification = '';
		verifyProject = '';
		onProjectChange('');
		selectRoutes(engine, preference(preferenceKey(engine, '')) || '');
		pendingOperation = null;
		text = '';
		uploads = [];
		resetPanel();
		panelOpen = false;
		actionError = '';
	}

	onMount(async () => {
		const queryEngine = $page.url.searchParams.get('engine');
		if (!embeddedMode && isCodeEngine(queryEngine)) engine = queryEngine;
		const queryId = embeddedMode ? initialProject : $page.url.searchParams.get('id');
		try {
			await loadCore();
			if (queryId) await openBuild(queryId);
			else if (!embeddedMode && chats.length) await openBuild(chats[0].id);
		} catch (err) {
			actionError = extractCoveErrorMessage(err);
		} finally {
			loading = false;
		}
	});

	onDestroy(() => {
		destroyed = true;
		resetCheck();
		managedVersion++;
		if (managedTimer) clearTimeout(managedTimer);
		onBusyChange(false);
		buildRequestVersion++;
		fileVersion++; diffVersion++; previewVersion++;
		if (pollTimer) clearTimeout(pollTimer);
	});
</script>

<CoveShell title="Code" subtitle="Private MacNAS project workspace" {embeddedMode}
	selectedLabel={profileLabel} routerReady={status?.routerReady ?? null}
	providerMode={status?.providerMode || ''} userRole={$user?.role || ''}>
	{#if loading}
		<div class="desktop-loading" role="status">Opening MacNAS workspace…</div>
	{:else}
		<div class="desktop-workspace">
			<header class="workspace-bar">
				<div class="workspace-heading">
					<span class="workspace-icon" aria-hidden="true">⌘</span>
					<div class="workspace-title"><strong>{current?.title || 'New coding project'}</strong>
						<small class="engine-line">
                            <select class:clone={engine === 'claude'} aria-label="Project engine" value={engine} disabled={busy || projectOpening || !!deletingProject}
                                on:change={e => chooseEngine(e.currentTarget.value)}>
                                {#each COVE_CODE_ENGINES as eng}
                                    <option value={eng} disabled={!status?.engines?.[eng]?.available}>{engineLabel(eng)}{status?.engines?.[eng]?.available ? '' : ' — ' + (status?.engines?.[eng]?.reason || 'Unavailable')}</option>
                                {/each}
                            </select> · MacNAS
                        </small></div>
				</div>
				{#if status?.providerMode !== 'live'}<span class="badge warn">Offline fixture</span>{/if}
                <span class="badge {statusBadge.tone}">{statusBadge.text}</span>
				{#if current?.id}<span class="subtle">{current.files?.length || 0} {current.files?.length === 1 ? 'file' : 'files'}</span><button type="button" class="work-btn danger" disabled={busy || projectOpening || !!deletingProject} on:click={() => deletionTarget = current}>Delete project</button>{/if}
				<button type="button" class="work-btn" on:click={() => panelOpen = !panelOpen} aria-expanded={panelOpen}>{panelOpen ? 'Hide workspace' : 'Show workspace'}</button>
			</header>
			<div class="workspace-grid" class:split={panelOpen}>
				<div class="conversation-column">
					<div class="conversation-scroll" bind:this={messagesPane} on:scroll={() => {
						if (messagesPane) followOutput = messagesPane.scrollHeight - messagesPane.scrollTop - messagesPane.clientHeight < 80;
					}}>
						{#if !current?.messages?.length}
							<div class="workspace-empty">
								<span class="workspace-emblem">⌘</span>
								<h2>What are we building?</h2>
								<p>Choose a project or describe a new one. {engineLabel(engine)} works inside its own MacNAS workspace.</p>
								<div class="example-row">
									{#each ['Build a browser game', 'Create a website', 'Review an existing project'] as example}
										<button type="button" class="work-btn" on:click={() => { text = example; composer?.focus(); }}>{example}</button>
									{/each}
								</div>
							</div>
						{:else}
							<div class="conversation-messages" aria-label="Build conversation" aria-live="polite">
								{#each current.messages as m, i (i)}
									<article class="conversation-message" class:from-user={m.role === 'user'}>
										<div class="message-label">{m.role === 'user' ? 'You' : (m.engine || engine) === 'claude' && m.executionMode !== 'cc-clone' ? (m.executionMode === 'official-cli' ? 'Claude Code (official CLI)' : 'Claude Code') : engineLabel(m.engine || engine)}
											{#if m.model && !m.error && !m.failureKind}<small>{displayModelName(m.model)}{#if m.modelRequested && displayModelName(m.modelRequested) !== displayModelName(m.model)} (from {displayModelName(m.modelRequested)}){/if}</small>{/if}
										</div>
										{#if m.role === 'assistant' && /API Error:|returned HTTP 429|returned HTTP 503|RESOURCE_EXHAUSTED/i.test(m.text || '')}
											<p>{coveFailureSummary(m.text)}</p>
											<details><summary>Technical details</summary><pre>{friendlyCoveText(m.text)}</pre></details>
										{:else if m.role === 'assistant'}
											<div class="markdown-prose max-w-none break-words">
												<Markdown id={'cove-code-' + (current?.id || 'new') + '-' + i} content={friendlyCoveText(m.text)} allowHtml={false} allowRemoteContent={false} allowEmbeds={false} editCodeBlock={false} />
											</div>
										{:else}
											<div class="user-text">{m.text || ''}</div>
										{/if}
										{#each m.handoffs || [] as h}
                                            <small class="handoff">{displayModelName(h.fromModel)} → {displayModelName(h.toModel)} · {failureKindLabel(h.reason)}{h.httpStatus ? ' (' + h.httpStatus + ')' : ''} · checkpoint {h.checkpointRev}</small>
                                        {/each}
                                        {#if m.uploads?.length}<small>Attachments: {m.uploads.join(', ')}</small>{/if}
									</article>
								{/each}
							</div>
						{/if}
						{#if busy}
							<div class="working-state" role="status"><span class="working-dot"></span>{engineLabel(current?.engine || engine)} is working…</div>
							{#if current?.live?.text}<pre class="worker-excerpt">{friendlyCoveText(current.live.text)}</pre>{/if}
						{/if}
						{#if lastAssistant?.error}<div class="callout crit" role="alert">{lastAssistant.failureKind ? failureKindLabel(lastAssistant.failureKind) + ': ' : ''}{coveFailureSummary(lastAssistant.error)}</div>{/if}
						{#if cliVerification}<div role="status" class="callout {cliVerification.startsWith('Verified:') ? 'ok' : 'warn'}">{cliVerification}</div>{/if}
						{#if !busy && current?.retryKey && (lastAssistant?.error || lastAssistant?.failureKind === 'stopped' || current?.handoff?.nonce)}
							<button class="work-btn" type="button" disabled={!engineAvailable || !profile || projectOpening} on:click={retryBuild}>{current?.handoff ? 'Resume' : 'Retry'} with {profileLabel}</button>
						{/if}
					</div>
					<div class="composer-dock">
						{#if actionError}<div class="callout crit" role="alert">{actionError}</div>{/if}
						{#if !engineAvailable}
							<div class="callout warn" role="status"><strong>{engineLabel(engine)} unavailable.</strong> {engineDisabledReason}</div>
						{/if}
						{#if engineAvailable && !profile}
                            <div class="callout warn" role="status">{profiles.length ? 'Choose a compatible free route. The previous selection is unavailable.' : 'No compatible free route is ready. Check Cove Router for cooldowns.'}</div>
                        {/if}
                        <div class="project-picker-bar">
							<span class="computer-label"><svg aria-hidden="true" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8m-4-4v4"/></svg>MacNAS</span>
							<span class="divider"></span>
							<label class="sr-only" for="project-select">Choose project</label>
							<select id="project-select" aria-label="Choose project" value={current?.id || ''} disabled={busy || projectOpening} on:change={(e) => selectProject(e.currentTarget.value)}>
								<option value="">Choose project · New project</option>
								{#each chats as item (item.id)}
									<option value={item.id}>{item.title || 'Untitled project'}{item.busy ? ' · running' : ''}</option>
								{/each}
							</select>
							<button type="button" class="work-btn compact" disabled={busy || projectOpening} on:click={newBuild}>+ New</button>
						</div>
						<div class="composer-card">
							<textarea bind:this={composer} bind:value={text} rows="3" aria-label="Code request" on:keydown={submitShortcut}
								placeholder={current ? 'Describe a change to this project…' : 'What would you like to build?'}></textarea>
							{#if uploads.length}
								<div class="attachment-list">
									{#each uploads as upload, i (upload.name)}
										<button type="button" class="work-btn compact" on:click={() => uploads = uploads.filter((_, j) => j !== i)} title="Remove attachment">{upload.name} ×</button>
									{/each}
								</div>
							{/if}
							<div class="composer-controls">
								<label class="attach-btn" title="Attach files">+<span class="sr-only">Attach files</span><input type="file" multiple on:change={handleUploadInput} /></label>
								<span class="sandbox-indicator" title="Runs inside a confined Cove workspace. Host filesystem and unapproved network access remain blocked.">◈ Workspace only</span>

								<label class="sr-only" for="codeProfile">Code model route</label>
								<select id="codeProfile" bind:value={profile} on:change={e => rememberRoute(e.currentTarget.value)} aria-label="Code route" disabled={busy || projectOpening}>
									<option value="" disabled>Choose model route</option>
									{#each [...new Set(profiles.map(p => p.provider || 'Free models'))] as group}
										<optgroup label={group}>
											{#each profiles.filter(p => (p.provider || 'Free models') === group) as p (p.profile)}<option value={p.profile}>{p.label}</option>{/each}
										</optgroup>
									{/each}
								</select>
								{#if busy}
									<button class="send-btn stop" type="button" disabled={!current?.id} aria-label="Stop build" title="Stop build and retain checkpoint" on:click={stopBuild}>■</button>
								{:else}
									<button class="send-btn" type="button" disabled={projectOpening || !text.trim() || checking || (!testIntent && (!profiles.some(p => p.profile === profile) || !engineAvailable))} aria-label={testIntent ? 'Review MacNAS test and build' : 'Send to ' + engineLabel(engine)} title="Send (Ctrl+Enter)" on:click={sendCode}>↑</button>
								{/if}
							</div>
						</div>

						{#if canManage}
							<div class="project-access">
								<button class="work-btn primary compact" type="button" disabled={checking || (manageLocked && check?.status !== 'building')}
									on:click={() => check && check.status !== 'idle' ? (checkOpen = true) : testBuild('review')}>Test / build · MacNAS</button>
								{#if check && check.status !== 'idle'}<span role="status">Test only · {check.status}</span>{/if}
								{#if engine !== 'claude' || current.hostDiagnosticsEnabled}
								<button class="work-btn compact" type="button" disabled={manageLocked}
									aria-pressed={!!current.hostDiagnosticsEnabled} on:click={hostDiagnosticsPreference}>
									{current.hostDiagnosticsEnabled ? 'Turn off host diagnostics' : 'Allow host diagnostics'}
								</button>
								{/if}
								{#if engine === 'claude'}<span>Host diagnostics unavailable in cc-clone</span>{/if}
								<button class="work-btn compact" type="button" disabled={manageLocked}
									on:click={() => deploymentDecision('review')}>Review deployment</button>
								{#if managed?.status === 'published' && managed.requestId === current.deploymentReview?.requestId && !deploymentView}
									<span>Published · private app</span>
									<button class="work-btn primary compact" disabled={manageLocked} on:click={openManagedApp}>Open managed app</button>
								{:else if ['building','validating'].includes(managed?.status)}
									<span role="status">{managed.status === 'building' ? 'Installing & testing in isolation' : 'Checking app health'}</span>
								{:else if managed?.status === 'failed'}
									<span role="alert">Managed deployment failed · review for details</span>
								{:else if releaseStatus === 'approved-awaiting-deployer'}
									<span>{managed?.available ? 'Approved · ready for managed worker' : 'Approved · awaiting operator'}</span>
								{:else if releaseStatus === 'stale'}
									<span>Project changed · review again</span>
								{:else if releaseStatus === 'pending-review'}
									<span>Awaiting approval</span>
								{:else if releaseStatus === 'cancelled'}
									<span>Request cancelled</span>
								{/if}
							</div>
						{/if}
						<p class="composer-note">Private MacNAS projects · Verified free routes only</p>
					</div>
				</div>
				{#if panelOpen}
					<aside class="workbench" aria-label="Project workspace">
						<nav class="panel-tabs" aria-label="Workspace views">
							{#each ['preview', 'files', 'changes', 'activity'] as view}
								<button type="button" class:active={activePanel === view} aria-pressed={activePanel === view} on:click={() => activePanel = view as typeof activePanel}>{view[0].toUpperCase() + view.slice(1)}{view === 'files' && current?.files?.length ? ' (' + current.files.length + ')' : ''}</button>
							{/each}
						</nav>
						{#if activePanel === 'preview'}
							<div class="panel-toolbar">
								<strong>Browser preview</strong>
								{#if htmlFiles.length && !busy}
									<button class="work-btn primary" type="button" disabled={previewLoading} on:click={checkPreview}>{previewLoading ? 'Preparing…' : previewFrameUrl ? 'Refresh preview' : '▶ Run & Preview'}</button>
									{#if previewFrameUrl}<button class="work-btn compact" type="button" on:click={openLargePreview}>Expand ↗</button>{/if}
								{/if}
							</div>
							{#if htmlFiles.length > 1}<div class="panel-toolbar"><label for="preview-entry">Entry</label><select id="preview-entry" bind:value={entryChoice} disabled={busy || previewLoading}>{#each htmlFiles as file}<option value={file.name}>{file.name}</option>{/each}</select></div>{/if}
							{#if previewFrameUrl}
								<div class="preview-surface"><iframe title="Private project preview" sandbox="allow-scripts" referrerpolicy="no-referrer" src={previewFrameUrl}></iframe></div>
								<p class="panel-note">Static check {previewMeta?.startup || 'pending'} · {previewMeta?.interaction === 'pass' ? 'Interaction verified' : 'Interaction unverified'} · Private snapshot</p>
							{:else}
								<div class="panel-empty"><span class="panel-symbol">▣</span>
									<strong>{busy ? 'Build in progress' : htmlFiles.length ? 'HTML found · run a private preview' : 'No browser entry yet'}</strong>
									<p>{busy ? 'Preview is enabled after the project is saved.' : htmlFiles.length ? 'Run the saved HTML snapshot in a network-blocked browser sandbox.' : current?.files?.length ? 'This project is not a web app. Create an HTML entry point to play or view it here.' : 'Build a project with an HTML entry point to see it here.'}</p>
									{#if current?.files?.length && !htmlFiles.length && !busy}<button class="work-btn" type="button" on:click={promptForWeb}>Convert to browser app</button>{/if}
								</div>
							{/if}
						{:else if activePanel === 'files' || activePanel === 'changes'}
							<div class="panel-toolbar"><strong>{activePanel === 'files' ? 'Project files' : 'Compare checkpoint'}</strong>
								{#if current?.files?.length}<button type="button" class="work-btn compact" on:click={() => download('zip')}>Download ZIP</button>{/if}
							</div>
							{#if current?.files?.length}
								<input class="file-search" bind:value={fileSearch} placeholder="Filter files…" aria-label="Filter project files" />
								<div class="file-browser">
									{#each filteredFiles as file (file.name)}
										<button type="button" class:selected={fileName === file.name} title={file.name} aria-pressed={fileName === file.name} on:click={() => showFile(file.name)}><span aria-hidden="true">▤</span><span>{file.name}</span><small>{Math.ceil(file.size / 1024)} KB</small></button>
									{/each}
									{#if !filteredFiles.length}<p class="panel-note">No matching files.</p>{/if}
								</div>
								{#if fileName}
									<div class="file-head"><strong>{fileName}</strong>{#if activePanel === 'files'}<button class="work-btn compact" on:click={() => { activePanel = 'changes'; }}>Compare</button>{/if}</div>
									{#if fileLoading}<p class="panel-note">Reading…</p>
									{:else if fileError}<p class="panel-note" role="alert">{fileError}</p>
									{:else if activePanel === 'changes'}
										{#if checkpoints.length}
											<div class="panel-toolbar"><select aria-label="Baseline checkpoint" bind:value={diffRevision} on:change={() => {diffVersion++; diffText = ''; diffError = ''; diffLoading = false;}}><option value="">Choose checkpoint</option>{#each checkpoints as cp}<option value={cp.rev}>{cp.label} · {cp.rev}</option>{/each}</select><button type="button" class="work-btn primary" disabled={busy || diffLoading || !diffRevision} on:click={compareFile}>{diffLoading ? 'Comparing…' : 'Compare'}</button></div>
											{#if diffError}<p class="panel-note" role="alert">{diffError}</p>{/if}
											{#if diffText}<pre class="code-view diff-view">{#each diffText.split('\n') as line}<span class:add={line.startsWith('+') && !line.startsWith('+++')} class:remove={line.startsWith('-') && !line.startsWith('---')}>{line}{'\n'}</span>{/each}</pre>{:else if !diffError}<p class="panel-note">Compare an exact saved checkpoint with the current file.</p>{/if}
										{:else}<p class="panel-note">No saved checkpoints are available.</p>{/if}
									{:else}<pre class="code-view">{fileContent}</pre>{/if}
								{:else}<p class="panel-note">Select a file to inspect its contents.</p>{/if}
							{:else}<div class="panel-empty"><span class="panel-symbol">▤</span><strong>No project files yet</strong><p>Files appear here after the coding engine saves them.</p></div>{/if}
						{:else}
							<div class="panel-toolbar"><strong>Activity & checkpoints</strong>{#if busy}<span class="badge accent">● Live</span>{:else if current?.engine}<span class="badge">{engineLabel(current.engine)}</span>{/if}</div>
							<div class="activity-scroll">
								{#if lastAssistant?.executionMode}<div class="panel-toolbar"><span class="badge">{lastAssistant.executionMode}{lastAssistant.fixture ? ' (fixture)' : ''}</span>{#if lastAssistant.cliVersion}<span class="badge">CLI {lastAssistant.cliVersion}</span>{/if}</div>{/if}
								{#if validation}<p class="panel-note">Startup: {validation.startup} · Interaction: {validation.interaction}</p>{/if}
								{#if current?.live?.text}<pre class="code-view live-output">{friendlyCoveText(current.live.text)}</pre>{/if}
								{#if toolRows.length}
									<ol class="tool-events">{#each toolRows as tool, i (i)}<li><span class:failed={tool.failed}>{tool.failed ? '✗' : '●'}</span><div><strong>{tool.name}</strong>{#if tool.detail}<small>{friendlyCoveText(tool.detail)}</small>{/if}</div><span class="badge {tool.failed ? 'crit' : busy ? 'info' : 'ok'}">{tool.failed ? 'failed' : tool.status === 'started' || tool.status === 'in_progress' ? 'running' : tool.status === 'done' || tool.status === 'completed' ? 'done' : busy ? 'recorded' : 'done'}</span></li>{/each}</ol>
								{:else}<p class="panel-note">No tool activity recorded yet.</p>{/if}
								{#if current?.handoff}<p class="panel-note">Checkpoint retained: {failureKindLabel(current.handoff.reason || 'saved')}</p>{/if}
								{#if lastAssistant?.handoffs?.length}
									<h3>Model handoffs</h3>
									<ol class="tool-events">
										{#each lastAssistant.handoffs as h, i (i)}
											<li>
												<span>⇄</span>
												<div>
													<strong>{displayModelName(h.fromModel)} → {displayModelName(h.toModel)}</strong>
													<small>{failureKindLabel(h.reason || 'quota')}{#if h.checkpointRev} · checkpoint {h.checkpointRev}{/if}</small>
												</div>
												<span class="badge info">free</span>
											</li>
										{/each}
									</ol>
								{/if}
								{#if checkpoints.length}
									<h3>Checkpoints</h3>
									{#each checkpoints.slice(0, 10) as cp (cp.rev)}<div class="checkpoint-row"><span>{cp.label} · {cp.fileCount} files</span><button type="button" class="work-btn compact" on:click={async () => {try { await downloadCoveArtifact(current.id, 'checkpoint', { checkpoint: cp.rev }); } catch (err) { actionError = extractCoveErrorMessage(err); }}}>Download</button></div>{/each}
								{/if}
								{#if current?.files?.length}<div class="panel-toolbar"><button class="work-btn compact" type="button" on:click={() => download('original')}>First snapshot</button><button class="work-btn compact" type="button" on:click={() => download('zip')}>Project ZIP</button></div>{/if}
								<p class="panel-note">Rate-limited free routes can fail over only to verified free models within a selected combo. Paid fallback is never used. Your engine remains fixed for the run.</p>
								<h3>Saved builds</h3>
								{#each chats as item (item.id)}
									<div class="saved-build-row"><div><strong>{item.title || 'Untitled project'}</strong><small>{engineLabel(item.engine)} · {item.fileCount ?? 0} files{item.busy ? ' · running' : ''}</small></div>
										<div class="saved-build-actions">{#if item.id === current?.id}<span class="badge accent">Open</span>{:else}<button type="button" class="work-btn compact" disabled={busy || projectOpening || !!deletingProject} on:click={() => selectProject(item.id)}>Open</button>{/if}
                                        <button type="button" class="work-btn compact danger" aria-label={'Delete project: ' + (item.title || 'Untitled project')} disabled={busy || item.busy || projectOpening || !!deletingProject} on:click={() => deletionTarget = item}>Delete</button></div>
									</div>
								{:else}<p class="panel-note">No saved builds yet.</p>{/each}
								<p class="panel-note">Commands run through the selected CLI, not an unrestricted terminal. Cove's existing isolation and free-only routing remain enforced.</p>
							</div>
						{/if}
					</aside>
				{/if}
			</div>
		</div>
	{/if}
	{#if canManage && checkOpen}
		<dialog class="delete-dialog release-dialog" use:openDeleteDialog aria-labelledby="test-title"
			on:cancel={(e) => { e.preventDefault(); checkOpen = false; }}>
			<h2 id="test-title">Test / build only · MacNAS</h2>
			<p><strong>{current.title}</strong> · Saved files only. No model call, publication or host diagnostics.</p>
			{#if checkError}<p role="alert">{checkError}</p>{/if}
			{#if checking}<p role="status">Checking request…</p>{/if}
			{#if check?.revision}
				<p>Checkpoint <code>{check.revision}</code> · {check.fileCount} files · {check.bytes} bytes<br/>
					{check.runtime} · SHA-256 <code>{check.digest}</code></p>
				{#each check.steps || [] as step}<p>{step}</p>{/each}
				{#if check.status === 'pending-review'}<p>Approve one isolated run of this checkpoint within 5 minutes. Project tests and build code run offline. Temporary outputs are discarded.</p>{/if}
				<p role="status"><strong>{check.status}</strong> · {check.message}</p>
				{#if check.results?.length}<pre>{check.results.join('\n')}</pre>{/if}
			{/if}
			<div class="saved-build-actions">
				<button class="work-btn" on:click={() => checkOpen = false}>Close</button>
				{#if !checkError && check?.status === 'pending-review'}
					<button class="work-btn primary" disabled={checking || manageLocked} on:click={() => testBuild('approve')}>Approve test / build once</button>
				{/if}
				{#if ['pending-review','building'].includes(check?.status)}
					<button class="work-btn" disabled={checking} on:click={() => testBuild('cancel')}>Cancel test</button>
				{:else}
					<button class="work-btn" disabled={checking || manageLocked} on:click={() => testBuild('review')}>Review latest checkpoint</button>
				{/if}
				{#if checkError}<button class="work-btn" disabled={checking} on:click={() => testBuild('status')}>Refresh status</button>{/if}
			</div>
		</dialog>
	{/if}

	{#if canManage && deploymentView && current.id === deploymentView.projectId}
		{@const record = deploymentView}
		<dialog class="delete-dialog release-dialog" use:openDeleteDialog aria-labelledby="release-title"
			on:cancel={(e) => { e.preventDefault(); if (!deploymentAction) deploymentView = null; }}>
			<h2 id="release-title">Deployment review</h2>
			<p><strong>{current.title}</strong> · Private LAN · Sign-in required</p>
			{#if reviewError}
				<p role="alert">{reviewError} Close this window and review again.</p>
			{:else if record.status === 'pending-review'}
				<p>{managed?.available ? 'Approval queues the exact checkpoint for isolated package installation, build, tests and health checks. Private publication happens only after verification.' : 'Review the proposal below. Approval records this checkpoint for a trusted operator to verify. It does not run commands or publish the app.'}</p>
			{:else if record.status === 'approved-awaiting-deployer'}
				<p role="status">{managed?.status === 'published' ? 'Published privately · startup checks passed.' : managed?.available ? 'Approved · managed worker has not published the app unless explicitly shown as published below.' : 'Approved · awaiting operator verification and deployment. The app has not been published by Cove.'}</p>
			{:else}
				<p role="status">Deployment request cancelled.</p>
			{/if}
			{#if managed?.available}
				<p><strong>Managed worker:</strong> {managed.status}</p>
				{#if managed.message}<pre>{managed.message}</pre>{/if}
				{#if managed.artifactSha256}<p>Verified artifact: <code>{managed.artifactSha256}</code></p>{/if}
				{#if managed.status === 'published'}<p>{managed.health ? 'HTTP startup check ' + managed.health : 'Static files verified'} · private session required</p>{/if}
			{/if}
			<strong>Checkpoint {record.revision}</strong>
			<p>{record.fileCount} files · {record.bytes} bytes · {record.plan.runtime}</p>
			<details><summary>Review digest and file hashes</summary>
				<code>{record.digest}</code>
				{#each (record.files || []) as file}
					<p>{file.name} · {file.size} bytes<br/><code>{file.sha256}</code></p>
				{/each}
			</details>
			<h3>Agent proposal · unverified</h3>
			<p>{record.plan.summary}</p>
			<p>Host readings requested for the app · {record.plan.hostDiagnostics ? 'Yes' : 'No'}<br/>Health check · <code>{record.plan.healthPath}</code></p>
			{#if record.plan.build.length}
				<strong>Proposed build steps</strong>
				{#each record.plan.build as command}<pre>{command}</pre>{/each}
			{/if}
			<strong>Proposed startup</strong>
			<pre>{record.plan.start}</pre>
			<strong>Agent-reported tests</strong>
			<pre>{record.plan.testEvidence}</pre>
			<div class="saved-build-actions">
				<button type="button" class="work-btn" disabled={deploymentAction} on:click={() => deploymentView = null}>Close</button>
				{#if !reviewError && ['pending-review','approved-awaiting-deployer'].includes(record.status)}
					<button type="button" class="work-btn danger" disabled={manageLocked} on:click={() => deploymentDecision('cancel')}>Cancel request</button>
					{#if record.status === 'pending-review'}
						<button type="button" class="work-btn primary" disabled={manageLocked} on:click={() => deploymentDecision('approve')}>{managed?.available ? 'Approve & deploy' : 'Approve handoff'}</button>
					{:else if managed?.status === 'published' && record.requestId === managed.requestId}
						<button type="button" class="work-btn primary" disabled={manageLocked} on:click={openManagedApp}>Open managed app</button>
					{:else if managed?.available && !['building','validating'].includes(managed?.status)}
						<button type="button" class="work-btn primary" disabled={manageLocked} on:click={runManagedAgain}>Run approved deployment</button>
					{/if}
				{/if}
			</div>
		</dialog>
	{/if}
    {#if deletionTarget}
        <dialog class="delete-dialog" use:openDeleteDialog aria-labelledby="delete-heading" aria-describedby="delete-description" on:cancel={(e) => { e.preventDefault(); if (!deletingProject) deletionTarget = null; }}>
                <h2 id="delete-heading">Delete project?</h2>
                <p id="delete-description"><strong>{deletionTarget.title || 'Untitled project'}</strong> and its files, conversation and checkpoints will be removed from your saved builds. A private recovery copy is retained on MacNAS. Other projects are not affected.</p>
                <div class="saved-build-actions">
                    <button class="work-btn" type="button" disabled={!!deletingProject} on:click={() => deletionTarget = null}>Cancel</button>
                    <button class="work-btn danger confirm" type="button" disabled={!!deletingProject || busy || deletionTarget.busy} on:click={deleteBuild}>{deletingProject ? 'Deleting…' : 'Delete project'}</button>
                </div>
        </dialog>
    {/if}
	<PreviewDialog onRestart={dialogUrl.includes('/managed-app/') ? openManagedApp : null} bind:open={dialogOpen} url={dialogUrl} title={current?.title || 'Private preview'} metaText={dialogMeta} />
</CoveShell>

<style>
	:global(.cove-shell.cove-embedded .cove-main:has(.desktop-workspace)) {width:100%;max-width:100%;padding:0;margin:0;}
	.desktop-workspace {display:flex;flex-direction:column;height:calc(100dvh - 160px);min-height:480px;min-width:0;container-type:inline-size;}
	.desktop-loading {text-align:center;padding:40px;color:var(--muted);}
	.engine-line {display:flex;align-items:center;gap:5px;white-space:nowrap}
    .engine-line select {width:8.6rem;max-width:100%;padding:3px 4px;border:0;background-color:transparent;color:inherit;font:inherit;cursor:pointer;appearance:auto}
    .engine-line select.clone {width:11.5rem}
    .engine-line option {background:Canvas;color:CanvasText}
    .handoff {display:block;overflow-wrap:anywhere;color:var(--muted)}
    .workspace-bar {display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px 18px;border-bottom:1px solid var(--line);min-width:0;}
	.workspace-heading {display:flex;align-items:center;gap:10px;min-width:0;flex:1;}
	.workspace-icon,.workspace-emblem {display:grid;place-items:center;background:var(--accent-soft);color:var(--accent);border-radius:13px;font-size:20px;width:36px;height:36px;flex:none;}
	.workspace-title {display:grid;min-width:0;line-height:1.4;}
	.workspace-title strong {overflow:hidden;white-space:nowrap;text-overflow:ellipsis;}
	.workspace-title small,.subtle,.panel-note,.composer-note {color:var(--muted);font-size:12px;}
	.workspace-grid {display:grid;grid-template-columns:minmax(0,1fr);flex:1;min-height:0;}
	.workspace-grid.split {grid-template-columns:minmax(340px,1.08fr) minmax(300px,1fr);}
	.conversation-column {display:flex;flex-direction:column;min-height:0;min-width:0;}
	.conversation-scroll {flex:1;overflow:auto;padding:24px clamp(16px,3vw,48px);min-height:0;}
	.workspace-empty {max-width:680px;min-height:100%;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;margin:auto;gap:14px;}
	.workspace-emblem {font-size:32px;width:64px;height:64px;border-radius:20px;}
	.workspace-empty h2 {font-size:28px;font-weight:550;letter-spacing:-.55px;}
	.workspace-empty p {max-width:360px;color:var(--muted);}
	.example-row,.attachment-list {display:flex;gap:6px;flex-wrap:wrap;justify-content:center;}
	.conversation-messages {max-width:800px;margin:auto;display:grid;gap:16px;}
	.conversation-message {padding:13px 15px;min-width:0;overflow-wrap:anywhere;}
	.conversation-message.from-user {background:var(--surface-2);border-radius:16px;justify-self:end;max-width:min(85%,650px);}
	.message-label {display:flex;gap:8px;align-items:center;font-size:12px;font-weight:650;margin-bottom:7px;color:var(--muted);}
	.message-label small {font-size:11px;font-weight:400;}
	.user-text {white-space:pre-wrap;}
	.conversation-message pre,.worker-excerpt {max-height:160px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.5 var(--mono);}
	.working-state {display:flex;align-items:center;gap:8px;padding:16px;color:var(--muted);}
	.working-dot {width:8px;height:8px;border-radius:50%;background:var(--accent);animation:pulse 1.8s infinite;}
	@keyframes pulse {50% {opacity:.25;}}
	.composer-dock {padding:8px clamp(12px,3vw,42px) 12px;max-width:950px;width:100%;margin:auto;}
	.project-picker-bar {display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-bottom:0;border-radius:16px 16px 0 0;padding:8px 12px 14px;margin:0 14px -6px;min-width:0;}
	.computer-label {display:flex;align-items:center;gap:6px;white-space:nowrap;font-size:12px;}
	.divider {height:18px;width:1px;background:var(--line);}
	.project-picker-bar select {flex:1;min-width:0;max-width:100%;background:transparent;border:0;font-size:12px;overflow:hidden;text-overflow:ellipsis;}
	.composer-card {position:relative;background:var(--surface);border:1px solid var(--line);border-radius:22px;padding:11px 15px;box-shadow:var(--shadow);}
	.composer-card textarea {width:100%;background:transparent;border:0;outline:none;resize:vertical;min-height:65px;max-height:180px;font:15px/1.5 var(--font);padding:5px 3px;}
	.composer-controls {display:flex;align-items:center;gap:8px;min-width:0;}
	.composer-controls select {margin-left:auto;max-width:min(52%,235px);min-width:96px;border:1px solid var(--line);border-radius:8px;padding:6px 8px;background:var(--surface);appearance:auto;font-size:12px;overflow:hidden;text-overflow:ellipsis;}
	.composer-note {text-align:center;font-size:10px;margin-top:7px;}
	.attach-btn,.send-btn {display:grid;place-items:center;flex:none;width:33px;height:33px;border-radius:50%;cursor:pointer;background:var(--surface-2);font-size:21px;line-height:1;}
	.attach-btn input {position:absolute;width:1px;height:1px;opacity:0;overflow:hidden;}
	.attach-btn:focus-within {outline:2px solid var(--accent);}
	.send-btn {border:0;color:var(--accent-ink);background:var(--accent);font-weight:700;}
	.send-btn:disabled {opacity:.35;}
	.send-btn.stop {font-size:14px;}
	.sandbox-indicator {white-space:nowrap;color:var(--muted);font-size:11px;}
	.work-btn {background:transparent;border:1px solid var(--line);font-size:12px;padding:7px 11px;border-radius:9px;white-space:nowrap;}
	.work-btn:hover:not(:disabled) {background:var(--surface-2);}
	.work-btn:disabled {opacity:.45;}
	.work-btn.compact {padding:4px 8px;}
    .work-btn.danger {color:var(--crit);border-color:color-mix(in srgb,var(--crit) 35%,transparent);background:transparent;}
    .work-btn.danger:hover:not(:disabled) {background:var(--crit-soft);}
    .work-btn.danger.confirm {background:var(--crit);color:var(--surface);border-color:var(--crit);}
    .saved-build-actions {display:flex;align-items:center;gap:6px;flex:none;}
	.project-access {display:flex;align-items:center;justify-content:center;flex-wrap:wrap;gap:6px;margin-top:8px;font-size:12px;}
	.project-access [aria-pressed=true] {color:var(--accent);}
	dialog.release-dialog {width:min(600px,calc(100% - 24px));max-height:88dvh;overflow:auto;overflow-wrap:anywhere;font-size:14px;line-height:1.45;}
	dialog.release-dialog p {margin:6px 0 12px;}
	.release-dialog h3 {font-weight:650;margin-top:16px;}
	.release-dialog summary {cursor:pointer;}
	.release-dialog pre {white-space:pre-wrap;overflow-wrap:anywhere;background:var(--surface);padding:10px;border-radius:8px;margin:4px 0 12px;}
	.release-dialog code {font-size:12px;}
	.release-dialog .saved-build-actions {flex-wrap:wrap;margin-top:16px;}
    .delete-dialog::backdrop {background:#0009;}
    .delete-dialog {margin:auto;color:inherit;width:min(440px,calc(100% - 40px));background:var(--surface-2);border:1px solid var(--line);border-radius:16px;padding:22px;box-shadow:0 18px 60px #0007;}
    .delete-dialog h2 {font-weight:650;font-size:20px;margin-bottom:12px;}
    .delete-dialog p {font-size:14px;line-height:1.6;overflow-wrap:anywhere;margin-bottom:20px;}
    .delete-dialog .saved-build-actions {justify-content:flex-end;}
	.work-btn.primary {background:var(--accent);color:var(--accent-ink);border-color:var(--accent);}
	.workbench {display:flex;flex-direction:column;border-left:1px solid var(--line);min-width:0;min-height:0;overflow:hidden;background:color-mix(in srgb,var(--surface) 65%,transparent);}
	.panel-tabs {display:flex;gap:3px;padding:8px 9px;border-bottom:1px solid var(--line);overflow-x:auto;flex:none;}
	.panel-tabs button {background:transparent;border:0;color:var(--muted);font-size:12px;border-radius:7px;padding:7px 10px;white-space:nowrap;}
	.panel-tabs button.active {background:var(--surface-2);color:var(--text);font-weight:600;}
	.panel-toolbar {display:flex;align-items:center;gap:8px;padding:10px 12px;flex-wrap:wrap;min-width:0;}
	.panel-toolbar strong {flex:1;font-size:13px;}
	.panel-toolbar select {min-width:0;max-width:100%;border:1px solid var(--line);border-radius:8px;padding:6px;background:var(--surface);}
	.panel-empty {display:flex;flex:1;align-items:center;justify-content:center;flex-direction:column;text-align:center;gap:10px;padding:20px;color:var(--muted);}
	.panel-empty strong {font-size:15px;color:var(--text);}
	.panel-empty p {max-width:260px;font-size:12px;}
	.panel-symbol {font-size:35px;color:var(--accent);}
	.preview-surface {flex:1;min-height:210px;margin:4px 10px;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:white;}
	.preview-surface iframe {width:100%;height:100%;display:block;border:0;}
	.panel-note {padding:8px 12px;overflow-wrap:anywhere;}
	.file-search {margin:0 12px 8px;border:1px solid var(--line);border-radius:8px;padding:7px 9px;background:var(--surface);}
	.file-browser {display:flex;flex-direction:column;overflow:auto;max-height:30%;min-height:60px;border-bottom:1px solid var(--line);}
	.file-browser button {background:transparent;border:0;text-align:left;display:flex;align-items:center;gap:9px;padding:6px 12px;min-width:0;font:12px var(--mono);}
	.file-browser button span:nth-child(2) {flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
	.file-browser button small {color:var(--muted);font-size:10px;white-space:nowrap;}
	.file-browser button.selected,.file-browser button:hover {background:var(--surface-2);}
	.file-head {display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 12px;font:12px var(--mono);border-bottom:1px solid var(--line);}
	.file-head strong {min-width:0;overflow-wrap:anywhere;}
	.code-view {margin:0;padding:12px;white-space:pre;overflow:auto;flex:1;min-height:0;font:12px/1.6 var(--mono);background:var(--surface);}
	.diff-view span.add {background:var(--ok-soft);color:var(--ok);}
	.diff-view span.remove {background:var(--crit-soft);color:var(--crit);}
	.activity-scroll {overflow:auto;min-height:0;}
	.activity-scroll h3 {padding:10px 12px;font-size:13px;}
	.live-output {max-height:160px;white-space:pre-wrap;overflow-wrap:anywhere;}
	.tool-events {list-style:none;display:grid;gap:4px;padding:0 12px;}
	.tool-events li {display:flex;gap:10px;padding:9px 0;border-bottom:1px solid var(--line);}
	.tool-events li>span {color:var(--ok);}
	.tool-events li>span.failed {color:var(--crit);}
	.tool-events li>div {min-width:0;flex:1;}
	.tool-events li .badge {align-self:start;}
	.saved-build-row {display:flex;align-items:center;justify-content:space-between;gap:8px;margin:0 12px;padding:9px 0;border-bottom:1px solid var(--line);}
	.saved-build-row div {min-width:0;overflow-wrap:anywhere;}
	.saved-build-row small {display:block;color:var(--muted);font-size:11px;}
	.tool-events li small {display:block;color:var(--muted);font-size:11px;overflow-wrap:anywhere;}
	.checkpoint-row {display:flex;align-items:center;justify-content:space-between;gap:6px;margin:0 12px;padding:8px 0;border-bottom:1px solid var(--line);font-size:12px;}
	@container (max-width:720px) {
        .workspace-bar {padding:8px;gap:6px}
        .workspace-heading {flex-basis:100%}
        .composer-controls {flex-wrap:wrap}
        .composer-controls select {min-width:0;flex:1;max-width:70%}
		.workspace-grid {display:flex;flex-direction:column;overflow-y:auto;overscroll-behavior:contain}
        .conversation-column,.workbench {flex:none;}
        .conversation-scroll {flex:auto;}
		.workspace-grid.split {grid-template-columns:minmax(0,1fr);}
		.conversation-scroll {min-height:240px;max-height:50dvh;}
		.workbench {height:min(65dvh,600px);border-left:0;border-top:1px solid var(--line);}
		.sandbox-indicator,.subtle {display:none;}
	}
	@media (prefers-reduced-motion:reduce) {.working-dot {animation:none;}}
</style>
