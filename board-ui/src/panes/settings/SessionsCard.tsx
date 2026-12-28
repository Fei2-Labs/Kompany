// End every dashboard login session at once (all browsers and the desktop
// app); everybody logs in again with the token.

import { useState } from 'react';

export function SessionsCard() {
  const [result, setResult] = useState<{ ok: boolean; detail: string } | null>(null);
  const endAll = async () => {
    try {
      const r = await fetch('/dashboard/logout-everywhere', { method: 'POST' });
      setResult(r.ok ? { ok: true, detail: 'All sessions ended. Log in again.' } : { ok: false, detail: `Failed (${r.status})` });
      if (r.ok) window.location.assign('/dashboard/login');
    } catch (e) {
      setResult({ ok: false, detail: e instanceof Error ? e.message : 'Failed' });
    }
  };
  return (
    <section className="settings__card">
      <header className="settings__card-head"><h2 className="settings__card-title">Login sessions</h2></header>
      <p className="settings__hint">Ends every logged-in browser and desktop app, this one too.</p>
      <button type="button" className="btn" onClick={() => void endAll()}>Log out everywhere</button>
      {result && <span className={'settings__result ' + (result.ok ? 'settings__result--ok' : 'settings__result--err')}>{result.detail}</span>}
    </section>
  );
}
