import { useEffect, useRef, useState } from "react";
import { DockviewReact } from "dockview-react";
import type { DockviewApi, DockviewReadyEvent, IDockviewPanelProps } from "dockview-react";
import "dockview-react/dist/styles/dockview.css";
import { coreKey } from "./api";
import type { Core } from "./api";
import { SessionProvider, useSession } from "./session";
import { ConnectionPanel } from "./components/ConnectionPanel";
import { CoresPanel } from "./components/CoresPanel";
import { ElaPanel } from "./components/ElaPanel";
import { EioPanel } from "./components/EioPanel";
import { AxiPanel } from "./components/AxiPanel";
import { AxiMonPanel } from "./components/AxiMonPanel";
import { AxiTxnPanel } from "./components/AxiTxnPanel";
import { LogOverlay } from "./components/LogOverlay";
import { SurferView } from "./components/SurferView";
import {
  deleteNamedLayout,
  listNamedLayouts,
  loadCurrentLayout,
  loadNamedLayout,
  saveCurrentLayout,
  saveNamedLayout,
} from "./layouts";
import { TriggerOverlay } from "./components/TriggerOverlay";
import { RunOverlay } from "./components/RunOverlay";

function Empty({ text }: { text: string }) {
  return <div className="dock-empty muted">{text}</div>;
}

// Dock panels. Each reads the shared session; dockview-react keeps React
// context, so these stay in sync as the connection/capture changes.
function ConnectionDock(_: IDockviewPanelProps) {
  const s = useSession();
  return (
    <ConnectionPanel
      identity={s.identity}
      onConnected={s.onConnected}
      onDisconnected={s.onDisconnected}
    />
  );
}
function CoresDock(_: IDockviewPanelProps) {
  return <CoresPanel />;
}
function ElaDock(_: IDockviewPanelProps) {
  const s = useSession();
  return s.conn && s.identity ? <ElaPanel /> : <Empty text="Connect to a target first." />;
}
// EIO and AXI attach a SECOND transport beside the analyzer's. A JTAG probe
// daemon multiplexes that; a serial bridge owns its port exclusively, so the
// second one cannot be opened at all. Say so here rather than letting the panel
// try and report a port-in-use error.
const SIDE_UNSUPPORTED = "Not available over the serial backend: the analyzer holds the port.";
// The UDP link is a register bus: the EIO shares the analyzer's session, but
// the EJTAG-AXI bridge needs raw JTAG DR scans, which it cannot carry.
const AXI_UDP_UNSUPPORTED =
  "Not available over UDP: the EJTAG-AXI bridge needs JTAG DR scans, which the register link does not carry.";

function EioDock(_: IDockviewPanelProps) {
  const s = useSession();
  if (!s.conn) return <Empty text="Connect to a target first." />;
  if (s.conn.backend === "serial") return <Empty text={SIDE_UNSUPPORTED} />;
  return <EioPanel conn={s.conn} />;
}
function AxiDock(_: IDockviewPanelProps) {
  const s = useSession();
  if (!s.conn) return <Empty text="Connect to a target first." />;
  if (s.conn.backend === "serial") return <Empty text={SIDE_UNSUPPORTED} />;
  if (s.conn.backend === "udp") return <Empty text={AXI_UDP_UNSUPPORTED} />;
  return <AxiPanel conn={s.conn} />;
}
function AxiMonDock(_: IDockviewPanelProps) {
  return <AxiMonPanel />;
}
function AxiTxnDock(_: IDockviewPanelProps) {
  return <AxiTxnPanel />;
}
/** Capture cores (plain ELAs and AXI monitors) in stable tab order. */
function captureCores(cores: Core[]): Core[] {
  return cores
    .filter((c) => c.type === "ela" || c.type === "axi_mon")
    .sort((a, b) => a.chain - b.chain || (a.instance ?? -1) - (b.instance ?? -1));
}

function viewerTitle(core: Core): string {
  const label = core.type === "axi_mon" ? "Viewer: AXI Mon" : "Viewer: ELA";
  return core.instance == null ? label : `${label} (slot ${core.instance})`;
}

function viewerCore(id: string, cores: Core[]): Core | undefined {
  const capture = captureCores(cores);
  return id === "viewer" ? capture[0] : capture.find((c) => id === `viewer-${coreKey(c)}`);
}

function ViewerDock(props: IDockviewPanelProps) {
  const s = useSession();
  // Every capture core gets its own viewer tab pinned to its waveforms: the
  // default viewer shows the first core. Other IDs name the chain and slot.
  const core = viewerCore(props.api.id, s.cores) ?? (props.api.id === "viewer" ? s.conn : null);
  const cap = core ? s.captures[coreKey(core)] : undefined;
  // Run bar docks above the viewer (pinned) or collapses to a top rail; the
  // Trigger drawer slides out over the waveform from the right edge (hover/pin).
  return (
    <div className="viewer-host">
      <RunOverlay />
      <div className="viewer-body">
        <SurferView vcd={cap?.vcd ?? ""} triggerTime={cap?.triggerTime} />
        <TriggerOverlay />
      </div>
      <LogOverlay />
    </div>
  );
}

/** Keeps the dock's viewer tabs matched to the discovered capture cores:
 *  retitles the default viewer after the first core and adds/removes a
 *  viewer tab per additional core (stacked with the default one).
 *  Activating a viewer tab also re-binds the session to that tab's core, so
 *  clicking "Viewer: AXI Mon" makes the ELA/Run tabs drive the monitor. */
function ViewerTabsSync({ api }: { api: DockviewApi }) {
  const { cores, conn, chainSwitch } = useSession();
  // Latest session state for the (long-lived) dockview event handler.
  const stateRef = useRef({ cores, conn });
  stateRef.current = { cores, conn };
  const switching = useRef(false);

  useEffect(() => {
    const sync = () => {
      const cc = captureCores(cores);
      const base = api.getPanel("viewer");
      base?.api.setTitle(cc.length ? viewerTitle(cc[0]) : "Viewer");
      const wanted = new Set(cc.slice(1).map((c) => `viewer-${coreKey(c)}`));
      for (const p of [...api.panels]) {
        if (/^viewer-\d+(?:-\d+)?$/.test(p.id) && !wanted.has(p.id)) p.api.close();
      }
      let added = false;
      for (const c of cc.slice(1)) {
        const id = `viewer-${coreKey(c)}`;
        const existing = api.getPanel(id);
        if (existing) existing.api.setTitle(viewerTitle(c));
        else {
          addExtraViewer(api, id, viewerTitle(c));
          added = true;
        }
      }
      // Keep the first core's viewer frontmost — a freshly added tab would win.
      if (added) api.getPanel("viewer")?.api.setActive();
    };
    sync();
    // Re-sync when a tab is restored from the Tabs menu or Reset layout.
    const d = api.onDidAddPanel(sync);
    return () => d.dispose();
  }, [api, cores]);

  useEffect(() => {
    // origin "user" filters out our own setActive/addPanel activations.
    const d = api.onDidActivePanelChange((e) => {
      if (e.origin !== "user" || switching.current) return;
      const id = e.panel?.id;
      if (!id) return;
      const { cores, conn } = stateRef.current;
      if (!conn) return;
      const core = viewerCore(id, cores);
      if (!core || coreKey(core) === coreKey(conn)) return;
      const sw = chainSwitch.current;
      if (!sw) return;
      switching.current = true;
      // Errors surface in the Connection panel via the switch itself.
      sw(core)
        .catch(() => {})
        .finally(() => {
          switching.current = false;
        });
    });
    return () => d.dispose();
  }, [api, chainSwitch]);
  return null;
}

/** Bring the Cores tab forward once a connection lands, so the discovered
 *  cores are the first thing the user sees. */
function FocusCoresOnConnect({ api }: { api: DockviewApi }) {
  const { conn } = useSession();
  const hadConn = useRef(false);
  useEffect(() => {
    if (conn && !hadConn.current) api.getPanel("cores")?.api.setActive();
    hadConn.current = conn !== null;
  }, [api, conn]);
  return null;
}

/** Add a per-core viewer tab, stacked with the default viewer when it exists. */
function addExtraViewer(api: DockviewApi, id: string, title: string) {
  if (api.getPanel(id)) return;
  const anchor = firstOpen(api, ["viewer", "connection", "ela", "eio", "axi", "axi_mon"]);
  api.addPanel({
    id,
    component: "viewer",
    title,
    ...(anchor
      ? {
          position: {
            referencePanel: anchor,
            direction: anchor === "viewer" ? ("within" as const) : ("below" as const),
          },
        }
      : {}),
    ...(anchor !== "viewer" ? { initialHeight: 400 } : {}),
  });
}

const components = {
  connection: ConnectionDock,
  cores: CoresDock,
  ela: ElaDock,
  eio: EioDock,
  axi: AxiDock,
  axi_mon: AxiMonDock,
  axi_txn: AxiTxnDock,
  viewer: ViewerDock,
};

// Every panel the Tabs menu can restore (component key == panel id).
const PANELS: { id: keyof typeof components; title: string }[] = [
  { id: "connection", title: "Connection" },
  { id: "cores", title: "Cores" },
  { id: "ela", title: "ELA" },
  { id: "eio", title: "EIO" },
  { id: "axi", title: "AXI" },
  { id: "axi_mon", title: "AXI Mon" },
  { id: "axi_txn", title: "AXI Txn" },
  { id: "viewer", title: "Viewer" },
];

function buildDefaultLayout(api: DockviewApi) {
  api.addPanel({ id: "connection", component: "connection", title: "Connection" });
  // Cores stacks with Connection; the dock jumps to it once a connect lands.
  api.addPanel({
    id: "cores",
    component: "cores",
    title: "Cores",
    position: { referencePanel: "connection", direction: "within" },
  });
  // Viewer spans the full width across the bottom; controls live in the top row.
  api.addPanel({
    id: "viewer",
    component: "viewer",
    title: "Viewer",
    position: { referencePanel: "connection", direction: "below" },
    initialHeight: 400,
  });
  // Top row: Connection on the left, ELA/EIO/AXI tabs on the right.
  api.addPanel({
    id: "ela",
    component: "ela",
    title: "ELA",
    position: { referencePanel: "connection", direction: "right" },
  });
  api.addPanel({
    id: "eio",
    component: "eio",
    title: "EIO",
    position: { referencePanel: "ela", direction: "within" },
  });
  api.addPanel({
    id: "axi",
    component: "axi",
    title: "AXI",
    position: { referencePanel: "ela", direction: "within" },
  });
  api.addPanel({
    id: "axi_mon",
    component: "axi_mon",
    title: "AXI Mon",
    position: { referencePanel: "ela", direction: "within" },
  });
  api.addPanel({
    id: "axi_txn",
    component: "axi_txn",
    title: "AXI Txn",
    position: { referencePanel: "ela", direction: "within" },
  });
  // Show Connection (not Cores) in its group, and select ELA at startup
  // (panels added later in a group would otherwise win).
  api.getPanel("connection")?.api.setActive();
  api.getPanel("ela")?.api.setActive();
}

/** First panel id from `candidates` that is currently open, for anchoring a
 *  restored panel somewhere sensible in whatever layout the user has left. */
function firstOpen(api: DockviewApi, candidates: string[]): string | undefined {
  return candidates.find((id) => api.getPanel(id) !== undefined);
}

/** Re-add one closed panel near where the default layout puts it. */
function restorePanel(api: DockviewApi, id: (typeof PANELS)[number]["id"]) {
  if (api.getPanel(id)) return;
  const title = PANELS.find((p) => p.id === id)?.title;
  if (id === "viewer") {
    const anchor = firstOpen(api, ["connection", "ela", "eio", "axi", "axi_mon", "axi_txn"]);
    api.addPanel({
      id,
      component: id,
      title,
      ...(anchor ? { position: { referencePanel: anchor, direction: "below" as const } } : {}),
      initialHeight: 400,
    });
    return;
  }
  if (id === "connection" || id === "cores") {
    // Connection and Cores stack together when either survives.
    const sibling = firstOpen(api, id === "connection" ? ["cores"] : ["connection"]);
    const anchor =
      sibling ?? firstOpen(api, ["ela", "eio", "axi", "axi_mon", "axi_txn", "viewer"]);
    api.addPanel({
      id,
      component: id,
      title,
      ...(anchor
        ? {
            position: {
              referencePanel: anchor,
              direction: sibling ? ("within" as const) : ("left" as const),
            },
          }
        : {}),
    });
    return;
  }
  // ELA / EIO / AXI / AXI Mon / AXI Txn: stack with their sibling config
  // tabs when any survive.
  const sibling = firstOpen(api, ["ela", "eio", "axi", "axi_mon", "axi_txn"]);
  const anchor = sibling ?? firstOpen(api, ["connection", "viewer"]);
  api.addPanel({
    id,
    component: id,
    title,
    ...(anchor
      ? {
          position: {
            referencePanel: anchor,
            direction: sibling ? ("within" as const) : ("right" as const),
          },
        }
      : {}),
  });
}

/** Topbar dropdown: toggle tabs (checked = open, click to close; unchecked =
 *  closed, click to reopen) or rebuild the default layout — no page reload,
 *  so the session survives. */
function TabsMenu({ api }: { api: DockviewApi }) {
  const [open, setOpen] = useState(false);
  const [openIds, setOpenIds] = useState<string[]>(() => api.panels.map((p) => p.id));
  const ref = useRef<HTMLDivElement>(null);
  // Per-core viewer tabs come and go with the connection's core list.
  const { cores } = useSession();
  const extraViewers = captureCores(cores).slice(1);

  useEffect(() => {
    const sync = () => setOpenIds(api.panels.map((p) => p.id));
    const add = api.onDidAddPanel(sync);
    const remove = api.onDidRemovePanel(sync);
    return () => {
      add.dispose();
      remove.dispose();
    };
  }, [api]);

  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);

  return (
    <div className="tabs-menu" ref={ref}>
      <button className="secondary" onClick={() => setOpen((o) => !o)}>
        Tabs &#9662;
      </button>
      {open && (
        <div className="tabs-menu-list">
          {PANELS.map((p) => {
            const isOpen = openIds.includes(p.id);
            return (
              <button
                key={p.id}
                className="tabs-menu-item"
                onClick={() => {
                  const panel = api.getPanel(p.id);
                  if (panel) panel.api.close();
                  else restorePanel(api, p.id);
                }}
              >
                <span className="tabs-menu-check">{isOpen ? "✓" : ""}</span>
                {p.title}
              </button>
            );
          })}
          {extraViewers.map((c) => {
            const id = `viewer-${coreKey(c)}`;
            const isOpen = openIds.includes(id);
            return (
              <button
                key={id}
                className="tabs-menu-item"
                onClick={() => {
                  const panel = api.getPanel(id);
                  if (panel) panel.api.close();
                  else addExtraViewer(api, id, viewerTitle(c));
                }}
              >
                <span className="tabs-menu-check">{isOpen ? "✓" : ""}</span>
                {viewerTitle(c)}
              </button>
            );
          })}
          <div className="tabs-menu-sep" />
          <button
            className="tabs-menu-item"
            onClick={() => {
              api.clear();
              buildDefaultLayout(api);
              setOpen(false);
            }}
          >
            <span className="tabs-menu-check" />
            Reset layout
          </button>
        </div>
      )}
    </div>
  );
}

/** Topbar dropdown: save the current dock arrangement under a name and reload
 *  a saved one later. The current layout also auto-persists across page reloads
 *  (handled in Dock's onReady); these named slots are for switching between a
 *  few arrangements on purpose. */
function LayoutMenu({ api }: { api: DockviewApi }) {
  const [open, setOpen] = useState(false);
  const [names, setNames] = useState<string[]>(() => listNamedLayouts());
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);

  const saveAs = () => {
    const name = window.prompt("Save current layout as:")?.trim();
    if (!name) return;
    if (names.includes(name) && !window.confirm(`Overwrite layout "${name}"?`)) return;
    saveNamedLayout(name, api.toJSON());
    setNames(listNamedLayouts());
  };

  const load = (name: string) => {
    const data = loadNamedLayout(name);
    if (!data) return;
    try {
      api.fromJSON(data);
    } catch {
      window.alert(`Layout "${name}" could not be loaded (incompatible with this build).`);
    }
    setOpen(false);
  };

  const remove = (name: string) => {
    deleteNamedLayout(name);
    setNames(listNamedLayouts());
  };

  return (
    <div className="tabs-menu" ref={ref}>
      <button className="secondary" onClick={() => setOpen((o) => !o)}>
        Layout &#9662;
      </button>
      {open && (
        <div className="tabs-menu-list">
          <button className="tabs-menu-item" onClick={saveAs}>
            <span className="tabs-menu-check" />
            Save current as…
          </button>
          {names.length > 0 && <div className="tabs-menu-sep" />}
          {names.length === 0 ? (
            <span className="tabs-menu-empty muted">No saved layouts</span>
          ) : (
            names.map((n) => (
              <div key={n} className="tabs-menu-row">
                <button
                  className="tabs-menu-item tabs-menu-grow"
                  onClick={() => load(n)}
                  title={`Load layout "${n}"`}
                >
                  <span className="tabs-menu-check" />
                  {n}
                </button>
                <button
                  className="tabs-menu-del"
                  title={`Delete "${n}"`}
                  onClick={(e) => {
                    e.stopPropagation();
                    remove(n);
                  }}
                >
                  ×
                </button>
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
}

function Dock({ onApi }: { onApi: (api: DockviewApi) => void }) {
  // While a tab is being dragged, stop the Surfer iframe from swallowing the
  // pointer so drops land on the dock, not inside the waveform.
  useEffect(() => {
    const on = () => document.body.classList.add("dv-dragging-tabs");
    const off = () => document.body.classList.remove("dv-dragging-tabs");
    document.addEventListener("dragstart", on, true);
    document.addEventListener("dragend", off, true);
    document.addEventListener("drop", off, true);
    return () => {
      document.removeEventListener("dragstart", on, true);
      document.removeEventListener("dragend", off, true);
      document.removeEventListener("drop", off, true);
    };
  }, []);

  return (
    <DockviewReact
      className="dockview-theme-abyss dock"
      components={components}
      onReady={(event: DockviewReadyEvent) => {
        const api = event.api;
        // Restore the last layout if one was saved and still loads with the
        // current panel set; otherwise fall back to the default arrangement (a
        // layout saved by an older build could reference a panel that no longer
        // exists — fromJSON throws, and we rebuild from scratch).
        const saved = loadCurrentLayout();
        let restored = false;
        if (saved) {
          try {
            api.fromJSON(saved);
            restored = api.panels.length > 0;
          } catch {
            restored = false;
          }
        }
        if (!restored) {
          api.clear();
          buildDefaultLayout(api);
        }
        // Persist the layout as it changes (debounced) so it survives reloads.
        let timer: number | undefined;
        api.onDidLayoutChange(() => {
          if (timer) window.clearTimeout(timer);
          timer = window.setTimeout(() => saveCurrentLayout(api.toJSON()), 300);
        });
        onApi(api);
      }}
      // Keep hidden tabs mounted (just CSS-hidden) so the Surfer iframe — and
      // every panel's state — survives switching to a stacked tab.
      defaultRenderer="always"
    />
  );
}

export function App() {
  const [version, setVersion] = useState("");
  const [dockApi, setDockApi] = useState<DockviewApi | null>(null);
  useEffect(() => {
    fetch("/api/version")
      .then((r) => r.json())
      .then((d) => setVersion(typeof d.version === "string" ? d.version : ""))
      .catch(() => {});
  }, []);

  return (
    <SessionProvider>
      <div className="app-shell">
        <header className="topbar">
          <img className="logo" src="/fcapz_logo.png" alt="fcapz logo" />
          <h1>fpgacapZero</h1>
          <span className="muted">web{version ? ` · v${version}` : ""}</span>
          {dockApi && <LayoutMenu api={dockApi} />}
          {dockApi && <TabsMenu api={dockApi} />}
        </header>
        {dockApi && <ViewerTabsSync api={dockApi} />}
        {dockApi && <FocusCoresOnConnect api={dockApi} />}
        <Dock onApi={setDockApi} />
      </div>
    </SessionProvider>
  );
}
