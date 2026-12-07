<script lang="ts">
  // Problems I should know about (2026-12-07: the YouTube Music sign-in lapsed for two weeks and only the Pi's log
  // said so). Shown at the top of Home and every playlist until fixed; kept on the device so it shows at once.
  import { onMount } from "svelte";
  import { api, cached, keep } from "../core/api";

  interface Notice { id: string; title: string; text: string }
  let notices = $state<Notice[]>(cached<Notice[]>("next:notices") ?? []);

  async function load() {
    try {
      notices = await api<Notice[]>("/api/notices");
      keep("next:notices", notices);
    } catch { /* an older server, or offline: keep what's shown */ }
  }

  onMount(() => {
    void load();
    const poll = setInterval(() => { if (!document.hidden) void load(); }, 60000);
    const seen = () => { if (!document.hidden) void load(); };
    document.addEventListener("visibilitychange", seen);
    return () => { clearInterval(poll); document.removeEventListener("visibilitychange", seen); };
  });
</script>

{#each notices as n (n.id)}
  <div class="notice" role="status"><b>{n.title}</b><span>{n.text}</span></div>
{/each}

<style>
  .notice { margin: 0 0 16px; padding: 12px 14px; border-radius: 8px; border-left: 3px solid var(--bad);
    background: color-mix(in srgb, var(--bad) 12%, var(--surface)); font-size: 14px; line-height: 1.4; }
  .notice b { display: block; color: var(--bad); font-weight: 600; margin-bottom: 2px; }
  .notice span { color: var(--fg); }
</style>
