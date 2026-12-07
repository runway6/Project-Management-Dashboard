import { icon } from "../icons.js";
import { store } from "../store.js";
import {
  appendHighlightedText,
  classifyLogLine,
  compressIndices,
  escapeHtml,
  formatCompactNum,
  utcToBeijing,
} from "../utils.js";

function selectedProject() {
  const list = store.af?.daily_report?.projects || [];
  return list.find((p) => p.id === store.selectedTaskId) || null;
}

function getLogOptions(proj) {
  if (store.logMode === "system") {
    const sysLogs = [...(store.af?.system_logs || [])];
    if (!sysLogs.some((f) => (f.rel_path || f.name) === "mobile_control.log")) {
      sysLogs.push({ name: "mobile_control.log", rel_path: "mobile_control.log" });
    }
    return sysLogs.map((f) => ({
      value: f.rel_path || f.name,
      label: f.name || f.rel_path,
    }));
  }
  const list = [];
  if (proj?.today_log_rel) {
    list.push({ value: proj.today_log_rel, label: proj.today_log_rel });
  }
  const projFiles = store.af?.project_logs?.[proj?.id] || [];
  for (const f of projFiles) {
    const rp = f.rel_path || f.name;
    if (rp && !list.some((o) => o.value === rp)) {
      list.push({ value: rp, label: rp });
    }
  }
  return list;
}

export function getActiveLogPath(proj) {
  if (store.logMode === "system") {
    const opts = getLogOptions(proj);
    if (store.logSystemPath && opts.some((o) => o.value === store.logSystemPath)) {
      return store.logSystemPath;
    }
    return opts[0]?.value || "mobile_control.log";
  }
  if (!proj) return "";
  const saved = store.logPathByTask[proj.id];
  const opts = getLogOptions(proj);
  if (saved && opts.some((o) => o.value === saved)) return saved;
  return proj.today_log_rel || opts[0]?.value || "";
}

function renderHeaderHtml(p) {
  const isToday = Boolean(store.af?.is_today) && !store.dateSwitching;
  const writeEnabled = Boolean(store.af?.write_enabled) && !store.dateSwitching;
  const configWritable = Boolean(store.af?.config_writable) && !store.dateSwitching;
  const atomicWarn = Boolean(store.af?.config_atomic_warning);
  const busy = store.busyTasks.has(p.id);
  const bjTime = p.shanghai_time ? String(p.shanghai_time).replace(" (次日)", "+1") : utcToBeijing(p.utc_time);

  return `
    <div class="wb-header">
      <div class="wb-title-group">
        <span class="wb-title">${escapeHtml(p.name)}</span>
        <span class="badge mono">${escapeHtml(p.id)}</span>
        <span class="badge mono">${escapeHtml(p.type || "python")}</span>
        <span class="badge mono" title="UTC ${escapeHtml(p.utc_time)} · 北京 ${escapeHtml(bjTime)}">北京 ${escapeHtml(bjTime)}</span>
        ${
          isToday
            ? `<label class="switch" title="${!configWritable ? "双机只读发布目录不可在此开关" : atomicWarn ? "热切换每日自动调度（下次从 Windows 发版将被覆盖）" : "启用/暂停每日自动调度"}">
                <input type="checkbox" id="wbEnableSwitch" ${p.enabled && !p.archived ? "checked" : ""} ${!configWritable || p.archived ? "disabled" : ""} />
                <span>自动调度</span>
              </label>`
            : ""
        }
      </div>
      <div class="wb-actions">
        ${
          !isToday
            ? `
              <span class="badge badge-warn">历史只读视图</span>
              <button type="button" class="btn btn-primary btn-xs" data-action="back-to-today">回到今日</button>
            `
            : `
              <button type="button" class="btn btn-primary btn-xs" data-action="wb-run-default" ${p.is_running || busy || !writeEnabled ? "disabled" : ""}>
                ${icon("play")}
                <span>运行默认</span>
              </button>
              ${
                p.is_running
                  ? `
                    <button type="button" class="btn btn-warn btn-xs" data-action="wb-stop" data-task-id="${escapeHtml(p.id)}" ${busy || !writeEnabled ? "disabled" : ""}>
                      ${icon("stop")}
                      <span>停止</span>
                    </button>
                    <span class="danger-zone">
                      <button type="button" class="btn btn-danger btn-xs" data-action="wb-kill" data-task-id="${escapeHtml(p.id)}" ${busy || !writeEnabled ? "disabled" : ""}>
                        ${icon("alert")}
                        <span>强杀</span>
                      </button>
                    </span>
                  `
                  : ""
              }
              <button type="button" class="btn btn-xs" data-action="open-task-config" data-task-id="${escapeHtml(p.id)}">
                ${icon("sliders")}
                <span>配置</span>
              </button>
            `
        }
      </div>
    </div>
  `;
}

function renderTabsBarHtml(p) {
  const acctTotal = Number(p.total || 0);
  const tabList = [
    ["logs", "实时日志", "terminal", ""],
    ["run", "自定义运行", "bolt", ""],
    ["accounts", "账号明细", "list", acctTotal > 0 ? String(acctTotal) : ""],
  ];
  return `
    <div class="wb-tabs-bar">
      <div class="wb-tabs" role="tablist">
        ${tabList
          .map(
            ([id, label, ic, count]) => `
            <button type="button" class="wb-tab ${store.workbenchTab === id ? "active" : ""}" data-action="switch-wb-tab" data-tab="${id}">
              ${icon(ic)}
              <span>${label}</span>
              ${count ? `<span class="filter-count">${count}</span>` : ""}
            </button>`
          )
          .join("")}
      </div>
      <div class="muted-text mono" style="font-size:11px;" id="wbTabRightMeta"></div>
    </div>
  `;
}

export function renderLogViewportOnly() {
  const viewport = document.getElementById("wbLogViewport");
  if (!viewport) return;

  const metaEl = document.getElementById("wbTabRightMeta");
  if (metaEl && store.logMeta) {
    metaEl.textContent = store.logMeta.exists
      ? `${store.logMeta.rel_path} · ${(store.logMeta.size_bytes / 1024).toFixed(1)} KB`
      : `${store.logMeta.rel_path} (未生成)`;
  }

  const scrollBottomBtn = document.getElementById("wbScrollBottomBtn");
  if (scrollBottomBtn) {
    scrollBottomBtn.classList.toggle("hidden", !store.logScrollLocked);
  }

  const prevScrollTop = viewport.scrollTop;
  const frag = document.createDocumentFragment();
  const text = store.logContent || "";
  if (!text) {
    const empty = document.createElement("div");
    empty.className = "log-line lv-muted";
    empty.textContent = store.logMeta?.exists === false ? "(日志文件尚未生成)" : "(无匹配日志输出)";
    frag.appendChild(empty);
  } else {
    const lines = text.split(/\r?\n/);
    for (const ln of lines) {
      const cleanLn = ln.replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "");
      const div = document.createElement("div");
      const cls = classifyLogLine(cleanLn);
      div.className = cls ? `log-line ${cls}` : "log-line";
      appendHighlightedText(div, cleanLn, store.logQuery);
      frag.appendChild(div);
    }
  }

  viewport.replaceChildren(frag);
  if (store.logScrollLocked || store.logPaused) {
    viewport.scrollTop = prevScrollTop;
  } else {
    viewport.scrollTop = viewport.scrollHeight;
  }
}

function renderLogsTabHtml(p) {
  const opts = getLogOptions(p);
  const activePath = getActiveLogPath(p);
  const authHint = store.logMode === "project" ? p.auth_hint : null;

  return `
    ${
      authHint
        ? `<div class="auth-hint-bar" id="wbAuthHintBar">
            <span>${icon("key")} 末次运行检测到 <strong>${authHint.count}</strong> 条疑似鉴权/Cookie 异常（重跑清零后自动消警）</span>
            <button type="button" class="btn btn-warn btn-xs" data-action="filter-auth-logs">仅看鉴权报错</button>
          </div>`
        : ""
    }
    <div class="log-toolbar">
      <div class="seg-group">
        <button type="button" class="seg-btn ${store.logMode === "project" ? "active" : ""}" data-action="set-log-mode" data-mode="project">项目日志</button>
        <button type="button" class="seg-btn ${store.logMode === "system" ? "active" : ""}" data-action="set-log-mode" data-mode="system">系统日志</button>
      </div>
      <select class="select mono" id="wbLogFileSelect" style="max-width:260px;">
        ${opts.map((o) => `<option value="${escapeHtml(o.value)}" ${o.value === activePath ? "selected" : ""}>${escapeHtml(o.label)}</option>`).join("")}
      </select>
      <select class="select" id="wbLogLevelSelect">
        <option value="all" ${store.logLevel === "all" ? "selected" : ""}>全部级别</option>
        <option value="error" ${store.logLevel === "error" ? "selected" : ""}>仅报错</option>
        <option value="warn" ${store.logLevel === "warn" ? "selected" : ""}>警告+报错</option>
        <option value="auth" ${store.logLevel === "auth" ? "selected" : ""}>仅鉴权/401</option>
      </select>
      <select class="select tabular-nums" id="wbLogLinesSelect">
        <option value="120" ${store.logLines === 120 ? "selected" : ""}>120 行</option>
        <option value="250" ${store.logLines === 250 ? "selected" : ""}>250 行</option>
        <option value="500" ${store.logLines === 500 ? "selected" : ""}>500 行</option>
      </select>
      <input class="input" id="wbLogQueryInput" type="search" placeholder="关键字过滤/高亮..." value="${escapeHtml(store.logQuery)}" style="flex:1;min-width:140px;" />
      <button type="button" class="btn btn-xs ${store.logPaused ? "btn-warn" : ""}" data-action="toggle-log-pause">
        ${icon("pause")}<span>${store.logPaused ? "继续轮询" : "暂停轮询"}</span>
      </button>
      <button type="button" class="btn btn-xs" data-action="copy-log">${icon("copy")}<span>复制</span></button>
      <button type="button" class="btn btn-xs" data-action="refresh-log">${icon("refresh")}</button>
    </div>
    <div id="wbLogViewport" class="log-viewport"></div>
    <button type="button" id="wbScrollBottomBtn" class="btn btn-primary btn-xs scroll-bottom-fab ${store.logScrollLocked ? "" : "hidden"}" data-action="scroll-log-bottom">
      ${icon("arrowDown")}<span>回到底部</span>
    </button>
  `;
}

function computeRunSig(p) {
  const cli = store.cliByTask[p.id];
  const draft = store.runDrafts[p.id];
  const actionKeys = (cli?.actions || []).map((a) => a.value).join(",");
  return `${p.id}|${Boolean(cli)}|${draft?.rangeMode || ""}|${Boolean(cli?.supports_range)}|${Boolean(cli?.supports_force)}|${cli?.workers_flag || ""}|${actionKeys}`;
}

export function syncRunTabDynamicState(p) {
  if (!p) return;
  const draft = store.runDrafts[p.id];
  if (!draft) return;

  const isToday = Boolean(store.af?.is_today) && !store.dateSwitching;
  const writeEnabled = Boolean(store.af?.write_enabled) && !store.dateSwitching;
  const acct = store.accountsData && store.accountsData.task_id === p.id ? store.accountsData : null;
  const failedCount = acct?.rerunnable_failed ? acct.failed_indices.length : (isToday && p.failed > 0 ? p.failed : 0);
  const canFailedRerun = acct ? acct.rerunnable_failed : false;
  const cli = store.cliByTask[p.id];
  const busy = store.busyTasks.has(p.id);

  const warnEl = document.getElementById("crHistoryWarn");
  if (warnEl) {
    warnEl.classList.toggle("hidden", isToday);
  }

  const failedBtn = document.getElementById("crFailedRangeBtn");
  if (failedBtn) {
    failedBtn.disabled = !cli?.supports_range || !canFailedRerun;
    failedBtn.title = canFailedRerun ? "使用今日日表中的失败账号编号" : "需先加载今日日表且存在失败号";
    failedBtn.textContent = `仅失败号 (${failedCount})`;
  }

  if (draft.rangeMode !== "custom") {
    const rangeTextEl = document.getElementById("crRangePreviewText");
    if (rangeTextEl) {
      rangeTextEl.textContent =
        draft.rangeMode === "all" ? "all" : draft.rangeMode === "head10" ? "1-10" : draft.rangeSpec || "";
    }
  }

  const submitBtn = document.getElementById("crSubmitBtn");
  if (submitBtn) {
    submitBtn.disabled =
      !isToday || !writeEnabled || p.is_running || busy || store.previewPending || Boolean(draft.previewErr);
    const labelEl = submitBtn.querySelector("span");
    if (labelEl) {
      labelEl.textContent = store.previewPending ? "校验参数中..." : "启动自定义运行";
    }
  }

  const previewEl = document.getElementById("crPreviewBox");
  if (previewEl) {
    previewEl.innerHTML = draft.previewErr
      ? `<span style="color:var(--err-text);">${escapeHtml(draft.previewErr)}</span>`
      : escapeHtml(`${p.entry || ""} ${draft.previewStr}`.trim());
  }
}

function renderRunTabHtml(p) {
  const isToday = Boolean(store.af?.is_today) && !store.dateSwitching;
  const writeEnabled = Boolean(store.af?.write_enabled) && !store.dateSwitching;
  const cli = store.cliByTask[p.id];
  if (!cli) {
    return `<div class="custom-run-pane"><div class="muted-text">正在解析 ${escapeHtml(p.id)} 的真实 CLI 参数能力...</div></div>`;
  }

  let draft = store.runDrafts[p.id];
  if (!draft) {
    draft = {
      action: cli.defaults?.action || cli.actions?.[0]?.value || "daily",
      rangeMode: cli.defaults?.range && cli.defaults.range !== "all" ? "custom" : "all",
      rangeSpec: cli.defaults?.range || "all",
      workers: cli.defaults?.workers ?? "",
      forceFlag: Boolean(cli.defaults?.force_flag),
      previewStr: cli.defaults?.raw || p.args || "",
      previewErr: "",
    };
    store.runDrafts[p.id] = draft;
  }

  const acct = store.accountsData && store.accountsData.task_id === p.id ? store.accountsData : null;
  const failedCount = acct?.rerunnable_failed ? acct.failed_indices.length : (isToday && p.failed > 0 ? p.failed : 0);
  const canFailedRerun = acct ? acct.rerunnable_failed : false;
  const busy = store.busyTasks.has(p.id);

  return `
    <div class="custom-run-pane">
      <div id="crHistoryWarn" class="badge badge-warn ${isToday ? "hidden" : ""}">历史日期视图仅可预览，回到今日后可执行启动</div>
      <div class="form-grid">
        <div class="form-field">
          <label>运行动作 (--action)</label>
          <select id="crActionSelect" class="select">
            ${(cli.actions || [])
              .map(
                (a) =>
                  `<option value="${escapeHtml(a.value)}" ${a.value === draft.action ? "selected" : ""}>${escapeHtml(a.label)}</option>`
              )
              .join("")}
          </select>
        </div>

        <div class="form-field">
          <label>并发线程 (${cli.workers_flag || "不支持"})</label>
          <input
            id="crWorkersInput"
            class="input tabular-nums"
            type="number"
            min="1"
            max="64"
            placeholder="留空沿用项目默认"
            value="${draft.workers !== null && draft.workers !== undefined ? escapeHtml(draft.workers) : ""}"
            ${!cli.workers_flag ? "disabled" : ""}
          />
        </div>

        <div class="form-field full">
          <label>账号范围 (--range ${cli.supports_range ? "" : "· 该项目未声明"})</label>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <div class="seg-group">
              <button type="button" class="seg-btn ${draft.rangeMode === "all" ? "active" : ""}" data-action="cr-range-mode" data-mode="all" ${!cli.supports_range ? "disabled" : ""}>全部 (all)</button>
              <button type="button" class="seg-btn ${draft.rangeMode === "head10" ? "active" : ""}" data-action="cr-range-mode" data-mode="head10" ${!cli.supports_range ? "disabled" : ""}>前 10 (1-10)</button>
              <button type="button" id="crFailedRangeBtn" class="seg-btn ${draft.rangeMode === "failed" ? "active" : ""}" data-action="cr-range-mode" data-mode="failed" ${!cli.supports_range || !canFailedRerun ? "disabled" : ""} title="${canFailedRerun ? "使用今日日表中的失败账号编号" : "需先加载今日日表且存在失败号"}">仅失败号 (${failedCount})</button>
              <button type="button" class="seg-btn ${draft.rangeMode === "custom" ? "active" : ""}" data-action="cr-range-mode" data-mode="custom" ${!cli.supports_range ? "disabled" : ""}>自定义</button>
            </div>
            ${
              draft.rangeMode === "custom"
                ? `<input id="crCustomRangeInput" class="input mono" placeholder="如 1-50 或 2,17-19,45" value="${escapeHtml(draft.rangeSpec)}" style="width:220px;" />`
                : `<span id="crRangePreviewText" class="mono muted-text">${escapeHtml(draft.rangeMode === "all" ? "all" : draft.rangeMode === "head10" ? "1-10" : draft.rangeSpec || "")}</span>`
            }
          </div>
        </div>

        <div class="form-field full">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
            <label class="checkbox-label">
              <input id="crForceChk" type="checkbox" ${draft.forceFlag ? "checked" : ""} ${!cli.supports_force ? "disabled" : ""} />
              <span>附带 <code>--force</code>（忽略今日已完成标记）${cli.supports_force ? "" : " · 该项目未声明支持"}</span>
            </label>
            <button
              type="button"
              id="crSubmitBtn"
              class="btn btn-primary"
              data-action="submit-custom-run"
              ${!isToday || !writeEnabled || p.is_running || busy || store.previewPending || Boolean(draft.previewErr) ? "disabled" : ""}
            >
              ${icon("play")}
              <span>${store.previewPending ? "校验参数中..." : "启动自定义运行"}</span>
            </button>
          </div>
        </div>
      </div>

      <div class="form-field">
        <label>服务端命令预览（所见即所得，与实际启动完全一致）</label>
        <div class="cmd-preview-box" id="crPreviewBox">
          ${draft.previewErr ? `<span style="color:var(--err-text);">${escapeHtml(draft.previewErr)}</span>` : escapeHtml(`${p.entry || ""} ${draft.previewStr}`.trim())}
        </div>
      </div>
    </div>
  `;
}

function acctStatusBadge(row) {
  const st = row.status;
  if (st === "completed") return `<span class="badge badge-completed">已完成</span>`;
  if (st === "skipped_done") return `<span class="badge badge-completed">已完成跳过</span>`;
  if (st === "skipped_other") return `<span class="badge badge-pending">冷却/跳过</span>`;
  if (st === "failed") return `<span class="badge badge-error">失败</span>`;
  if (st === "running") return `<span class="badge badge-running">运行中</span>`;
  if (st === "unverified") return `<span class="badge badge-warn">未核实</span>`;
  return `<span class="badge badge-pending">待跑</span>`;
}

function renderAccountsTabHtml(p) {
  const data = store.accountsData && store.accountsData.task_id === p.id ? store.accountsData : null;
  if (!data) {
    return `<div class="custom-run-pane"><div class="muted-text">正在读取脱敏账号台账...</div></div>`;
  }

  let sourceLabel = "无当日明细";
  let sourceCls = "badge-warn";
  if (data.source === "daily_csv") {
    sourceLabel = `今日台账 daily_tasks_${data.date}.csv`;
    sourceCls = "badge-completed";
  } else if (data.source === "accounts_fallback") {
    sourceLabel = "名册回退 accounts.csv（无日表，仅供按选号重跑）";
    sourceCls = "badge-warn";
  }

  if (!data.available) {
    return `
      <div class="accounts-pane">
        <div class="accounts-toolbar">
          <span class="badge ${sourceCls}">${escapeHtml(sourceLabel)}</span>
          <span class="muted-text">${escapeHtml(data.date)} UTC 无每日 CSV 快照</span>
        </div>
        <div style="padding:28px;text-align:center;" class="muted-text">该日期未找到每日账号明细文件</div>
      </div>
    `;
  }

  const sm = data.summary || {};
  const rows = data.rows || [];
  const filtered = rows.filter((r) => {
    if (store.accountsFilter === "all") return true;
    if (store.accountsFilter === "skipped") return r.status === "skipped_done" || r.status === "skipped_other";
    return r.status === store.accountsFilter;
  });

  const busy = store.busyTasks.has(p.id);
  const isToday = Boolean(store.af?.is_today && data.is_today) && !store.dateSwitching;
  const writeEnabled = Boolean(store.af?.write_enabled) && !store.dateSwitching;
  const selectedArr = Array.from(store.selectedAccountIndices);
  const selectedPreview = compressIndices(selectedArr);
  const filterTabs = [
    ["all", "全部", sm.total || 0],
    ["failed", "失败", sm.failed || 0],
    ["pending", "待跑", sm.pending || 0],
    ["completed", "完成", (sm.completed || 0) + (sm.skipped_done || 0)],
    ["skipped", "跳过", (sm.skipped_done || 0) + (sm.skipped_other || 0)],
    ["unverified", "未核实", sm.unverified || 0],
  ];

  return `
    <div class="accounts-pane">
      <div class="accounts-toolbar">
        <div class="filter-pills">
          <span class="badge ${sourceCls}" style="margin-right:4px;">${escapeHtml(sourceLabel)}</span>
          ${filterTabs
            .filter(([k, , cnt]) => k === "all" || cnt > 0 || store.accountsFilter === k)
            .map(
              ([k, lbl, cnt]) => `
              <button type="button" class="filter-pill ${store.accountsFilter === k ? "active" : ""}" data-action="set-acct-filter" data-filter="${k}">
                <span>${lbl}</span><span class="filter-count">${cnt}</span>
              </button>`
            )
            .join("")}
        </div>
        <div class="toolbar-controls">
          <button
            type="button"
            class="btn btn-warn btn-xs"
            data-action="rerun-failed-accounts"
            ${!isToday || !writeEnabled || p.is_running || busy || !data.rerunnable_failed ? "disabled" : ""}
            title="${data.failed_range ? `将重跑范围: ${escapeHtml(data.failed_range)}` : "无可重跑的今日失败号"}"
          >
            ${icon("bolt")}
            <span>一键重跑失败 (${data.failed_indices?.length || 0})</span>
          </button>
          <button
            type="button"
            class="btn btn-primary btn-xs"
            data-action="rerun-selected-accounts"
            ${!isToday || !writeEnabled || p.is_running || busy || !data.rerunnable_selection || selectedArr.length === 0 ? "disabled" : ""}
            title="${selectedPreview ? `将重跑范围: ${escapeHtml(selectedPreview)}` : "请先勾选下方账号行"}"
          >
            ${icon("play")}
            <span>重跑所选 (${selectedArr.length})</span>
          </button>
        </div>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:32px;"><input type="checkbox" id="acctSelectAllChk" aria-label="全选当前筛选账号" /></th>
              <th>序号</th>
              <th>脱敏钱包</th>
              <th>状态</th>
              <th>积分</th>
              <th>原因 / 备注</th>
              <th>更新时间</th>
            </tr>
          </thead>
          <tbody>
            ${
              filtered.length === 0
                ? `<tr><td colspan="7" style="text-align:center;padding:24px;" class="muted-text">当前筛选条件下无账号记录</td></tr>`
                : filtered
                    .map((r) => {
                      const hasIdx = Number.isInteger(r.index) && r.index > 0;
                      const checked = hasIdx && store.selectedAccountIndices.has(r.index);
                      return `
                      <tr>
                        <td><input type="checkbox" class="acct-row-chk" data-index="${hasIdx ? r.index : ""}" ${checked ? "checked" : ""} ${!hasIdx ? "disabled" : ""} /></td>
                        <td class="mono tabular-nums">${hasIdx ? `#${r.index}` : "--"}</td>
                        <td class="mono">${escapeHtml(r.wallet_masked || "--")}</td>
                        <td>${acctStatusBadge(r)}</td>
                        <td class="mono tabular-nums">${r.points !== null && r.points !== undefined ? formatCompactNum(r.points) : "--"}</td>
                        <td class="reason-cell">${escapeHtml(r.reason || "")}</td>
                        <td class="mono muted-text">${escapeHtml(r.updated_at || "--")}</td>
                      </tr>`;
                    })
                    .join("")
            }
          </tbody>
        </table>
      </div>
    </div>
  `;
}

export function renderWorkbench(opts = { headerOnly: false, bodyOnly: false }) {
  const wb = document.getElementById("afWorkbench");
  if (!wb) return;

  const p = selectedProject();
  if (!p) {
    wb.innerHTML = `<div style="padding:32px;text-align:center;" class="muted-text">点击上方矩阵中的任意项目卡片，即可在此查看实时日志、自定义运行与账号明细</div>`;
    return;
  }

  // Ensure workbench skeleton exists and avoids tearing down log input focus
  const headerEl = wb.querySelector(".wb-header");
  const tabsEl = wb.querySelector(".wb-tabs-bar");
  const bodyEl = wb.querySelector(".wb-body");

  if (!headerEl || !tabsEl || !bodyEl) {
    wb.innerHTML = `${renderHeaderHtml(p)}${renderTabsBarHtml(p)}<div class="wb-body" id="wbBody"></div>`;
  } else {
    const tmpHeader = document.createElement("div");
    tmpHeader.innerHTML = renderHeaderHtml(p).trim();
    const newHeader = tmpHeader.firstElementChild;
    if (headerEl.innerHTML !== newHeader.innerHTML) {
      headerEl.replaceWith(newHeader);
    }

    const tmpTabs = document.createElement("div");
    tmpTabs.innerHTML = renderTabsBarHtml(p).trim();
    const newTabs = tmpTabs.firstElementChild;
    const oldMeta = tabsEl.dataset.taskId === p.id ? (document.getElementById("wbTabRightMeta")?.textContent || "") : "";
    if (tabsEl.dataset.taskId !== p.id || tabsEl.dataset.tab !== store.workbenchTab || tabsEl.dataset.total !== String(p.total || 0)) {
      newTabs.dataset.taskId = p.id;
      newTabs.dataset.tab = store.workbenchTab;
      newTabs.dataset.total = String(p.total || 0);
      tabsEl.replaceWith(newTabs);
      const restoredMeta = document.getElementById("wbTabRightMeta");
      if (restoredMeta) {
        if (store.workbenchTab === "logs") restoredMeta.textContent = oldMeta;
        else if (store.workbenchTab === "run") restoredMeta.textContent = "结构化参数生成器";
        else if (store.workbenchTab === "accounts") restoredMeta.textContent = "脱敏只读台账";
      }
    }
  }

  if (opts.headerOnly) return;

  const targetBody = document.getElementById("wbBody");
  if (!targetBody) return;

  if (store.workbenchTab === "logs") {
    targetBody.dataset.runSig = "";
    const existingLogViewport = document.getElementById("wbLogViewport");
    const logSig = `${p.id}|${store.logMode}|${store.logLevel}|${store.logLines}|${store.logPaused}|${Boolean(p.auth_hint?.count)}|${p.auth_hint?.count || 0}|${getLogOptions(p).length}`;
    const activeEl = document.activeElement;
    const isLogToolbarControlFocused = Boolean(
      activeEl &&
        activeEl.closest?.(".log-toolbar") &&
        (activeEl.tagName === "SELECT" || activeEl.tagName === "INPUT")
    );
    const sameLogContext =
      existingLogViewport &&
      targetBody.dataset.logTaskId === p.id &&
      targetBody.dataset.logMode === store.logMode &&
      targetBody.dataset.logPaused === String(store.logPaused);

    if ((!existingLogViewport || targetBody.dataset.logSig !== logSig) && !(sameLogContext && isLogToolbarControlFocused)) {
      targetBody.dataset.logSig = logSig;
      targetBody.dataset.logTaskId = p.id;
      targetBody.dataset.logMode = store.logMode;
      targetBody.dataset.logPaused = String(store.logPaused);
      targetBody.innerHTML = renderLogsTabHtml(p);
    }
    renderLogViewportOnly();
  } else {
    targetBody.dataset.logSig = "";
    targetBody.dataset.logTaskId = "";
    targetBody.dataset.logMode = "";
    targetBody.dataset.logPaused = "";
    if (store.workbenchTab === "run") {
      const cli = store.cliByTask[p.id];
      const hasMountedPane = cli
        ? Boolean(targetBody.querySelector("#crActionSelect"))
        : Boolean(targetBody.querySelector(".custom-run-pane"));
      const sigBefore = computeRunSig(p);

      if (!hasMountedPane || targetBody.dataset.runSig !== sigBefore) {
        targetBody.innerHTML = renderRunTabHtml(p);
        targetBody.dataset.runSig = computeRunSig(p);
      } else {
        syncRunTabDynamicState(p);
      }
    } else if (store.workbenchTab === "accounts") {
      targetBody.dataset.runSig = "";
      const prevScroll = targetBody.querySelector(".table-scroll")?.scrollTop || 0;
      targetBody.innerHTML = renderAccountsTabHtml(p);
      const nextScroll = targetBody.querySelector(".table-scroll");
      if (nextScroll && prevScroll > 0) nextScroll.scrollTop = prevScroll;
    }
  }
}
