// rei tv broadcast schedule
// Pure functions, no DOM. Every viewer computes the same thing from the clock,
// so the whole world watches the same programme at the same moment.
//
// Adapted from the handoff's lib/schedule.js. The maths, names and signatures are unchanged
// (the handoff's schedule.test.js passes against this file as-is). The only additions are
// defensive guards for bad data: non-array film lists, null films, non-finite times and a
// missing airing return null / 0 instead of throwing. Valid input behaves identically.
//
// A channel is a loop of its films, played back to back, forever, starting at EPOCH.
// Time is measured in seconds since EPOCH ("broadcast seconds").

/**
 * @typedef {{ id: string, title: string, duration: number }} Film   duration in seconds, > 0
 * @typedef {{ id: string, name: string, films: Film[] }} Channel
 * @typedef {{ film: Film, index: number, offset: number, start: number, end: number }} Airing
 *   index: position of the film in channel.films
 *   offset: seconds into the film at time t
 *   start/end: broadcast seconds when this airing began / ends
 */

// Fixed anchor shared by every viewer: 2026-01-01 00:00 in New York (05:00 UTC).
// Do NOT use the viewer's local midnight, or viewers in different time zones see different programmes.
export const EPOCH_MS = Date.UTC(2026, 0, 1, 5, 0, 0);

/** Broadcast seconds for a wall-clock time. */
export function broadcastNow(nowMs = Date.now()) {
  return (nowMs - EPOCH_MS) / 1000;
}

/** Wall-clock ms for a broadcast second (for showing "aired 6:15pm"). */
export function toWallMs(t) {
  return EPOCH_MS + t * 1000;
}

/** Films that can actually air (positive duration). */
export function playable(channel) {
  const films = channel && Array.isArray(channel.films) ? channel.films : [];
  return films.filter((f) => f && Number.isFinite(f.duration) && f.duration > 0);
}

/** Length of one full loop of the channel, in seconds. 0 if nothing can air. */
export function loopLength(channel) {
  return playable(channel).reduce((sum, f) => sum + f.duration, 0);
}

/** What is airing on `channel` at broadcast second `t`. null if the channel is empty. */
export function airingAt(channel, t) {
  if (!Number.isFinite(t)) return null;
  const films = playable(channel);
  const loop = loopLength(channel);
  if (!loop) return null;
  let x = ((t % loop) + loop) % loop;
  const loopStart = t - x;
  let acc = 0;
  for (let i = 0; i < films.length; i++) {
    const f = films[i];
    if (x < f.duration) {
      const start = loopStart + acc;
      return { film: f, index: i, offset: x, start, end: start + f.duration };
    }
    x -= f.duration;
    acc += f.duration;
  }
  // floating point edge: x landed exactly on loop length
  const f = films[0];
  return { film: f, index: 0, offset: 0, start: loopStart + loop, end: loopStart + loop + f.duration };
}

/** The airing that follows `airing` on the same channel. */
export function nextAiring(channel, airing) {
  if (!airing || !Number.isFinite(airing.end)) return null;
  return airingAt(channel, airing.end + 1e-6);
}

/** The next `count` airings starting with the one on now (for listings / "next at"). */
export function upcoming(channel, t, count = 5) {
  const out = [];
  let a = airingAt(channel, t);
  for (let i = 0; a && i < count; i++) {
    out.push(a);
    a = nextAiring(channel, a);
  }
  return out;
}

/**
 * Start (broadcast seconds) of the most recent airing of film `filmId` that began at or before t.
 * null if the film is not on the channel or has never aired (before EPOCH).
 * Used for "watch from the start" on something that already aired.
 */
export function lastAiringStart(channel, filmId, t) {
  if (!Number.isFinite(t)) return null;
  const films = playable(channel);
  const loop = loopLength(channel);
  const i = films.findIndex((f) => f.id === filmId);
  if (!loop || i < 0) return null;
  const before = films.slice(0, i).reduce((s, f) => s + f.duration, 0);
  const loopStart = t - (((t % loop) + loop) % loop);
  let start = loopStart + before;
  if (start > t) start -= loop;
  return start < 0 ? null : start;
}

/** Start of the next airing of `filmId` strictly after t. */
export function nextAiringStart(channel, filmId, t) {
  const last = lastAiringStart(channel, filmId, t);
  const loop = loopLength(channel);
  if (!loop) return null;
  if (last === null) {
    // never aired yet: first airing is at loop offset
    const films = playable(channel);
    const i = films.findIndex((f) => f.id === filmId);
    if (i < 0) return null;
    return films.slice(0, i).reduce((s, f) => s + f.duration, 0);
  }
  return last + loop;
}

/**
 * Player position helper for time-shifted viewing.
 * Given where the viewer is watching (broadcast seconds) and now, how far behind live they are.
 * Returns 0 when within `liveTolerance` seconds of live.
 */
export function behindLive(watchingAt, now, liveTolerance = 2) {
  const d = now - watchingAt;
  if (!Number.isFinite(d)) return 0;
  return d <= liveTolerance ? 0 : d;
}

/** h:mm:ss for the VCR display. */
export function timecode(sec) {
  const s = Math.max(0, Math.floor(Number.isFinite(sec) ? sec : 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor(s / 60) % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}
