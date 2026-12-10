// This signal only invalidates private displays. No account or credential is shared.
const changed = "zof-workspace-connection-changed";

export function notifyZofConnectionChanged(): void {
  window.dispatchEvent(new Event(changed));
  try {
    window.localStorage.setItem(changed, "1");
    window.localStorage.removeItem(changed);
  } catch {
    // Storage can be disabled. Subscribers in this window still received the event.
  }
}

export function subscribeZofConnectionChanged(callback: () => void): () => void {
  const onStorage = (event: StorageEvent) => {
    if (event.key === changed && event.newValue === null) callback();
  };
  window.addEventListener(changed, callback);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(changed, callback);
    window.removeEventListener("storage", onStorage);
  };
}
