type Visibility = Pick<Document, "hidden" | "addEventListener" | "removeEventListener">;

export function startPreparationPolling(
  refresh: (signal: AbortSignal) => Promise<void>,
  active: boolean,
  visibility: Visibility = document,
) {
  let disposed = false;
  let pending = false;
  let controller: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout>;
  async function poll() {
    if (disposed || pending || visibility.hidden) return;
    pending = true;
    const current = new AbortController();
    controller = current;
    let delay = 5000;
    try {
      await refresh(current.signal);
    } catch {
      delay = 10000;
    } finally {
      if (controller === current) {
        pending = false;
        controller = null;
        if (!disposed && !visibility.hidden && active) timer = setTimeout(() => void poll(), delay);
      }
    }
  }
  function wake() {
    clearTimeout(timer);
    if (!visibility.hidden) {
      void poll();
    } else {
      controller?.abort();
      controller = null;
      pending = false;
    }
  }
  const focus = () => {
    if (!visibility.hidden) wake();
  };
  visibility.addEventListener("visibilitychange", wake);
  if (typeof window !== "undefined") window.addEventListener("focus", focus);
  void poll();
  return () => {
    disposed = true;
    clearTimeout(timer);
    controller?.abort();
    visibility.removeEventListener("visibilitychange", wake);
    if (typeof window !== "undefined") window.removeEventListener("focus", focus);
  };
}
