<script lang="ts">
  // A menu item's words that change while the menu is open (Sync's progress, 2026-12-07).
  import { onMount } from "svelte";

  let {label, live}: {label: string; live?: (set: (text: string) => void) => () => void} = $props();
  // svelte-ignore state_referenced_locally
  let text = $state(label);           // (the first words; live() takes over)
  onMount(() => live?.((t) => (text = t)));
</script>

{text}
