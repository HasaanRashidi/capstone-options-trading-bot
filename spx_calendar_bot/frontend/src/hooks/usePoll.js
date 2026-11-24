import { useCallback, useEffect, useRef, useState } from "react";

/**
 * Calls `fetcher` now and then every `intervalMs` while the component is mounted
 * (paused while the browser tab is hidden). Returns { data, error, reload }.
 */
export default function usePoll(fetcher, intervalMs = 2000, deps = []) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const alive = useRef(true);

  const reload = useCallback(async () => {
    try {
      const d = await fetcher();
      if (alive.current) {
        setData(d);
        setError(null);
      }
    } catch (e) {
      if (alive.current) setError(e.message);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useEffect(() => {
    alive.current = true;
    reload();
    const id = setInterval(() => {
      if (!document.hidden) reload();
    }, intervalMs);
    return () => {
      alive.current = false;
      clearInterval(id);
    };
  }, [reload, intervalMs]);

  return { data, error, reload };
}
