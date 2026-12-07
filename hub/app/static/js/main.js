import { afApi, billingApi, hubApi } from "./api.js";
import { renderBillingView } from "./components/billing_view.js";
import { closeDrawer, renderDrawer, renderTaskConfigDiff } from "./components/drawer.js";
import { renderHubView } from "./components/hub_view.js";
import { renderMatrix } from "./components/matrix.js";
import { renderTopbar } from "./components/topbar.js";
import { getActiveLogPath, renderLogViewportOnly, renderWorkbench, syncRunTabDynamicState } from "./components/workbench.js";
import { icon } from "./icons.js";
import { pickInitialTaskId, setTheme, store } from "./store.js";
import { escapeHtml, newClientOpId, showToast } from "./utils.js";

let overviewTimer = null;
let logTimer = null;
let previewDebounce = null;
let hubPollTimer = null;
let proxyPollTimer = null;

function selectedProject() {
  return (store.af?.daily_report?.projects || []).find((p) => p.id === store.selectedTaskId) || null;
}

function nextOverviewIntervalMs() {
  const anyRunning = (store.af?.active_tasks || []).length > 0 || store.proxyPool?.refresh_running;
  return anyRunning ? 3000 : 6000;
}

function scheduleOverviewPoll() {
  clearTimeout(overviewTimer);
  if (document.visibilityState === "hidden" || store.mainView !== "af") return;
  overviewTimer = setTimeout(() => {
    refreshOverview();
  }, nextOverviewIntervalMs());
}

function scheduleLogPoll() {
  clearTimeout(logTimer);
  if (document.visibilityState === "hidden" || store.mainView !== "af" || store.workbenchTab !== "logs" || store.logPaused) {
    return;
  }
  const p = selectedProject();
  if (!p) return;
  const interval = p.is_running ? 2000 : 6000;
  logTimer = setTimeout(() => {
    refreshLogs();
  }, interval);
}

async function refreshProxyPool(silent = true) {
  clearTimeout(proxyPollTimer);
  try {
    const data = await afApi.getProxyPool();
    store.proxyPool = data;
    renderTopbar();
    if (data.refresh_running && document.visibilityState === "visible") {
      proxyPollTimer = setTimeout(() => refreshProxyPool(true), 2000);
    }
  } catch (e) {
    if (!silent && e.status !== 401) showToast(`读取代理池失败：${e.message}`, "err");
  }
}

async function refreshOverview(forceImmediate = false) {
  if (store.mainView !== "af") return;
  clearTimeout(overviewTimer);
  if (store.inFlight.overview) {
    if (!forceImmediate) return;
    store.inFlight.overview.abort();
  }
  const ctrl = new AbortController();
  store.inFlight.overview = ctrl;
  const gen = ++store.generations.overview;
  const reqDate = store.afDate;

  try {
    const data = await afApi.getOverview(reqDate, ctrl.signal);
    if (gen !== store.generations.overview || reqDate !== store.afDate || store.mainView !== "af") return;

    store.af = data;
    store.dateSwitching = false;
    if (!store.afDate && data.report_date) {
      store.afDate = data.report_date;
    }

    const projects = data.daily_report?.projects || [];
    if (!store.selectedTaskId || !projects.some((p) => p.id === store.selectedTaskId)) {
      store.selectedTaskId = pickInitialTaskId(projects);
      store.logScrollLocked = false;
    }

    renderTopbar();
    renderMatrix();
    renderWorkbench({ headerOnly: store.workbenchTab === "logs" && Boolean(document.getElementById("wbLogViewport")) });

    if (store.workbenchTab === "logs" && !store.logPaused) {
      refreshLogs(true);
    } else if (store.workbenchTab === "accounts") {
      refreshAccounts(true);
    } else if (store.workbenchTab === "run") {
      const p = selectedProject();
      if (p && !store.cliByTask[p.id]) loadCliAndMaybeAccounts(p.id);
    }
  } catch (e) {
    if (e.name !== "AbortError") {
      store.dateSwitching = false;
      if (e.status !== 401) showToast(`读取状态失败：${e.message}`, "err");
    }
  } finally {
    if (store.inFlight.overview === ctrl) store.inFlight.overview = null;
    scheduleOverviewPoll();
  }
}

async function refreshLogs(silent = true) {
  if (store.mainView !== "af" || store.workbenchTab !== "logs") return;
  const p = selectedProject();
  if (!p) return;
  const relPath = getActiveLogPath(p);
  if (!relPath) return;

  clearTimeout(logTimer);
  if (store.inFlight.logs) {
    store.inFlight.logs.abort();
  }
  const ctrl = new AbortController();
  store.inFlight.logs = ctrl;
  const gen = ++store.generations.logs;
  const ctxKey = `${p.id}|${relPath}|${store.logLevel}|${store.logLines}|${store.logQuery}`;

  try {
    const res = await afApi.getLogTail(relPath, store.logLines, store.logLevel, store.logQuery, ctrl.signal);
    if (gen !== store.generations.logs || store.workbenchTab !== "logs") return;
    const pNow = selectedProject();
    if (!pNow || `${pNow.id}|${getActiveLogPath(pNow)}|${store.logLevel}|${store.logLines}|${store.logQuery}` !== ctxKey) {
      return;
    }
    store.logMeta = res;
    store.logContent = res.content || "";
    if (!document.getElementById("wbLogViewport")) {
      renderWorkbench();
    } else {
      renderLogViewportOnly();
    }
  } catch (e) {
    if (e.name !== "AbortError" && !silent && e.status !== 401) {
      showToast(`读取日志失败：${e.message}`, "err");
    }
  } finally {
    if (store.inFlight.logs === ctrl) store.inFlight.logs = null;
    scheduleLogPoll();
  }
}

async function refreshAccounts(preserveSelection = true) {
  const p = selectedProject();
  if (!p) return;
  const gen = ++store.generations.accounts;
  const reqDate = store.afDate || store.af?.report_date || "";
  if (!preserveSelection) {
    store.selectedAccountIndices.clear();
  }
  try {
    const res = await afApi.getTaskAccounts(p.id, reqDate);
    if (gen !== store.generations.accounts) return;
    if (selectedProject()?.id !== p.id || (store.afDate || store.af?.report_date || "") !== reqDate) return;
    const prevVer = store.selectedAccountSnapshotVer;
    const nextVer = String(res.snapshot_version || "");
    store.accountsData = res;
    if (!preserveSelection || (prevVer && nextVer && prevVer !== nextVer) || (!prevVer && nextVer)) {
      if (prevVer !== nextVer) {
        store.selectedAccountIndices.clear();
      }
    }
    store.selectedAccountSnapshotVer = nextVer;
    if (store.workbenchTab === "accounts" || store.workbenchTab === "run") {
      renderWorkbench();
    }
  } catch (e) {
    if (e.status !== 401) showToast(`读取账号明细失败：${e.message}`, "err");
  }
}

async function loadCliAndMaybeAccounts(taskId) {
  const gen = ++store.generations.cli;
  try {
    const [cli] = await Promise.all([
      afApi.getTaskCli(taskId),
      refreshAccounts(true),
    ]);
    if (gen !== store.generations.cli || store.selectedTaskId !== taskId) return;
    store.cliByTask[taskId] = cli;
    if (store.workbenchTab === "run") {
      renderWorkbench();
    }
  } catch (e) {
    if (e.status !== 401) showToast(`加载 CLI 参数能力失败：${e.message}`, "err");
  }
}

async function updateCustomRunPreview(taskId) {
  const draft = store.runDrafts[taskId];
  if (!draft) return;
  const payload = buildStructuredFromDraft(taskId, draft);
  if (!payload) {
    store.previewPending = false;
    renderWorkbench();
    return;
  }
  const gen = ++store.generations.preview;
  store.previewPending = true;
  const pStart = selectedProject();
  if (pStart && pStart.id === taskId) {
    syncRunTabDynamicState(pStart);
  }

  try {
    const res = await afApi.previewArgs(taskId, payload);
    if (gen !== store.generations.preview || selectedProject()?.id !== taskId) return;
    draft.previewStr = res.args_str || "";
    draft.previewErr = "";
  } catch (e) {
    if (gen !== store.generations.preview || selectedProject()?.id !== taskId) return;
    draft.previewErr = e.message;
  } finally {
    if (gen === store.generations.preview) {
      store.previewPending = false;
      const pNow = selectedProject();
      if (pNow && pNow.id === taskId) {
        syncRunTabDynamicState(pNow);
      }
    }
  }
}

function buildStructuredFromDraft(taskId, draft) {
  const cli = store.cliByTask[taskId];
  const out = { action: draft.action };
  if (cli?.supports_range) {
    if (draft.rangeMode === "all") out.range_spec = "all";
    else if (draft.rangeMode === "head10") out.range_spec = "1-10";
    else if (draft.rangeMode === "failed") {
      const acct = store.accountsData && store.accountsData.task_id === taskId ? store.accountsData : null;
      if (acct?.failed_indices?.length) {
        out.account_indices = acct.failed_indices;
        out.snapshot_version = acct.snapshot_version || "";
      } else {
        draft.previewErr = "当前没有可重跑的今日失败账号";
        return null;
      }
    } else {
      out.range_spec = String(draft.rangeSpec || "").trim();
      if (!out.range_spec) {
        draft.previewErr = "自定义账号范围不能为空";
        return null;
      }
    }
  }
  if (cli?.workers_flag && draft.workers !== "" && draft.workers !== null && draft.workers !== undefined) {
    const w = Number(draft.workers);
    if (!Number.isInteger(w) || w < 1 || w > 64) {
      draft.previewErr = "并发线程数必须为 1–64 整数";
      return null;
    }
    out.workers = w;
  }
  if (cli?.supports_force) {
    out.force_flag = Boolean(draft.forceFlag);
  }
  draft.previewErr = "";
  return out;
}

async function executeRun(taskId, body) {
  if (store.busyTasks.has(taskId) || store.dateSwitching) return false;
  const viewDate = store.af?.report_date || store.afDate || "";
  if (!store.af?.is_today || store.af?.write_enabled === false) {
    showToast("当前处于只读/历史视图，请先回到今日", "warn");
    return false;
  }
  store.busyTasks.add(taskId);
  renderMatrix();
  renderWorkbench({ headerOnly: true });
  try {
    const res = await afApi.runTask(taskId, {
      expected_utc_date: viewDate,
      client_op_id: newClientOpId(),
      ...body,
    });
    showToast(res.message || `已受理运行 ${taskId}`, "ok");
    await refreshOverview(true);
    return true;
  } catch (e) {
    const type = e.status === 409 ? "warn" : "err";
    showToast(e.message, type, 4200);
    if (e.status === 409) refreshOverview(true);
    return false;
  } finally {
    store.busyTasks.delete(taskId);
    renderMatrix();
    renderWorkbench({ headerOnly: true });
  }
}

async function executeStop(taskId, force) {
  if (store.busyTasks.has(taskId) || store.dateSwitching) return;
  const viewDate = store.af?.report_date || store.afDate || "";
  if (!store.af?.is_today || store.af?.write_enabled === false) {
    showToast("当前处于只读/历史视图，请先回到今日", "warn");
    return;
  }
  const p = (store.af?.daily_report?.projects || []).find((x) => x.id === taskId);
  const expectedPid = p?.active_lock?.pid ?? null;
  store.busyTasks.add(taskId);
  renderMatrix();
  renderWorkbench({ headerOnly: true });
  try {
    const res = await afApi.stopTask(taskId, {
      force,
      expected_utc_date: viewDate,
      expected_pid: expectedPid,
    });
    showToast(res.message || "已发送停止信号", res.stopped ? "ok" : "warn");
    await refreshOverview(true);
  } catch (e) {
    showToast(e.message, e.status === 409 ? "warn" : "err");
    if (e.status === 409) refreshOverview(true);
  } finally {
    store.busyTasks.delete(taskId);
    renderMatrix();
    renderWorkbench({ headerOnly: true });
  }
}

async function refreshBillingView() {
  if (store.mainView !== "billing") return;
  if (store.inFlight.billing) store.inFlight.billing.abort();
  const ctrl = new AbortController();
  store.inFlight.billing = ctrl;
  const gen = ++store.generations.billing;
  const { showArchived } = store.billing;
  const effectiveRange = store.billing.page === "accounts" ? "all" : store.billing.range;
  const effectiveProjectId = store.billing.page === "accounts" ? "" : store.billing.projectId;
  try {
    const data = await billingApi.getOverview(effectiveRange, effectiveProjectId, showArchived, ctrl.signal);
    if (gen !== store.generations.billing || store.mainView !== "billing") return;
    const curRange = store.billing.page === "accounts" ? "all" : store.billing.range;
    const curProjId = store.billing.page === "accounts" ? "" : store.billing.projectId;
    if (effectiveRange !== curRange || effectiveProjectId !== curProjId) return;
    store.billing.data = data;
    renderBillingView();
  } catch (e) {
    if (e.name !== "AbortError" && e.status !== 401) showToast(`加载计费数据失败：${e.message}`, "err");
  } finally {
    if (store.inFlight.billing === ctrl) store.inFlight.billing = null;
  }
}

async function refreshHubView() {
  if (store.mainView !== "hub") return;
  clearTimeout(hubPollTimer);
  if (store.inFlight.hub) store.inFlight.hub.abort();
  const ctrl = new AbortController();
  store.inFlight.hub = ctrl;
  const gen = ++store.generations.hub;
  try {
    const data = await hubApi.getDashboard(store.hubDate, store.hubFilter === "archived", ctrl.signal);
    if (gen !== store.generations.hub || store.mainView !== "hub") return;
    store.hubDashboard = data;
    if (!store.hubDate && data.date) store.hubDate = data.date;
    renderHubView();
  } catch (e) {
    if (e.name !== "AbortError" && e.status !== 401) showToast(`加载扩展项目失败：${e.message}`, "err");
  } finally {
    if (store.inFlight.hub === ctrl) store.inFlight.hub = null;
    if (document.visibilityState === "visible" && store.mainView === "hub") {
      hubPollTimer = setTimeout(refreshHubView, 6000);
    }
  }
}

function selectTask(taskId) {
  if (!taskId || store.selectedTaskId === taskId) return;
  store.selectedTaskId = taskId;
  store.logMode = "project";
  store.logContent = "";
  store.logMeta = null;
  store.logScrollLocked = false;
  store.selectedAccountIndices.clear();
  renderMatrix();
  renderWorkbench();
  if (store.workbenchTab === "logs") {
    refreshLogs(true);
  } else if (store.workbenchTab === "run") {
    loadCliAndMaybeAccounts(taskId);
  } else if (store.workbenchTab === "accounts") {
    refreshAccounts(false);
  }
}

function initSplitter() {
  const splitter = document.getElementById("workspaceSplitter");
  const wb = document.getElementById("afWorkbench");
  if (!splitter || !wb) return;

  const savedH = Number(localStorage.getItem("af_wb_h") || 320);
  if (savedH >= 220) {
    wb.style.setProperty("--wb-height", `${savedH}px`);
  }

  let dragging = false;
  let startY = 0;
  let startH = 320;

  splitter.addEventListener("pointerdown", (e) => {
    dragging = true;
    startY = e.clientY;
    startH = wb.getBoundingClientRect().height;
    splitter.setPointerCapture(e.pointerId);
  });

  splitter.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const maxH = Math.max(260, window.innerHeight - 240);
    const nextH = Math.min(maxH, Math.max(220, Math.round(startH + (startY - e.clientY))));
    wb.style.setProperty("--wb-height", `${nextH}px`);
  });

  splitter.addEventListener("pointerup", (e) => {
    if (!dragging) return;
    dragging = false;
    splitter.releasePointerCapture(e.pointerId);
    const h = Math.round(wb.getBoundingClientRect().height);
    localStorage.setItem("af_wb_h", String(h));
  });

  splitter.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    e.preventDefault();
    const cur = wb.getBoundingClientRect().height;
    const delta = e.key === "ArrowUp" ? 28 : -28;
    const maxH = Math.max(260, window.innerHeight - 240);
    const nextH = Math.min(maxH, Math.max(220, Math.round(cur + delta)));
    wb.style.setProperty("--wb-height", `${nextH}px`);
    localStorage.setItem("af_wb_h", String(nextH));
  });
}

function attachEvents() {
  const lockIconSlot = document.getElementById("lockIconSlot");
  if (lockIconSlot) lockIconSlot.innerHTML = icon("shield");

  document.getElementById("lockSubmitBtn")?.addEventListener("click", async () => {
    const pw = document.getElementById("lockPasswordInput")?.value || "";
    try {
      await hubApi.login(pw);
      document.getElementById("lockScreen")?.classList.add("hidden");
      document.getElementById("lockPasswordInput").value = "";
      if (store.mainView === "af") {
        refreshOverview(true);
        refreshProxyPool(true);
      } else if (store.mainView === "billing") {
        refreshBillingView();
      } else {
        refreshHubView();
      }
    } catch (e) {
      showToast(e.message, "err");
    }
  });

  document.getElementById("lockPasswordInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("lockSubmitBtn")?.click();
  });

  // Global delegated click handler (zero inline onclick)
  document.addEventListener("click", async (e) => {
    const actionEl = e.target.closest("[data-action]");
    if (!actionEl) {
      if (store.proxyPopoverOpen && !e.target.closest(".popover-anchor")) {
        store.proxyPopoverOpen = false;
        renderTopbar();
      }
      const card = e.target.closest(".m-card[data-task-id]");
      if (card) selectTask(card.getAttribute("data-task-id"));
      return;
    }

    const action = actionEl.getAttribute("data-action");
    if (action === "card-run" || action === "card-stop") {
      e.stopPropagation();
      const tid = actionEl.getAttribute("data-task-id");
      if (tid) {
        if (action === "card-run") executeRun(tid, {});
        else executeStop(tid, false);
      }
      return;
    }

    if (action === "switch-view") {
      const view = actionEl.getAttribute("data-view");
      if (view && view !== store.mainView) {
        store.mainView = view;
        document.getElementById("viewAf")?.classList.toggle("hidden", view !== "af");
        document.getElementById("viewBilling")?.classList.toggle("hidden", view !== "billing");
        document.getElementById("viewHub")?.classList.toggle("hidden", view !== "hub");
        renderTopbar();
        if (view === "af") {
          clearTimeout(hubPollTimer);
          store.inFlight.hub?.abort();
          store.inFlight.billing?.abort();
          refreshOverview(true);
          refreshProxyPool(true);
          if (store.workbenchTab === "logs" && !store.logPaused) refreshLogs(true);
        } else if (view === "billing") {
          clearTimeout(overviewTimer);
          clearTimeout(logTimer);
          clearTimeout(hubPollTimer);
          store.inFlight.overview?.abort();
          store.inFlight.logs?.abort();
          store.inFlight.hub?.abort();
          refreshBillingView();
        } else {
          clearTimeout(overviewTimer);
          clearTimeout(logTimer);
          store.inFlight.overview?.abort();
          store.inFlight.logs?.abort();
          store.inFlight.billing?.abort();
          refreshHubView();
        }
      }
      return;
    }

    if (action === "billing-set-range") {
      store.billing.page = "ledger";
      store.billing.range = actionEl.getAttribute("data-range") || "all";
      renderBillingView();
      refreshBillingView();
      return;
    }
    if (action === "billing-set-gas-filter") {
      store.billing.gasFilter = actionEl.getAttribute("data-filter") || "all";
      renderBillingView();
      return;
    }
    if (action === "billing-set-gas-entry-filter") {
      store.billing.gasEntryFilter = actionEl.getAttribute("data-filter") || "all";
      renderBillingView();
      return;
    }
    if (action === "billing-set-page") {
      store.billing.page = actionEl.getAttribute("data-page") === "accounts" ? "accounts" : "ledger";
      renderBillingView();
      refreshBillingView();
      return;
    }
    if (action === "billing-set-currency") {
      const curr = actionEl.getAttribute("data-currency") === "CNY" ? "CNY" : "USD";
      store.billing.currency = curr;
      try {
        localStorage.setItem("af_billing_currency", curr);
      } catch {}
      renderBillingView();
      return;
    }
    if (action === "billing-set-tab") {
      store.billing.subTab = actionEl.getAttribute("data-tab") || "gas";
      renderBillingView();
      return;
    }
    if (action === "billing-filter-project") {
      const pid = actionEl.getAttribute("data-id") || "";
      store.billing.projectId = String(store.billing.projectId) === String(pid) ? "" : pid;
      refreshBillingView();
      return;
    }
    if (action === "billing-open-entry") {
      store.drawer = {
        kind: "billing-entry",
        entryKind: actionEl.getAttribute("data-kind") || "gas",
        projectId: actionEl.getAttribute("data-id") || "",
        reduceScopeId: actionEl.getAttribute("data-scope") || "",
        reduceProjectId: actionEl.getAttribute("data-reduce-project-id"),
        operationId: newClientOpId(),
        returnFocusEl: actionEl,
      };
      renderDrawer();
      return;
    }
    if (action === "billing-open-valuation") {
      store.drawer = {
        kind: "billing-valuation",
        projectId: actionEl.getAttribute("data-project-id") ?? "",
        scopeId: actionEl.getAttribute("data-scope") || "",
        category: actionEl.getAttribute("data-category") || "",
        returnFocusEl: actionEl,
      };
      renderDrawer();
      return;
    }
    if (action === "billing-open-gas-sync") {
      store.drawer = {
        kind: "billing-gas-sync",
        projectId: actionEl.getAttribute("data-id") || store.billing.projectId || "",
        returnFocusEl: actionEl,
      };
      renderDrawer();
      return;
    }
    if (action === "billing-open-project" || action === "billing-edit-project") {
      const pid = actionEl.getAttribute("data-id");
      const proj = pid ? (store.billing.data?.projects || []).find((x) => String(x.id) === String(pid)) : null;
      store.drawer = { kind: "billing-project", project: proj || null, returnFocusEl: actionEl };
      renderDrawer();
      return;
    }
    if (action === "billing-open-quotes") {
      store.drawer = { kind: "billing-quotes", returnFocusEl: actionEl };
      renderDrawer();
      return;
    }
    if (action === "billing-export-csv") {
      try {
        const scope = actionEl.getAttribute("data-scope") || "entries";
        const effectiveRange = store.billing.page === "accounts" ? "all" : store.billing.range;
        const effectivePid = store.billing.page === "accounts" ? "" : store.billing.projectId;
        await billingApi.exportCsv(effectiveRange, effectivePid, scope, store.billing.showArchived);
        showToast("CSV 已导出", "ok");
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "billing-reverse-entry") {
      const id = Number(actionEl.getAttribute("data-id"));
      if (!id) return;
      try {
        await billingApi.reverseEntry(id, "页面手动冲销");
        showToast("已冲销该笔流水", "ok");
        await refreshBillingView();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "billing-save-entry") {
      if (actionEl.disabled) return;
      const prevTxt = actionEl.textContent;
      actionEl.disabled = true;
      actionEl.textContent = "保存中...";
      try {
        const dateVal = document.getElementById("bilEntDate")?.value || "";
        const todayUtc = new Date().toISOString().slice(0, 10);
        const occUtc = dateVal === todayUtc ? new Date().toISOString().slice(0, 19) + "Z" : dateVal;
        const rawReduce = document.getElementById("bilEntReduceScope")?.value || "";
        let reduceScope = "";
        let reduceProjectId = null;
        let reduceStandalone = false;
        if (rawReduce.includes("|")) {
          const sepIdx = rawReduce.indexOf("|");
          const pPart = rawReduce.slice(0, sepIdx);
          reduceScope = rawReduce.slice(sepIdx + 1);
          if (pPart === "standalone") reduceStandalone = true;
          else if (pPart !== "") reduceProjectId = Number(pPart);
        } else {
          reduceScope = rawReduce;
        }
        const payload = {
          project_id: Number(document.getElementById("bilEntProject")?.value),
          kind: document.getElementById("bilEntKind")?.value || "gas",
          occurred_at_utc: occUtc,
          category: document.getElementById("bilEntCategory")?.value.trim() || "",
          asset_key: document.getElementById("bilEntAsset")?.value.trim() || "USDT",
          amount: document.getElementById("bilEntAmount")?.value,
          unit_price_usd: document.getElementById("bilEntPrice")?.value || null,
          fx_usdcny: document.getElementById("bilEntFx")?.value || null,
          network_id: document.getElementById("bilEntNetwork")?.value.trim() || "",
          tx_id: document.getElementById("bilEntTx")?.value.trim() || "",
          is_testnet: Boolean(document.getElementById("bilEntTestnetChk")?.checked),
          note: document.getElementById("bilEntNote")?.value.trim() || "",
          reduce_scope_id: reduceScope,
          reduce_project_id: reduceProjectId,
          reduce_standalone: reduceStandalone,
          reduce_quantity: document.getElementById("bilEntReduceQty")?.value || null,
          operation_id: store.drawer?.operationId || newClientOpId(),
        };
        await billingApi.createEntry(payload);
        showToast("计费流水已保存", "ok");
        closeDrawer();
        await refreshBillingView();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      } finally {
        actionEl.disabled = false;
        actionEl.textContent = prevTxt;
      }
      return;
    }
    if (action === "billing-save-valuation") {
      try {
        const pidAttr = actionEl.getAttribute("data-project-id");
        const preservePid = pidAttr ? Number(pidAttr) : null;
        const dateVal = document.getElementById("bilValDate")?.value || "";
        const todayUtc = new Date().toISOString().slice(0, 10);
        const effUtc = dateVal === todayUtc ? new Date().toISOString().slice(0, 19) + "Z" : dateVal;
        const payload = {
          project_id: preservePid,
          category: document.getElementById("bilValCategory")?.value.trim() || "",
          scope_id: document.getElementById("bilValScope")?.value.trim() || "",
          label: document.getElementById("bilValLabel")?.value.trim() || "",
          effective_at: effUtc,
          quantity: document.getElementById("bilValQty")?.value,
          unit_price: document.getElementById("bilValPrice")?.value,
          currency: document.getElementById("bilValCurr")?.value || "USD",
          status: document.getElementById("bilValStatus")?.value || "holding",
          reason: document.getElementById("bilValReason")?.value.trim() || "",
        };
        await billingApi.createValuation(payload);
        showToast("账号资产快照已保存", "ok");
        closeDrawer();
        await refreshBillingView();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "billing-run-gas-sync" || action === "billing-gas-sync-next") {
      if (actionEl.disabled) return;
      const prevTxt = actionEl.textContent;
      actionEl.disabled = true;
      actionEl.textContent = "同步中...";
      try {
        const cursor = action === "billing-gas-sync-next" ? Number(actionEl.getAttribute("data-cursor") || 0) : 0;
        const mode = document.getElementById("bilSyncMode")?.value || "scan";
        const payload = {
          project_id: Number(document.getElementById("bilSyncProject")?.value),
          mode,
          network: document.getElementById("bilSyncNetwork")?.value || "BSC",
          tx_hashes_text: mode === "paste" ? document.getElementById("bilSyncHashes")?.value || "" : "",
          custom_rpc_url: document.getElementById("bilSyncCustomRpc")?.value.trim() || "",
          max_txs: Math.min(100, Math.max(1, Number(document.getElementById("bilSyncMaxTxs")?.value || 50))),
          cursor,
          include_invites: Boolean(document.getElementById("bilSyncInvitesChk")?.checked),
        };
        const res = await billingApi.syncGas(payload);
        if (store.drawer?.kind === "billing-gas-sync") {
          store.drawer.projectId = String(payload.project_id);
          store.drawer.mode = payload.mode;
          store.drawer.network = payload.network;
          store.drawer.txHashesText = payload.tx_hashes_text;
          store.drawer.customRpcUrl = payload.custom_rpc_url;
          store.drawer.maxTxs = payload.max_txs;
          store.drawer.includeInvites = payload.include_invites;
          store.drawer.result = res;
        }
        showToast(`链上同步完成：新增 ${res.synced} 笔，跳过 ${res.already_synced} 笔`, "ok");
        await refreshBillingView();
        renderDrawer();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      } finally {
        actionEl.disabled = false;
        actionEl.textContent = prevTxt;
      }
      return;
    }
    if (action === "billing-sync-all-gas") {
      if (actionEl.disabled) return;
      const prevTxt = actionEl.textContent;
      actionEl.disabled = true;
      actionEl.textContent = "同步中...";
      try {
        const res = await billingApi.syncAllGas();
        if (res.skipped_busy) {
          showToast("后台正在执行真Gas同步，请稍后再试", "warn");
        } else {
          const errSuffix = res.total_errors > 0 ? `，异常 ${res.total_errors} 条` : "";
          showToast(
            `已扫描 ${res.projects_checked} 个真Gas项目：新增 ${res.total_synced} 笔，跳过 ${res.total_already_synced} 笔${errSuffix}`,
            res.total_errors > 0 ? "warn" : "ok"
          );
        }
        await refreshBillingView();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      } finally {
        actionEl.disabled = false;
        actionEl.textContent = prevTxt;
      }
      return;
    }
    if (action === "billing-save-project") {
      try {
        const pid = actionEl.getAttribute("data-id");
        const payload = {
          display_name: document.getElementById("bilProjName")?.value.trim() || "",
          network: document.getElementById("bilProjNet")?.value.trim() || "BSC",
          gas_symbol: document.getElementById("bilProjSym")?.value.trim() || "BNB",
          stage: document.getElementById("bilProjStage")?.value || "farming",
          note: document.getElementById("bilProjNote")?.value.trim() || "",
        };
        const archChk = document.getElementById("bilProjArch");
        if (pid && archChk) payload.archived = archChk.checked;
        if (pid) await billingApi.updateProject(Number(pid), payload);
        else await billingApi.createProject(payload);
        showToast("项目计费配置已保存", "ok");
        closeDrawer();
        await refreshBillingView();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "billing-save-quote") {
      try {
        await billingApi.createQuote({
          base_asset: document.getElementById("bilQuoteAsset")?.value.trim() || "USD",
          quote_currency: document.getElementById("bilQuoteCurr")?.value || "CNY",
          rate: document.getElementById("bilQuoteRate")?.value,
          source: "manual",
        });
        showToast("报价快照已追加", "ok");
        await refreshBillingView();
        renderDrawer();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "billing-refresh-quotes") {
      const prevText = actionEl.textContent;
      actionEl.disabled = true;
      actionEl.textContent = "同步中...";
      try {
        const res = await billingApi.refreshQuotes();
        const cnt = Array.isArray(res?.updated) ? res.updated.length : 0;
        const warn = Array.isArray(res?.errors) && res.errors.length > 0 ? `（部分源降级或失败 ${res.errors.length} 项）` : "";
        showToast(`已同步 ${cnt} 项实时汇率/币价${warn}`, "ok");
        await refreshBillingView();
        renderDrawer();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      } finally {
        actionEl.disabled = false;
        actionEl.textContent = prevText;
      }
      return;
    }

    if (action === "toggle-theme") {
      setTheme(store.theme === "dark" ? "light" : "dark");
      renderTopbar();
      return;
    }

    if (action === "toggle-proxy-popover") {
      store.proxyPopoverOpen = !store.proxyPopoverOpen;
      renderTopbar();
      if (store.proxyPopoverOpen) refreshProxyPool(false);
      return;
    }

    if (action === "refresh-proxy") {
      try {
        const res = await afApi.refreshProxyPool();
        showToast(res.message || "已受理代理池探活", "ok");
        await refreshProxyPool(true);
        setTimeout(() => refreshProxyPool(true), 2500);
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }

    if (action === "back-to-today") {
      store.afDate = store.af?.utc_today || "";
      store.dateSwitching = true;
      store.accountsData = null;
      store.selectedAccountIndices.clear();
      store.selectedAccountSnapshotVer = "";
      renderMatrix();
      renderWorkbench({ headerOnly: true });
      refreshOverview(true);
      return;
    }

    if (action === "restart-scheduler") {
      try {
        const res = await afApi.restartScheduler();
        showToast(res.message, res.ok ? "ok" : "err");
        setTimeout(() => refreshOverview(true), 1200);
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }

    if (action === "set-af-filter") {
      store.afFilter = actionEl.getAttribute("data-filter") || "all";
      renderMatrix();
      return;
    }

    if (action === "wb-run-default") {
      const p = selectedProject();
      if (p) executeRun(p.id, {});
      return;
    }

    if (action === "wb-stop") {
      const tid = actionEl.getAttribute("data-task-id");
      if (tid) executeStop(tid, false);
      return;
    }

    if (action === "wb-kill") {
      const tid = actionEl.getAttribute("data-task-id");
      if (tid) executeStop(tid, true);
      return;
    }

    if (action === "switch-wb-tab") {
      const tab = actionEl.getAttribute("data-tab");
      if (!tab || tab === store.workbenchTab) return;
      store.workbenchTab = tab;
      renderWorkbench();
      const p = selectedProject();
      if (!p) return;
      if (tab === "logs") refreshLogs(true);
      else if (tab === "run") loadCliAndMaybeAccounts(p.id);
      else if (tab === "accounts") refreshAccounts(true);
      return;
    }

    if (action === "set-log-mode") {
      store.logMode = actionEl.getAttribute("data-mode") || "project";
      store.logContent = "";
      store.logScrollLocked = false;
      renderWorkbench();
      refreshLogs(false);
      return;
    }

    if (action === "filter-auth-logs") {
      store.logMode = "project";
      store.logLevel = "auth";
      renderWorkbench();
      refreshLogs(false);
      return;
    }

    if (action === "toggle-log-pause") {
      store.logPaused = !store.logPaused;
      renderWorkbench();
      if (!store.logPaused) refreshLogs(true);
      return;
    }

    if (action === "copy-log") {
      navigator.clipboard.writeText(store.logContent || "").then(() => showToast("已复制日志内容", "ok"));
      return;
    }

    if (action === "refresh-log") {
      refreshLogs(false);
      return;
    }

    if (action === "scroll-log-bottom") {
      store.logScrollLocked = false;
      const vp = document.getElementById("wbLogViewport");
      if (vp) vp.scrollTop = vp.scrollHeight;
      document.getElementById("wbScrollBottomBtn")?.classList.add("hidden");
      return;
    }

    if (action === "cr-range-mode") {
      const p = selectedProject();
      if (!p || !store.runDrafts[p.id]) return;
      const mode = actionEl.getAttribute("data-mode") || "all";
      store.runDrafts[p.id].rangeMode = mode;
      if (mode === "failed") {
        const acct = store.accountsData && store.accountsData.task_id === p.id ? store.accountsData : null;
        store.runDrafts[p.id].rangeSpec = acct?.failed_range || "";
      }
      renderWorkbench();
      updateCustomRunPreview(p.id);
      return;
    }

    if (action === "submit-custom-run") {
      const p = selectedProject();
      if (!p || !store.runDrafts[p.id]) return;
      const structured = buildStructuredFromDraft(p.id, store.runDrafts[p.id]);
      if (!structured) {
        renderWorkbench();
        return;
      }
      const ok = await executeRun(p.id, { structured });
      if (ok) {
        store.workbenchTab = "logs";
        store.logMode = "project";
        store.logScrollLocked = false;
        renderWorkbench();
        refreshLogs(true);
      }
      return;
    }

    if (action === "set-acct-filter") {
      store.accountsFilter = actionEl.getAttribute("data-filter") || "all";
      renderWorkbench();
      return;
    }

    if (action === "rerun-failed-accounts") {
      const p = selectedProject();
      const acct = store.accountsData;
      if (!p || !acct || !acct.rerunnable_failed) return;
      const cli = store.cliByTask[p.id] || (await afApi.getTaskCli(p.id));
      store.cliByTask[p.id] = cli;
      const ok = await executeRun(p.id, {
        structured: {
          action: cli.defaults?.action || "daily",
          account_indices: acct.failed_indices,
          snapshot_version: acct.snapshot_version || "",
          workers: cli.defaults?.workers ?? undefined,
        },
      });
      if (ok) {
        store.workbenchTab = "logs";
        renderWorkbench();
        refreshLogs(true);
      }
      return;
    }

    if (action === "rerun-selected-accounts") {
      const p = selectedProject();
      const acct = store.accountsData;
      const indices = Array.from(store.selectedAccountIndices);
      if (!p || !acct || indices.length === 0) return;
      const cli = store.cliByTask[p.id] || (await afApi.getTaskCli(p.id));
      store.cliByTask[p.id] = cli;
      const ok = await executeRun(p.id, {
        structured: {
          action: cli.defaults?.action || "daily",
          account_indices: indices,
          snapshot_version: acct.snapshot_version || "",
          workers: cli.defaults?.workers ?? undefined,
        },
      });
      if (ok) {
        store.workbenchTab = "logs";
        renderWorkbench();
        refreshLogs(true);
      }
      return;
    }

    // Drawers
    if (action === "close-drawer") {
      closeDrawer();
      return;
    }

    if (action === "open-task-config") {
      const tid = actionEl.getAttribute("data-task-id");
      const p = (store.af?.daily_report?.projects || []).find((x) => x.id === tid);
      if (!p) return;
      store.drawer = {
        kind: "task-config",
        task: { ...p },
        configEtag: store.af?.config_etag || "",
        returnFocusEl: actionEl,
      };
      renderDrawer();
      return;
    }

    if (action === "cfg-save") {
      const tid = actionEl.getAttribute("data-task-id");
      const etag = store.drawer?.kind === "task-config" ? (store.drawer.configEtag || "") : "";
      const payload = {
        name: document.getElementById("cfgNameInput")?.value.trim(),
        utc_time: document.getElementById("cfgUtcInput")?.value.trim(),
        timeout_minutes: Number(document.getElementById("cfgTimeoutInput")?.value) || 120,
        retry: Number(document.getElementById("cfgRetryInput")?.value) || 0,
        args: document.getElementById("cfgArgsInput")?.value.trim(),
        enabled: document.getElementById("cfgEnabledChk")?.checked,
        config_etag: etag,
      };
      try {
        const res = await afApi.updateTask(tid, payload);
        showToast(res.message, "ok");
        closeDrawer();
        refreshOverview(true);
      } catch (err) {
        showToast(err.message, err.status === 409 ? "warn" : "err");
      }
      return;
    }

    if (action === "cfg-toggle-archive") {
      const tid = actionEl.getAttribute("data-task-id");
      const archived = actionEl.getAttribute("data-archived") === "true";
      const etag = store.drawer?.kind === "task-config" ? (store.drawer.configEtag || "") : "";
      try {
        const res = await afApi.updateTask(tid, {
          archived,
          enabled: false,
          config_etag: etag,
        });
        showToast(archived ? `已归档 ${tid}` : `已从归档恢复 ${tid}（当前为暂停状态）`, "ok");
        closeDrawer();
        refreshOverview(true);
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }

    if (action === "cfg-reset-today") {
      const tid = actionEl.getAttribute("data-task-id");
      try {
        const res = await afApi.resetToday(tid, store.af?.report_date || store.afDate);
        showToast(res.message, "ok");
        refreshOverview(true);
      } catch (err) {
        showToast(err.message, err.status === 409 ? "warn" : "err");
      }
      return;
    }

    if (action === "open-settings") {
      try {
        const settings = await hubApi.getSettings();
        store.drawer = { kind: "settings", settings, reportPreview: "", returnFocusEl: actionEl };
        renderDrawer();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }

    if (action === "st-save") {
      const payload = {
        panel_url: document.getElementById("stPanelUrl")?.value.trim(),
        panel_password: document.getElementById("stPanelPassword")?.value.trim(),
        auto_git_sync_minutes: document.getElementById("stAutoGitMins")?.value,
        billing_auto_gas_sync_enabled: document.getElementById("stAutoGasEnabled")?.checked,
        billing_auto_gas_sync_minutes: document.getElementById("stAutoGasMins")?.value,
        daily_report_time: document.getElementById("stDailyTime")?.value.trim() || "21:00",
        log_retention_days: document.getElementById("stRetention")?.value,
        daily_report_enabled: document.getElementById("stDailyEnabled")?.checked,
        notify_on_auth_expired: document.getElementById("stNotifyAuth")?.checked,
        notify_on_failure: document.getElementById("stNotifyFail")?.checked,
        bark_url: document.getElementById("stBark")?.value.trim(),
        feishu_webhook: document.getElementById("stFeishu")?.value.trim(),
        wecom_webhook: document.getElementById("stWecom")?.value.trim(),
        dingtalk_webhook: document.getElementById("stDingtalk")?.value.trim(),
        telegram_bot_token: document.getElementById("stTgToken")?.value.trim(),
        telegram_chat_id: document.getElementById("stTgChat")?.value.trim(),
        custom_webhook: document.getElementById("stCustom")?.value.trim(),
      };
      try {
        await hubApi.saveSettings(payload);
        showToast("设置已保存并生效", "ok");
        closeDrawer();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }

    if (action === "st-test-notify") {
      try {
        const res = await hubApi.testNotify();
        const cnt = Object.keys(res.channels || {}).length;
        showToast(cnt > 0 ? `已向 ${cnt} 个通道发送测试推送` : "请先保存至少一个推送通道", "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }

    if (action === "st-daily-report") {
      try {
        const res = await hubApi.sendDailyReport();
        if (store.drawer?.kind === "settings") {
          store.drawer.reportPreview = `${res.title}\n\n${res.body}`;
          renderDrawer();
        }
        showToast("今日日报已生成/触发推送", "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }

    // Secondary Hub View Actions
    if (action === "hub-set-filter") {
      store.hubFilter = actionEl.getAttribute("data-filter") || "all";
      refreshHubView();
      return;
    }
    if (action === "hub-sync-all") {
      try {
        const res = await hubApi.syncAllGit();
        showToast(`检查 ${res.count} 个仓库`, "ok");
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-open-create") {
      store.drawer = { kind: "hub-project", project: {} };
      renderDrawer();
      return;
    }
    if (action === "hub-edit") {
      try {
        const p = await hubApi.getProject(Number(actionEl.getAttribute("data-id")));
        store.drawer = { kind: "hub-project", project: p };
        renderDrawer();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-save-project") {
      const id = document.getElementById("hubPmId")?.value;
      const payload = {
        name: document.getElementById("hubPmName")?.value.trim(),
        category: document.getElementById("hubPmCategory")?.value.trim() || "默认",
        description: document.getElementById("hubPmDesc")?.value.trim(),
        mode: document.getElementById("hubPmMode")?.value,
        cron_expr: document.getElementById("hubPmCron")?.value.trim(),
        workdir: document.getElementById("hubPmWorkdir")?.value.trim(),
        command: document.getElementById("hubPmCommand")?.value.trim(),
        timeout_seconds: Number(document.getElementById("hubPmTimeout")?.value) || 600,
        git_repo_url: document.getElementById("hubPmGitUrl")?.value.trim(),
        git_branch: document.getElementById("hubPmGitBranch")?.value.trim() || "main",
        git_root: document.getElementById("hubPmGitRoot")?.value.trim(),
        post_sync_command: document.getElementById("hubPmPostSync")?.value.trim(),
        auto_sync_before_run: document.getElementById("hubPmAutoSync")?.checked,
        auth_expired_exit_code: Number(document.getElementById("hubPmAuthCode")?.value) || 41,
        auth_expired_pattern: document.getElementById("hubPmAuthPat")?.value.trim(),
        relogin_command: document.getElementById("hubPmRelogin")?.value.trim(),
        qr_image_path: document.getElementById("hubPmQrPath")?.value.trim(),
        enabled: document.getElementById("hubPmEnabled")?.checked,
      };
      try {
        if (id) await hubApi.updateProject(Number(id), payload);
        else await hubApi.createProject(payload);
        showToast("扩展项目已保存", "ok");
        closeDrawer();
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-run") {
      try {
        const res = await hubApi.runProject(Number(actionEl.getAttribute("data-id")));
        showToast(res.message || "已触发", "ok");
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-stop") {
      try {
        const res = await hubApi.stopProject(Number(actionEl.getAttribute("data-id")));
        showToast(res.message || "已停止", "ok");
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-sync") {
      try {
        const res = await hubApi.syncProject(Number(actionEl.getAttribute("data-id")));
        showToast(res.message, res.ok ? "ok" : "err");
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-archive") {
      try {
        const id = Number(actionEl.getAttribute("data-id"));
        const archived = actionEl.getAttribute("data-archived") === "true";
        await hubApi.updateProject(id, { archived, enabled: !archived });
        showToast(archived ? "已归档" : "已恢复", "ok");
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-delete") {
      try {
        const res = await hubApi.deleteProject(Number(actionEl.getAttribute("data-id")));
        showToast(res.message, "ok");
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-auth") {
      try {
        const p = await hubApi.getProject(Number(actionEl.getAttribute("data-id")), true);
        store.drawer = { kind: "hub-auth", project: p, authTab: "cookie", qrUrl: "", reloginLog: "" };
        renderDrawer();
      } catch (err) {
        if (err.status !== 401) showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-auth-tab") {
      if (store.drawer?.kind === "hub-auth") {
        store.drawer.authTab = actionEl.getAttribute("data-tab") || "cookie";
        renderDrawer();
      }
      return;
    }
    if (action === "hub-add-secret") {
      const box = document.getElementById("hubSecretsBox");
      if (box) {
        const div = document.createElement("div");
        div.className = "hub-secret-row";
        div.style.cssText = "display:grid;grid-template-columns:1fr 1.5fr auto;gap:6px;";
        div.innerHTML = `<input class="input mono hub-sec-key" placeholder="变量名" /><input class="input mono hub-sec-val" placeholder="凭证值" /><button type="button" class="btn btn-danger btn-xs" data-action="hub-del-secret">删</button>`;
        box.appendChild(div);
      }
      return;
    }
    if (action === "hub-del-secret") {
      actionEl.closest(".hub-secret-row")?.remove();
      return;
    }
    if (action === "hub-save-auth") {
      try {
        const id = Number(actionEl.getAttribute("data-id"));
        const rerun = actionEl.getAttribute("data-rerun") === "true";
        const secrets = {};
        document.querySelectorAll("#hubSecretsBox .hub-secret-row").forEach((row) => {
          const k = row.querySelector(".hub-sec-key")?.value.trim();
          const v = row.querySelector(".hub-sec-val")?.value ?? "";
          if (k) secrets[k] = v;
        });
        const res = await hubApi.updateAuth(id, {
          secrets,
          auth_file_path: document.getElementById("hubAuthFilePath")?.value.trim() || "",
          auth_file_content: document.getElementById("hubAuthFileContent")?.value || "",
          rerun_after_save: rerun,
        });
        showToast(res.message, "ok");
        closeDrawer();
        refreshHubView();
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-trigger-relogin") {
      try {
        const id = Number(actionEl.getAttribute("data-id"));
        const res = await hubApi.triggerRelogin(id);
        showToast(res.message, "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-refresh-qr") {
      try {
        const id = Number(actionEl.getAttribute("data-id"));
        const p = await hubApi.getProject(id);
        const runs = await hubApi.getRuns(id, 5);
        const reloginRun = runs.find((r) => r.trigger_type === "relogin") || runs[0];
        let reloginLog = "";
        if (reloginRun) {
          const lr = await hubApi.getRunLog(reloginRun.id);
          reloginLog = lr.log || "";
        }
        if (store.drawer?.kind === "hub-auth" && Number(store.drawer.project?.id) === id) {
          store.drawer.qrUrl = p.qr_available ? `/api/projects/${id}/qr?t=${Date.now()}` : "";
          store.drawer.reloginLog = reloginLog;
          renderDrawer();
        }
      } catch (err) {
        showToast(err.message, "err");
      }
      return;
    }
    if (action === "hub-log" || action === "hub-run-row-log") {
      try {
        const pid = Number(actionEl.getAttribute("data-id") || actionEl.getAttribute("data-proj-id"));
        const runId = actionEl.getAttribute("data-run-id");
        const runs = await hubApi.getRuns(pid, 25);
        const chosen = runId ? Number(runId) : runs[0]?.id;
        let logText = "(无运行记录)";
        let meta = "";
        if (chosen) {
          const lr = await hubApi.getRunLog(chosen);
          logText = lr.log || "(无输出)";
          meta = `状态 ${lr.run.status} · 退出码 ${lr.run.exit_code ?? "--"}`;
        }
        store.drawer = {
          kind: "hub-log",
          title: runs[0]?.project_name || `项目 #${pid}`,
          runs,
          selectedRunId: chosen,
          meta,
          log: logText,
        };
        renderDrawer();
      } catch (err) {
        showToast(err.message, "err");
      }
    }
  });

  // Keyboard support for matrix cards
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && store.drawer) {
      closeDrawer();
      return;
    }
    if ((e.key === "Enter" || e.key === " ") && e.target.classList?.contains("m-card")) {
      e.preventDefault();
      selectTask(e.target.getAttribute("data-task-id"));
    }
  });

  // Delegated change/input listeners
  document.addEventListener("change", async (e) => {
    const t = e.target;
    if (t.id === "afDatePicker") {
      store.afDate = t.value;
      store.dateSwitching = true;
      store.accountsData = null;
      store.selectedAccountIndices.clear();
      store.selectedAccountSnapshotVer = "";
      renderMatrix();
      renderWorkbench({ headerOnly: true });
      refreshOverview(true);
    } else if (t.id === "afSortSelect") {
      store.afSortMode = t.value;
      localStorage.setItem("af_sort", t.value);
      renderMatrix();
    } else if (t.id === "afShowArchivedChk") {
      store.afShowArchived = t.checked;
      renderMatrix();
      renderTopbar();
    } else if (t.id === "wbEnableSwitch") {
      const p = selectedProject();
      if (!p) return;
      try {
        const res = await afApi.updateTask(p.id, {
          enabled: t.checked,
          config_etag: store.af?.config_etag || "",
        });
        showToast(res.message, "ok");
        refreshOverview(true);
      } catch (err) {
        t.checked = !t.checked;
        showToast(err.message, "err");
      }
    } else if (t.id === "wbLogFileSelect") {
      const p = selectedProject();
      if (store.logMode === "system") store.logSystemPath = t.value;
      else if (p) store.logPathByTask[p.id] = t.value;
      store.logScrollLocked = false;
      refreshLogs(false);
    } else if (t.id === "wbLogLevelSelect") {
      store.logLevel = t.value;
      refreshLogs(false);
    } else if (t.id === "wbLogLinesSelect") {
      store.logLines = Number(t.value) || 250;
      refreshLogs(false);
    } else if (t.id === "crActionSelect" || t.id === "crForceChk") {
      const p = selectedProject();
      if (!p || !store.runDrafts[p.id]) return;
      if (t.id === "crActionSelect") store.runDrafts[p.id].action = t.value;
      else store.runDrafts[p.id].forceFlag = t.checked;
      updateCustomRunPreview(p.id);
    } else if (t.classList?.contains("acct-row-chk")) {
      const idx = Number(t.getAttribute("data-index"));
      if (idx > 0) {
        if (t.checked) store.selectedAccountIndices.add(idx);
        else store.selectedAccountIndices.delete(idx);
        renderWorkbench();
      }
    } else if (t.id === "acctSelectAllChk") {
      document.querySelectorAll(".acct-row-chk:not(:disabled)").forEach((chk) => {
        const idx = Number(chk.getAttribute("data-index"));
        if (idx > 0) {
          chk.checked = t.checked;
          if (t.checked) store.selectedAccountIndices.add(idx);
          else store.selectedAccountIndices.delete(idx);
        }
      });
      renderWorkbench();
    } else if (t.id === "hubDatePicker") {
      store.hubDate = t.value;
      refreshHubView();
    } else if (t.getAttribute("data-action") === "hub-toggle-enabled") {
      try {
        const id = Number(t.getAttribute("data-id"));
        await hubApi.updateProject(id, { enabled: t.checked });
        showToast(t.checked ? "已启用" : "已暂停", "ok");
        refreshHubView();
      } catch (err) {
        t.checked = !t.checked;
        showToast(err.message, "err");
      }
    } else if (t.id === "hubPmMode") {
      document.getElementById("hubPmCronWrap")?.classList.toggle("hidden", t.value !== "cron");
    } else if (t.id === "hubRunLogSelect" && store.drawer?.kind === "hub-log") {
      try {
        const lr = await hubApi.getRunLog(Number(t.value));
        store.drawer.selectedRunId = Number(t.value);
        store.drawer.log = lr.log || "(无输出)";
        store.drawer.meta = `状态 ${lr.run.status} · 退出码 ${lr.run.exit_code ?? "--"}`;
        renderDrawer();
      } catch (err) {
        showToast(err.message, "err");
      }
    } else if (t.id === "cfgEnabledChk") {
      renderTaskConfigDiff();
    } else if (t.id === "billingProjectFilter") {
      store.billing.projectId = t.value;
      refreshBillingView();
    } else if (t.id === "billingShowArchivedChk") {
      store.billing.showArchived = t.checked;
      refreshBillingView();
    } else if (t.id === "billingShowValHistChk") {
      store.billing.showValHistory = t.checked;
      renderBillingView();
    } else if (t.id === "bilEntKind" || t.id === "bilEntProject") {
      const k = document.getElementById("bilEntKind")?.value || "gas";
      const selPid = document.getElementById("bilEntProject")?.value;
      const projs = store.billing.data?.all_projects || store.billing.data?.projects || [];
      const curProj = projs.find((p) => String(p.id) === String(selPid));
      const isGas = k === "gas";
      const isInc = k === "income";
      document.getElementById("bilEntGasNetWrap")?.classList.toggle("hidden", !isGas);
      document.getElementById("bilEntGasTxWrap")?.classList.toggle("hidden", !isGas);
      document.getElementById("bilEntTestnetWrap")?.classList.toggle("hidden", !isGas);
      document.getElementById("bilEntPriceWrap")?.classList.toggle("hidden", isGas);
      document.getElementById("bilEntFxWrap")?.classList.toggle("hidden", isGas);
      const hasBatches = Boolean(document.getElementById("bilEntReduceScope")?.options?.length > 1);
      document.getElementById("bilEntReduceWrap")?.classList.toggle("hidden", !(isInc && hasBatches));
      document.getElementById("bilEntReduceQtyWrap")?.classList.toggle("hidden", !(isInc && hasBatches));
      const netEl = document.getElementById("bilEntNetwork");
      const assetEl = document.getElementById("bilEntAsset");
      if (t.id === "bilEntProject" || t.id === "bilEntKind") {
        if (netEl) netEl.value = isGas ? (curProj?.network || "BSC") : "";
        if (assetEl) assetEl.value = isGas ? (curProj?.gas_symbol || "BNB") : "USDT";
      }
      if (isGas) {
        const prEl = document.getElementById("bilEntPrice");
        const fxEl = document.getElementById("bilEntFx");
        if (prEl) prEl.value = "";
        if (fxEl) fxEl.value = "";
      } else {
        const txEl = document.getElementById("bilEntTx");
        if (txEl) txEl.value = "";
      }
      if (t.id === "bilEntKind") {
        const catEl = document.getElementById("bilEntCategory");
        if (catEl) catEl.value = isGas ? "gas" : isInc ? "airdrop" : "email";
      }
    } else if (t.id === "bilSyncProject" && store.drawer?.kind === "billing-gas-sync") {
      store.drawer.projectId = t.value;
      delete store.drawer.network;
      delete store.drawer.mode;
      delete store.drawer.result;
      renderDrawer();
    } else if (t.id === "bilSyncMode") {
      const mode = t.value === "paste" ? "paste" : "scan";
      if (store.drawer?.kind === "billing-gas-sync") store.drawer.mode = mode;
      document.getElementById("bilSyncInvitesWrap")?.classList.toggle("hidden", mode !== "scan");
      document.getElementById("bilSyncPasteWrap")?.classList.toggle("hidden", mode !== "paste");
    }
  });

  document.addEventListener("input", (e) => {
    const t = e.target;
    if (t.id === "afSearchInput") {
      store.afSearch = t.value;
      renderMatrix();
    } else if (t.id === "wbLogQueryInput") {
      store.logQuery = t.value;
      clearTimeout(previewDebounce);
      previewDebounce = setTimeout(() => refreshLogs(true), 220);
    } else if (t.id === "crCustomRangeInput" || t.id === "crWorkersInput") {
      const p = selectedProject();
      if (!p || !store.runDrafts[p.id]) return;
      if (t.id === "crCustomRangeInput") store.runDrafts[p.id].rangeSpec = t.value;
      else store.runDrafts[p.id].workers = t.value;
      clearTimeout(previewDebounce);
      previewDebounce = setTimeout(() => updateCustomRunPreview(p.id), 220);
    } else if (t.id && t.id.startsWith("cfg")) {
      renderTaskConfigDiff();
    } else if (t.id === "hubSearchInput") {
      store.hubSearch = t.value;
      renderHubView();
    } else if (t.id === "billingSearchInput") {
      store.billing.search = t.value;
      renderBillingView();
    }
  });

  // Detect user scroll inside log viewport to auto-lock scroll bottom
  document.getElementById("afWorkbench")?.addEventListener(
    "scroll",
    (e) => {
      const vp = e.target;
      if (vp?.id !== "wbLogViewport") return;
      const dist = vp.scrollHeight - vp.scrollTop - vp.clientHeight;
      const locked = dist > 36;
      if (locked !== store.logScrollLocked) {
        store.logScrollLocked = locked;
        document.getElementById("wbScrollBottomBtn")?.classList.toggle("hidden", !locked);
      }
    },
    true
  );

  // Close drawer on backdrop click
  document.getElementById("drawerBackdrop")?.addEventListener("click", (e) => {
    if (e.target.id === "drawerBackdrop") closeDrawer();
  });

  // Pause & abort polling when tab is hidden; resume immediately on visible
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      clearTimeout(overviewTimer);
      clearTimeout(logTimer);
      clearTimeout(hubPollTimer);
      store.inFlight.overview?.abort();
      store.inFlight.logs?.abort();
      store.inFlight.hub?.abort();
      store.inFlight.billing?.abort();
    } else {
      if (store.mainView === "af") {
        refreshOverview(true);
        refreshProxyPool(true);
        if (store.workbenchTab === "logs" && !store.logPaused) refreshLogs(true);
      } else if (store.mainView === "billing") {
        refreshBillingView();
      } else {
        refreshHubView();
      }
    }
  });
}

function boot() {
  renderTopbar();
  renderMatrix();
  renderWorkbench();
  initSplitter();
  attachEvents();
  refreshOverview(true);
  refreshProxyPool(true);
}

boot();
