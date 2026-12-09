// api.js —— 后端接口封装（只读用法与既有 POST 端点；不拼路径）。

const JSON_HEADERS = { 'Accept': 'application/json' };

export class ApiError extends Error {
  constructor(message, status, payload) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload || null;
  }
}

async function request(url, { method = 'GET', body, signal, headers,
                                timeoutMs } = {}) {
  // 第 39 轮：调用方可给单次请求设上限。向导的 handoff 查询必须有时限，
  // 否则请求一直挂起时 await 永不返回，页面的等待期限也就失效。
  let controller = null;
  let timer = null;
  if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
    controller = new AbortController();
    if (signal) {
      signal.addEventListener('abort', () => controller.abort(), { once: true });
    }
    timer = setTimeout(() => { try { controller.abort(); } catch (e) {} },
                       timeoutMs);
  }
  const options = { method, headers: { ...JSON_HEADERS, ...(headers || {}) },
    signal: controller ? controller.signal : signal };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(url, options);
  } catch (error) {
    if (error && error.name === 'AbortError') {
      const timeout = new ApiError('timeout', 0, null);
      timeout.timeout = true;
      throw timeout;
    }
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
  }
  let payload = null;
  const type = response.headers.get('Content-Type') || '';
  if (type.includes('application/json')) {
    try { payload = await response.json(); } catch (error) { payload = null; }
  }
  if (!response.ok) {
    const reason = (payload && (payload.error || payload.reason)) || '';
    throw new ApiError(reason || `HTTP ${response.status}`, response.status, payload);
  }
  return payload;
}

function query(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined || value === '') continue;
    search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

function setupHeaders() {
  const token = document.documentElement.dataset.setupToken || '';
  return token ? { 'X-Setup-Token': token } : {};
}

export const api = {
  // ---- 配置模式（首次配置 / 恢复向导；与主服务接口无关） ----
  setupMode: () => request('/api/mode'),

  setupTest: (body, options) =>
    request('/api/setup/test', {
      method: 'POST', body, headers: setupHeaders(),
      signal: options && options.signal,
    }),

  setupSave: (body) =>
    request('/api/setup', { method: 'POST', body, headers: setupHeaders() }),

  // timeoutMs：给查询设上限，避免挂起请求拖住页面状态。
  setupHandoff: (timeoutMs) => request('/api/setup/handoff',
                                        { timeoutMs }),

  setupOpenFolder: () =>
    request('/api/setup/open-folder', {
      method: 'POST', body: {}, headers: setupHeaders(),
    }),
  setupLocalEngines: () =>
    request('/api/setup/local-engines', { headers: setupHeaders() }),

  // ---- 就绪与运行状态 ----
  ready: () => request('/api/ready'),

  //: 通用 POST（只用于本文件里没有专名的端点，路径仍是固定的）。
  postJson: (path, body) => request(path, { method: 'POST', body }),

  health: () => request('/api/health'),

  access: () => request('/api/access'),

  config: () => request('/api/config'),

  saveConfig: (body) => request('/api/config', { method: 'POST', body }),

  capabilities: () => request('/api/capabilities'),

  // ---- 摄像头 ----
  cameras: () => request('/api/cameras'),

  zones: (camera) => request(`/api/zones/${encodeURIComponent(camera)}`),

  saveZones: (body) => request('/api/zones/save', { method: 'POST', body }),

  environment: (camera) =>
    request(`/api/environment/${encodeURIComponent(camera)}`),

  // ---- 事件 ----
  // 统一走 v2（新库优先）：字段与前端一致，旧库自动回退。
  events: (params) => request(`/api/event-facts${query(params)}`),

  eventDetail: (id) =>
    request(`/api/event-facts/${encodeURIComponent(id)}`),

  search: (params) => request(`/api/convergence/search${query(params)}`),

  convergenceEvents: (params) =>
    request(`/api/convergence/events${query(params)}`),

  convergenceDetail: (id) =>
    request(`/api/convergence/events/${encodeURIComponent(id)}`),

  notifications: (params) => request(`/api/notifications${query(params)}`),

  ackNotification: (id) =>
    request('/api/notifications/ack', {
      method: 'POST', body: { notification_id: id },
    }),

  confirmNotification: (id) =>
    request('/api/notifications/user-confirm', {
      method: 'POST', body: { notification_id: id },
    }),

  confirmDescription: (body) =>
    request('/api/convergence/descriptions/confirm', { method: 'POST', body }),

  feedback: (body) =>
    request('/api/event-facts/feedback', { method: 'POST', body }),

  // ---- 今日摘要与画面 ----
  summary: (params) => request(`/api/summary/today${query(params)}`),

  snapshots: (params) => request(`/api/snapshots${query(params)}`),

  attention: (params) => request(`/api/ui/attention${query(params)}`),

  uiCameras: (params) => request(`/api/ui/cameras${query(params)}`),

  candidateHints: (params) =>
    request(`/api/ui/candidate-hints${query(params)}`),

  // 统一事件投影（卡片 + 游标分页 + 详情）：地址与状态都由后端给
  uiEvents: (params) => request(`/api/ui/events${query(params)}`),

  uiEventDetail: (id) =>
    request(`/api/ui/events/${encodeURIComponent(id)}`),

  // ---- 回放 ----
  // 录像段与事件时间线；后端按天返回可播放区间与缺口。
  timeline: (params) => request(`/api/playback/timeline${query(params)}`),

  // ---- 设置 ----
  models: () => request('/api/models'),

  // 本机已下载但未登记的模型：采用（写登记簿）与取消登记。
  // 只改登记簿，不搬文件、不删文件。
  adoptLocalModel: (name, path, note) => request('/api/models/local/adopt', {
    method: 'POST', body: { name, path, note },
  }),

  dropLocalModel: (name) => request('/api/models/local/drop', {
    method: 'POST', body: { name },
  }),

  reportsDaily: (params) => request(`/api/reports/daily${query(params)}`),

  layerMetrics: () => request('/api/stats/layers'),

  stats: () => request('/api/stats'),

  audit: (params) => request(`/api/audit${query(params)}`),

  // ---- 高级页 ----
  layerContribution: () => request('/api/stats/contribution'),

  storageUsage: () => request('/api/storage/usage'),

  openDataDir: () => request('/api/ui/open-data-dir', { method: 'POST', body: {} }),

  // 旧版数据接口已从界面移除（产品从未上线过旧版）。

  // ---- 设置 / 规则（写操作） ----
  settings: () => request('/api/ui/settings'),

  saveSettings: (body) =>
    request('/api/ui/settings', { method: 'POST', body }),

  confirmCleanup: (token) =>
    request('/api/ui/storage/cleanup/confirm', {
      method: 'POST', body: { token },
    }),

  rules: () => request('/api/ui/rules'),

  saveRule: (body) => request('/api/ui/rules', { method: 'POST', body }),

  deleteRule: (body) => request('/api/ui/rules', {
    method: 'POST', body: { ...body, action: 'delete' },
  }),

  venueFacts: (params) => request(`/api/venue/facts${query(params)}`),

  addFact: (body) => request('/api/venue/facts', { method: 'POST', body }),

  deleteFact: (factId) => request('/api/venue/facts', {
    method: 'POST', body: { action: 'delete', fact_id: factId },
  }),

  testCamera: (body, options) =>
    request('/api/ui/cameras/test', { method: 'POST', body,
      signal: options && options.signal }),
  localEngines: () => request('/api/local-engines'),
  testNotify: () =>
    request('/api/ui/notify/test', { method: 'POST', body: {} }),

  restartService: () =>
    request('/api/ui/restart', { method: 'POST', body: {} }),

  createCamera: (body) =>
    request('/api/ui/cameras/create', { method: 'POST', body }),

  updateCamera: (body) =>
    request('/api/ui/cameras/update', { method: 'POST', body }),

  deleteCamera: (body) =>
    request('/api/ui/cameras/delete', { method: 'POST', body }),
};

/** 证据图与录像的地址只来自后端（这里只做原样透传的便利函数）。 */
export function evidenceUrl(item) {
  if (!item) return null;
  if (typeof item === 'string') return item;
  return item.content_url || item.contentUrl || item.url || null;
}

export default api;
