<script lang="ts">
  // A short note ("Added to queue: …"), above the player bar; over the full view, above the song's title
  // (it was hidden behind it, #155).
  import { fullView, toastText } from "./overlay";
</script>

<div class="toast" class:show={!!$toastText} class:full={$fullView} role="status">{$toastText?.text ?? ""}</div>

<style>
  .toast { position: fixed; left: 50%; bottom: 120px; transform: translate(-50%, 20px); z-index: 45; opacity: 0;
    background: var(--fg); color: #111; font: 600 13px var(--body); padding: 8px 14px; border-radius: 999px;
    pointer-events: none; transition: opacity .2s, transform .2s; max-width: calc(100vw - 32px); white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; }
  .toast.full { bottom: 250px; }
  .toast.show { opacity: 1; transform: translate(-50%, 0); }
</style>
