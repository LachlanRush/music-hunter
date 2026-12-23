// DJ sets (SPEC.md §20.11): a playlist with the set on top. While the set's own file plays, the song (or songs)
// playing at that moment are lit and the rest greyed; near a change the outgoing song stays lit until `overlap`
// seconds after the next one starts, so both show while they're mixed.
import type { Playlist, SetLine, Track } from "./api";

/** The set's own audio as a song the player can play (its own tempo, no EQ), or null until it's downloaded. */
export function setTrack(p: Playlist): Track | null {
  const s = p.set;
  if (!s || !s.track_id) return null;
  return {
    id: s.track_id, artist: s.channel ?? "", title: s.title ?? p.name, duration_s: s.duration_s, gain_db: s.gain_db,
    bpm: null, bpm_shown: null, stars: null, status: "member", audio: s.audio ?? `/audio/${s.track_id}`, art: p.image, rate: 1,
    tempo_note: "", starred_at: null, added_at: null, position: null, bpm_override: null, eq: null, copy: null,
  };
}

/** The line playing `t` seconds into the set: the latest start at or before it (null before the first). */
export function currentLine(lines: SetLine[], t: number): SetLine | null {
  let best: SetLine | null = null;
  for (const l of lines) {
    if (l.start_s == null || l.start_s > t) continue;
    if (!best || l.start_s > best.start_s!) best = l;
  }
  return best;
}

/** The lines lit at `t`: the current one and any sharing its start ("w/"), plus the one before while within
 *  `overlap` seconds of the change. */
export function litLines(lines: SetLine[], t: number, overlap: number): Set<number> {
  const cur = currentLine(lines, t);
  const out = new Set<number>();
  if (!cur) return out;
  const at = cur.start_s!;
  let before: number | null = null;
  for (const l of lines) {
    if (l.start_s == null) continue;
    if (l.start_s === at) out.add(l.position);
    else if (l.start_s < at && (before == null || l.start_s > before)) before = l.start_s;
  }
  if (before != null && t < at + overlap) for (const l of lines) if (l.start_s === before) out.add(l.position);
  return out;
}

/** 4:05, 1:02:03 */
export function clock(secs: number): string {
  const s = Math.max(0, Math.floor(secs)), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}
