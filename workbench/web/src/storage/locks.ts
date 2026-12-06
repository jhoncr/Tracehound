/**
 * Cross-tab Web Locks helper (`navigator.locks`) with an in-process
 * per-key FIFO mutex fallback for environments without Web Locks (e.g. jsdom).
 */

const inProcessQueues = new Map<string, Promise<unknown>>();

export async function withStorageLock<T>(lockName: string, task: () => Promise<T>): Promise<T> {
  const nav = typeof navigator !== "undefined" ? navigator : undefined;
  if (nav?.locks && typeof nav.locks.request === "function") {
    return nav.locks.request(lockName, async () => task());
  }

  // In-process serialized promise queue fallback
  const previous = inProcessQueues.get(lockName) ?? Promise.resolve();
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const tail = previous.then(() => gate);
  inProcessQueues.set(lockName, tail);

  await previous;
  try {
    return await task();
  } finally {
    release();
    if (inProcessQueues.get(lockName) === tail) {
      inProcessQueues.delete(lockName);
    }
  }
}
