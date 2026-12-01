<script>
  import Queue from "#lib/Queue.svelte";
  import { screen } from "#lib/screen.svelte.js";
</script>

<svelte:head><title>review queue — mailmind</title></svelte:head>

<!-- Wide, the queue is already beside this, drawn by the layout. -->
{#if screen.wide}
  <p class="muted">Pick a bundle on the left, or press j to open the first one.</p>
{:else}
  <Queue />
{/if}
