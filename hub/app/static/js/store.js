export const store = {
  mainView: "af", // "af" | "billing" | "hub"
  theme: localStorage.getItem("af_theme") === "light" ? "light" : "dark",

  // Auto-Factory state
  af: null,
  afDate: "",
  dateSwitching: false,
  afFilter: "all", // "all" | "running" | "error" | "completed" | "pending"
  afSearch: "",
  afSortMode: localStorage.getItem("af_sort") || "fixed", // "fixed" | "priority"
  afShowArchived: false,
  selectedTaskId: null,
  workbenchTab: "logs", // "logs" | "run" | "accounts"

  // Busy locks shared across card quick-action & workbench header
  busyTasks: new Set(),
  previewPending: false,

  // Proxy pool popover
  proxyPool: null,
  proxyPopoverOpen: false,

  // Logs tab state
  logMode: "project", // "project" | "system"
  logPathByTask: {}, // taskId -> rel_path
  logSystemPath: "",
  logLevel: "all",
  logLines: 250,
  logQuery: "",
  logPaused: false,
  logScrollLocked: false,
  logMeta: null,
  logContent: "",

  // Custom run form drafts per taskId
  cliByTask: {},
  runDrafts: {}, // taskId -> { action, rangeMode, rangeSpec, workers, forceFlag, previewStr }

  // Accounts tab state
  accountsData: null,
  accountsFilter: "all", // "all" | "failed" | "pending" | "completed" | "skipped" | "unverified"
  selectedAccountIndices: new Set(),
  selectedAccountSnapshotVer: "",

  // Secondary Hub view state
  hubDashboard: null,
  hubDate: "",
  hubFilter: "all",
  hubSearch: "",

  // Billing & PnL view state
  billing: {
    data: null,
    page: "ledger", // "ledger" | "accounts"
    range: "all", // "all" | "month" | "today"
    gasFilter: "all", // "all" | "mainnet" | "testnet" | "none"
    gasEntryFilter: "all", // "all" | "mainnet" | "testnet"
    projectId: "",
    subTab: "gas", // "gas" | "op_cost" | "income"
    currency: localStorage.getItem("af_billing_currency") === "CNY" ? "CNY" : "USD",
    search: "",
    showArchived: false,
    showValHistory: false,
  },

  // Polling / concurrency tokens
  generations: {
    overview: 0,
    logs: 0,
    accounts: 0,
    cli: 0,
    preview: 0,
    hub: 0,
    billing: 0,
  },
  inFlight: {
    overview: null,
    logs: null,
    hub: null,
    billing: null,
  },
  drawer: null, // null | { kind, ... }
};

export function setTheme(theme) {
  const clean = theme === "light" ? "light" : "dark";
  store.theme = clean;
  try {
    localStorage.setItem("af_theme", clean);
  } catch {
    // ignore storage errors
  }
  document.documentElement.setAttribute("data-theme", clean);
}

export function pickInitialTaskId(projects) {
  if (!Array.isArray(projects) || projects.length === 0) return null;
  const visible = projects.filter((p) => store.afShowArchived || !p.archived);
  const pool = visible.length > 0 ? visible : projects;
  const running = pool.find((p) => p.ui_status === "running");
  if (running) return running.id;
  const err = pool.find((p) => p.ui_status === "error");
  if (err) return err.id;
  return pool[0].id;
}
