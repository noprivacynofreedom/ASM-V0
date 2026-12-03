/** How long ago something happened, from epoch ms or an ISO time. Empty for no time or an unreadable one. */
export function timeAgo(when: number | string | null | undefined, now: number = Date.now()): string {
  const ts = typeof when === 'string' ? Date.parse(when) : when;
  // A time past what a Date can hold would make the caller's toISOString throw.
  if (!ts || Number.isNaN(new Date(ts).getTime())) return '';
  const s = Math.max(0, Math.floor((now - ts) / 1000));
  return s < 60 ? `${s}s ago` : s < 3600 ? `${Math.floor(s / 60)}m ago` : s < 86400 ? `${Math.floor(s / 3600)}h ago` : `${Math.floor(s / 86400)}d ago`;
}
