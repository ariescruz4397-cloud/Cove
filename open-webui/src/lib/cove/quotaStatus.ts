// Presentation-only status; does not change admission, fallback or quota policy.
type Quota = {
  provider?: string; model?: string; kind?: string; source?: string;
  remaining?: number; used?: number; limit?: number;
  resetAt?: string; fetchedAt?: string; observedAt?: string; stale?: boolean; cooldownSeconds?: number
};
export function accountQuotaStatus(quotas: Quota[], providerId: string, now = Date.now()): string {
  const account = quotas.filter(q => q.provider === providerId && !q.stale &&
    (!q.model || /^(?:account-wide|account)$/i.test(q.model)));
  for (const q of account) {
    const reset = Date.parse(q.resetAt || '');
    const exhausted = (typeof q.remaining === 'number' && Number.isFinite(q.remaining) && q.remaining <= 0) ||
      (typeof q.used === 'number' && typeof q.limit === 'number' && q.limit > 0 && q.used >= q.limit);
    if (['provider_meter','openrouter'].includes(q.kind || '') && exhausted && reset > now) return 'Quota exhausted';
    const observed = Date.parse(q.fetchedAt || q.observedAt || '');
    if (Number.isFinite(observed) && typeof q.cooldownSeconds === 'number' &&
        q.cooldownSeconds > 0 && observed <= now && observed + q.cooldownSeconds * 1000 > now) return 'Rate limited';
  }
  return '';
}
