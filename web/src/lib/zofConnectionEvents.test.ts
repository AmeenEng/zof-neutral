import { expect, it, vi } from "vitest";
import { notifyZofConnectionChanged, subscribeZofConnectionChanged } from "./zofConnectionEvents";

it("invalidates the current window and a subscribing tab using an empty storage marker", () => {
  const removed = vi.spyOn(Storage.prototype, "removeItem");
  const privateAnswer = vi.fn();
  const unsubscribe = subscribeZofConnectionChanged(privateAnswer);
  try {
    notifyZofConnectionChanged();
    const [key] = removed.mock.calls[0];
    expect(privateAnswer).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem(key)).toBeNull();
    const tabNotification = new StorageEvent("storage", { key, oldValue: "1", newValue: null });
    window.dispatchEvent(tabNotification);
    expect(privateAnswer).toHaveBeenCalledTimes(2);
    unsubscribe();
    window.dispatchEvent(tabNotification);
    expect(privateAnswer).toHaveBeenCalledTimes(2);
  } finally {
    unsubscribe();
    removed.mockRestore();
  }
});
