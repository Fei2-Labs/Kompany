// Settings pane. Cards are grouped into sections and only the selected
// section renders, so the page is a short list instead of one long scroll.
// Each card still loads on its own (own useAsync + save handler), so a slow
// or failing card never blocks the others. The section lives in the URL
// (`/settings?section=ai`) so it survives reload and can be linked.

import { useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { ModelCard } from './settings/ModelCard';
import { StartPageCard } from './settings/StartPageCard';
import { AppearanceCard } from './settings/AppearanceCard';
import { UpdateCard } from './settings/UpdateCard';
import { ModelSourceCard } from './settings/ModelSourceCard';
import { ResendCard } from './settings/ResendCard';
import { EmailSmtpCard } from './settings/EmailSmtpCard';
import { TelegramCard } from './settings/TelegramCard';
import { BrowserCard } from './settings/BrowserCard';
import { FounderProfileCard } from './settings/FounderProfileCard';
import { FounderRulesCard } from './settings/FounderRulesCard';
import { IntegrationsCard } from './settings/IntegrationsCard';
import { CredentialsCard } from './settings/CredentialsCard';
import { WorkspacesCard } from './settings/WorkspacesCard';
import { SessionsCard } from './settings/SessionsCard';
import {
  SETTINGS_SECTIONS,
  resolveSettingsSection,
  type SettingsSectionId,
} from './settings/sections';

function AiSection() {
  // ModelCard re-reads the connection after ModelSourceCard saves one, so
  // the two cards share this revision and must stay in the same section.
  const [connectionRevision, setConnectionRevision] = useState(0);
  return (
    <>
      <ModelCard key={connectionRevision} />
      <ModelSourceCard onConnectionSaved={() => setConnectionRevision((value) => value + 1)} />
    </>
  );
}

function SectionCards({ section }: { section: SettingsSectionId }) {
  switch (section) {
    case 'ai':
      return <AiSection />;
    case 'messaging':
      return (
        <>
          <ResendCard />
          <EmailSmtpCard />
          <TelegramCard />
        </>
      );
    case 'founder':
      return (
        <>
          <FounderProfileCard />
          <FounderRulesCard />
        </>
      );
    case 'connections':
      return (
        <>
          <IntegrationsCard />
          <CredentialsCard />
          <BrowserCard />
        </>
      );
    default:
      return (
        <>
          <StartPageCard />
          <AppearanceCard />
          <UpdateCard />
          <WorkspacesCard />
          <SessionsCard />
        </>
      );
  }
}

export function Settings() {
  const location = useLocation();
  const active = resolveSettingsSection(location.search, location.hash);
  const activeSection = SETTINGS_SECTIONS.find((section) => section.id === active)!;

  return (
    <section className="pane">
      <header className="pane__header">
        <h1 className="pane__title">Settings</h1>
        <p className="pane__subtitle">
          Model, integrations, founder profile + rules — verified before
          anything hits the vault or the live engine.
        </p>
      </header>

      <div className="settings-layout">
        <nav className="settings-nav" aria-label="Settings sections">
          {SETTINGS_SECTIONS.map((section) => (
            <Link
              key={section.id}
              to={`/settings?section=${section.id}`}
              replace
              className={
                'settings-nav__item' +
                (section.id === active ? ' settings-nav__item--active' : '')
              }
              aria-current={section.id === active ? 'page' : undefined}
            >
              <span className="settings-nav__label">{section.label}</span>
              <span className="settings-nav__summary">{section.summary}</span>
            </Link>
          ))}
        </nav>

        <div className="settings" role="region" aria-label={`${activeSection.label} settings`}>
          <SectionCards section={active} />
        </div>
      </div>
    </section>
  );
}
