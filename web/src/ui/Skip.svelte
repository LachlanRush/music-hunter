<script lang="ts">
  // Back / forward 10 s while a DJ set plays, like a podcast player (thread #91).
  import { player } from "../app";
  import { SKIP_S } from "../core/player";
  import { REPLAY } from "./icons";

  let { dir }: { dir: -1 | 1 } = $props();
</script>

<button class="round skip" aria-label={dir < 0 ? `Back ${SKIP_S} seconds` : `Forward ${SKIP_S} seconds`}
        onclick={() => player.skipBy(dir * SKIP_S)}>
  <svg viewBox="0 0 24 24">
    <path d={REPLAY} transform={dir > 0 ? "translate(24 0) scale(-1 1)" : undefined}/>
    <text x="12" y="16.2" text-anchor="middle">{SKIP_S}</text>
  </svg>
</button>

<style>
  .skip svg { width: 24px; height: 24px; }
  text { font: 700 6.4px/1 var(--font, sans-serif); fill: currentColor; }
</style>
