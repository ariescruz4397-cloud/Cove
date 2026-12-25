<script lang="ts">
 import { onMount } from 'svelte';
 export let provider = '';
 export let hideWhenInstalled = false;
 let installed = false;
 onMount(() => {
  const check = () => installed = document.documentElement.dataset.coveQuotaCompanion === '1';
  check();
  const observer = new MutationObserver(check);
  observer.observe(document.documentElement,{attributes:true,attributeFilter:['data-cove-quota-companion']});
  return () => observer.disconnect();
 });
</script>
{#if !hideWhenInstalled || !installed}
<section class="card">
 <div class="spread"><h2>Quota Companion</h2><span class="badge {installed ? 'ok' : 'warn'}">{installed ? 'Installed in this browser' : 'One-time browser setup'}</span></div>
 {#if provider}<p class="muted">{provider === 'google' ? 'Google AI Studio' : 'Cloudflare Workers AI'} is connected. You can now link its read-only quota dashboard to Cove.</p>{/if}
 {#if installed}
  <p class="muted">Open Quotas and configure the matching dashboard account. Automatic refresh is optional, every 10 minutes while the browser is open and signed in.</p>
  {#if provider}<a class="btn quiet" href="/cove/quotas">Configure quota dashboards</a>{/if}
 {:else}
  <p>Google and Cloudflare dashboard readings use a browser companion. Install it once per browser; Chrome requires your approval.</p>
  <div class="row"><a class="btn" href="/cove-quota-companion.zip" download>Download Quota Companion</a></div>
  <details><summary>Install in Chrome</summary><ol><li>Extract the ZIP to a permanent local folder.</li><li>Open <code>chrome://extensions</code>, enable Developer mode if you choose to use the private unpacked companion, and select Load unpacked.</li><li>Select the extracted CoveQuotaCompanion folder. Review the installation and the requested provider permission.</li><li>Refresh this page. Select the matching provider dashboard and opt in to automatic refresh if desired.</li></ol></details>
 {/if}
 <small class="muted">No API keys, passwords or cookies are collected. Snapshots stay in the browser. Google peak readings are not a real-time remaining balance. OpenRouter uses its direct meter and does not need the companion.</small>
</section>
{/if}
