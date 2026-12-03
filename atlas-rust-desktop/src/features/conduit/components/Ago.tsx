import { useEffect, useState } from 'react';
import { timeAgo } from '../utils/timeAgo';

/** "5m ago", kept current while it is on screen. Hover shows the full local date and time. */
export function Ago({ when, className }: { when: number | string; className?: string }) {
  const [, setTick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => setTick((n) => n + 1), 10000);
    return () => window.clearInterval(timer);
  }, []);
  const text = timeAgo(when);
  if (!text) return null;
  const at = new Date(when);
  return (
    // Off: an age that ticks inside a live feed must not be read out again by a screen reader.
    <time className={className} dateTime={at.toISOString()} title={at.toLocaleString()} aria-live="off">
      {text}
    </time>
  );
}
