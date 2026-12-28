import { WEBUI_API_BASE_URL } from '$lib/constants';
import { getAccessToken } from '$lib/stores/session';

export const COVE_API_BASE = `${WEBUI_API_BASE_URL}/cove`;

export type CoveEngine = 'chat' | 'claude' | 'codex' | 'opencode' | 'antigravity';

export const ENGINE_LABELS: Record<string, string> = {
	chat: 'Chat',
	claude: 'Claude Code (cc-clone)',
	codex: 'Codex',
	opencode: 'OpenCode',
	antigravity: 'Antigravity'
};

export class CoveApiError extends Error {
	status: number;
	code: string;
	codeLabel: string;
	detail: any;

	constructor(status: number, code: string, message: string, detail: any = null) {
		super(message);
		this.name = 'CoveApiError';
		this.status = status;
		this.code = code || 'COVE_REQUEST_FAILED';
		this.codeLabel = detail?.codeLabel || this.code;
		this.detail = detail;
	}
}

function bearerToken(): string {
	try {
		const t = getAccessToken();
		if (t) return t;
	} catch {
		// fall back to persisted token below
	}
	if (typeof localStorage !== 'undefined') {
		return localStorage.getItem('token') || '';
	}
	return '';
}

export function coveAuthHeaders(extra: Record<string, string> = {}): Record<string, string> {
	const headers = { ...extra };
	const token = bearerToken();
	if (token) headers.Authorization = `Bearer ${token}`;
	return headers;
}

function extractDetail(payload: any, status: number): CoveApiError {
	const raw = payload?.detail ?? payload;
	if (typeof raw === 'string') {
		return new CoveApiError(status, 'COVE_HTTP_' + status, raw);
	}
	if (Array.isArray(raw)) {
		return new CoveApiError(status, 'VALIDATION_ERROR', 'Request validation failed. Check the highlighted fields.', { errors: raw });
	}
	if (raw && typeof raw === 'object') {
		const code = raw.code || raw.error || `COVE_HTTP_${status}`;
		const msg = raw.message || raw.reason || raw.detail || `Cove request failed (HTTP ${status}).`;
		return new CoveApiError(status, code, msg, raw);
	}
	return new CoveApiError(status, `COVE_HTTP_${status}`, `Cove request failed (HTTP ${status}).`);
}

export async function coveApi<T = any>(path: string, options: { method?: string; body?: any } = {}): Promise<T> {
	const headers = coveAuthHeaders({ Accept: 'application/json' });
	const init: RequestInit = {
		method: options.method || 'GET',
		credentials: 'same-origin',
		headers
	};
	if (options.body !== undefined) {
		headers['Content-Type'] = 'application/json';
		init.body = JSON.stringify(options.body);
	}
	let res: Response;
	try {
		res = await fetch(`${COVE_API_BASE}${path}`, init);
	} catch {
		throw new CoveApiError(0, 'COVE_UNREACHABLE', 'Cove did not answer. Check that the local service is running.');
	}
	let data: any = null;
	const text = await res.text();
	if (text) {
		try {
			data = JSON.parse(text);
		} catch {
			data = { detail: text.slice(0, 400) };
		}
	}
	if (!res.ok) throw extractDetail(data, res.status);
	return data as T;
}

export async function coveApiText(path: string): Promise<string> {
	const res = await fetch(`${COVE_API_BASE}${path}`, {
		credentials: 'same-origin',
		headers: coveAuthHeaders({ Accept: 'text/plain' })
	});
	if (!res.ok) {
		let data: any = null;
		try {
			data = await res.json();
		} catch {
			data = null;
		}
		throw extractDetail(data, res.status);
	}
	return res.text();
}

/** Authenticated download via Blob so Bearer-token sessions work without cookies. */
export async function downloadCoveArtifact(
	chatId: string,
	kind: 'zip' | 'original' | 'checkpoint' | 'file',
	params: { checkpoint?: string; name?: string } = {}
): Promise<string> {
	const qs = new URLSearchParams({ chat: chatId, kind });
	if (params.checkpoint) qs.set('checkpoint', params.checkpoint);
	if (params.name) qs.set('name', params.name);
	const res = await fetch(`${COVE_API_BASE}/code/download?${qs.toString()}`, {
		credentials: 'same-origin',
		headers: coveAuthHeaders()
	});
	if (!res.ok) {
		let data: any = null;
		try {
			data = await res.json();
		} catch {
			data = null;
		}
		throw extractDetail(data, res.status);
	}
	const blob = await res.blob();
	const cd = res.headers.get('Content-Disposition') || '';
	const match = cd.match(/filename="?([^";]+)"?/);
	const fallback = kind === 'file' && params.name ? params.name.split('/').pop() || 'file' : `${chatId}-${kind}.zip`;
	const filename = match?.[1] || fallback;
	const url = URL.createObjectURL(blob);
	const a = document.createElement('a');
	a.href = url;
	a.download = filename;
	document.body.appendChild(a);
	a.click();
	a.remove();
	setTimeout(() => URL.revokeObjectURL(url), 5000);
	return filename;
}

export async function readCoveUploads(fileList: FileList | null, existingNames: string[] = []): Promise<{ name: string; data: string }[]> {
	const picked = Array.from(fileList || []);
	const out: { name: string; data: string }[] = [];
	const names = new Set(existingNames.map(n => n.toLowerCase()));
	if (picked.length + existingNames.length > 10) throw new CoveApiError(422, 'UPLOAD_LIMIT', 'Choose no more than 10 files. No files were added.');
	for (const file of picked) {
		if (!file.size) throw new CoveApiError(422, 'EMPTY_UPLOAD', file.name + ' is empty. No files were added.');
		if (file.size > 1_200_000) {
			throw new CoveApiError(422, 'UPLOAD_TOO_LARGE', `${file.name} exceeds the 1.2 MB attachment limit.`);
		}
		const dataUrl = await new Promise<string>((resolve, reject) => {
			const reader = new FileReader();
			reader.onload = () => resolve(String(reader.result));
			reader.onerror = () => reject(new Error('read failed'));
			reader.readAsDataURL(file);
		});
		const data = dataUrl.split(',')[1] || '';
		let name = file.name.replace(/[^A-Za-z0-9._-]/g, '_').replace(/^[^A-Za-z0-9]/, 'f_').slice(0, 100);
		if (!name || name.includes('..')) name = `file_${Math.random().toString(16).slice(2, 8)}`;
		if (!data) throw new CoveApiError(422, 'EMPTY_UPLOAD', file.name + ' could not be read.');
		if (names.has(name.toLowerCase())) throw new CoveApiError(422, 'DUPLICATE_UPLOAD', 'Two attachments have the same safe filename: ' + name + '. Rename one before adding.');
		names.add(name.toLowerCase());
		out.push({ name, data });
	}
	return out;
}

/* ---------- Labels and pure formatting helpers (matching staging model.js semantics) ---------- */

export function engineLabel(engine: string | null | undefined): string {
	return ENGINE_LABELS[String(engine || 'chat')] || String(engine);
}

/** Clean presentation labels. Never use these as request identifiers. */
const PROVIDER_NAMES: Record<string, string> = {
  custom_11111111111111111111111111111111: 'Google AI Studio',
  custom_22222222222222222222222222222222: 'Cloudflare Workers AI',
  custom_33333333333333333333333333333333: 'OpenRouter',
  google:'Google AI Studio', gemini:'Google AI Studio',
  cloudflare:'Cloudflare Workers AI', open_router:'OpenRouter', openrouter:'OpenRouter'
};
export function displayProviderName(value: unknown, name?: unknown): string {
  const id=String(value || '');
  const label=String(name || '');
  return PROVIDER_NAMES[id] || (label && !label.startsWith('custom_') ? label.replace(/\s*\((?:guarded free|free tier|free models)\)\s*$/i,'') : '') ||
    (/^custom_[0-9a-f]{32}$/i.test(id) ? 'Managed provider' : id || 'Provider');
}
export function displayModelName(value: unknown): string {
  let v=String(value || '').trim();
  if (!v) return '—';
  if (/^(?:cove:)?combo:/.test(v)) {
    const id=v.replace(/^(?:cove:)?combo:/,'');
    return /^(?:cove-free|free-auto|cove-free-auto)$/i.test(id) ? 'Cove Free Auto' : id.replace(/[-_]+/g,' ');
  }
  v=v.replace(/^(?:cove:model:|cove:subscription:openai\/|model:)/,'');
  v=v.replace(/^custom_[0-9a-f]{32}\/[^/]+\/custom_[0-9a-f]{32}\//i,'');
  v=v.replace(/^[^/]+\/custom_[0-9a-f]{32}\//i,'');
  v=v.replace(/^(?:custom_[0-9a-f]{32}|open_router|openrouter|cloudflare|gemini)\//i,'');
  if (/^custom_[0-9a-f]{32}$/i.test(v)) return displayProviderName(v);
  if (v==='—') return v;
  return v || '—';
}
export function friendlyCoveText(value: unknown): string {
  return String(value || '')
    .replace(/(?:cove:model:|model:)?custom_[0-9a-f]{32}\/[^/]+\/custom_[0-9a-f]{32}\//gi,'')
    .replace(/(?:anthropic|openai|gemini|google)\/custom_[0-9a-f]{32}\//gi,'')
    .replace(/custom_[0-9a-f]{32}/gi,id=>displayProviderName(id));
}
export function coveFailureSummary(value: unknown): string {
  const text=friendlyCoveText(value);
  if (/429|RESOURCE_EXHAUSTED|rate.?limit|quota/i.test(text)) return 'Free quota reached. Wait for the quota to reset or choose another free model.';
  if (/max_output_tokens|output token limit|maximum output tokens|empty\/truncated/i.test(text)) return 'Stopped at the model output token limit before finishing. Try a model with a higher output limit or split the task into smaller steps.';
  if (/401|403|unauthorized|invalid api key|authentication/i.test(text)) return 'Provider authentication failed. Check the connected free-tier account or key in Cove Router.';
  if (/503|temporarily unavailable|overload/i.test(text)) return 'This model is temporarily unavailable. Choose another free model or retry later.';
  if (/timed out|timeout|ETIMEDOUT/i.test(text)) return 'The request timed out before finishing. Retry or choose a faster free model.';
  return text.slice(0,350);
}

export function failureKindLabel(kind: string): string {
	const labels: Record<string, string> = {
		quota: 'Free quota / rate limit',
		token_limit: 'Output token limit',
		auth: 'Provider authentication',
		eligibility: 'Route eligibility',
		model_defect: 'Model/tool defect',
		transport: 'Transport error',
		stopped: 'Stopped by user',
		internal: 'Local worker error'
	};
	return labels[kind] || kind;
}

export function statusLabel(p: any): string {
	const s = p?.state || (p?.ready ? 'ready' : 'unavailable');
	const labels: Record<string, string> = {
		ready: 'Ready',
		unconfigured: 'Disconnected',
		unverified: 'Not verified',
		disconnected: 'Disconnected',
		unavailable: 'Unavailable'
	};
	return labels[s] || s;
}

export function quotaPercent(used: any, limit: any): number | null {
	const u = Number(used);
	const l = Number(limit);
	if (used === null || used === undefined || limit === null || limit === undefined) return null;
	if (!Number.isFinite(u) || !Number.isFinite(l) || l <= 0) return null;
	return Math.max(0, Math.min(100, (u / l) * 100));
}

export function quotaTone(used: any, limit: any): string {
	const pct = quotaPercent(used, limit);
	if (pct === null) return '';
	if (pct >= 90) return 'crit';
	if (pct >= 70) return 'warn';
	return 'ok';
}

export function filterModels(models: any[], query: string): any[] {
	const q = (query || '').trim().toLowerCase();
	const list = Array.isArray(models) ? models : [];
	if (!q) return list;
	return list.filter((m) =>
		[m?.name, m?.id, m?.model, m?.provider].some((v) => String(v || '').toLowerCase().includes(q))
	);
}

export interface CoveRouteOption {
	profile: string;
	label: string;
	model: string;
	kind: string;
	provider?: string;
}

export function routeProfiles(routing: any, mode: 'code' | CoveEngine): CoveRouteOption[] {
	if (!routing) return [];
	const table = mode === 'chat' ? routing.chatRoutes || {} : routing.routes || {};
	return Object.keys(table).map((profile) => {
		const info = (routing.profiles || []).find((p: any) => p.profile === profile);
		const model =
			info?.model ||
			(routing.combos || [])
				.find((c: any) => c.profile === profile)
				?.targets?.map((t: any) => t.model)
				.filter(Boolean)
				.join(' → ') ||
			profile;
		const combo = profile.startsWith('combo:') || profile.startsWith('cove:combo:');
		const subscription=profile.startsWith('cove:subscription:openai/');
		const row = [...(routing.models || []),...(routing.subscriptionModels || [])].find((m: any) => m.profile === profile || 'model:' + m.id === profile);
		const provider = (routing.connections || []).find((p: any) => p.provider === row?.provider);
		return {
			profile,
			label: subscription ? (table[profile] || info?.label || displayModelName(row?.model || profile)) : combo ? (table[profile] || info?.label || displayModelName(profile)) : displayModelName(row?.model || profile),
			model,
			kind: combo ? 'combo' : 'model',
			provider: subscription ? 'ChatGPT subscription · manual only' : combo ? 'Automatic routing' : displayProviderName(row?.provider || profile.replace(/^(?:cove:model:|model:)/,'').split('/')[0],provider?.name)
		};
	});
}

export function extractCoveErrorMessage(err: unknown): string {
	if (err instanceof CoveApiError) {
		const label = err.code && err.code !== 'COVE_UNREACHABLE' ? `[${err.codeLabel}] ` : '';
		return friendlyCoveText(`${label}${err.message}`);
	}
	return friendlyCoveText(err instanceof Error ? err.message : String(err || 'Unexpected Cove error.'));
}
