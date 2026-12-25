import adapter from '@sveltejs/adapter-static';
import { resolveBuildInfo } from './scripts/build-info.js';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';
import fs from 'node:fs';
import { loadEnv } from 'vite';

// Only this licensed private Cove deployment opts in to its own app shell.
const privateCove = (process.env.VITE_COVE_PRIVATE_BRANDING ?? loadEnv('production', process.cwd(), 'VITE_COVE_').VITE_COVE_PRIVATE_BRANDING) === 'true';

/** @type {import('@sveltejs/kit').Config} */
const config = {
	// Consult https://kit.svelte.dev/docs/integrations#preprocessors
	// for more information about preprocessors
	preprocess: vitePreprocess(),
	kit: {
		...(privateCove ? { files: { appTemplate: 'src/app.cove.html' } } : {}),
		// adapter-auto only supports some environments, see https://kit.svelte.dev/docs/adapter-auto for a list.
		// If your environment is not supported or you settled on a specific environment, switch out the adapter.
		// See https://kit.svelte.dev/docs/adapters for more information about adapters.
		adapter: adapter({
			pages: 'build',
			assets: 'build',
			fallback: 'index.html'
		}),
		// poll for new version name every 60 seconds (to trigger reload mechanic in +layout.svelte)
		version: {
			name: (() => {
				const { hash } = resolveBuildInfo();
				if (hash) return hash;
				try {
					return (
						JSON.parse(fs.readFileSync(new URL('./package.json', import.meta.url), 'utf8'))
							?.version || Date.now().toString()
					);
				} catch {
					return Date.now().toString();
				}
			})(),
			pollInterval: 60000
		}
	},
	vitePlugin: {
		// inspector: {
		// 	toggleKeyCombo: 'meta-shift', // Key combination to open the inspector
		// 	holdMode: false, // Enable or disable hold mode
		// 	showToggleButton: 'always', // Show toggle button ('always', 'active', 'never')
		// 	toggleButtonPos: 'bottom-right' // Position of the toggle button
		// }
	},
	onwarn: (warning, handler) => {
		const { code } = warning;
		if (code === 'css-unused-selector') return;

		handler(warning);
	}
};

export default config;
