import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { ROTATION_NOTE } from '../src/panes/settings/CredentialsCard';

// The vault key is rotated on the command line only: the card has no key field and names the command.
describe('vault key rotation on the dashboard', () => {
  it('names the command and the compromised flow', () => {
    expect(ROTATION_NOTE).toContain('kompany vault rotate-key');
    expect(ROTATION_NOTE).toContain('kompany vault rotate-key --compromised');
    expect(ROTATION_NOTE).toContain('every Kompany program stopped');
  });

  it('has no key field and never sends a key', () => {
    const card = readFileSync(new URL('../src/panes/settings/CredentialsCard.tsx', import.meta.url), 'utf8');
    const client = readFileSync(new URL('../src/api/client.ts', import.meta.url), 'utf8');
    expect(card).not.toMatch(/New vault key|type="password"[^]*newKey|rotateCredentialKey/);
    expect(client).not.toContain('/credentials/rotate-key');
    expect(client).not.toContain('new_vault_key');
  });
});
