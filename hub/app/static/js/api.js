export async function apiRequest(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401) {
    const lock = document.getElementById("lockScreen");
    if (lock) lock.classList.remove("hidden");
    const err = new Error("需要输入面板密码");
    err.status = 401;
    throw err;
  }
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const err = new Error(data.detail || data.message || `请求失败 (${res.status})`);
    err.status = res.status;
    err.payload = data;
    throw err;
  }
  return data;
}

export const afApi = {
  getOverview: (date = "", signal = undefined) => {
    const q = date ? `?date=${encodeURIComponent(date)}` : "";
    return apiRequest(`/api/af/overview${q}`, { signal });
  },
  getProxyPool: (signal = undefined) => apiRequest("/api/af/proxy-pool", { signal }),
  refreshProxyPool: () => apiRequest("/api/af/proxy-pool/refresh", { method: "POST" }),
  getLogTail: (path, lines = 250, level = "all", query = "", signal = undefined) => {
    const params = new URLSearchParams({
      path,
      lines: String(lines),
      level,
      q: query || "",
    });
    return apiRequest(`/api/af/logs/tail?${params.toString()}`, { signal });
  },
  getTaskCli: (taskId, signal = undefined) =>
    apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}/cli`, { signal }),
  previewArgs: (taskId, structured) =>
    apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}/preview-args`, {
      method: "POST",
      body: JSON.stringify(structured),
    }),
  getTaskAccounts: (taskId, date = "", signal = undefined) => {
    const q = date ? `?date=${encodeURIComponent(date)}` : "";
    return apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}/accounts${q}`, { signal });
  },
  runTask: (taskId, payload) =>
    apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}/run`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  stopTask: (taskId, payload) =>
    apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}/stop`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateTask: (taskId, payload) =>
    apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  resetToday: (taskId, expectedUtcDate) =>
    apiRequest(`/api/af/tasks/${encodeURIComponent(taskId)}/reset-today`, {
      method: "POST",
      body: JSON.stringify({ expected_utc_date: expectedUtcDate }),
    }),
  restartScheduler: () => apiRequest("/api/af/scheduler/restart", { method: "POST" }),
};

export const hubApi = {
  login: (password) =>
    apiRequest("/api/auth/login", { method: "POST", body: JSON.stringify({ password }) }),
  getDashboard: (date = "", includeArchived = false, signal = undefined) => {
    const params = new URLSearchParams();
    if (date) params.set("date", date);
    params.set("include_archived", String(Boolean(includeArchived)));
    return apiRequest(`/api/dashboard?${params.toString()}`, { signal });
  },
  getProject: (id, revealSecrets = false) =>
    apiRequest(`/api/projects/${id}${revealSecrets ? "?reveal_secrets=1" : ""}`),
  createProject: (payload) =>
    apiRequest("/api/projects", { method: "POST", body: JSON.stringify(payload) }),
  updateProject: (id, payload) =>
    apiRequest(`/api/projects/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteProject: (id) => apiRequest(`/api/projects/${id}`, { method: "DELETE" }),
  runProject: (id) => apiRequest(`/api/projects/${id}/run`, { method: "POST" }),
  stopProject: (id) => apiRequest(`/api/projects/${id}/stop`, { method: "POST" }),
  syncProject: (id) => apiRequest(`/api/projects/${id}/sync`, { method: "POST" }),
  syncAllGit: () => apiRequest("/api/projects/sync-all", { method: "POST" }),
  updateAuth: (id, payload) =>
    apiRequest(`/api/projects/${id}/auth`, { method: "PUT", body: JSON.stringify(payload) }),
  triggerRelogin: (id) => apiRequest(`/api/projects/${id}/relogin`, { method: "POST" }),
  getRuns: (projectId, limit = 25) =>
    apiRequest(`/api/runs?project_id=${projectId}&limit=${limit}`),
  getRunLog: (runId) => apiRequest(`/api/runs/${runId}/log`),
  getSettings: () => apiRequest("/api/settings"),
  saveSettings: (payload) =>
    apiRequest("/api/settings", { method: "PUT", body: JSON.stringify(payload) }),
  testNotify: () => apiRequest("/api/notifications/test", { method: "POST" }),
  sendDailyReport: () => apiRequest("/api/notifications/daily-report", { method: "POST" }),
};

export const billingApi = {
  getOverview: (range = "all", projectId = "", includeArchived = false, signal = undefined) => {
    const params = new URLSearchParams({ range: range || "all" });
    if (projectId) params.set("project_id", String(projectId));
    if (includeArchived) params.set("include_archived", "true");
    return apiRequest(`/api/billing/overview?${params.toString()}`, { signal });
  },
  createProject: (payload) =>
    apiRequest("/api/billing/projects", { method: "POST", body: JSON.stringify(payload) }),
  updateProject: (id, payload) =>
    apiRequest(`/api/billing/projects/${id}`, { method: "PATCH", body: JSON.stringify(payload) }),
  createEntry: (payload) =>
    apiRequest("/api/billing/entries", { method: "POST", body: JSON.stringify(payload) }),
  reverseEntry: (id, reason = "") =>
    apiRequest(`/api/billing/entries/${id}/reverse`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  createValuation: (payload) =>
    apiRequest("/api/billing/valuations", { method: "POST", body: JSON.stringify(payload) }),
  listQuotes: () => apiRequest("/api/billing/quotes"),
  createQuote: (payload) =>
    apiRequest("/api/billing/quotes", { method: "POST", body: JSON.stringify(payload) }),
  refreshQuotes: () =>
    apiRequest("/api/billing/quotes/refresh", { method: "POST" }),
  listRpcChains: () => apiRequest("/api/billing/rpc/chains"),
  syncGas: (payload) =>
    apiRequest("/api/billing/gas/sync", { method: "POST", body: JSON.stringify(payload) }),
  syncAllGas: () => apiRequest("/api/billing/gas/sync-all", { method: "POST" }),
  async exportCsv(range = "all", projectId = "", scope = "entries", includeArchived = false) {
    const params = new URLSearchParams({
      range: range || "all",
      scope: scope || "entries",
    });
    if (projectId) params.set("project_id", String(projectId));
    if (includeArchived) params.set("include_archived", "true");
    const res = await fetch(`/api/billing/export.csv?${params.toString()}`);
    if (res.status === 401) {
      const lock = document.getElementById("lockScreen");
      if (lock) lock.classList.remove("hidden");
      const err = new Error("需要输入面板密码");
      err.status = 401;
      throw err;
    }
    if (!res.ok) {
      const text = await res.text();
      throw new Error(text || `导出失败 (${res.status})`);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `autofactory-billing-${scope}-${range || "all"}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  },
};
