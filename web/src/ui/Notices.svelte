<script lang="ts">
  // Problems I should know about (2026-12-07: the YouTube Music sign-in lapsed for two weeks and only the Pi's log
  // said so). Shown at the top of Home and every playlist until fixed; kept on the device so it shows at once.
  // Tapping "YouTube cookies expired" uploads a new cookies file (thread #79); the PC collects it from the Pi.
  import { onMount } from "svelte";
  import { api, cached, keep } from "../core/api";

  interface Notice { id: string; title: string; text: string; upload?: boolean }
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

  let dlg: HTMLDialogElement | undefined = $state();
  let file: File | null = $state(null);
  let error = $state("");
  let sending = $state(false);

  function open() {
    file = null;
    error = "";
    dlg?.showModal();
  }

  async function send(e: SubmitEvent) {
    e.preventDefault();
    if (!file || sending) return;
    sending = true;
    error = "";
    try {
      await api("/api/youtube-cookies", { text: await file.text() });
      dlg?.close();
      void load();
    } catch (err) {
      error = err instanceof Error ? err.message : "Couldn't send it";
    } finally {
      sending = false;
    }
  }
</script>

{#each notices as n (n.id)}
  {#if n.upload}
    <button class="notice" type="button" title={n.text} onclick={open}><i></i>{n.title}</button>
  {:else}
    <div class="notice" role="status" title={n.text}><i></i>{n.title}</div>
  {/if}
{/each}

<dialog bind:this={dlg} class="cookies">
  <h3>YouTube sign-in</h3>
  <form onsubmit={send}>
    <ol>
      <li>In a private window, sign in at music.youtube.com.</li>
      <li>Export youtube.com's cookies (cookies.txt extension), then close the window.</li>
      <li>Choose the file below.</li>
    </ol>
    <input type="file" accept=".txt,text/plain" onchange={(e) => { file = e.currentTarget.files?.[0] ?? null; error = ""; }}>
    {#if error}<p class="err">{error}</p>{/if}
    <div class="row">
      <button type="button" class="btn" onclick={() => dlg?.close()}>Cancel</button>
      <button class="btn primary" disabled={!file || sending}>{sending ? "Sending…" : "Send"}</button>
    </div>
  </form>
</dialog>

<style>
  .notice { display: flex; align-items: center; gap: 7px; margin: 0 0 10px; font-size: 12px; color: var(--muted); }
  button.notice { background: none; border: 0; padding: 0; font: inherit; font-size: 12px; cursor: pointer; }
  .notice i { width: 6px; height: 6px; border-radius: 50%; background: var(--bad); flex: none; }
  .cookies { width: min(420px, calc(100vw - 32px)); }
  .cookies ol { margin: 0; padding-left: 20px; display: grid; gap: 6px; font-size: 14px; line-height: 1.4; }
  .cookies input[type="file"] { font-size: 14px; }
  .err { margin: 0; font-size: 13px; color: var(--bad); }
</style>
