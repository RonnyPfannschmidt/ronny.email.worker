<script>
  import { onMount } from "svelte";
  import { page } from "$app/state";
  import { listen } from "#lib/api.js";
  import Queue from "#lib/Queue.svelte";
  import { screen } from "#lib/screen.svelte.js";
  import { choose, refresh, session } from "#lib/session.svelte.js";

  let { children } = $props();
  let error = $state("");

  const others = (account) => {
    const waiting = session.waiting[account.id];
    return waiting && account.id !== session.current_account?.id ? ` (${waiting} waiting)` : "";
  };

  async function load() {
    try {
      await refresh();
      error = "";
    } catch (problem) {
      error = problem.message;
    }
  }

  async function switchTo(event) {
    try {
      await choose(Number(event.currentTarget.value));
    } catch (problem) {
      error = problem.message;
    }
  }

  // The review views, wide: the queue on the left stays put while what it opens changes.
  const opened = $derived(page.url.pathname.match(/^\/bundle\/(\d+)$/));
  const paired = $derived(screen.wide && (page.url.pathname === "/" || !!opened));
  // A folder's listing is a table that uses the room; a message is prose, read at a measure.
  const roomy = $derived(screen.wide && /^\/mail\/\d+$/.test(page.url.pathname));

  // What waits where changes with the queue, so the header follows it too.
  onMount(() => listen(load, null, load));
</script>

<div class="page" class:paired class:roomy>
<nav class="small">
  <a href="/">review queue</a><a href="/mail">mail</a><a href="/accounts">accounts</a>
  <a href="/agents" data-sveltekit-reload>agents</a>
  {#if session.accounts.length > 1}
    <label class="switch">
      working in
      <select value={session.current_account?.id} onchange={switchTo}>
        {#each session.accounts as account (account.id)}
          <option value={account.id}>{account.name}{others(account)}</option>
        {/each}
      </select>
    </label>
  {:else if session.current_account}
    <span class="muted switch">
      working in <span class="here">{session.current_account.name}</span>
    </span>
  {/if}
</nav>
{#if error}<div class="banner error">{error}</div>{/if}

{#if paired}
  <aside>
    {#key session.switched}<Queue side current={opened ? Number(opened[1]) : null} />{/key}
  </aside>
{/if}
<!-- A view is drawn fresh for each address and each account; what it read before is in the
     cache, so drawing it again is instant. -->
<main tabindex="-1">
  {#key `${session.switched} ${page.url.pathname}${page.url.search}`}
    {@render children()}
  {/key}
</main>
</div>

<style>
  .switch {
    margin-left: auto;
  }
  .page {
    margin: 0 auto;
    max-width: 62rem;
  }
  .roomy {
    max-width: 120rem;
  }
  .paired {
    max-width: 120rem;
    display: grid;
    grid-template-columns: minmax(22rem, 30rem) minmax(0, 1fr);
    gap: 0 2.5rem;
  }
  .paired nav,
  .paired > :global(.banner) {
    grid-column: 1 / -1;
  }
  aside {
    position: sticky;
    top: 0;
    align-self: start;
    max-height: 100vh;
    overflow: auto;
    padding-right: 0.5rem;
  }
  main:focus {
    outline: none;
  }
</style>
