/**
 * Whether a person sees skipped steps in request traces: off until they switch it on.
 * Read from their preferences once per page, saved with the preferences API, and
 * forgotten when who is signed in may change (``onAccessCleared``).
 */
import { useCallback, useEffect, useState } from "react";

import { preferences } from "~/api/preferences";
import { onAccessCleared } from "~/lib/adminConstants";

let cache: boolean | null = null;
let loading: Promise<boolean> | null = null;
/** Counts the resets: a read that started before one is not kept for the next person. */
let generation = 0;

function load(): Promise<boolean> {
  if (cache !== null) return Promise.resolve(cache);
  const started = generation;
  loading ??= preferences
    .get()
    .then((res) => {
      const stored = res.preferences.trace?.show_skipped === true;
      if (started !== generation) return stored;
      // A choice made while this was on its way wins over what was stored.
      cache ??= stored;
      return cache;
    })
    .catch(() => {
      // Not saved yet, or not reachable: hidden; the next change still saves.
      if (started !== generation) return false;
      cache ??= false;
      return cache;
    })
    .finally(() => {
      if (started === generation) loading = null;
    });
  return loading;
}

/** Forget what was read: at sign-out and the like, and in tests. */
export function resetTraceShowSkippedCache(): void {
  generation += 1;
  cache = null;
  loading = null;
}

onAccessCleared(resetTraceShowSkippedCache);

export function useTraceShowSkipped(): [boolean, (show: boolean) => void] {
  const [show, setShow] = useState<boolean>(cache ?? false);

  useEffect(() => {
    let alive = true;
    void load().then((value) => {
      if (alive) setShow(value);
    });
    return () => {
      alive = false;
    };
  }, []);

  const choose = useCallback((next: boolean) => {
    cache = next;
    setShow(next);
    void preferences.update({ trace: { show_skipped: next } }).catch(() => undefined);
  }, []);

  return [show, choose];
}
