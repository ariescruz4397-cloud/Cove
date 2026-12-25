// Display-only grouping: never change a route/model ID or its billing policy.
const labels: Record<string, string> = {
  custom_11111111111111111111111111111111: 'Google AI Studio',
  custom_22222222222222222222222222222222: 'Cloudflare Workers AI',
  custom_33333333333333333333333333333333: 'OpenRouter',
  google: 'Google AI Studio', gemini: 'Google AI Studio',
  cloudflare: 'Cloudflare Workers AI', open_router: 'OpenRouter', openrouter: 'OpenRouter',
  groq: 'Groq', cerebras: 'Cerebras', mistral: 'Mistral AI', openai: 'OpenAI',
  anthropic: 'Anthropic', ollama: 'Ollama', lmstudio: 'LM Studio', 'llama.cpp': 'llama.cpp'
};

type ModelLike = { id?: string; provider?: string; owned_by?: string; connection_type?: string };
type ConnectionLike = { provider?: string; name?: string };
export const isCoveRoute = (id = '') => /^(?:cove:|model:|combo:|custom_[0-9a-f]{32}\/)/i.test(id);
export function getCoveModelProvider(model: ModelLike, connections: ConnectionLike[] = []): string {
  const id = String(model?.id || '');
  if (/^(?:cove:)?combo:/i.test(id)) return 'Automatic routing';
  if (id.startsWith('cove:subscription:openai/')) return 'ChatGPT subscription';
  const route = id.replace(/^(?:cove:model:|model:)/, '');
  // The first component identifies the gateway connection; nested names are upstream model IDs.
  const routeProvider = route.split('/')[0];
  const explicit = String(model?.provider || '');
  const provider = isCoveRoute(id) ? routeProvider : explicit;
  const configured = connections.find(c => c.provider === provider);
  const name = String(configured?.name || '').replace(/\s*\((?:guarded free|free tier|free models)\)\s*$/i, '');
  if (labels[provider.toLowerCase()]) return labels[provider.toLowerCase()];
  if (name && !name.startsWith('custom_')) return name;
  if (provider && !/^custom_[0-9a-f]{32}$/i.test(provider)) return provider;
  if (route.startsWith('@cf/')) return 'Cloudflare Workers AI';
  if (model?.owned_by === 'ollama') return 'Ollama';
  if (model?.owned_by === 'machine' || model?.owned_by === 'terminal') return 'Local agent';
  return 'Provider not identified';
}

export function coveProviderFilters(items: {model: ModelLike}[], connections: ConnectionLike[], allLabel = 'All') {
  const names = Array.from(new Set(items.map(item => getCoveModelProvider(item.model, connections))))
    .sort((a,b) => a.localeCompare(b));
  return [{value: '', label: allLabel}, ...names.map(name => ({value: 'provider:'+name,label:name}))];
}
