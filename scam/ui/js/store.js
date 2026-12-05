// store.js —— 全局状态与连接（就绪探测、SSE、摄像头/今日摘要缓存）。
//
// 纪律：
// - SSE 只推「有变化」，数据仍从接口读（避免推送与库内容不一致）。
// - 断线按 5s→10s→30s 退避重连，并保留旧内容（页面显示「正在重连」）。
// - 每条 SSE 消息带递增 id；重连时带 Last-Event-ID，后端补发错过的消息；
//   前端再按 id + 版本去重，补发与实时推送重复到达也不会重复渲染。

import { api, ApiError } from './api.js';
import { cameraStatusOf } from './lib/states.js';

const RECONNECT_DELAYS = [5000, 10000, 30000];
const READY_INTERVAL = 1000;

const listeners = new Map();

export const state = {
  ready: 'unknown',        // unknown | starting | ready | down
  readyDetail: null,
  connection: 'idle',      // idle | connecting | open | reconnecting | lost | closed | unavailable
  reconnectIn: 0,
  bootId: null,            // 后端进程启动标识（hello 帧）；变了就清空去重表
  cameras: [],
  camerasError: null,
  health: null,
  summary: null,
  summaryError: null,
  notifications: [],
  diskFull: false,
  storageUsage: null,
  storageLowSpace: false,
  recordingStoppedLowSpace: false,
  maintenance: null,
  lastEventId: null,
  updatedAt: null,
  errorAt: null,
};

/** 与后端一致的磁盘低水位：低于 5 GiB 或剩余不足 5%。 */
export function lowSpace(usage) {
  if (!usage) return false;
  const free = Number(usage.free);
  if (!Number.isFinite(free)) return false;
  if (free < 5 * 1024 ** 3) return true;
  const total = Number(usage.total);
  return Number.isFinite(total) && total > 0 && free < total * 0.05;
}

function emit(topic, payload) {
  const set = listeners.get(topic);
  if (!set) return;
  for (const handler of set) {
    try { handler(payload, state); } catch (error) { console.error(error); }
  }
  const all = listeners.get('*');
  if (all) {
    for (const handler of all) {
      try { handler({ topic, payload }, state); } catch (error) { console.error(error); }
    }
  }
}

export function subscribe(topic, handler) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(handler);
  return () => listeners.get(topic).delete(handler);
}

// ---------------------------------------------------------------- 就绪探测

let readyTimer = null;

function scheduleReady() {
  if (readyTimer) return;
  readyTimer = setTimeout(async () => {
    readyTimer = null;
    const status = await probeReady();
    if (status !== 'ready') scheduleReady();
  }, READY_INTERVAL);
}

export async function probeReady() {
  try {
    const payload = await api.ready();
    const previous = state.ready;
    // 第 30 轮：区分「正在初始化」与「已知数据库故障」。
    // 后端在库打不开时返回 ready=false + stage='waiting_database'。
    // 此前一律当成 starting，页面永远停在「正在启动」，既不说明原因
    // 也没有重试入口。
    const stage = payload && payload.stage;
    if (payload && payload.ready) state.ready = 'ready';
    else if (stage === 'waiting_database') state.ready = 'unavailable';
    else state.ready = 'starting';
    state.readyDetail = payload;
    if (previous !== state.ready) emit('ready', state.ready);
    return state.ready;
  } catch (error) {
    const previous = state.ready;
    // 连接被拒（服务未启动）与「服务在但没就绪」必须分开说。
    state.ready = error instanceof ApiError ? 'starting' : 'down';
    state.readyDetail = null;
    if (previous !== state.ready) emit('ready', state.ready);
    if (state.ready === 'down') scheduleReady();
    return state.ready;
  }
}

// ---------------------------------------------------------------- SSE

let stream = null;
let reconnectTimer = null;
let reconnectAttempt = 0;
let openedOnce = false;
const seen = new Set();     // "event_id:type:version" 去重键（有界）

function remember(key) {
  seen.add(key);
  if (seen.size > 500) {
    // 有界：只保留最近 500 条身份，避免长时间运行后无限增长。
    const first = seen.values().next();
    if (!first.done) seen.delete(first.value);
  }
}

function alreadySeen(key) {
  return seen.has(key);
}

/** 去重键：事件身份 + 类型 + 版本。
 *
 * 不能只用推送序号：后端重启后序号从 1 重来，旧序号会把新事件当成重复
 * 丢掉。也带上类型与版本：同一事件"开始/结束/新描述"是三件不同的事。
 */
function dedupeKey(payload) {
  const type = String(payload && payload.type || 'event');
  const version = payload && (payload.version ?? payload.description_count
    ?? payload.revision ?? payload.state);
  const identity = payload && (payload.event_id || payload.camera) || 'global';
  return `${identity}:${type}:${version === undefined || version === null
    ? '' : version}`;
}

//: 供契约测试直接验证去重键（页面不依赖这个导出）。
export { dedupeKey };

function streamUrl() {
  const base = '/api/stream';
  if (state.lastEventId === null || state.lastEventId === undefined
      || state.lastEventId === '') return base;
  return `${base}?last_event_id=${encodeURIComponent(String(state.lastEventId))}`;
}

/** 后端进程换了：清空去重表与序号，交给页面整页/列表重拉。 */
function resetForNewBoot(nextBootId) {
  const previous = state.bootId;
  if (!nextBootId || previous === nextBootId) return;
  // 先把进程身份落进状态：reset 的监听者（页面刷新、顶栏）读到的必须已经是
  // 新进程，而不是"正在切换"的旧值。
  state.bootId = nextBootId;
  if (previous !== null) {
    seen.clear();
    state.lastEventId = null;
    emit('reset', { from: previous, to: nextBootId });
    // 全量重拉：相机/健康/摘要先刷新，页面自己再拉当前列表。
    Promise.all([
      refreshCameras({ quiet: true }),
      refreshHealth({ quiet: true }),
      refreshSummary({ quiet: true }),
    ]).catch(() => {});
  }
}

export function connectStream() {
  if (stream) return stream;
  if (typeof EventSource === 'undefined') {
    state.connection = 'closed';
    emit('connection', state.connection);
    return null;
  }
  const source = new EventSource(streamUrl());
  stream = source;
  state.connection = openedOnce ? 'reconnecting' : 'connecting';
  source.onopen = () => {
    const reopened = openedOnce;
    openedOnce = true;
    state.connection = 'open';
    state.reconnectIn = 0;
    reconnectAttempt = 0;
    emit('connection', state.connection);
    // 连上之后重新拉一次：补发缓冲有界，错过太多时靠整页数据兜底。
    refreshHealth({ quiet: true });
    if (reopened) emit('reopen', true);
  };
  source.onmessage = (event) => {
    if (event.lastEventId) state.lastEventId = event.lastEventId;
    let payload = null;
    try { payload = JSON.parse(event.data); } catch (error) { return; }
    handleStreamMessage(payload);
  };
  source.onerror = () => {
    if (source.readyState === EventSource.CLOSED) {
      state.connection = openedOnce ? 'closed' : 'unavailable';
      emit('connection', state.connection);
    }
    scheduleReconnect();
  };
  return source;
}

function scheduleReconnect() {
  if (stream) { stream.close(); stream = null; }
  if (reconnectTimer) return;
  const delay = RECONNECT_DELAYS[Math.min(reconnectAttempt, RECONNECT_DELAYS.length - 1)];
  reconnectAttempt += 1;
  // 从没连上过（例如服务没有推送能力、/api/stream 返回 503）：如实说
  // 「实时更新不可用」，页面保留已加载内容，不让整页变成空白。
  state.connection = openedOnce ? 'reconnecting' : 'unavailable';
  state.reconnectIn = Math.round(delay / 1000);
  emit('connection', state.connection);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectStream();
  }, delay);
}

export function disconnectStream() {
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  if (stream) { stream.close(); stream = null; }
  state.connection = 'closed';
  emit('connection', state.connection);
}

function handleStreamMessage(payload) {
  const type = payload && payload.type;
  if (!type || type === 'ping') return;
  if (type === 'hello') {
    // hello 是每次连接都会收到的第一帧；boot_id 变了说明后端换了一个进程。
    resetForNewBoot(payload.boot_id || null);
    return;
  }
  if (type === 'recording_status'
      && payload.reason === 'low_disk_space'
      && payload.state === 'stopped') {
    // 录像因空间不足停止：立刻让横幅出现，不等下一次 health 轮询。
    const changed = !state.recordingStoppedLowSpace;
    state.recordingStoppedLowSpace = true;
    state.storageLowSpace = true;
    if (changed) emit('health', state.health);
  }
  const key = dedupeKey(payload);
  if (alreadySeen(key)) return;
  remember(key);
  emit('stream', payload);
}

/** 普通接口请求失败 = 本地服务可能已不可达：置为 lost 并让页面出现横条。
 *
 * SSE 的 onerror 负责主动断线；这里兜底"SSE 还没报错、但数据请求已经失败"
 * 的情况。只有服务曾经就绪时才提示，避免启动阶段闪一下横条。
 */
function markConnectionLost() {
  if (state.ready !== 'ready') return;
  if (state.connection === 'reconnecting' || state.connection === 'lost') return;
  state.connection = 'lost';
  state.reconnectIn = state.reconnectIn || 10;
  emit('connection', state.connection);
}

// ---------------------------------------------------------------- 数据读取

export async function refreshCameras({ quiet = false } = {}) {
  try {
    // /api/ui/cameras 是界面投影：带名字、状态与今天事件数，历史相机也在其中。
    const payload = await api.uiCameras();
    state.cameras = Array.isArray(payload && payload.cameras) ? payload.cameras : [];
    state.camerasError = null;
  } catch (error) {
    state.camerasError = error;
    markConnectionLost();
    if (!quiet) emit('cameras', state.cameras);
    return state.cameras;
  }
  emit('cameras', state.cameras);
  return state.cameras;
}

export async function refreshHealth({ quiet = false } = {}) {
  try {
    const payload = await api.health();
    state.health = payload;
    state.errorAt = null;
    const resources = payload && payload.resources;
    if (resources && typeof resources === 'object') {
      state.diskFull = resources.disk_full === true ||
        (typeof resources.disk_free_ratio === 'number' &&
          resources.disk_free_ratio <= 0.01);
    }
    // 存储占用只读运行时缓存；低水位与"录像因空间不足停止"都从同一份
    // 快照判定，界面不自己再扫一遍磁盘。
    const usage = (payload && payload.storage_usage)
      || (payload && payload.runtime && payload.runtime.storage_usage)
      || null;
    state.storageUsage = usage;
    state.storageLowSpace = lowSpace(usage);
    const maintenance = (payload && payload.maintenance)
      || (payload && payload.runtime && payload.runtime.maintenance)
      || null;
    state.maintenance = maintenance;
    const recordingRows = (payload && payload.recording) || [];
    const rowStopped = Array.isArray(recordingRows) && recordingRows.some(
      (row) => String((row && row.error) || '').includes('low_disk_space'));
    state.recordingStoppedLowSpace = Boolean(
      (maintenance && maintenance.last_error === 'low_disk_space')
      || rowStopped
      || (state.recordingStoppedLowSpace && state.storageLowSpace));
    if (Array.isArray(payload && payload.runtime) === false &&
        payload && payload.runtime && Array.isArray(payload.runtime.cameras)) {
      // runtime 快照也可能直接带相机行
      state.runtimeCameras = payload.runtime.cameras;
    }
  } catch (error) {
    state.errorAt = Date.now();
    markConnectionLost();
    if (!quiet) emit('health', null);
    return null;
  }
  emit('health', state.health);
  return state.health;
}

export async function refreshSummary({ quiet = false } = {}) {
  try {
    const payload = await api.summary({});
    state.summary = payload;
    state.summaryError = null;
    // 通知铃铛与「需要关注」同源：都只收待确认与失败，避免两个列表各说一套。
    state.notifications = ((payload && payload.attention) || []).map((item) => ({
      event_id: item.event_id,
      text: item.text || item.camera_name || item.camera,
      pending: item.reason === 'pending',
      // 第 28 轮：铃铛此前只映射正文，门控状态被丢掉 -> 候选结论
      // 在铃铛里看起来和正式告警一样。这里原样带上后端给的 gate。
      gate: item.gate || null,
      time: item.t_start
        ? new Date(Number(item.t_start) * 1000).toTimeString().slice(0, 5)
        : '',
    }));
  } catch (error) {
    state.summaryError = error;
    markConnectionLost();
    if (!quiet) emit('summary', null);
    return null;
  }
  emit('summary', state.summary);
  return state.summary;
}

/** 一次性装配：就绪 → 相机/健康/摘要 → SSE。 */
export async function bootstrap() {
  const status = await probeReady();
  if (status !== 'ready') {
    emit('ready', status);
    if (status === 'starting') scheduleReady();
    return status;
  }
  await Promise.all([refreshCameras(), refreshHealth(), refreshSummary()]);
  connectStream();
  return status;
}

/** 页面重新可见时补拉一次（轮询在隐藏时暂停）。 */
export function resumeIfVisible() {
  if (document.visibilityState !== 'visible') return;
  if (state.ready !== 'ready') { probeReady(); return; }
  refreshHealth({ quiet: true });
  if (state.connection !== 'open') connectStream();
}

/** 顶栏统计：在线数/总数。 */
export function cameraCounts() {
  const rows = state.cameras || [];
  let online = 0;
  let detectorDown = 0;
  for (const row of rows) {
    // 第 49 轮：统一用 cameraStatusOf（与首页画面格、设备页同一判断）。
    // 此前这里直接看 row.online，而 detector_unavailable 的 online 仍为
    // true —— 检测故障会被算进"在线"，顶栏因此可能显示绿色"全部正常"。
    const status = cameraStatusOf(row);
    if (status === 'online') online += 1;
    else if (status === 'detector_unavailable') detectorDown += 1;
  }
  // 注意：detectorDown 不计入 online（它们不是正常值守），
  // 但也不计入断线——由 statusPill 的 partial 分支表达"部分不可用"。
  return { total: rows.length, online, detectorDown };
}

export function cameraName(id) {
  const row = (state.cameras || []).find((item) => item.id === id);
  return (row && (row.name || row.display_name)) || id || '—';
}

export default { state, subscribe, bootstrap, connectStream, disconnectStream,
  refreshCameras, refreshHealth, refreshSummary, cameraCounts, cameraName,
  probeReady, resumeIfVisible };
