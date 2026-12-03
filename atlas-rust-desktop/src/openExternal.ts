// Opens an http(s) address in the person's default browser. A Tauri WebView drops window.open(), so the
// opener plugin does the work; window.open stays as the fallback for a plain browser tab (tests, dev server).
export async function openExternal(url: string): Promise<void> {
  if (!/^https?:\/\//i.test(url.trim())) throw new Error('Only http and https addresses can be opened.');
  try {
    const mod = await import('@tauri-apps/plugin-opener');
    await mod.openUrl(url.trim());
  } catch {
    window.open(url.trim(), '_blank', 'noopener,noreferrer');
  }
}
