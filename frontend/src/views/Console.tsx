import { lazy, Suspense, useEffect } from 'react';
import { copy } from '../copy';
import { ErrorBoundary } from '../components/ErrorBoundary';
import { Skeleton } from '../components/ui';
import { Icon } from '../components/Icon';
import { Crumbs } from '../components/Crumbs';
import { Containment } from '../components/Containment';
import { HistoryFeed } from '../components/History';
import { Inspector } from '../components/Inspector';
import { MindMap } from '../components/MindMap';
import { ScenarioControls } from '../components/Scenario';
import { Timeline } from '../components/Timeline';
import { GraphCanvas } from '../graph/GraphCanvas';
import { graphBus } from '../graph/bus';
import { useStore, visibleGraph, type Tab } from '../state/store';
import { isTourSeen, startTour } from '../tour/tour';

const PromptDiff = lazy(() => import('../components/PromptDiff').then((m) => ({ default: m.PromptDiff })));
const Ledger = lazy(() => import('../components/Ledger').then((m) => ({ default: m.Ledger })));
const Insights = lazy(() => import('../components/Insights').then((m) => ({ default: m.Insights })));

function MindTab() {
  const g = useStore((s) => visibleGraph(s));
  const tenant = useStore((s) => s.tenant);
  const selected = useStore((s) => s.selectedId);
  const set = useStore((s) => s.set);
  const n = Object.values(g.nodes);
  return (
    <div className="mind-tab">
      <MindMap
        nodes={n}
        edges={Object.values(g.edges)}
        tenant={tenant}
        selected={selected}
        compact
        onPick={(id) => {
          set({ selectedId: id, tab: 'graph' });
          graphBus.focus.emit(id);
        }}
      />
    </div>
  );
}

const TABS: Tab[] = ['graph', 'mindmap', 'diff', 'ledger', 'insights'];
const TAB_ICON: Record<Tab, string> = { graph: 'graph', mindmap: 'map', diff: 'doc', ledger: 'bolt', insights: 'chart' };

export function Console({ visible }: { visible: boolean }) {
  const story = useStore((s) => s.story);
  const tab = useStore((s) => s.tab);
  const presentation = useStore((s) => s.presentation);
  const set = useStore((s) => s.set);
  const reportRoot = useStore((s) => s.reportRoot);

  useEffect(() => {
    // The tour walks through the guided story, so it opens by itself only there (a fresh install has nothing to point at yet; the
    // header still offers it). It never opens under automation, and Escape, Skip or the close button always end it for good.
    if (!visible || !story) return;
    if (isTourSeen() || (typeof navigator !== 'undefined' && navigator.webdriver)) return;
    const timer = setTimeout(() => {
      startTour();
    }, 500);
    return () => clearTimeout(timer);
  }, [visible, story]);

  return (
    <div className={`console${presentation ? ' presenting' : ''}`}>
      {!presentation && (
        <aside className="col left" aria-label="Scenario and history">
          {story && <ScenarioControls />}
          <HistoryFeed />
        </aside>
      )}
      <main className="col center">
        <h1 className="sr-only">Quorum console</h1>
        <div className="center-head">
          <div className="seg" role="tablist">
            {TABS.map((t) => (
              <button key={t} role="tab" aria-selected={tab === t} className={`seg-btn${tab === t ? ' on' : ''}`} title={copy.tabs[t]} aria-label={copy.tabs[t]} onClick={() => set({ tab: t })}>
                <Icon name={TAB_ICON[t]} size={14} />
                <span className="tab-label">{copy.tabs[t]}</span>
              </button>
            ))}
          </div>
          {tab === 'graph' && <Crumbs />}
        </div>
        <GraphCanvas active={visible && tab === 'graph'} />
        <ErrorBoundary inline label={tab} key={tab}>
          <Suspense fallback={<div className="tab-fallback"><Skeleton lines={5} /></div>}>
            {tab === 'mindmap' && <MindTab />}
            {tab === 'diff' && <PromptDiff />}
            {tab === 'ledger' && <Ledger />}
            {tab === 'insights' && <Insights />}
          </Suspense>
        </ErrorBoundary>
      </main>
      <aside className="col right" aria-label="Inspector">
        <Containment />
        {!presentation && <Inspector />}
        {presentation && !reportRoot && <p className="empty">{copy.containment.empty}</p>}
      </aside>
      {!presentation && <Timeline />}
    </div>
  );
}
