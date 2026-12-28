import { writable } from 'svelte/store';
import { browser } from '$app/environment';

export interface CoveNavItem {
	id: string;
	label: string;
	title: string;
	subtitle: string;
	icon: string;
	href: string;
}

/** Unified staging-faithful navigation. Chat opens native Open WebUI chat on FCC; others are Cove pages. */
export const COVE_NAV: CoveNavItem[] = [
	{
		id: 'chat',
		label: 'Chat',
		title: 'Chat',
		subtitle: 'Native Open WebUI chat routed through FCC free-only models',
		icon: 'chat',
		href: '/'
	},
	{
		id: 'code',
		label: 'Code',
		title: 'Code',
		subtitle: 'Isolated Claude Code (cc-clone), Codex, OpenCode and Antigravity engines on explicit free routes',
		icon: 'code',
		href: '/cove/code'
	},
	{
		id: 'projects',
		label: 'Projects',
		title: 'Projects',
		subtitle: 'Saved workspace files, checkpoints and private /deploy previews',
		icon: 'folder',
		href: '/cove/projects'
	},
	{
		id: 'routing',
		label: 'Providers & routing',
		title: 'Provider Routing',
		subtitle: 'Free-only providers, priority/round-robin combos and failover order',
		icon: 'route',
		href: '/cove/routing'
	},
	{
		id: 'catalog',
		label: 'Models',
		title: 'Model Catalog',
		subtitle: 'Verified free models, capabilities, readiness and capability tests',
		icon: 'grid',
		href: '/cove/catalog'
	},
	{
		id: 'quotas',
		label: 'Quotas',
		title: 'Quotas',
		subtitle: 'Observed free-tier quota meters with honest unknown and dashboard-only states',
		icon: 'gauge',
		href: '/cove/quotas'
	},
	{
		id: 'testing',
		label: 'Testing & activity',
		title: 'Testing & Activity',
		subtitle: 'Capability tests, recent requests and runtime health from FCC',
		icon: 'check',
		href: '/cove/testing'
	},
	{
		id: 'settings',
		label: 'Settings',
		title: 'Settings',
		subtitle: 'Theme preference, native session scope, blockers, limits and rollback',
		icon: 'gear',
		href: '/cove/settings'
	}
];

export const COVE_CODE_ENGINES = ['claude', 'codex', 'opencode', 'antigravity'] as const;
export type CoveCodeEngine = typeof COVE_CODE_ENGINES[number];
export type CoveMode = 'chat' | CoveCodeEngine;
export function isCodeEngine(value: unknown): value is CoveCodeEngine {
    return typeof value === 'string' && (COVE_CODE_ENGINES as readonly string[]).includes(value);
}
export type CoveConversation = { mode: CoveMode; project: string };
const DEFAULT_CONVERSATION: CoveConversation = { mode: 'chat', project: '' };
export function coveConversationKey(userId: string | undefined, chatId: string): string {
	return userId && chatId && !chatId.startsWith('local:') ? 'cove.conversation.v1:' + encodeURIComponent(userId) + ':' + encodeURIComponent(chatId) : '';
}
export function loadCoveConversation(key: string): CoveConversation {
	if (!browser || !key) return { ...DEFAULT_CONVERSATION };
	try {
		const value = JSON.parse(localStorage.getItem(key) || 'null');
		if (!value) return { ...DEFAULT_CONVERSATION };
		const mode = isCodeEngine(value.mode) ? value.mode : 'chat';
		return { mode, project: typeof value.project === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(value.project) ? value.project : '' };
	} catch { return { ...DEFAULT_CONVERSATION }; }
}
export function saveCoveConversation(key: string, value: CoveConversation) {
	if (!browser || !key) return;
	try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* local preference only */ }
}
/** Staging-style toast text for Cove pages (rendered by CoveShell). */
export const coveToastMessage = writable<string | null>(null);
let toastTimer: ReturnType<typeof setTimeout> | null = null;

export function showCoveToast(message: string) {
	coveToastMessage.set(message);
	if (toastTimer) clearTimeout(toastTimer);
	if (browser) {
		toastTimer = setTimeout(() => coveToastMessage.set(null), 4200);
	}
}

export function lastEngine(user?: string): CoveCodeEngine {
    try {
        const saved = user && browser && localStorage.getItem('cove.engine.v2:' + user);
        if (isCodeEngine(saved)) return saved;
    } catch { /* Storage may be blocked. */ }
    return 'claude';
}
