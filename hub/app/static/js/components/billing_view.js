import { icon } from "../icons.js";
import { store } from "../store.js";
import { escapeHtml } from "../utils.js";

const STAGE_LABEL = {
  farming: "撸毛中",
  tge: "已发币",
  exited: "已清仓",
  rugged: "已反撸",
};

const STAGE_BADGE = {
  farming: "badge-running",
  tge: "badge-warn",
  exited: "badge-completed",
  rugged: "badge-error",
};

const KIND_LABEL = {
  gas: "Gas",
  op_cost: "投入",
  income: "收益",
};

const STATUS_BADGE = {
  confirmed: '<span class="badge badge-completed">已确认</span>',
  unpriced: '<span class="badge badge-warn">待定价</span>',
  testnet: '<span class="badge">测试网</span>',
};

const VAL_STATUS_LABEL = {
  holding: "持有中",
  sold: "已卖出",
  banned: "已封号",
  zeroed: "已归零",
};

const RPC_EVM_CHAINS = new Set(["BSC", "OPBNB", "ETH", "BASE", "ARB", "OP", "SEPOLIA", "BSC-TESTNET", "BASE-SEPOLIA"]);

function moneyText(usdRaw, cnyRaw, { signed = false } = {}) {
  const isCny = store.billing.currency === "CNY";
  const val = Number(isCny ? cnyRaw : usdRaw) || 0;
  const sym = isCny ? "¥" : "$";
  const abs = Math.abs(val);
  const formatted =
    abs > 0 && abs < 0.01 ? abs.toFixed(4) : abs.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (signed) {
    const sign = val > 0 ? "+" : val < 0 ? "-" : "";
    return `${sign}${sym}${formatted}`;
  }
  return `${val < 0 ? "-" : ""}${sym}${formatted}`;
}

function pnlClass(usdRaw) {
  const v = Number(usdRaw) || 0;
  if (v > 0) return "pnl-pos";
  if (v < 0) return "pnl-neg";
  return "";
}

function formatGasAssets(byAsset, fallbackSym = "") {
  const entries = Object.entries(byAsset || {}).filter(([, val]) => Number(val) !== 0);
  if (entries.length === 0) {
    return fallbackSym ? `0 ${fallbackSym}` : "0";
  }
  return entries.map(([sym, amt]) => `${amt} ${sym}`).join(" + ");
}

export function renderBillingView() {
  const host = document.getElementById("viewBilling");
  if (!host) return;
  const d = store.billing.data;
  if (!d) {
    host.innerHTML = `<div class="muted-text" style="padding:24px;text-align:center;">正在加载计费盈亏账本...</div>`;
    return;
  }

  const b = store.billing;
  const isAccountsPage = b.page === "accounts";
  const kpi = d.kpi || {};
  const projects = d.projects || [];
  const entries = d.entries || [];
  const vals = d.valuations || [];
  const valHist = d.valuation_history || [];
  const isCny = b.currency === "CNY";
  const kw = b.search.trim().toLowerCase();

  const filteredProjects = projects.filter((p) => {
    if (!kw) return true;
    return `${p.display_name} ${p.source_key} ${p.network} ${p.gas_symbol} ${p.note}`.toLowerCase().includes(kw);
  });

  const filterEntry = (e) => {
    if (!kw) return true;
    return `${e.project_name} ${e.category} ${e.asset_key} ${e.network_id} ${e.tx_id} ${e.note}`.toLowerCase().includes(kw);
  };

  const filterVal = (v) => {
    if (!kw) return true;
    return `${v.category || ""} ${v.label} ${v.scope_id} ${v.reason}`.toLowerCase().includes(kw);
  };

  const gasEntries = entries.filter((e) => e.kind === "gas" && filterEntry(e));
  const opCostEntries = entries.filter((e) => e.kind === "op_cost" && filterEntry(e));
  const incomeEntries = entries.filter((e) => e.kind === "income" && filterEntry(e));
  const filteredActiveVals = vals.filter(filterVal);
  const filteredVals = (b.showValHistory ? valHist : vals).filter(filterVal);

  const rangeButtons = [
    ["all", "全部"],
    ["month", "本月"],
    ["today", "今日"],
  ]
    .map(
      ([k, lbl]) =>
        `<button type="button" class="filter-pill ${!isAccountsPage && b.range === k ? "active" : ""}" data-action="billing-set-range" data-range="${k}">${lbl}</button>`
    )
    .join("") +
    `<button type="button" class="filter-pill ${isAccountsPage ? "active" : ""}" data-action="billing-set-page" data-page="accounts">账号</button>`;

  const allProjects = d.all_projects || projects;
  const projOptions = allProjects
    .map(
      (p) =>
        `<option value="${p.id}" ${String(b.projectId) === String(p.id) ? "selected" : ""}>${escapeHtml(p.display_name)}${p.source_kind === "manual" ? " [外部]" : ""}</option>`
    )
    .join("");

  if (!host.querySelector("#billingRoot")) {
    host.innerHTML = `
      <div id="billingRoot" class="billing-root">
        <div class="hub-header">
          <div>
            <h2 style="margin:0;font-size:16px;">计费与盈亏账本</h2>
            <div id="billingMetaLine" class="muted-text mono" style="font-size:11.5px;"></div>
          </div>
          <div class="toolbar-controls">
            <div class="seg-group" role="group" aria-label="计价币种">
              <button type="button" id="billingCurrUsdBtn" class="seg-btn ${!isCny ? "active" : ""}" data-action="billing-set-currency" data-currency="USD">USD ($)</button>
              <button type="button" id="billingCurrCnyBtn" class="seg-btn ${isCny ? "active" : ""}" data-action="billing-set-currency" data-currency="CNY">CNY (¥)</button>
            </div>
            <button type="button" class="btn btn-xs" data-action="billing-open-quotes">${icon("sliders")}<span>汇率与币价</span></button>
            <button type="button" class="btn btn-xs" data-action="billing-export-csv" data-scope="entries">${icon("download")}<span>导出流水</span></button>
            <button type="button" class="btn btn-xs" data-action="billing-export-csv" data-scope="projects">${icon("download")}<span>导出汇总</span></button>
            <button type="button" class="btn btn-xs" data-action="billing-open-project">${icon("plus")}<span>外部项目</span></button>
            <button type="button" class="btn btn-primary btn-xs" data-action="billing-open-entry" data-kind="gas">${icon("plus")}<span>记一笔</span></button>
          </div>
        </div>

        <div class="matrix-toolbar" style="margin-bottom:12px;">
          <div class="filter-pills" id="billingRangePills">${rangeButtons}</div>
          <div class="toolbar-controls">
            <select id="billingProjectFilter" class="select" aria-label="按项目筛选">
              <option value="">全部项目</option>
              ${projOptions}
            </select>
            <label class="checkbox-label"><input id="billingShowArchivedChk" type="checkbox" ${b.showArchived ? "checked" : ""} /><span>含已归档</span></label>
            <input id="billingSearchInput" class="input" type="search" placeholder="搜索项目/Tx/备注..." style="width:190px;" />
          </div>
        </div>

        <div id="billingKpiGrid" class="billing-kpis"></div>
        <section id="billingProjectsBox" class="billing-panel"></section>
        <section id="billingDetailsBox" class="billing-panel"></section>
      </div>
    `;
  } else {
    const rangeWrap = document.getElementById("billingRangePills");
    if (rangeWrap) rangeWrap.innerHTML = rangeButtons;
    document.getElementById("billingCurrUsdBtn")?.classList.toggle("active", !isCny);
    document.getElementById("billingCurrCnyBtn")?.classList.toggle("active", isCny);
    const sel = document.getElementById("billingProjectFilter");
    if (sel) {
      sel.innerHTML = `<option value="">全部项目</option>${projOptions}`;
      sel.value = b.projectId || "";
      sel.classList.toggle("hidden", isAccountsPage);
    }
    const archChk = document.getElementById("billingShowArchivedChk");
    if (archChk) {
      archChk.checked = Boolean(b.showArchived);
      archChk.closest("label")?.classList.toggle("hidden", isAccountsPage);
    }
  }

  const selToggle = document.getElementById("billingProjectFilter");
  if (selToggle) selToggle.classList.toggle("hidden", isAccountsPage);
  const archWrapToggle = document.getElementById("billingShowArchivedChk")?.closest("label");
  if (archWrapToggle) archWrapToggle.classList.toggle("hidden", isAccountsPage);

  const metaEl = document.getElementById("billingMetaLine");
  if (metaEl) {
    const quoteMap = new Map((d.quotes || []).map((q) => [`${q.base_asset}/${q.quote_currency}`, Number(q.rate)]));
    const fx = Number(d.meta?.fx_usdcny || quoteMap.get("USD/CNY") || 6.674);
    const spotParts = ["BNB", "ETH", "SOL"]
      .map((sym) => {
        const rate = quoteMap.get(`${sym}/USD`);
        return Number.isFinite(rate)
          ? `${sym} $${rate.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
          : null;
      })
      .filter(Boolean);
    const ags = d.meta?.auto_gas_sync;
    let autoGasPart = "";
    if (ags) {
      if (ags.enabled) {
        const lastInfo = ags.last_run?.ran_at_utc
          ? ` (上次 ${ags.last_run.ran_at_utc.slice(11, 16)} UTC +${ags.last_run.total_synced || 0}笔)`
          : "";
        autoGasPart = `真Gas自动同步 每 ${ags.interval_minutes}m${lastInfo}`;
      } else {
        autoGasPart = "真Gas自动同步 已关";
      }
    }
    metaEl.textContent = [
      `汇率 1 USD = ${fx.toFixed(4)} CNY`,
      ...spotParts,
      "时间口径 UTC (左闭右开)",
      isAccountsPage ? `账号资产 ${vals.length} 批` : `共 ${projects.length} 个项目`,
      autoGasPart,
    ]
      .filter(Boolean)
      .join(" · ");
  }

  const searchEl = document.getElementById("billingSearchInput");
  if (searchEl) {
    searchEl.placeholder = isAccountsPage ? "搜索资产名称/类型/批次/说明..." : "搜索项目/Tx/备注...";
    if (document.activeElement !== searchEl && searchEl.value !== b.search) {
      searchEl.value = b.search;
    }
  }

  const kpiHost = document.getElementById("billingKpiGrid");
  const projBox = document.getElementById("billingProjectsBox");
  const detBox = document.getElementById("billingDetailsBox");
  const realizedRoi = kpi.cum_realized_roi_pct === null || kpi.cum_realized_roi_pct === undefined ? "—" : `${kpi.cum_realized_roi_pct}%`;
  const totalRoi = kpi.cum_total_roi_pct === null || kpi.cum_total_roi_pct === undefined ? "—" : `${kpi.cum_total_roi_pct}%`;

  if (isAccountsPage) {
    let activeAccounts = 0;
    let activeBatches = 0;
    let totalValUsd = 0;
    let totalValCny = 0;
    let holdingCnt = 0;
    let soldCnt = 0;
    let bannedCnt = 0;
    let zeroedCnt = 0;
    const activeCats = new Set();

    for (const v of filteredActiveVals) {
      const qty = Math.max(0, Number(v.quantity) || 0);
      const valUsd = Number(v.value_usd) || 0;
      const valCny = Number(v.value_cny) || 0;
      const cat = String(v.category || "").trim() || "未分类";

      activeAccounts += qty;
      if (qty > 0) {
        activeBatches += 1;
        activeCats.add(cat);
      }
      totalValUsd += valUsd;
      totalValCny += valCny;
      if (v.status === "holding") holdingCnt += 1;
      else if (v.status === "sold") soldCnt += 1;
      else if (v.status === "banned") bannedCnt += 1;
      else if (v.status === "zeroed") zeroedCnt += 1;
    }

    if (kpiHost) {
      kpiHost.innerHTML = `
        <article class="kpi-card">
          <div class="kpi-label">有效持有账号数</div>
          <div class="kpi-value tabular-nums">${activeAccounts.toLocaleString("en-US")}</div>
          <div class="kpi-sub muted-text tabular-nums">有效批次 ${activeBatches} 个 · 资产类型 ${activeCats.size} 类</div>
        </article>
        <article class="kpi-card">
          <div class="kpi-label">账号资产总估值</div>
          <div class="kpi-value tabular-nums">${moneyText(totalValUsd, totalValCny)}</div>
          <div class="kpi-sub muted-text">独立账号资产当前估值汇总</div>
        </article>
        <article class="kpi-card">
          <div class="kpi-label">含账号资产综合盈亏</div>
          <div class="kpi-value tabular-nums ${pnlClass(kpi.total_pnl_usd)}">${moneyText(kpi.total_pnl_usd, kpi.total_pnl_cny, { signed: true })}</div>
          <div class="kpi-sub muted-text tabular-nums">累计含浮盈 ROI ${totalRoi}</div>
        </article>
        <article class="kpi-card">
          <div class="kpi-label">批次状态分布</div>
          <div class="kpi-value tabular-nums">持有 ${holdingCnt} · 已卖 ${soldCnt}</div>
          <div class="kpi-sub muted-text tabular-nums">封号 ${bannedCnt} · 归零 ${zeroedCnt}</div>
        </article>
      `;
    }

    if (projBox) {
      projBox.innerHTML = `
        <div class="billing-panel-head" style="justify-content:space-between;flex-wrap:wrap;gap:8px;">
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <strong>账号资产台账（${filteredVals.length}）</strong>
            <span class="muted-text" style="font-size:11.5px;">${b.showValHistory ? "显示全部修改历史快照" : "账号作为独立资产管理，不绑定单个项目"}</span>
            <label class="checkbox-label"><input id="billingShowValHistChk" type="checkbox" ${b.showValHistory ? "checked" : ""} /><span>查看修改历史</span></label>
          </div>
          <button type="button" class="btn btn-primary btn-xs" data-action="billing-open-valuation">${icon("plus")}<span>新增账号资产</span></button>
        </div>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>资产类型</th>
                <th>资产名称 / 批次</th>
                <th>数量</th>
                <th>单价</th>
                <th>估算总价值</th>
                <th>状态</th>
                <th>生效时间 (UTC)</th>
                <th>说明</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${
                filteredVals.length === 0
                  ? `<tr><td colspan="9" class="muted-text" style="text-align:center;padding:18px;">暂无账号资产手记</td></tr>`
                  : filteredVals
                      .map(
                        (v) => `
                        <tr>
                          <td><span class="badge">${escapeHtml(String(v.category || "").trim() || "未分类")}</span></td>
                          <td>
                            <strong>${escapeHtml(v.label || v.scope_id)}</strong>
                            <span class="muted-text mono" style="font-size:11px;">${escapeHtml(v.scope_id)}</span>
                          </td>
                          <td class="tabular-nums">${Number(v.quantity)}</td>
                          <td class="tabular-nums">${Number(v.unit_price).toFixed(2)} ${escapeHtml(v.currency)}</td>
                          <td class="tabular-nums"><strong>${moneyText(v.value_usd, v.value_cny)}</strong></td>
                          <td><span class="badge">${escapeHtml(VAL_STATUS_LABEL[v.status] || v.status)}</span></td>
                          <td class="mono muted-text">${escapeHtml(v.effective_at)} (r${v.revision})</td>
                          <td class="reason-cell">${escapeHtml(v.reason || "")}</td>
                          <td>
                            <div style="display:flex;gap:4px;">
                              <button type="button" class="btn btn-xs" data-action="billing-open-valuation" data-project-id="${v.project_id ?? ""}" data-scope="${escapeHtml(v.scope_id)}">调价</button>
                              ${
                                Number(v.quantity) > 0
                                  ? `<button type="button" class="btn btn-xs" data-action="billing-open-entry" data-kind="income" data-reduce-project-id="${v.project_id ?? ""}" data-scope="${escapeHtml(v.scope_id)}">卖号</button>`
                                  : ""
                              }
                            </div>
                          </td>
                        </tr>
                      `
                      )
                      .join("")
              }
            </tbody>
          </table>
        </div>
      `;
    }

    if (detBox) {
      detBox.classList.add("hidden");
      detBox.innerHTML = "";
    }
    return;
  }

  // Ledger view (全部 / 本月 / 今日): Gas + 投入 + 收益
  const alerts = [];
  if (Number(kpi.unpriced_count || 0) > 0) alerts.push(`待定价 ${kpi.unpriced_count} 笔`);
  if (Number(kpi.testnet_count || 0) > 0) alerts.push(`测试网 ${kpi.testnet_count} 笔未折算`);

  if (kpiHost) {
    const testGasText = formatGasAssets(kpi.testnet_gas_by_asset);
    const gasSub =
      Number(kpi.testnet_count || 0) > 0
        ? `测试网 ${kpi.testnet_count} 笔 (${testGasText}) 单独计入`
        : "纯币本位统计，不折算法币";

    kpiHost.innerHTML = `
      <article class="kpi-card">
        <div class="kpi-label">Gas 消耗 (币本位)</div>
        <div class="kpi-value tabular-nums mono">${escapeHtml(formatGasAssets(kpi.gas_by_asset))}</div>
        <div class="kpi-sub muted-text">${escapeHtml(gasSub)}</div>
      </article>
      <article class="kpi-card">
        <div class="kpi-label">投入</div>
        <div class="kpi-value tabular-nums">${moneyText(kpi.op_cost_usd, kpi.op_cost_cny)}</div>
        <div class="kpi-sub muted-text">法币计价运维/买号成本</div>
      </article>
      <article class="kpi-card">
        <div class="kpi-label">收益</div>
        <div class="kpi-value tabular-nums pnl-pos">${moneyText(kpi.income_usd, kpi.income_cny)}</div>
        <div class="kpi-sub muted-text">空投兑现 / 卖号落袋收入</div>
      </article>
      <article class="kpi-card">
        <div class="kpi-label">净盈亏</div>
        <div class="kpi-value tabular-nums ${pnlClass(kpi.realized_pnl_usd)}">${moneyText(kpi.realized_pnl_usd, kpi.realized_pnl_cny, { signed: true })}</div>
        <div class="kpi-sub muted-text tabular-nums">收益 − 投入 (不含币本位 Gas) · 累计 ROI ${realizedRoi}</div>
      </article>
    `;
  }

  const cntAllProj = filteredProjects.length;
  const cntMainnetProj = filteredProjects.filter((p) => (p.gas_type || "mainnet") === "mainnet").length;
  const cntTestnetProj = filteredProjects.filter((p) => p.gas_type === "testnet").length;
  const cntNoneProj = filteredProjects.filter((p) => p.gas_type === "none").length;
  const visibleProjects = filteredProjects.filter((p) => {
    const gt = p.gas_type || "mainnet";
    if (b.gasFilter === "mainnet") return gt === "mainnet";
    if (b.gasFilter === "testnet") return gt === "testnet";
    if (b.gasFilter === "none") return gt === "none";
    return true;
  });

  if (projBox) {
    const gfBtns = [
      ["all", `全部 (${cntAllProj})`],
      ["mainnet", `真Gas (${cntMainnetProj})`],
      ["testnet", `测试网 (${cntTestnetProj})`],
      ["none", `无Gas (${cntNoneProj})`],
    ]
      .map(
        ([k, lbl]) =>
          `<button type="button" class="filter-pill ${b.gasFilter === k ? "active" : ""}" data-action="billing-set-gas-filter" data-filter="${k}">${lbl}</button>`
      )
      .join("");
    projBox.innerHTML = `
      <div class="billing-panel-head" style="justify-content:space-between;flex-wrap:wrap;gap:8px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <strong>按项目计费汇总（${visibleProjects.length}）</strong>
          <div class="filter-pills">${gfBtns}</div>
        </div>
        <span class="muted-text" style="font-size:11.5px;">单项目区分真Gas / 测试网 / 无Gas；账号估值请切上方「账号」分页</span>
      </div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>项目</th>
              <th>阶段 / Gas属性</th>
              <th>Gas</th>
              <th>投入</th>
              <th>收益</th>
              <th>净盈亏</th>
              <th>快捷记账</th>
            </tr>
          </thead>
          <tbody>
            ${
              visibleProjects.length === 0
                ? `<tr><td colspan="7" class="muted-text" style="text-align:center;padding:18px;">暂无匹配项目</td></tr>`
                : visibleProjects
                    .map((p) => {
                      const selected = String(b.projectId) === String(p.id);
                      const gt = p.gas_type || "mainnet";
                      const netUpper = String(p.network || "").toUpperCase();
                      const canRpcSync = gt !== "none" && RPC_EVM_CHAINS.has(netUpper);
                      const gasBadge =
                        gt === "none"
                          ? `<span class="badge">无Gas</span>`
                          : gt === "testnet"
                            ? `<span class="badge">测试网</span> <span class="mono muted-text">${escapeHtml(p.network)}</span>`
                            : `<span class="badge badge-warn">真Gas</span> <span class="mono muted-text">${escapeHtml(p.network)}/${escapeHtml(p.gas_symbol)}</span>${p.has_tx_table ? "" : ` <span class="muted-text" style="font-size:11px;" title="该项目的 accounts/daily CSV 暂未记录 TxHash 列">(无Tx表)</span>`}`;
                      const gasCell =
                        gt === "none"
                          ? `<span class="muted-text">—</span>`
                          : gt === "testnet"
                            ? `<span class="muted-text">${escapeHtml(formatGasAssets(p.testnet_gas_by_asset, p.gas_symbol))}</span>`
                            : escapeHtml(formatGasAssets(p.gas_by_asset, p.gas_symbol));
                      return `
                        <tr class="${selected ? "billing-row-selected" : ""}">
                          <td>
                            <button type="button" class="link-btn" data-action="billing-filter-project" data-id="${p.id}">
                              <strong>${escapeHtml(p.display_name)}</strong>
                            </button>
                            ${p.source_kind === "manual" ? `<span class="badge">外部</span>` : `<span class="badge">工厂</span>`}
                            ${p.archived ? `<span class="badge badge-warn">已归档</span>` : ""}
                          </td>
                          <td>
                            <span class="badge ${STAGE_BADGE[p.stage] || ""}">${escapeHtml(STAGE_LABEL[p.stage] || p.stage)}</span>
                            ${gasBadge}
                          </td>
                          <td class="tabular-nums mono">${gasCell}</td>
                          <td class="tabular-nums">${moneyText(p.op_cost_usd, p.op_cost_cny)}</td>
                          <td class="tabular-nums pnl-pos">${moneyText(p.income_usd, p.income_cny)}</td>
                          <td class="tabular-nums ${pnlClass(p.realized_pnl_usd)}"><strong>${moneyText(p.realized_pnl_usd, p.realized_pnl_cny, { signed: true })}</strong></td>
                          <td>
                            <div style="display:flex;gap:4px;">
                              ${canRpcSync ? `<button type="button" class="btn btn-xs" data-action="billing-open-gas-sync" data-id="${p.id}">同步Gas</button>` : ""}
                              ${gt !== "none" ? `<button type="button" class="btn btn-xs" data-action="billing-open-entry" data-kind="gas" data-id="${p.id}">+Gas</button>` : ""}
                              <button type="button" class="btn btn-xs" data-action="billing-open-entry" data-kind="op_cost" data-id="${p.id}">+投入</button>
                              <button type="button" class="btn btn-xs" data-action="billing-open-entry" data-kind="income" data-id="${p.id}">+收益</button>
                              <button type="button" class="btn btn-xs" data-action="billing-edit-project" data-id="${p.id}">设置</button>
                            </div>
                          </td>
                        </tr>
                      `;
                    })
                    .join("")
            }
          </tbody>
        </table>
      </div>
    `;
  }

  if (detBox) {
    detBox.classList.remove("hidden");
    const activeSubTab = ["gas", "op_cost", "income"].includes(b.subTab) ? b.subTab : "gas";
    const visibleGasEntries = gasEntries.filter((e) => {
      if (b.gasEntryFilter === "mainnet") return e.status !== "testnet";
      if (b.gasEntryFilter === "testnet") return e.status === "testnet";
      return true;
    });
    let tabBody = "";
    if (activeSubTab === "gas") {
      const geBtns = [
        ["all", `全部 (${gasEntries.length})`],
        ["mainnet", `仅真Gas (${gasEntries.filter((e) => e.status !== "testnet").length})`],
        ["testnet", `仅测试网 (${gasEntries.filter((e) => e.status === "testnet").length})`],
      ]
        .map(
          ([k, lbl]) =>
            `<button type="button" class="filter-pill ${b.gasEntryFilter === k ? "active" : ""}" data-action="billing-set-gas-entry-filter" data-filter="${k}">${lbl}</button>`
        )
        .join("");
      tabBody = `
        <div class="billing-sub-actions">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="muted-text">共 ${visibleGasEntries.length} 条 Gas 记录</span>
            <div class="filter-pills">${geBtns}</div>
          </div>
          <div style="display:flex;gap:6px;">
            <button type="button" class="btn btn-xs" data-action="billing-sync-all-gas">一键同步全部真Gas</button>
            <button type="button" class="btn btn-xs" data-action="billing-open-gas-sync">链上同步 Gas</button>
            <button type="button" class="btn btn-primary btn-xs" data-action="billing-open-entry" data-kind="gas">${icon("plus")}<span>记一笔 Gas</span></button>
          </div>
        </div>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>发生时间 (UTC)</th>
                <th>项目</th>
                <th>网络 / 资产</th>
                <th>Gas 消耗 (币本位)</th>
                <th>状态</th>
                <th>Tx Hash / 备注</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${
                visibleGasEntries.length === 0
                  ? `<tr><td colspan="7" class="muted-text" style="text-align:center;padding:18px;">暂无匹配的 Gas 流水</td></tr>`
                  : visibleGasEntries.map((e) => renderEntryRow(e, { mode: "gas" })).join("")
              }
            </tbody>
          </table>
        </div>
      `;
    } else if (activeSubTab === "op_cost") {
      tabBody = `
        <div class="billing-sub-actions">
          <span class="muted-text">共 ${opCostEntries.length} 条投入记录（买号、邮箱、代理、打码等）</span>
          <button type="button" class="btn btn-primary btn-xs" data-action="billing-open-entry" data-kind="op_cost">${icon("plus")}<span>记一笔投入</span></button>
        </div>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>发生时间 (UTC)</th>
                <th>项目</th>
                <th>分类</th>
                <th>原币数量</th>
                <th>折算金额</th>
                <th>状态</th>
                <th>备注</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${
                opCostEntries.length === 0
                  ? `<tr><td colspan="8" class="muted-text" style="text-align:center;padding:18px;">暂无投入流水</td></tr>`
                  : opCostEntries.map((e) => renderEntryRow(e, { mode: "op_cost" })).join("")
              }
            </tbody>
          </table>
        </div>
      `;
    } else {
      tabBody = `
        <div class="billing-sub-actions">
          <span class="muted-text">共 ${incomeEntries.length} 条收益记录（空投兑现、卖号等，可联动扣减账号估值）</span>
          <button type="button" class="btn btn-primary btn-xs" data-action="billing-open-entry" data-kind="income">${icon("plus")}<span>记一笔收益</span></button>
        </div>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr>
                <th>发生时间 (UTC)</th>
                <th>项目</th>
                <th>分类</th>
                <th>原币数量</th>
                <th>折算金额</th>
                <th>状态</th>
                <th>备注</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${
                incomeEntries.length === 0
                  ? `<tr><td colspan="8" class="muted-text" style="text-align:center;padding:18px;">暂无收益流水</td></tr>`
                  : incomeEntries.map((e) => renderEntryRow(e, { mode: "income" })).join("")
              }
            </tbody>
          </table>
        </div>
      `;
    }

    detBox.innerHTML = `
      <div class="billing-tabs">
        <button type="button" class="wb-tab ${activeSubTab === "gas" ? "active" : ""}" data-action="billing-set-tab" data-tab="gas">Gas 流水 (${gasEntries.length})</button>
        <button type="button" class="wb-tab ${activeSubTab === "op_cost" ? "active" : ""}" data-action="billing-set-tab" data-tab="op_cost">投入流水 (${opCostEntries.length})</button>
        <button type="button" class="wb-tab ${activeSubTab === "income" ? "active" : ""}" data-action="billing-set-tab" data-tab="income">收益流水 (${incomeEntries.length})</button>
      </div>
      ${tabBody}
    `;
  }
}

function renderEntryRow(e, { mode = "gas" } = {}) {
  const isGas = mode === "gas";
  const isIncome = mode === "income";
  const isRev = e.reverses_id !== null && e.reverses_id !== undefined;
  const alreadyRev = Number(e.is_reversed || 0) !== 0;
  const amtCls = isIncome ? (Number(e.amount_usd) < 0 ? "pnl-neg" : "pnl-pos") : "";
  const extraCol = isGas
    ? `<td class="reason-cell mono">${escapeHtml(e.tx_id ? e.tx_id.slice(0, 14) + "... " : "")}${escapeHtml(e.note || "")}</td>`
    : `<td class="reason-cell">${escapeHtml(e.note || "")}</td>`;
  const catCol = isGas
    ? `<td class="mono">${escapeHtml(e.network_id || "-")} / ${escapeHtml(e.asset_key)}</td>`
    : `<td>${escapeHtml(e.category || KIND_LABEL[e.kind] || e.kind)}</td>`;

  const rawAmtText = escapeHtml(String(e.amount_raw ?? "0"));
  return `
    <tr class="${isRev || alreadyRev ? "billing-row-muted" : ""}">
      <td class="mono muted-text">${escapeHtml(e.occurred_at_utc)}</td>
      <td><strong>${escapeHtml(e.project_name || "")}</strong></td>
      ${catCol}
      <td class="tabular-nums mono">${rawAmtText} ${escapeHtml(e.asset_key)}</td>
      ${isGas ? "" : `<td class="tabular-nums ${amtCls}"><strong>${moneyText(e.amount_usd, e.amount_cny, { signed: isIncome })}</strong></td>`}
      <td>
        ${STATUS_BADGE[e.status] || `<span class="badge">${escapeHtml(e.status)}</span>`}
        ${e.exec_status === "reverted" ? `<span class="badge badge-warn">Reverted</span>` : ""}
        ${isRev ? `<span class="badge badge-warn">冲销 #${e.reverses_id}</span>` : ""}
        ${alreadyRev ? `<span class="badge">已冲销</span>` : ""}
      </td>
      ${extraCol}
      <td>
        ${
          !isRev && !alreadyRev
            ? `<button type="button" class="btn btn-xs" data-action="billing-reverse-entry" data-id="${e.id}" title="冲销该笔错误入账">${icon("undo")}<span>冲销</span></button>`
            : `<span class="muted-text">—</span>`
        }
      </td>
    </tr>
  `;
}
