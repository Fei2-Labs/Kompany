// Settings section model. The pane shows one section at a time so the
// founder picks a topic instead of scrolling through every card.

export type SettingsSectionId = 'general' | 'ai' | 'messaging' | 'founder' | 'connections';

export interface SettingsSection {
  id: SettingsSectionId;
  label: string;
  /** What lives in the section, shown under the label in the section list. */
  summary: string;
}

export const SETTINGS_SECTIONS: SettingsSection[] = [
  { id: 'general', label: 'General', summary: 'Start page, appearance, updates, workspaces' },
  { id: 'ai', label: 'AI model', summary: 'Model and where it runs' },
  { id: 'messaging', label: 'Messaging', summary: 'Email and Telegram' },
  { id: 'founder', label: 'Founder', summary: 'Profile and rules' },
  { id: 'connections', label: 'Connections', summary: 'Integrations, credentials, browser' },
];

export const DEFAULT_SETTINGS_SECTION: SettingsSectionId = 'general';

/** Anchor prefix used by deep links such as `/settings#integration-github`. */
export const INTEGRATION_ANCHOR_PREFIX = 'integration-';

export function integrationAnchor(integrationId: string): string {
  return `${INTEGRATION_ANCHOR_PREFIX}${integrationId}`;
}

/**
 * Pick the section for a location. `?section=` wins when it names a real
 * section. An integration anchor always lands on Connections, because that
 * is the only place the integration row exists.
 */
export function resolveSettingsSection(search: string, hash: string): SettingsSectionId {
  if (hash.replace(/^#/, '').startsWith(INTEGRATION_ANCHOR_PREFIX)) return 'connections';
  const wanted = new URLSearchParams(search).get('section');
  const match = SETTINGS_SECTIONS.find((section) => section.id === wanted);
  return match ? match.id : DEFAULT_SETTINGS_SECTION;
}
