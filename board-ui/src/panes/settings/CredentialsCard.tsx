// Credentials vault card — raw vault entries (values stay encrypted, never
// shown). Update writes a new value; delete removes the entry (the
// integration using it shows as not connected). The vault key is rotated
// on the command line only; this card shows the command (ROTATION_NOTE).

import { useCallback, useState } from 'react';
import {
  deleteCredential,
  getCredentials,
  setCredential,
  type CredentialEntry,
} from '../../api/client';
import { useAsync } from '../useAsync';

const credentialsLoader = (signal?: AbortSignal) => getCredentials(signal);

function CredentialRow({
  entry,
  onChanged,
}: {
  entry: CredentialEntry;
  onChanged: () => void;
}) {
  const [value, setValue] = useState('');
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; detail: string } | null>(null);

  const onUpdate = useCallback(async () => {
    const trimmed = value.trim();
    if (!trimmed) {
      setResult({ ok: false, detail: 'type a new value first' });
      return;
    }
    setBusy(true);
    setResult(null);
    try {
      await setCredential(entry.name, trimmed);
      setResult({ ok: true, detail: `${entry.name} updated` });
      setValue('');
      onChanged();
    } catch (err) {
      setResult({
        ok: false,
        detail: err instanceof Error ? err.message : 'update failed',
      });
    } finally {
      setBusy(false);
    }
  }, [value, entry.name, onChanged]);

  const onDelete = useCallback(async () => {
    if (!confirming) {
      setConfirming(true);
      return;
    }
    setBusy(true);
    setResult(null);
    try {
      await deleteCredential(entry.name);
      setResult({ ok: true, detail: `${entry.name} deleted` });
      onChanged();
    } catch (err) {
      setResult({
        ok: false,
        detail: err instanceof Error ? err.message : 'delete failed',
      });
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  }, [confirming, entry.name, onChanged]);

  return (
    <div className="settings__row">
      <div className="settings__row-label" title={entry.updated_at ? `updated ${entry.updated_at}` : ''}>
        {entry.name}
      </div>
      <input
        className="settings__input settings__row-input"
        type="password"
        placeholder="•••••• — type to replace"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        autoComplete="off"
      />
      <div className="settings__row-actions">
        <button className="btn btn--primary btn--sm" onClick={onUpdate} disabled={busy}>
          Update
        </button>
        <button className="btn btn--ghost btn--sm" onClick={onDelete} disabled={busy}>
          {confirming ? 'Confirm' : '×'}
        </button>
        {result && (
          <span
            className={
              'settings__result ' +
              (result.ok ? 'settings__result--ok' : 'settings__result--err')
            }
          >
            {result.ok ? '✓ ' : '✗ '}
            {result.detail}
          </span>
        )}
      </div>
    </div>
  );
}

/** The vault key is rotated only on the command line (kompany vault rotate-key); same text as the server's. */
export const ROTATION_NOTE =
  'The vault key is rotated only on the command line, with every Kompany program stopped: ' +
  'kompany vault rotate-key (after a leak: kompany vault rotate-key --compromised).';

export function CredentialsCard() {
  const creds = useAsync<CredentialEntry[]>(credentialsLoader);
  return (
    <section className="settings__card">
      <header className="settings__card-head">
        <h2 className="settings__card-title">Credentials</h2>
      </header>
      <p className="settings__hint">
        Raw vault entries (values stay encrypted — never shown). Update
        writes a new value; delete removes the entry (the integration using
        it shows as not connected).
      </p>

      {creds.state === 'loading' ? (
        <p className="settings__meta">loading…</p>
      ) : creds.state === 'error' ? (
        <p className="settings__meta">{creds.error ?? 'credentials unavailable'}</p>
      ) : !creds.data?.length ? (
        <p className="settings__meta">vault is empty</p>
      ) : (
        <div>
          {creds.data.map((entry) => (
            <CredentialRow key={entry.name} entry={entry} onChanged={() => creds.reload()} />
          ))}
        </div>
      )}

      <p className="settings__meta" data-testid="rotation-note">
        {ROTATION_NOTE}
      </p>
    </section>
  );
}
