import { renderToStaticMarkup } from 'react-dom/server';
import { createElement } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { Settings } from '../src/panes/Settings';
import {
  SETTINGS_SECTIONS,
  integrationAnchor,
  resolveSettingsSection,
} from '../src/panes/settings/sections';

vi.mock('../src/panes/useAsync', () => ({
  useAsync: () => ({ state: 'loading', data: null, error: null, reload: vi.fn() }),
}));

// The tests run without a DOM; the real hook reads `document`.
vi.mock('../src/studio/useSkin', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/studio/useSkin')>()),
  useSkin: () => ({ skin: 'default', setSkin: vi.fn() }),
}));

function render(url: string): string {
  return renderToStaticMarkup(
    createElement(MemoryRouter, { initialEntries: [url] }, createElement(Settings)),
  );
}

function cardTitles(html: string): string[] {
  return [...html.matchAll(/settings__card-title[^>]*>([^<]+)</g)].map((m) => m[1] ?? '');
}

describe('settings sections', () => {
  it('resolves the section from the URL', () => {
    expect(resolveSettingsSection('', '')).toBe('general');
    expect(resolveSettingsSection('?section=ai', '')).toBe('ai');
    expect(resolveSettingsSection('?section=nope', '')).toBe('general');
  });

  it('sends an integration anchor to Connections', () => {
    expect(resolveSettingsSection('', `#${integrationAnchor('github')}`)).toBe('connections');
    expect(resolveSettingsSection('?section=ai', '#integration-github')).toBe('connections');
  });

  it('renders only the selected section', () => {
    const general = cardTitles(render('/settings'));
    expect(general).toContain('Start page');
    expect(general).not.toContain('Telegram');
    expect(general).not.toContain('Integrations');

    const messaging = cardTitles(render('/settings?section=messaging'));
    expect(messaging).toContain('Telegram');
    expect(messaging).not.toContain('Start page');
  });

  it('keeps every card reachable and in exactly one section', () => {
    const all = SETTINGS_SECTIONS.flatMap((s) => cardTitles(render(`/settings?section=${s.id}`)));
    expect(all).toHaveLength(15);
    expect(new Set(all).size).toBe(15);
    expect(all).toContain('Login sessions');
  });

  it('marks the active section for assistive tech', () => {
    const html = render('/settings?section=founder');
    expect(html.match(/aria-current="page"/g)).toHaveLength(1);
    expect(html).toMatch(/aria-current="page"[^>]*>\s*<span[^>]*>Founder</);
  });

  it('opens Connections for the Needs You integration link', () => {
    expect(cardTitles(render('/settings#integration-github'))).toContain('Integrations');
  });
});
