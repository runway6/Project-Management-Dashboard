import { icon } from "../icons.js";
import { store } from "../store.js";
import { escapeHtml, utcToBeijing } from "../utils.js";

export function closeDrawer() {
  const prevTrigger = store.drawer?.returnFocusEl || null;
  store.drawer = null;
  const backdrop = document.getElementById("drawerBackdrop");
  const panel = document.getElementById("drawerPanel");
  if (backdrop) {
    backdrop.classList.add("hidden");
    backdrop.setAttribute("aria-hidden", "true");
  }
  if (panel) panel.innerHTML = "";
  if (prevTrigger && typeof prevTrigger.focus === "function") {
    try {
      prevTrigger.focus();
    } catch {
      // ignore
    }
  }
}

export function renderTaskConfigDiff() {
  const diffBox = document.getElementById("cfgDiffBox");
  if (!diffBox || store.drawer?.kind !== "task-config") return;
  const orig = store.drawer.task;

  const curName = document.getElementById("cfgNameInput")?.value.trim() ?? orig.name;
  const curUtc = document.getElementById("cfgUtcInput")?.value.trim() ?? orig.utc_time;
  const curTimeout = Number(document.getElementById("cfgTimeoutInput")?.value || orig.timeout_minutes);
  const curRetry = Number(document.getElementById("cfgRetryInput")?.value ?? orig.retry);
  const curEnabled = document.getElementById("cfgEnabledChk")?.checked ?? Boolean(orig.enabled);
  const curArgs = document.getElementById("cfgArgsInput")?.value.trim() ?? orig.args;

  const bjEl = document.getElementById("cfgBjHint");
  if (bjEl) bjEl.textContent = `北京时间 ${utcToBeijing(curUtc)}`;

  const diffs = [];
  if (curName !== String(orig.name || "")) diffs.push(["名称", orig.name, curName]);
  if (curUtc !== String(orig.utc_time || "")) diffs.push(["UTC排期", orig.utc_time, curUtc]);
  if (curTimeout !== Number(orig.timeout_minutes || 60)) diffs.push(["超时(分)", orig.timeout_minutes, curTimeout]);
  if (curRetry !== Number(orig.retry ?? 0)) diffs.push(["重试次数", orig.retry, curRetry]);
  if (curEnabled !== Boolean(orig.enabled && !orig.archived)) diffs.push(["自动调度", Boolean(orig.enabled), curEnabled]);
  if (curArgs !== String(orig.args || "")) diffs.push(["默认参数", orig.args, curArgs]);

  if (diffs.length === 0) {
    diffBox.innerHTML = `<span class="muted-text">暂无未保存修改</span>`;
  } else {
    diffBox.innerHTML = diffs
      .map(
        ([k, a, b]) =>
          `<div><strong>${escapeHtml(k)}</strong>: <span class="diff-del">- ${escapeHtml(String(a))}</span> <span class="diff-add">+ ${escapeHtml(String(b))}</span></div>`
      )
      .join("");
  }
}

export function renderDrawer() {
  const backdrop = document.getElementById("drawerBackdrop");
  const panel = document.getElementById("drawerPanel");
  if (!backdrop || !panel) return;

  if (!store.drawer) {
    backdrop.classList.add("hidden");
    backdrop.setAttribute("aria-hidden", "true");
    panel.innerHTML = "";
    return;
  }

  backdrop.classList.remove("hidden");
  backdrop.setAttribute("aria-hidden", "false");
  const d = store.drawer;

  if (d.kind === "task-config") {
    const p = d.task;
    const writable = Boolean(store.af?.config_writable);
    const atomicWarn = Boolean(store.af?.config_atomic_warning);
    const archived = Boolean(p.archived);
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>项目配置 · ${escapeHtml(p.id)}</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        ${
          !writable
            ? `<div class="badge badge-warn">当前为双机只读发布目录，配置仅展示，请在 Windows 权威源编辑</div>`
            : atomicWarn
              ? `<div class="badge badge-warn">双机发布目录热改模式：保存后 20 秒内生效，但下次从权威源发版会被覆盖，长期变更请同步回 Windows projects.yaml</div>`
              : `<div class="muted-text">保存即提交至 projects.yaml，调度器 20 秒内热生效（保留原 Webhook）。</div>`
        }
        <div class="form-grid">
          <div class="form-field full">
            <label>显示名称</label>
            <input id="cfgNameInput" class="input" value="${escapeHtml(p.name)}" ${!writable ? "disabled" : ""} />
          </div>
          <div class="form-field">
            <label>每日 UTC 排期 (HH:MM) · <span id="cfgBjHint" class="mono">北京时间 ${escapeHtml(utcToBeijing(p.utc_time))}</span></label>
            <input id="cfgUtcInput" class="input mono" value="${escapeHtml(p.utc_time)}" ${!writable ? "disabled" : ""} />
          </div>
          <div class="form-field">
            <label>超时 (分钟) / 重试次数</label>
            <div style="display:flex;gap:6px;">
              <input id="cfgTimeoutInput" class="input tabular-nums" type="number" min="1" max="1440" value="${Number(p.timeout_minutes || 120)}" ${!writable ? "disabled" : ""} style="flex:1;" />
              <input id="cfgRetryInput" class="input tabular-nums" type="number" min="0" max="10" value="${Number(p.retry ?? 1)}" ${!writable ? "disabled" : ""} style="width:76px;" />
            </div>
          </div>
          <div class="form-field full">
            <label>默认启动参数 (args)</label>
            <input id="cfgArgsInput" class="input mono" value="${escapeHtml(p.args || "")}" ${!writable ? "disabled" : ""} />
          </div>
          <div class="form-field full">
            <label class="checkbox-label">
              <input id="cfgEnabledChk" type="checkbox" ${p.enabled && !archived ? "checked" : ""} ${!writable || archived ? "disabled" : ""} />
              <span>启用每日自动调度 ${archived ? "（请先从归档恢复）" : ""}</span>
            </label>
          </div>
        </div>

        <div class="form-field">
          <label>变更预览 (Diff)</label>
          <div class="diff-box" id="cfgDiffBox"><span class="muted-text">暂无未保存修改</span></div>
        </div>

        <div style="border-top:1px solid var(--border-hairline);padding-top:10px;display:flex;gap:8px;flex-wrap:wrap;justify-content:space-between;">
          <button type="button" class="btn btn-warn btn-xs" data-action="cfg-reset-today" data-task-id="${escapeHtml(p.id)}" ${!store.af?.is_today ? "disabled" : ""} title="仅解除今日自动触发锁，保留启动历史">
            清除今日触发标记
          </button>
          <button type="button" class="btn btn-xs" data-action="cfg-toggle-archive" data-task-id="${escapeHtml(p.id)}" data-archived="${archived ? "false" : "true"}" ${!writable ? "disabled" : ""}>
            ${archived ? "从归档恢复" : "归档项目"}
          </button>
        </div>
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">关闭</button>
        <button type="button" class="btn btn-primary" data-action="cfg-save" data-task-id="${escapeHtml(p.id)}" ${!writable ? "disabled" : ""}>保存并热生效</button>
      </div>
    `;
    return;
  }

  if (d.kind === "settings") {
    const s = d.settings || {};
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>系统设置与手机推送通知</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="form-grid">
          <div class="form-field full">
            <label>外网访问域名（用于推送附带直达链接）</label>
            <input id="stPanelUrl" class="input" placeholder="https://panel.example.com" value="${escapeHtml(s.panel_url || "")}" />
          </div>
          <div class="form-field">
            <label>面板密码（Cloudflare Zero Trust 可留空）</label>
            <input id="stPanelPassword" class="input" type="password" value="${escapeHtml(s.panel_password || "")}" />
          </div>
          <div class="form-field">
            <label>每日日报发送时间 (HH:MM)</label>
            <input id="stDailyTime" class="input mono" value="${escapeHtml(s.daily_report_time || "21:00")}" />
          </div>
          <div class="form-field">
            <label>Git 自动拉取间隔 (分钟，0=关)</label>
            <input id="stAutoGitMins" class="input tabular-nums" type="number" min="0" value="${escapeHtml(s.auto_git_sync_minutes || "0")}" />
          </div>
          <div class="form-field">
            <label>真Gas自动同步间隔 (分钟，0=关)</label>
            <input id="stAutoGasMins" class="input tabular-nums" type="number" min="0" value="${escapeHtml(s.billing_auto_gas_sync_minutes || "720")}" />
          </div>
          <div class="form-field">
            <label>日志保留天数</label>
            <input id="stRetention" class="input tabular-nums" type="number" min="1" value="${escapeHtml(s.log_retention_days || "14")}" />
          </div>
          <div class="form-field full">
            <label class="checkbox-label"><input id="stAutoGasEnabled" type="checkbox" ${s.billing_auto_gas_sync_enabled === "true" ? "checked" : ""} /><span>开启真Gas项目定时自动同步（默认关闭；开启后将直连公共 RPC 查交易回执）</span></label>
            <label class="checkbox-label"><input id="stDailyEnabled" type="checkbox" ${s.daily_report_enabled === "true" ? "checked" : ""} /><span>开启每日日报推送</span></label>
            <label class="checkbox-label"><input id="stNotifyAuth" type="checkbox" ${s.notify_on_auth_expired === "true" ? "checked" : ""} /><span>独立扩展项目登录过期立即推送</span></label>
            <label class="checkbox-label"><input id="stNotifyFail" type="checkbox" ${s.notify_on_failure === "true" ? "checked" : ""} /><span>独立扩展项目失败立即推送</span></label>
          </div>
          <div class="form-field full"><label>Bark URL</label><input id="stBark" class="input" value="${escapeHtml(s.bark_url || "")}" /></div>
          <div class="form-field full"><label>飞书 Webhook</label><input id="stFeishu" class="input" value="${escapeHtml(s.feishu_webhook || "")}" /></div>
          <div class="form-field full"><label>企业微信 Webhook</label><input id="stWecom" class="input" value="${escapeHtml(s.wecom_webhook || "")}" /></div>
          <div class="form-field full"><label>钉钉 Webhook</label><input id="stDingtalk" class="input" value="${escapeHtml(s.dingtalk_webhook || "")}" /></div>
          <div class="form-field"><label>Telegram Bot Token</label><input id="stTgToken" class="input" value="${escapeHtml(s.telegram_bot_token || "")}" /></div>
          <div class="form-field"><label>Telegram Chat ID</label><input id="stTgChat" class="input" value="${escapeHtml(s.telegram_chat_id || "")}" /></div>
          <div class="form-field full"><label>自定义 Webhook</label><input id="stCustom" class="input" value="${escapeHtml(s.custom_webhook || "")}" /></div>
        </div>
        ${d.reportPreview ? `<pre class="log-viewport" style="max-height:180px;">${escapeHtml(d.reportPreview)}</pre>` : ""}
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn btn-xs" data-action="st-test-notify">测试推送</button>
        <button type="button" class="btn btn-xs" data-action="st-daily-report">发送今日日报</button>
        <button type="button" class="btn btn-primary" data-action="st-save">保存设置</button>
      </div>
    `;
  }

  if (d.kind === "hub-project") {
    const p = d.project || {};
    const isEdit = Boolean(p.id);
    const mode = p.mode || "cron";
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>${isEdit ? `编辑扩展项目 · ${escapeHtml(p.name)}` : "新增独立扩展项目"}</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <input type="hidden" id="hubPmId" value="${p.id || ""}" />
        <div class="form-grid">
          <div class="form-field"><label>项目名称 *</label><input id="hubPmName" class="input" value="${escapeHtml(p.name || "")}" /></div>
          <div class="form-field"><label>分类标签</label><input id="hubPmCategory" class="input" value="${escapeHtml(p.category || "默认")}" /></div>
          <div class="form-field full"><label>说明</label><input id="hubPmDesc" class="input" value="${escapeHtml(p.description || "")}" /></div>
          <div class="form-field">
            <label>运行模式</label>
            <select id="hubPmMode" class="select">
              <option value="cron" ${mode === "cron" ? "selected" : ""}>定时任务 (Cron)</option>
              <option value="daemon" ${mode === "daemon" ? "selected" : ""}>24h 常驻守护</option>
              <option value="manual" ${mode === "manual" ? "selected" : ""}>仅手动触发</option>
            </select>
          </div>
          <div class="form-field ${mode === "cron" ? "" : "hidden"}" id="hubPmCronWrap">
            <label>Cron 表达式</label>
            <input id="hubPmCron" class="input mono" value="${escapeHtml(p.cron_expr || "0 9 * * *")}" />
          </div>
          <div class="form-field"><label>工作目录 *</label><input id="hubPmWorkdir" class="input mono" value="${escapeHtml(p.workdir || "")}" /></div>
          <div class="form-field"><label>超时 (秒)</label><input id="hubPmTimeout" class="input tabular-nums" type="number" min="5" value="${Number(p.timeout_seconds || 600)}" /></div>
          <div class="form-field full"><label>启动命令 *</label><input id="hubPmCommand" class="input mono" value="${escapeHtml(p.command || "uv run main.py")}" /></div>
          <div class="form-field full"><label>Git 仓库地址</label><input id="hubPmGitUrl" class="input" value="${escapeHtml(p.git_repo_url || "")}" /></div>
          <div class="form-field"><label>Git 分支</label><input id="hubPmGitBranch" class="input" value="${escapeHtml(p.git_branch || "main")}" /></div>
          <div class="form-field"><label>Git 根目录</label><input id="hubPmGitRoot" class="input" value="${escapeHtml(p.git_root || "")}" /></div>
          <div class="form-field full"><label>同步后命令</label><input id="hubPmPostSync" class="input mono" value="${escapeHtml(p.post_sync_command || "")}" /></div>
          <div class="form-field"><label>过期退出码</label><input id="hubPmAuthCode" class="input tabular-nums" type="number" value="${Number(p.auth_expired_exit_code || 41)}" /></div>
          <div class="form-field"><label>过期匹配正则</label><input id="hubPmAuthPat" class="input mono" value="${escapeHtml(p.auth_expired_pattern || "")}" /></div>
          <div class="form-field"><label>重登命令</label><input id="hubPmRelogin" class="input mono" value="${escapeHtml(p.relogin_command || "")}" /></div>
          <div class="form-field"><label>二维码路径</label><input id="hubPmQrPath" class="input mono" value="${escapeHtml(p.qr_image_path || "")}" /></div>
          <div class="form-field full">
            <label class="checkbox-label"><input id="hubPmAutoSync" type="checkbox" ${p.auto_sync_before_run ? "checked" : ""} /><span>运行前自动拉取 Git</span></label>
            <label class="checkbox-label"><input id="hubPmEnabled" type="checkbox" ${p.enabled !== false ? "checked" : ""} /><span>启用此项目调度</span></label>
          </div>
        </div>
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">取消</button>
        <button type="button" class="btn btn-primary" data-action="hub-save-project">保存项目</button>
      </div>
    `;
    return;
  }

  if (d.kind === "hub-auth") {
    const p = d.project;
    const entries = Object.entries(p.secrets || {});
    const rows = entries.length > 0 ? entries : [["COOKIE", ""]];
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>凭证与扫码重登 · ${escapeHtml(p.name)}</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="seg-group">
          <button type="button" class="seg-btn ${d.authTab !== "qr" ? "active" : ""}" data-action="hub-auth-tab" data-tab="cookie">环境变量 / 文件</button>
          <button type="button" class="seg-btn ${d.authTab === "qr" ? "active" : ""}" data-action="hub-auth-tab" data-tab="qr">扫码 / 脚本重登</button>
        </div>
        ${
          d.authTab !== "qr"
            ? `
            <div id="hubSecretsBox" style="display:flex;flex-direction:column;gap:8px;">
              ${rows
                .map(
                  ([k, v]) => `
                  <div class="hub-secret-row" style="display:grid;grid-template-columns:1fr 1.5fr auto;gap:6px;">
                    <input class="input mono hub-sec-key" placeholder="变量名" value="${escapeHtml(k)}" />
                    <input class="input mono hub-sec-val" placeholder="凭证值" value="${escapeHtml(v)}" />
                    <button type="button" class="btn btn-danger btn-xs" data-action="hub-del-secret">删</button>
                  </div>`
                )
                .join("")}
            </div>
            <div><button type="button" class="btn btn-xs" data-action="hub-add-secret">添加环境变量</button></div>
            <div class="form-field"><label>凭证文件相对路径</label><input id="hubAuthFilePath" class="input mono" value="${escapeHtml(p.auth_file_path || "")}" /></div>
            <div class="form-field"><label>文件内容</label><textarea id="hubAuthFileContent" class="textarea">${escapeHtml(p.auth_file_content || "")}</textarea></div>
          `
            : `
            <div class="muted-text">${p.relogin_command ? `重登命令：${escapeHtml(p.relogin_command)}` : "未配置 relogin_command"}</div>
            <div style="display:flex;gap:8px;">
              <button type="button" class="btn btn-warn btn-xs" data-action="hub-trigger-relogin" data-id="${p.id}" ${p.relogin_command ? "" : "disabled"}>运行重登脚本</button>
              <button type="button" class="btn btn-xs" data-action="hub-refresh-qr" data-id="${p.id}">刷新二维码</button>
            </div>
            ${d.qrUrl ? `<div class="qr-preview"><img src="${escapeHtml(d.qrUrl)}" alt="登录二维码" /></div>` : ""}
            <pre class="log-viewport" style="max-height:220px;">${escapeHtml(d.reloginLog || "(点击运行重登脚本查看实时日志)")}</pre>
          `
        }
      </div>
      ${
        d.authTab !== "qr"
          ? `<div class="drawer-footer">
              <button type="button" class="btn" data-action="hub-save-auth" data-id="${p.id}" data-rerun="false">仅保存凭证</button>
              <button type="button" class="btn btn-ok" data-action="hub-save-auth" data-id="${p.id}" data-rerun="true">保存并重跑验证</button>
            </div>`
          : ""
      }
    `;
    return;
  }

    if (d.kind === "hub-log") {
    const runs = d.runs || [];
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>运行日志 · ${escapeHtml(d.title || "")}</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <select id="hubRunLogSelect" class="select">
          ${
            runs.length === 0
              ? `<option value="">暂无运行记录</option>`
              : runs
                  .map(
                    (r) =>
                      `<option value="${r.id}" ${Number(r.id) === Number(d.selectedRunId) ? "selected" : ""}>#${r.id} · ${escapeHtml(r.status)} · ${escapeHtml(r.started_at || "")}</option>`
                  )
                  .join("")
          }
        </select>
        <div class="muted-text mono">${escapeHtml(d.meta || "")}</div>
        <pre class="log-viewport" style="flex:1;">${escapeHtml(d.log || "(无日志)")}</pre>
      </div>
    `;
  } else if (d.kind === "billing-entry") {
    const projects = store.billing.data?.all_projects || store.billing.data?.projects || [];
    const curKind = d.entryKind || "gas";
    const selProjId = d.projectId || store.billing.projectId || projects[0]?.id || "";
    const curProj = projects.find((p) => String(p.id) === String(selProjId));
    const defaultAsset = curKind === "gas" ? (curProj?.gas_symbol || "BNB") : "USDT";
    const valBatches = (store.billing.data?.valuations || []).filter((v) => Number(v.quantity) > 0);
    const todayUtc = new Date().toISOString().slice(0, 10);
    const wantPid = d.reduceProjectId === "" || d.reduceProjectId === undefined ? null : Number(d.reduceProjectId);
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>记一笔计费流水</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="form-grid">
          <div class="form-field">
            <label>所属项目</label>
            <select id="bilEntProject" class="select">
              ${projects.map((p) => `<option value="${p.id}" ${String(p.id) === String(selProjId) ? "selected" : ""}>${escapeHtml(p.display_name)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label>流水类型</label>
            <select id="bilEntKind" class="select">
              <option value="gas" ${curKind === "gas" ? "selected" : ""}>Gas 消耗</option>
              <option value="op_cost" ${curKind === "op_cost" ? "selected" : ""}>投入成本（买号/邮箱/代理等）</option>
              <option value="income" ${curKind === "income" ? "selected" : ""}>收益（空投/卖号等）</option>
            </select>
          </div>
          <div class="form-field">
            <label>发生日期 (UTC)</label>
            <input id="bilEntDate" type="date" class="input mono" value="${todayUtc}" />
          </div>
          <div class="form-field">
            <label>分类标签</label>
            <input id="bilEntCategory" class="input" value="${curKind === "gas" ? "gas" : curKind === "income" ? "airdrop" : "email"}" placeholder="如 gas / email / proxy / airdrop" />
          </div>
          <div class="form-field">
            <label>原币种</label>
            <input id="bilEntAsset" class="input mono" value="${escapeHtml(defaultAsset)}" placeholder="BNB / ETH / USDT / CNY" />
          </div>
          <div class="form-field">
            <label>数量</label>
            <input id="bilEntAmount" type="number" step="any" class="input mono" placeholder="如 0.015 或 100" />
          </div>
          <div class="form-field ${curKind === "gas" ? "hidden" : ""}" id="bilEntPriceWrap">
            <label>当时单价 (USD, 可留空用当前报价)</label>
            <input id="bilEntPrice" type="number" step="any" class="input mono" placeholder="留空则查最新报价" />
          </div>
          <div class="form-field ${curKind === "gas" ? "hidden" : ""}" id="bilEntFxWrap">
            <label>USD/CNY 汇率 (可选，仅本笔使用)</label>
            <input id="bilEntFx" type="number" step="any" class="input mono" value="" placeholder="留空按当日汇率 (${escapeHtml(String(Number(store.billing.data?.meta?.fx_usdcny || 6.674)))})" />
          </div>
          <div class="form-field ${curKind === "gas" ? "" : "hidden"}" id="bilEntGasNetWrap">
            <label>网络</label>
            <input id="bilEntNetwork" class="input mono" value="${escapeHtml(curProj?.network || "BSC")}" placeholder="BSC / OPBNB / BASE / SEPOLIA" />
          </div>
          <div class="form-field ${curKind === "gas" ? "" : "hidden"}" id="bilEntGasTxWrap">
            <label>交易哈希 TxHash (可选，防重用)</label>
            <input id="bilEntTx" class="input mono" placeholder="0x..." />
          </div>
          <div class="form-field full ${curKind === "gas" ? "" : "hidden"}" id="bilEntTestnetWrap">
            <label class="checkbox-label"><input id="bilEntTestnetChk" type="checkbox" /><span>属于测试网免费 Gas（只记用量，不计入真实亏损）</span></label>
          </div>
          <div class="form-field full ${curKind === "income" && valBatches.length > 0 ? "" : "hidden"}" id="bilEntReduceWrap">
            <label>卖出联动扣减估值批次 (可选)</label>
            <select id="bilEntReduceScope" class="select">
              <option value="">不扣减账号估值</option>
              ${valBatches
                .map((v) => {
                  const pKey = v.project_id === null || v.project_id === undefined ? "standalone" : String(v.project_id);
                  const valKey = `${pKey}|${v.scope_id}`;
                  const catPrefix = v.category ? `[${v.category}] ` : v.project_name ? `[${v.project_name}] ` : "";
                  const isSel =
                    d.reduceScopeId &&
                    d.reduceScopeId === v.scope_id &&
                    (wantPid === null ? (v.project_id === null || v.project_id === undefined) : Number(v.project_id) === wantPid);
                  return `<option value="${escapeHtml(valKey)}" ${isSel ? "selected" : ""}>${escapeHtml(catPrefix)}${escapeHtml(v.label)} (${Number(v.quantity)} 个 @ ${Number(v.unit_price)} ${escapeHtml(v.currency)})</option>`;
                })
                .join("")}
            </select>
          </div>
          <div class="form-field ${curKind === "income" && valBatches.length > 0 ? "" : "hidden"}" id="bilEntReduceQtyWrap">
            <label>卖出扣减数量</label>
            <input id="bilEntReduceQty" type="number" step="any" class="input mono" placeholder="如 10" />
          </div>
          <div class="form-field full">
            <label>备注</label>
            <input id="bilEntNote" class="input" placeholder="如 100个号日常交互 / 场外卖号 40U" />
          </div>
        </div>
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">取消</button>
        <button type="button" class="btn btn-primary" data-action="billing-save-entry">保存流水</button>
      </div>
    `;
  } else if (d.kind === "billing-valuation") {
    const targetPid = d.projectId === "" || d.projectId === undefined || d.projectId === null ? null : Number(d.projectId);
    const existing = d.scopeId
      ? (store.billing.data?.valuations || []).find(
          (v) => v.scope_id === d.scopeId && (v.project_id ?? null) === targetPid
        )
      : null;
    const defaultCat = existing?.category || d.category || "推特";
    const catOpts = ["推特", "DC", "邮箱"];
    if (defaultCat && !catOpts.includes(defaultCat)) catOpts.push(defaultCat);
    const todayUtc = new Date().toISOString().slice(0, 10);
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>${existing ? "调整账号资产估值" : "新增账号资产"}</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="form-grid">
          <div class="form-field">
            <label>资产类型</label>
            <select id="bilValCategory" class="select">
              ${catOpts.map((c) => `<option value="${escapeHtml(c)}" ${defaultCat === c ? "selected" : ""}>${escapeHtml(c)}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label>批次标识 Scope ID</label>
            <input id="bilValScope" class="input mono" value="${escapeHtml(existing?.scope_id || "")}" ${existing ? "readonly" : ""} placeholder="留空自动生成批次 ID" />
          </div>
          <div class="form-field">
            <label>资产名称 / 批次</label>
            <input id="bilValLabel" class="input" value="${escapeHtml(existing?.label || "")}" placeholder="如 老蓝V号100个 / Outlook邮箱" />
          </div>
          <div class="form-field">
            <label>生效日期 (UTC)</label>
            <input id="bilValDate" type="date" class="input mono" value="${todayUtc}" />
          </div>
          <div class="form-field">
            <label>有效账号数量 (清仓/归零填 0)</label>
            <input id="bilValQty" type="number" step="any" class="input mono" value="${existing ? Number(existing.quantity) : 100}" />
          </div>
          <div class="form-field">
            <label>单号估算价值</label>
            <input id="bilValPrice" type="number" step="any" class="input mono" value="${existing ? Number(existing.unit_price) : ""}" placeholder="如 5" />
          </div>
          <div class="form-field">
            <label>估值币种</label>
            <select id="bilValCurr" class="select">
              <option value="USD" ${(existing?.currency || "USD") === "USD" ? "selected" : ""}>USD</option>
              <option value="CNY" ${existing?.currency === "CNY" ? "selected" : ""}>CNY</option>
            </select>
          </div>
          <div class="form-field">
            <label>账号状态</label>
            <select id="bilValStatus" class="select">
              <option value="holding" ${(existing?.status || "holding") === "holding" ? "selected" : ""}>持有中</option>
              <option value="sold" ${existing?.status === "sold" ? "selected" : ""}>已卖出</option>
              <option value="banned" ${existing?.status === "banned" ? "selected" : ""}>已封号</option>
              <option value="zeroed" ${existing?.status === "zeroed" ? "selected" : ""}>已归零</option>
            </select>
          </div>
          <div class="form-field full">
            <label>估值说明 / 依据</label>
            <input id="bilValReason" class="input" value="${escapeHtml(existing?.reason || "")}" placeholder="如 场外收购价参考 / 按成本计价" />
          </div>
        </div>
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">取消</button>
        <button type="button" class="btn btn-primary" data-action="billing-save-valuation" data-project-id="${existing?.project_id ?? ""}">保存资产快照</button>
      </div>
    `;
  } else if (d.kind === "billing-project") {
    const p = d.project || null;
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>${p ? `项目计费设置 · ${escapeHtml(p.display_name)}` : "新增外部计费项目"}</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="form-grid">
          <div class="form-field full">
            <label>项目名称</label>
            <input id="bilProjName" class="input" value="${escapeHtml(p?.display_name || "")}" placeholder="如 Abstract / Monad 测试网" />
          </div>
          <div class="form-field">
            <label>默认链 / 网络</label>
            <input id="bilProjNet" list="bilProjNetList" class="input mono" value="${escapeHtml(p?.network || "BSC")}" placeholder="BSC / BASE-SEPOLIA / OFFCHAIN" />
            <datalist id="bilProjNetList">
              <option value="BSC"></option>
              <option value="OPBNB"></option>
              <option value="ETH"></option>
              <option value="BASE"></option>
              <option value="ARB"></option>
              <option value="OP"></option>
              <option value="BASE-SEPOLIA"></option>
              <option value="SEPOLIA"></option>
              <option value="BSC-TESTNET"></option>
              <option value="QMS-TESTNET"></option>
              <option value="FLOP-TESTNET"></option>
              <option value="OFFCHAIN"></option>
            </datalist>
          </div>
          <div class="form-field">
            <label>默认 Gas 币种</label>
            <input id="bilProjSym" class="input mono" value="${escapeHtml(p?.gas_symbol || "BNB")}" placeholder="BNB / ETH / SOL" />
          </div>
          <div class="form-field">
            <label>当前阶段</label>
            <select id="bilProjStage" class="select">
              <option value="farming" ${(p?.stage || "farming") === "farming" ? "selected" : ""}>撸毛中</option>
              <option value="tge" ${p?.stage === "tge" ? "selected" : ""}>已发币</option>
              <option value="exited" ${p?.stage === "exited" ? "selected" : ""}>已清仓</option>
              <option value="rugged" ${p?.stage === "rugged" ? "selected" : ""}>已反撸</option>
            </select>
          </div>
          ${
            p
              ? `<div class="form-field"><label class="checkbox-label" style="margin-top:22px;"><input id="bilProjArch" type="checkbox" ${p.archived ? "checked" : ""} /><span>归档隐藏 (保留历史账目)</span></label></div>`
              : ""
          }
          <div class="form-field full">
            <label>备注</label>
            <input id="bilProjNote" class="input" value="${escapeHtml(p?.note || "")}" />
          </div>
        </div>
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">取消</button>
        <button type="button" class="btn btn-primary" data-action="billing-save-project" data-id="${p ? p.id : ""}">保存</button>
      </div>
    `;
  } else if (d.kind === "billing-quotes") {
    const quotes = store.billing.data?.quotes || [];
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>参考币价与汇率设置</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="muted-text">新报价仅作用于此后入账的流水，历史记录保持原始锁定汇率不变。</div>
        <div class="form-grid">
          <div class="form-field">
            <label>资产 / 币种</label>
            <input id="bilQuoteAsset" class="input mono" value="USD" placeholder="USD / BNB / ETH / SOL" />
          </div>
          <div class="form-field">
            <label>计价目标</label>
            <select id="bilQuoteCurr" class="select">
              <option value="CNY">CNY (外汇汇率)</option>
              <option value="USD">USD (币价)</option>
            </select>
          </div>
          <div class="form-field full">
            <label>最新汇率 / 单价</label>
            <input id="bilQuoteRate" type="number" step="any" class="input mono" value="${escapeHtml(String(Number(store.billing.data?.meta?.fx_usdcny || 6.674)))}" />
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
          <button type="button" class="btn btn-primary btn-xs" data-action="billing-save-quote">追加新报价快照</button>
          <button type="button" class="btn btn-xs" data-action="billing-refresh-quotes">一键同步实时汇率/币价</button>
        </div>
        <div class="table-scroll" style="max-height:260px;">
          <table class="data-table">
            <thead><tr><th>基准</th><th>目标</th><th>报价</th><th>生效时间(UTC)</th><th>来源</th></tr></thead>
            <tbody>
              ${quotes
                .map(
                  (q) => `<tr><td class="mono">${escapeHtml(q.base_asset)}</td><td class="mono">${escapeHtml(q.quote_currency)}</td><td class="mono tabular-nums">${Number(q.rate)}</td><td class="mono muted-text">${escapeHtml(q.quoted_at)}</td><td>${escapeHtml(q.source)}</td></tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">关闭</button>
      </div>
    `;
  } else if (d.kind === "billing-gas-sync") {
    const projects = store.billing.data?.all_projects || store.billing.data?.projects || [];
    const defaultSyncProj =
      projects.find((p) => (p.gas_type || "mainnet") === "mainnet" && p.has_tx_table) ||
      projects.find((p) => (p.gas_type || "mainnet") === "mainnet") ||
      projects[0];
    const selProjId = d.projectId || store.billing.projectId || defaultSyncProj?.id || "";
    const curProj = projects.find((p) => String(p.id) === String(selProjId));
    const curGt = curProj?.gas_type || "mainnet";
    const syncMode = d.mode || (curProj?.source_kind === "manual" || (curProj?.source_kind === "af" && !curProj?.has_tx_table) ? "paste" : "scan");
    const chainList = ["BSC", "OPBNB", "ETH", "BASE", "ARB", "OP", "SEPOLIA", "BSC-TESTNET", "BASE-SEPOLIA"];
    const selNet = d.network || (chainList.includes((curProj?.network || "").toUpperCase()) ? curProj.network.toUpperCase() : "BSC");
    const res = d.result || null;
    const projHint = curProj
      ? curGt === "none"
        ? "提示：该项目为纯链下交互（无 Gas），通常无需同步。"
        : curGt === "testnet"
          ? `提示：该项目为测试网 (${curProj.network})，同步后仅记数量，不计入真 Gas。`
          : curProj.has_tx_table
            ? `真Gas主网项目 (${curProj.network}) · 已检测到 TxHash 数据表，可直接点击「开始同步」。`
            : `真Gas主网项目 (${curProj.network}) · data/ 表暂无 TxHash 列，建议使用「手动粘贴 TxHash」。`
      : "";
    panel.innerHTML = `
      <div class="drawer-header">
        <h3>链上 RPC 自动同步 Gas</h3>
        <button type="button" class="btn btn-icon" data-action="close-drawer" aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="drawer-body">
        <div class="muted-text">只读请求公共或自定义 HTTPS RPC 回执，按链上真实 Fee 币本位入账（真Gas 与测试网自动隔离）。</div>
        <div class="form-grid">
          <div class="form-field">
            <label>目标项目</label>
            <select id="bilSyncProject" class="select">
              ${projects
                .map((p) => {
                  const tag =
                    p.gas_type === "none"
                      ? " [无Gas]"
                      : p.gas_type === "testnet"
                        ? " [测试网]"
                        : p.has_tx_table
                          ? " [真Gas·有表]"
                          : " [真Gas·无Tx表]";
                  return `<option value="${p.id}" ${String(p.id) === String(selProjId) ? "selected" : ""}>${escapeHtml(p.display_name)}${tag}</option>`;
                })
                .join("")}
            </select>
          </div>
          <div class="form-field">
            <label>同步方式</label>
            <select id="bilSyncMode" class="select">
              <option value="scan" ${syncMode === "scan" ? "selected" : ""} ${curProj?.source_kind === "manual" ? "disabled" : ""}>自动扫描项目 data/ 日志</option>
              <option value="paste" ${syncMode === "paste" ? "selected" : ""}>手动粘贴 TxHash 批量同步</option>
            </select>
          </div>
          ${projHint ? `<div class="form-field full"><div class="muted-text" style="font-size:11.5px;">${escapeHtml(projHint)}</div></div>` : ""}
          <div class="form-field">
            <label>目标 EVM 网络</label>
            <select id="bilSyncNetwork" class="select">
              ${chainList.map((net) => `<option value="${net}" ${selNet === net ? "selected" : ""}>${net}</option>`).join("")}
            </select>
          </div>
          <div class="form-field">
            <label>单批查链上限 (1~100)</label>
            <input id="bilSyncMaxTxs" type="number" min="1" max="100" class="input mono" value="${Number(d.maxTxs || 50)}" />
          </div>
          <div class="form-field full">
            <label>自定义 HTTPS RPC (可选)</label>
            <input id="bilSyncCustomRpc" class="input mono" value="${escapeHtml(d.customRpcUrl || "")}" placeholder="留空使用内置公共只读节点" />
          </div>
          <div class="form-field full ${syncMode === "scan" ? "" : "hidden"}" id="bilSyncInvitesWrap">
            <label class="checkbox-label"><input id="bilSyncInvitesChk" type="checkbox" ${d.includeInvites ? "checked" : ""} /><span>包含邀请扩展大表 (如 invite_wallets.csv)</span></label>
          </div>
          <div class="form-field full ${syncMode === "paste" ? "" : "hidden"}" id="bilSyncPasteWrap">
            <label>粘贴交易哈希 TxHash (换行或逗号分隔，最多 100 条)</label>
            <textarea id="bilSyncHashes" class="textarea mono" rows="4" placeholder="0x...&#10;0x...">${escapeHtml(d.txHashesText || "")}</textarea>
          </div>
        </div>
        ${
          res
            ? `<div class="diff-box">
                <div><strong>本次同步结果 (${escapeHtml(res.network)} · chainId=${res.chain_id}${res.rpc_host ? " · " + escapeHtml(res.rpc_host) : ""})</strong></div>
                <div>候选 ${res.total_candidates} · 已去重跳过 ${res.already_synced}${res.suppressed ? " · 已冲销抑制 " + res.suppressed : ""} · 新增入账 <strong class="diff-add">${res.synced}</strong> · 未上链/未查到 ${res.not_found}${res.reverted_count ? " · Reverted " + res.reverted_count : ""}</div>
                <div>本批新增 Gas：<strong>${escapeHtml(String(res.total_fee_native))} ${escapeHtml(res.gas_symbol || "")}</strong>（币本位） · 剩余未处理：${res.remaining}</div>
                ${res.scanned_files?.length ? `<div class="muted-text">扫描文件：${escapeHtml(res.scanned_files.join(", "))}</div>` : ""}
                ${res.errors?.length ? `<div class="diff-del">提示/错误：${escapeHtml(res.errors.join(" | "))}</div>` : ""}
              </div>`
            : ""
        }
      </div>
      <div class="drawer-footer">
        <button type="button" class="btn" data-action="close-drawer">关闭</button>
        ${res?.has_more ? `<button type="button" class="btn btn-warn" data-action="billing-gas-sync-next" data-cursor="${res.next_cursor}">继续同步下一批 (${res.remaining})</button>` : ""}
        <button type="button" class="btn btn-primary" data-action="billing-run-gas-sync">开始同步</button>
      </div>
    `;
  }

  const closeBtn = panel.querySelector("[data-action='close-drawer']");
  if (closeBtn && typeof closeBtn.focus === "function") {
    closeBtn.focus();
  }
}
