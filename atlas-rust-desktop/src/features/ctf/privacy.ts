import { useCallback, useEffect, useState } from 'react';

// The CTF profile handle and display name come from the Google sign-in, so they can be
// the user's real name. Hide them on screen by default; the user can show them with one click.
const KEY = 'atlas-ctf-hide-name';
const EVENT = 'atlas-ctf-hide-name-change';

function read(): boolean {
  try {
    return localStorage.getItem(KEY) !== '0';
  } catch {
    return true;
  }
}

export function useHideName(): [boolean, () => void] {
  const [hidden, setHidden] = useState(read);
  useEffect(() => {
    const sync = () => setHidden(read());
    window.addEventListener(EVENT, sync);
    return () => window.removeEventListener(EVENT, sync);
  }, []);
  const toggle = useCallback(() => {
    const next = !read();
    try {
      localStorage.setItem(KEY, next ? '1' : '0');
    } catch {
      /* private mode: keep it for this page only */
    }
    setHidden(next);
    window.dispatchEvent(new Event(EVENT));
  }, []);
  return [hidden, toggle];
}

/** The text to show for a handle. Only the signed-in user's own name is hidden. */
export function shownHandle(handle: string, isSelf: boolean, hidden: boolean): string {
  return isSelf && hidden ? 'you' : handle;
}
