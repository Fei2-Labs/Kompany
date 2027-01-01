import { useCallback, useEffect, useState } from 'react';
import { Route, Routes, useMatch } from 'react-router-dom';
import { Sidebar } from './components/Sidebar';
import { RestartBanner } from './components/RestartBanner';
import { MobileBar, MobileDrawer, MobileTabs } from './components/MobileShell';
import { CommandPalette } from './components/CommandPalette';
import { Placeholder } from './panes/Placeholder';
import { Board } from './panes/Board';
import { Studio } from './studio/Studio';
import { Agents } from './panes/Agents';
import { Usage } from './panes/Usage';
import { Projects } from './panes/Projects';
import { Autopilot } from './panes/Autopilot';
import { Reports } from './panes/Reports';
import { Runtimes } from './panes/Runtimes';
import { Live } from './panes/Live';
import { Settings } from './panes/Settings';
import { TalkToCeo } from './channel/TalkToCeo';
import { NeedsYou } from './panes/NeedsYou';
import { CommandBar } from './channel/CommandBar';
import { ActivityTimeline } from './timeline/ActivityTimeline';
import { useChannel } from './channel/useChannel';

export function App() {
  const inConversation = useMatch('/talk');
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  // A monotonically-bumped signal the palette / nav uses to focus the CEO input.
  const [ceoFocus, setCeoFocus] = useState(0);

  // One shared CEO channel across the command bar + Talk-to-CEO pane so a thread
  // started in the bar continues in the pane and vice-versa.
  const channel = useChannel();

  const openPalette = useCallback(() => setPaletteOpen(true), []);
  const closePalette = useCallback(() => setPaletteOpen(false), []);
  const openMenu = useCallback(() => setMenuOpen(true), []);
  const closeMenu = useCallback(() => setMenuOpen(false), []);
  const focusCeo = useCallback(() => setCeoFocus((n) => n + 1), []);

  // Global ⌘K / Ctrl+K toggle.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  return (
    <div className="layout layout--rail">
      <MobileBar onOpenPalette={openPalette} onOpenMenu={openMenu} />
      <Sidebar onOpenPalette={openPalette} />
      <main className="content">
        <RestartBanner />
        <Routes>
          <Route path="/" element={<Studio channel={channel} />} />
          <Route path="/board" element={<Board />} />
          <Route
            path="/talk"
            element={<TalkToCeo channel={channel} focusSignal={ceoFocus} />}
          />
          <Route path="/needs-you" element={<NeedsYou channel={channel} />} />
          <Route path="/activity" element={<ActivityTimeline variant="pane" />} />
          <Route path="/projects" element={<Projects />} />
          <Route path="/autopilot" element={<Autopilot />} />
          <Route path="/reports" element={<Reports />} />
          <Route path="/agents" element={<Agents />} />
          <Route path="/usage" element={<Usage />} />
          <Route path="/runtimes" element={<Runtimes />} />
          <Route path="/live" element={<Live />} />
          <Route path="/settings" element={<Settings />} />
          <Route
            path="*"
            element={<Placeholder title="Not found" hint="This pane does not exist." />}
          />
        </Routes>
      </main>
      <ActivityTimeline variant="rail" />
      {!inConversation && <CommandBar channel={channel} focusSignal={ceoFocus} />}
      <MobileTabs onOpenMenu={openMenu} />
      <MobileDrawer open={menuOpen} onClose={closeMenu} />
      <CommandPalette
        open={paletteOpen}
        onClose={closePalette}
        onSendToCeo={focusCeo}
      />
    </div>
  );
}
