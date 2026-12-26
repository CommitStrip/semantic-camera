// states.js —— 状态字典（唯一真源）。
//
// 界面上的状态文案与颜色只从这里取；后端原始枚举（open/closed/ok/failed…）
// 一律不直接上屏。未知枚举映射到明确的「状态未知」，并在控制台提示一次。

import { t } from '../copy.js';

// ---- 事件分析状态 ---------------------------------------------------------

export const EVENT_STATES = {
  analyzing: { label: 'state.event.analyzing', tone: 'info', spin: true },
  queued: { label: 'state.event.queued', tone: 'info' },
  described: { label: null, tone: null },
  no_finding: { label: 'state.event.noFinding', tone: 'neutral' },
  partial: { label: 'state.event.partial', tone: 'neutral' },
  retry: { label: 'state.event.retry', tone: 'warn' },
  failed: { label: 'state.event.failed', tone: 'danger' },
  disabled: { label: 'state.event.disabled', tone: 'neutral' },
  no_evidence: { label: 'state.event.noEvidence', tone: 'neutral' },
  pending: { label: 'state.event.pending', tone: 'warn' },
  confirmed: { label: 'state.event.confirmed', tone: 'ok' },
  delivered: { label: 'state.event.delivered', tone: 'outline' },
  unknown: { label: 'state.event.unknown', tone: 'neutral' },
};

//: 分析环节被跳过的原因（payload.layers.l2.status 等）→ 一句话。
export const SKIP_REASONS = {
  off: 'skip.off',
  relations_off: 'skip.off',
  skipped_relations_off: 'skip.off',
  failed: 'skip.failed',
  relations_failed: 'skip.failed',
  skipped_relations_failed: 'skip.failed',
  infer_failed: 'skip.failed',
  timeout: 'skip.budget',
  skipped_budget: 'skip.budget',
  skipped_timeout: 'skip.budget',
  no_objects: 'skip.noObjects',
  skipped_no_objects: 'skip.noObjects',
  skipped_no_boxes: 'skip.noObjects',
  skipped_insufficient_input: 'skip.noObjects',
  noObjects: 'skip.noObjects',
  single_object: 'skip.noObjects',
  no_relation_above_floor: 'skip.noObjects',
  low_confidence_only: 'skip.noObjects',
  unsupported: 'skip.off',
  model_unavailable: 'skip.failed',
  backend_isolated: 'skip.failed',
  identity_rejected: 'skip.failed',
  layers_not_run: 'skip.off',
};

// ---- 摄像头状态 -----------------------------------------------------------

export const CAMERA_STATES = {
  online: { tone: 'ok', label: 'state.camera.online' },
  stalled: { tone: 'warn', label: 'state.camera.stalled' },
  offline: { tone: 'danger', label: 'state.camera.offline' },
  disabled: { tone: 'neutral', label: 'state.camera.disabled' },
  // 第 48 轮：有画面但检测装不起来。不能报成 online（会让人以为
  // 一切正常），也不能报成 offline（那是相机断线，误导排查方向）。
  detector_unavailable: { tone: 'warn',
                          label: 'state.camera.detectorUnavailable' },
};

// ---- 应用与连接状态 -------------------------------------------------------

export const APP_STATES = {
  starting: { tone: 'info', label: 'state.app.starting' },
  disconnected: { tone: 'warn', label: 'state.app.reconnecting' },
  down: { tone: 'danger', label: 'state.app.serviceDown' },
  stale: { tone: 'warn', label: 'state.app.allNormal' },
  disk_full: { tone: 'danger', label: 'state.app.diskFull' },
  restart_required: { tone: 'neutral', label: 'state.app.allNormal' },
  // 没有相机时说"全部正常"是假信息：一台都没配，谈不上正不正常。
  unconfigured: { tone: 'neutral', label: 'state.app.noCamera' },
  ok: { tone: 'ok', label: 'state.app.allNormal' },
};

const eventUnknownWarned = new Set();

/**
 * 后端事件 → 显示用状态键。
 *
 * 入参是事件行（新库或旧库形状）；只读它已有的字段，不猜：
 * - state=open → 正在分析 / 排队（有 understanding 证据才算分析中）
 * - 描述已生成 → described（不显示标签，描述本身就是结果）
 * - understanding.state=not_described + reason → partial / retry / failed
 * - 待确认来自通知 did user_confirm，与描述状态并行
 */
export function eventStatusOf(event) {
  const row = event || {};
  const understanding = row.understanding || {};
  const text = firstDescription(row);
  const pending = row.pending === true || row.notification_state === 'pending';
  const confirmed = row.confirmed === true || row.notification_state === 'confirmed';
  if (pending) return 'pending';
  if (confirmed) return 'confirmed';
  if (text) return 'described';
  if (row.disabled === true) return 'disabled';
  if (row.state === 'open') {
    return row.queued === true ? 'queued' : 'analyzing';
  }
  const state = String(understanding.state || '');
  const reason = String(understanding.reason || '');
  if (state === 'described') return 'described';
  if (reason === 'skip' || reason.indexOf('skip') === 0 || reason === 'partial') {
    return 'partial';
  }
  if (reason === 'failed') return 'failed';
  // throttled / dropped / provider_unavailable 只是"这次没跑成"的历史记录，
  // 并不代表系统会自动再试；写成「稍后自动重试」是不实文案。已结束的事件
  // 统一显示「分析失败」，确实还在排队/运行的事件由上方 state==='open' 分支处理。
  if (reason === 'throttled' || reason === 'dropped') return 'failed';
  if (reason === 'provider_unavailable') return 'failed';
  if (state === 'not_described') return 'failed';
  if (state === 'not_requested') return 'disabled';
  if (row.evidence_state === 'metadata_only' && row.has_frame === false) {
    return 'no_evidence';
  }
  if (row.understanding === 'not_requested') return 'disabled';
  if (row.understanding === 'described') return 'described';
  return 'unknown';
}

function firstDescription(row) {
  if (typeof row.text === 'string' && row.text.trim()) return row.text;
  if (typeof row.description === 'string' && row.description.trim()) {
    return row.description;
  }
  if (row.analysis && typeof row.analysis.text === 'string' && row.analysis.text.trim()) {
    return row.analysis.text;
  }
  const descriptions = row.descriptions;
  if (Array.isArray(descriptions) && descriptions.length) {
    const latest = descriptions[descriptions.length - 1];
    if (latest && typeof latest.text === 'string' && latest.text.trim()) {
      return latest.text;
    }
  }
  return null;
}

/** 事件标签描述符：{key, label, tone, spin}；无标签时 label 为 null。 */
export function eventTag(statusKey) {
  const key = EVENT_STATES[statusKey] ? statusKey : 'unknown';
  if (key === 'unknown' && !eventUnknownWarned.has(String(statusKey))) {
    eventUnknownWarned.add(String(statusKey));
    console.warn('[states] 未知事件状态', statusKey);
  }
  const entry = EVENT_STATES[key];
  return {
    key,
    label: entry.label ? t(entry.label) : null,
    tone: entry.tone,
    spin: entry.spin === true,
  };
}

/** 摄像头：后端 runtime 行 → 状态键。 */
export function cameraStatusOf(row) {
  if (!row) return 'offline';
  if (row.enabled === false) return 'disabled';
  const raw = String(row.state || '');
  if (raw === 'disabled') return 'disabled';
  // 第 48 轮：检测不可用必须**先于** online 判断。
  // 该状态的 row.online 仍是 true（画面确实在线），若按 online 先返回，
  // 这个分支永远到不了——顶部计数会显示"3 台在线"与故障卡片矛盾。
  if (raw === 'detector_unavailable') return 'detector_unavailable';
  // 断流时画面停在最后一帧，row.online 仍为 true；卡顿必须先于 online 判断。
  if (raw === 'degraded' || raw === 'stalled') return 'stalled';
  if (raw === 'online' && row.online === false) return 'stalled';
  if (raw === 'online' || row.online === true) return 'online';
  if (raw === 'connecting' || raw === 'connecting_but_no_frame') return 'stalled';
  if (raw === 'offline' || raw === 'stopped') return 'offline';
  return row.online === true ? 'online' : 'offline';
}

export function cameraTag(statusKey, vars) {
  const key = CAMERA_STATES[statusKey] ? statusKey : 'offline';
  const entry = CAMERA_STATES[key];
  return {
    key,
    tone: entry.tone,
    label: t(entry.label, vars),
  };
}

/** 顶栏状态胶囊：一句结论 + 语气。 */
export function statusPill(input) {
  const data = input || {};
  if (data.service === 'down') {
    return { key: 'down', tone: 'danger', text: t('state.app.serviceDown') };
  }
  if (data.service === 'starting') {
    return { key: 'starting', tone: 'info', text: t('state.app.starting') };
  }
  if (data.reconnecting) {
    return { key: 'disconnected', tone: 'warn', text: t('state.app.reconnecting') };
  }
  if (data.diskFull) {
    return { key: 'disk_full', tone: 'danger', text: t('state.app.diskFull') };
  }
  if (data.paused) {
    return { key: 'paused', tone: 'neutral', text: t('state.app.paused') };
  }
  const total = Number(data.total || 0);
  const online = Number(data.online || 0);
  const detectorDown = Number(data.detectorDown || 0);
  // 第 49 轮：检测故障不算正常值守。即使画面全在线，只要有相机
  // 检测装不上，就不能显示绿色"全部正常"——那会让用户以为一切就绪。
  if (total > 0 && detectorDown > 0) {
    return {
      key: 'detector_degraded',
      tone: 'warn',
      text: t('state.app.detectorDegraded',
               { n: detectorDown, total }),
    };
  }
  if (total > 0 && online < total) {
    return {
      key: 'partial',
      tone: 'warn',
      text: t('state.app.onlineCount', { online, total }),
    };
  }
  if (total > 0) {
    // 全部到位时也要给出**具体台数**，而不是一句"全部正常"。
    // 用户需要一眼确认"我现在到底有几路在值守"——只说"正常"，
    // 就还得点开弹层才知道是 1 路还是 8 路。
    return {
      key: 'ok',
      tone: 'ok',
      text: t('state.app.onlineCount', { online, total }),
    };
  }
  return { key: 'unconfigured', tone: 'neutral', text: t('state.app.noCamera') };
}

/** 跳过原因 → 一句话；未知原因返回 null（界面不编造解释）。 */
export function skipReasonText(reason) {
  const key = SKIP_REASONS[String(reason || '')];
  return key ? t(key) : null;
}

/** 事件结束原因 → 一句话；未知返回 null。 */
export function endReasonText(reason) {
  const value = String(reason || '');
  return value ? t(`end.${value}`) : null;
}

/** 部分环节跳过时，把 payload.layers 里的跳过原因翻成一句（没有就 null）。 */
export function partialReasonOf(event) {
  const row = event || {};
  const layers = (row.payload && row.payload.layers) || row.layers || {};
  const l2 = layers.l2 || {};
  const raw = l2.status || layers.skip_reason || row.skip_reason;
  return raw ? skipReasonText(raw) : null;
}

export default {
  EVENT_STATES,
  CAMERA_STATES,
  APP_STATES,
  SKIP_REASONS,
  eventStatusOf,
  eventTag,
  cameraStatusOf,
  cameraTag,
  statusPill,
  skipReasonText,
  endReasonText,
  partialReasonOf,
};
