import { useEffect, useState } from 'react';
import { getStatus } from '../api/client';

/** Shown while the running engine has restored a backup and waits for a restart. */
export function RestartBanner() {
  const [needed, setNeeded] = useState(false);
  useEffect(() => {
    let alive = true;
    const check = () => {
      getStatus()
        .then((s) => alive && setNeeded(Boolean(s.restart_required)))
        .catch(() => undefined);
    };
    check();
    const timer = window.setInterval(check, 30000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, []);
  if (!needed) return null;
  return (
    <div role="alert" className="restart-banner">
      A backup was restored. Restart Kompany (the engine or the app) now: until then nothing can be
      approved, no protected setting can be changed and nothing is sent.
    </div>
  );
}
