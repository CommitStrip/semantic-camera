// pages/advanced.js —— 高级页：运行状态 / 处理流程 / 模型 / 能力清单 /
// 任务记录 / 操作记录 / 调试信息 / 旧版数据。
//
// 这一页是唯一允许出现层级代号（L1–L4）与内部标识的地方，且每个代号都
// 配产品名；数字都带口径（「最近 24 小时」），没样本显示「未测」。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import {
  emptyState, loadingState, errorState,
} from '../components/empty-state.js';
import { toast } from '../components/toast.js';
import { copyDiagnostics } from '../components/topbar.js';
import { openDataDir } from '../lib/datadir.js';
import { cloudErrorText } from '../lib/cloud.js';
import {
  bytes, count, milliseconds, secondsUnit, dateLabel, clock,
} from '../lib/format.js';

const GROUPS = [
  { key: 'runtime', label: 'groupRuntime', items: [
    ['status', 'navStatus', 'activity'],
    ['pipeline', 'navPipeline', 'layers'],
    ['models', 'navModels', 'cpu'],
    ['capabilities', 'navCapabilities', 'list-checks'],
  ] },
  { key: 'records', label: 'groupRecords', items: [
    ['tasks', 'navTasks', 'history'],
    ['audit', 'navAudit', 'scroll-text'],
    ['debug', 'navDebug', 'bug'],
    ['legacy', 'navLegacy', 'database'],
  ] },
];

let ctxRef = null;
let health = null;
let metrics = null;
let contribution = null;
let usage = null;
let settingsData = null;
let hostRef = null;
let mountSeq = 0;

function groupOf(key) {
  for (const group of GROUPS) {
    if (group.items.some(([itemKey]) => itemKey === key)) return group;
  }
  return GROUPS[0];
}

/**
 * 高级内部的下一级切换：横向标签，放在内容区顶部。
 *
 * 不再是第二套侧栏——侧栏已经是设置那一份，「运行 / 记录」是「高级」
 * 下面的层级，用标签表达层级关系，而不是把整个侧栏换掉。
 */
function groupTabs(current) {
  const tabs = h('div.tabs.adv-tabs', { 'data-testid': 'advanced-nav' });
  for (const group of GROUPS) {
    for (const [key, labelKey, iconName] of group.items) {
      tabs.appendChild(h('button', {
        type: 'button',
        class: key === current ? 'on' : null,
        'data-testid': `advanced-nav-${key}`,
        onclick: () => ctxRef.navigate(`#/advanced/${key}`),
      }, icon(iconName, 'sm'), h('span', { text: t(`advanced.${labelKey}`) })));
    }
  }
  return tabs;
}

/**
 * 页面顶部的说明条。诊断动作放在这里而不是顶栏：
 * 顶栏是全局三列结构（标题/搜索/状态），不该因为进了高级页就多一排按钮；
 * 这两个动作只对高级页有意义，就放在高级页的内容区。
 */
function noteBar() {
  return h('div.note', null, icon('info', 'sm'),
    h('span', { text: t('advanced.note') }),
    h('span.spacer'),
    h('button.link', {
      type: 'button', 'data-testid': 'copy-diagnostics',
      onclick: () => copyDiagnostics(),
    }, icon('copy', 'sm'), t('advanced.copyDiagnostics')),
    h('button.link', {
      type: 'button', 'data-testid': 'open-data-dir-top',
      onclick: () => openDataDir(),
    }, icon('folder-open', 'sm'), t('advanced.openDataDir')),
    h('span.faint', { text: t('advanced.shortcut') }));
}

function runtimeStartedAt() {
  const instance = health && health.runtime_instance;
  return instance && instance.started_at ? instance.started_at : null;
}

function uptimeText() {
  const started = runtimeStartedAt();
  if (!started) return { value: t('common.notMeasured'), sub: '' };
  const startedAt = Date.parse(started);
  if (!Number.isFinite(startedAt)) return { value: t('common.notMeasured'), sub: '' };
  const seconds = Math.max(0, (Date.now() - startedAt) / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.round((seconds % 3600) / 60);
  return {
    value: t('common.durationHM', { h: hours, m: minutes }),
    sub: t('advanced.kpiUptimeSub', { time: clock(startedAt / 1000) }),
  };
}

function statusSection() {
  const wrap = h('div.adv');
  wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.statusTitle') })));
  const kpis = h('div.kpis');
  const uptime = uptimeText();
  kpis.appendChild(h('div.card.kpi', null,
    h('div.k', null, icon('clock', 'sm'), t('advanced.kpiUptime')),
    h('div.v', { text: uptime.value }),
    h('div.s', { text: uptime.sub })));
  const understanding = (health && health.runtime && health.runtime.understanding)
    || {};
  const queued = Number.isFinite(Number(understanding.queued))
    ? Number(understanding.queued) : null;
  kpis.appendChild(h('div.card.kpi', null,
    h('div.k', null, icon('hourglass', 'sm'), t('advanced.kpiQueue')),
    h('div.v', null, queued === null ? t('common.notMeasured')
      : String(queued),
    h('span.s', { text: understanding.running ? t('common.running') : '' })),
    h('div.s', { text: queued === null
      ? t('advanced.kpiQueueIdle') : t('advanced.kpiQueueSub', { n: 0 }) })));
  const mode = (settingsData && settingsData.understanding
    && settingsData.understanding.mode) || 'off';
  const modeLabel = mode === 'cloud' ? t('settings.optionCloud')
    : mode === 'local' ? t('settings.optionLocal') : t('settings.optionOff');
  kpis.appendChild(h('div.card.kpi', null,
    h('div.k', null, icon('cloud', 'sm'), t('advanced.kpiUnderstanding')),
    h('div.v', { text: modeLabel }),
    h('div.s', { text: mode === 'off' ? t('state.event.disabled')
      : (settingsData.understanding.model || '—') })));
  const used = usage && usage.used !== null && usage.used !== undefined
    ? bytes(usage.used) : null;
  const writable = usage ? usage.writable : null;
  const diskSub = writable === true
    ? t('advanced.kpiDiskSub', { free: bytes(usage.free) || '—' })
    : writable === false ? t('advanced.kpiDiskReadOnly') : t('common.dash');
  kpis.appendChild(h('div.card.kpi', null,
    h('div.k', null, icon('hard-drive', 'sm'), t('advanced.kpiDisk')),
    h('div.v', { text: used || t('common.dash') }),
    h('div.s', { text: diskSub })));
  section.appendChild(kpis);
  const cloud = health && health.cloud_error;
  const cloudText = cloudErrorText(cloud);
  if (cloud && cloudText.text) {
    section.appendChild(h('div.banner.warn', {
      'data-testid': 'advanced-cloud-error',
      style: { marginTop: '10px' },
    }, icon('cloud', 'sm'), h('span.msg', { text: cloudText.text }),
    h('span.spacer'),
    h('button.btn.sm', {
      type: 'button',
      onclick: () => ctxRef.navigate('#/settings/understanding'),
    }, t('cloud.goSettings'))));
  }
  wrap.appendChild(section);
  return wrap;
}

function stageCard(code, nameKey, hintKey, rows) {
  const card = h('div.card.stage');
  card.appendChild(h('div.h', null,
    h('span.code', { text: code }),
    h('span.nm', { text: t(`advanced.stage${code}Name`) })));
  card.appendChild(h('div.ds', { text: t(`advanced.stage${code}Hint`) }));
  const dl = h('dl');
  for (const [label, value, tone] of rows) {
    dl.appendChild(h('dt', { text: label }));
    dl.appendChild(h('dd', {
      style: tone ? { color: `var(--${tone})` } : null,
      text: value,
    }));
  }
  card.appendChild(dl);
  return card;
}

function pipelineSection({ embedded = false } = {}) {
  const wrap = h('div', { class: embedded ? 'adv-block' : 'adv' });
  if (!embedded) wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.pipelineTitle') }),
    h('span.meta', { text: t('advanced.pipelineMeta') })));
  const pipe = h('div.pipe');
  const L1 = (metrics && metrics.L1) || {};
  const L2 = (metrics && metrics.L2) || {};
  const L3 = (metrics && metrics.L3) || {};
  const layers = (contribution && contribution.layers) || {};
  const L4 = layers.L4 || {};
  const latencyText = (stats) => stats && stats.n
    ? `${secondsUnit(stats.p50)} / ${secondsUnit(stats.p90)}`
    : t('common.notMeasured');
  pipe.appendChild(stageCard('L1', 'stageL1Name', 'stageL1Hint', [
    [t('advanced.metricObserved'), count(L1.observations) || t('common.notMeasured')],
    [t('advanced.metricHandoff'), count(L1.events) || t('common.notMeasured')],
    [t('advanced.metricLatency'), latencyText(L1.attach_latency)],
  ]));
  pipe.appendChild(h('div.arrow', null, icon('chevron-right')));
  pipe.appendChild(stageCard('L2', 'stageL2Name', 'stageL2Hint', [
    [t('advanced.metricDone'), count(L2.l2_used_versions) || t('common.notMeasured')],
    [t('advanced.metricSkipped'), count(L2.l2_skipped_versions)
      || t('common.notMeasured'), 'warn'],
    [t('advanced.metricFailed'), count(L2.failed_attempts)
      || t('common.notMeasured'), 'danger'],
  ]));
  pipe.appendChild(h('div.arrow', null, icon('chevron-right')));
  pipe.appendChild(stageCard('L3', 'stageL3Name', 'stageL3Hint', [
    [t('advanced.metricCalls'), count(L3.versions) || t('common.notMeasured')],
    [t('advanced.metricSkipped'), count(L3.inference_versions)
      || t('common.notMeasured')],
    [t('advanced.metricLatency'), latencyText(L3.first_visible_latency)],
  ]));
  pipe.appendChild(h('div.arrow', null, icon('chevron-right')));
  pipe.appendChild(stageCard('L4', 'stageL4Name', 'stageL4Hint', [
    [t('advanced.metricOutput'), count(L4.in_final) || t('common.notMeasured')],
    [t('advanced.metricAccuracy'), t('advanced.accuracyUnmeasured')],
    [t('advanced.metricLatency'), t('common.notMeasured')],
  ]));
  section.appendChild(pipe);
  wrap.appendChild(section);
  return wrap;
}

const PURPOSE_LABELS = {
  vlm: 'advanced.purposeVlm',
  relation: 'advanced.purposeRelation',
  detector: 'advanced.purposeDetector',
};

function purposeLabel(model) {
  const key = PURPOSE_LABELS[model && (model.purpose || model.kind)];
  if (key) return t(key);
  // 认不出的类型不当原始键展示：它只允许出现在调试信息里。
  return t('advanced.purposeOther');
}

function modelsSection({ embedded = false } = {}) {
  const wrap = h('div', { class: embedded ? 'adv-block' : 'adv' });
  if (!embedded) wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.modelsTitle') }),
    h('span.spacer'),
    h('button.link', {
      type: 'button',
      onclick: () => ctxRef.navigate('#/settings/understanding'),
    }, t('advanced.modelsChange'), icon('chevron-right', 'sm'))));
  const card = h('div.card.table-scroll', { role: 'region', tabindex: '0' });
  const scanHost = h('div');
  // 一次加载同时渲染"已登记表"与"扫描块"：采用/取消登记后两处必须同步，
  // 否则用户点了采用，上面的表还是旧的，要重进页面才看得到。
  const reload = (payload) => {
    renderRegistered(card, payload);
    renderScanned(scanHost, payload);
  };
  // 内层 reload 只"画"，不重新请求；采用成功、扫描失败重试必须走 modelsSection.reload()，
  // 否则拿到的是空 payload，已登记表会被画成"没有模型"、扫描块整块卸掉。
  modelsSection.reload = () => api.models().then(reload).catch(() => {
    // 读失败只影响本块，不把整页打空
    card.replaceChildren(emptyState({
      icon: 'cpu', title: t('advanced.modelsEmpty'),
      testid: 'models-empty',
    }));
  });
  modelsSection.reload();
  section.appendChild(card);
  section.appendChild(scanHost);
  wrap.appendChild(section);
  return wrap;
}

function renderRegistered(card, payload) {
  const models = (payload && payload.models) || [];
  if (!models.length) {
    card.replaceChildren(emptyState({
      icon: 'cpu', title: t('advanced.modelsEmpty'),
      testid: 'models-empty',
    }));
    return;
  }
  const table = h('table');
  table.appendChild(h('tr', null,
    h('th', { text: t('advanced.colPurpose') }),
    h('th', { text: t('advanced.colModel') }),
    h('th', { text: t('advanced.colLocation') }),
    h('th', { text: t('advanced.colState') }),
    h('th.r', { text: t('advanced.colCalls') }),
    h('th.r', { text: t('advanced.colLatency') }),
    h('th.r', { text: t('advanced.colAction') })));
  {
    for (const model of models) {
      const stateKey = model.installed ? 'ok' : 'neutral';
      table.appendChild(h('tr', null,
        h('td', { text: purposeLabel(model) }),
        h('td.mono', { text: model.name || model.model_ref || '—' }),
        h('td', { text: model.location === 'cloud'
          ? t('advanced.locationCloud') : t('advanced.locationLocal') }),
        h('td', null, h('span.tag', { class: stateKey,
          text: model.installed ? t('advanced.capabilityOk')
            : t('advanced.capabilityMissing') })),
        h('td.r.num', { text: model.calls === undefined
          ? t('common.notMeasured') : String(model.calls) }),
        h('td.r.num', { text: model.latency_ms === undefined
          ? t('common.notMeasured') : milliseconds(model.latency_ms) }),
        h('td.r', null, dropCell(model))));
    }
  }
  card.replaceChildren(table);
}

/**
 * 已登记表里的"取消登记"动作。
 *
 * 只对**本机登记**的模型出现（云端的 model_path 为空，清单里的内置模型
 * 也不该被注销）。注销只改登记簿，模型文件留在原处——所以要配一句
 * 明确的确认文案，别让用户以为删了文件。
 */
function dropCell(model) {
  if (!model || !model.model_path) return null;
  const button = h('button.btn.sm.danger', {
    type: 'button',
    'data-testid': 'registered-model-drop',
    onclick: () => {
      if (!window.confirm(t('advanced.localDropConfirm'))) return;
      button.disabled = true;
      api.dropLocalModel(model.name).then(() => {
        toast(t('advanced.localDropDone'), { tone: 'ok' });
        if (typeof modelsSection.reload === 'function') modelsSection.reload();
      }).catch((error) => {
        button.disabled = false;
        // tone 用 danger：toast 只认 ok/danger/warn，与设置页其它失败一致
        toast(t('advanced.localDropFailed') + '：'
          + ((error && error.message) || ''), { tone: 'danger' });
      });
    },
  }, t('advanced.localDrop'));
  return button;
}

/**
 * 本机已发现但未登记的模型。
 *
 * 为什么需要这块：扫描只回答"本机有什么"，采用与否必须由用户点头——
 * 自动登记等于替用户决定用哪个模型，出错时无法追责。所以这里只提供
 * 明确的"采用"动作，并且把"跳过了哪些目录、为什么"如实显示出来。
 */
function renderScanned(host, payload) {
  const scanned = (payload && payload.local_scanned) || {};
  const items = scanned.models || [];
  const skipped = scanned.skipped || [];
  // 没有未登记模型时整块不渲染：留一张空卡片只会把运行状态总览拉长。
  // 扫描本身失败要**看得见**（否则用户以为"本机没有模型"），所以错误态保留。
  if (!items.length && !scanned.error) {
    host.replaceChildren();
    return;
  }
  if (scanned.error) {
    // 扫描失败走同页现成的错误态（图标/标题/说明/重试），
    // 与已登记表读失败、整页读失败保持同一形态，不自造一行灰字。
    host.replaceChildren(errorState({
      title: t('advanced.localScanError'),
      detail: t('advanced.localScanErrorHint'),
      testid: 'local-scan-error',
      onRetry: () => { if (typeof modelsSection.reload === 'function') modelsSection.reload(); },
    }));
    return;
  }
  const block = h('div.card.local-scan', { 'data-testid': 'local-scan-block' });
  block.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.localScanTitle') }),
    h('span.spacer'),
    skipped.length
      ? h('span.meta', { text: t('advanced.localScanSkipped', { n: skipped.length }) })
      : null));
  block.appendChild(h('p.faint.local-scan-note', { text: t('advanced.localScanNote') }));
  const table = h('table');
  table.appendChild(h('tr', null,
    h('th', { text: t('advanced.colModel') }),
    h('th', { text: t('advanced.localScanType') }),
    h('th', { text: t('advanced.localScanPath') }),
    h('th.r', { text: t('advanced.colAction') })));
  for (const item of items) {
    const name = item.name || '';
    const path = item.path || '';
    const button = h('button.btn.sm', {
      type: 'button',
      'data-testid': 'local-scan-adopt',
      onclick: () => {
        button.disabled = true;
        api.adoptLocalModel(name, path).then(() => {
          toast(t('advanced.localScanAdopted'), { tone: 'ok' });
          // 上下两表一起刷新：只刷下面会让"采用成功了但上面没变"看起来像失败。
          // 走 modelsSection.reload()：先请求 /api/models 再同时刷两表。
          // 用内层 reload() 会把已登记表画成"没有模型"、扫描块整段消失。
          if (typeof modelsSection.reload === 'function') modelsSection.reload();
        }).catch((error) => {
          button.disabled = false;
          // 后端会说明原因（不是可用模型目录 / 同名冲突）
          toast(t('advanced.localScanFailed') + '：'
            + ((error && error.message) || ''), { tone: 'danger' });
        });
      },
    }, t('advanced.localScanAdopt'));
    table.appendChild(h('tr', null,
      h('td.mono', { text: name }),
      h('td', { text: item.model_type || t('advanced.localScanTypeUnknown') }),
      h('td.mono', { text: path }),
      h('td.r', null, button)));
  }
  block.appendChild(table);
  host.replaceChildren(block);
}

function capabilitiesSection({ embedded = false } = {}) {
  const wrap = h('div', { class: embedded ? 'adv-block' : 'adv' });
  if (!embedded) wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.capabilitiesTitle') }),
    h('span.meta', { text: t('advanced.capabilitiesMeta') })));
  const host = h('div');
  section.appendChild(host);
  api.capabilities().then((payload) => {
    const items = (payload && payload.items) || [];
    const summary = (payload && payload.summary) || {};
    const tags = h('div.cap-tags', { style: { marginBottom: '12px' } });
    const labels = [
      ['available', 'capabilityOk', 'ok'],
      ['requires', 'capabilityNeedsConfig', 'warn'],
      ['unavailable', 'capabilityMissing', 'danger'],
    ];
    for (const [key, labelKey, tone] of labels) {
      const value = summary[key];
      tags.appendChild(h('span.tag.lg', { class: tone },
        `${t(`advanced.${labelKey}`)} ${value === undefined || value === null
          ? '—' : value}`));
    }
    host.replaceChildren(tags);
    if (!items.length) {
      host.appendChild(emptyState({ icon: 'list-checks',
        title: t('advanced.capabilitiesTitle'), testid: 'capabilities-empty' }));
      return;
    }
    const list = h('div.rules-list');
    for (const item of items) {
      // 后端字段是 status/title；不要再回退到 id/name 原始键。
      const status = item.status || item.state;
      const tone = status === 'available' ? 'ok'
        : status === 'unavailable' ? 'danger' : 'warn';
      list.appendChild(h('div.rule-row', null,
        h('div.txt', null,
          h('div.t', { text: item.title || item.name || '—' }),
          h('div.m', { text: [item.reason, item.how].filter(Boolean).join(' · ') })),
        h('span.tag', { class: tone, text: status === 'available'
          ? t('advanced.capabilityOk')
          : status === 'unavailable' ? t('advanced.capabilityMissing')
            : t('advanced.capabilityNeedsConfig') })));
    }
    host.appendChild(list);
  }).catch(() => {
    host.replaceChildren(emptyState({ icon: 'list-checks',
      title: t('advanced.capabilitiesTitle'), testid: 'capabilities-empty' }));
  });
  wrap.appendChild(section);
  return wrap;
}

function tasksSection() {
  const wrap = h('div.adv');
  wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.tasksTitle') })));
  const host = h('div.card.table-scroll', { role: 'region', tabindex: '0' });
  section.appendChild(host);
  const maintenance = (health && health.runtime && health.runtime.maintenance)
    || {};
  const understanding = (health && health.runtime && health.runtime.understanding)
    || {};
  const rows = [];
  if (understanding.queued !== undefined) {
    rows.push([t('advanced.kpiQueue'), t('queue.summary', {
      waiting: understanding.queued || 0,
      running: understanding.running ? 1 : 0,
      failed: understanding.failed || 0,
    })]);
  }
  if (maintenance.runs !== undefined) {
    rows.push([t('advanced.navTasks'),
      t('advancedExtra.maintenance', {
        runs: maintenance.runs,
        segments: maintenance.segments_removed || 0,
        events: maintenance.events_removed || 0,
      })]);
  }
  if (!rows.length) {
    host.replaceChildren(emptyState({
      icon: 'history', title: t('advanced.tasksEmpty'),
      testid: 'tasks-empty',
    }));
  } else {
    const table = h('table');
    for (const [label, value] of rows) {
      table.appendChild(h('tr', null, h('th', { text: label }),
        h('td', { text: value })));
    }
    host.replaceChildren(table);
  }
  wrap.appendChild(section);
  return wrap;
}

function auditSection() {
  const wrap = h('div.adv');
  wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.auditTitle') })));
  const host = h('div.card.table-scroll', { role: 'region', tabindex: '0' });
  section.appendChild(host);
  api.audit({ limit: 50 }).then((payload) => {
    const entries = (payload && payload.entries) || [];
    if (!entries.length) {
      host.replaceChildren(emptyState({
        icon: 'scroll-text', title: t('advanced.auditEmpty'),
        testid: 'audit-empty',
      }));
      return;
    }
    const table = h('table');
    table.appendChild(h('tr', null,
      h('th', { text: t('advanced.auditTitle') }),
      h('th', { text: t('advanced.colState') }),
      h('th', { text: t('advanced.colAction') }),
      h('th', { text: t('advanced.colTime') })));
    for (const entry of entries) {
      table.appendChild(h('tr', null,
        h('td', { text: entry.actor || '—' }),
        h('td', null, h('span.tag', { class: entry.result === 'ok' ? 'ok' : 'warn',
          text: entry.result || '—' })),
        h('td', { text: entry.action || '—' }),
        h('td.num', { text: entry.t_audit
          ? dateLabel(entry.t_audit) + ' ' + clock(entry.t_audit) : '—' })));
    }
    host.replaceChildren(table);
  }).catch(() => {
    host.replaceChildren(emptyState({
      icon: 'scroll-text', title: t('advanced.auditEmpty'),
      testid: 'audit-empty',
    }));
  });
  wrap.appendChild(section);
  return wrap;
}

function debugSection() {
  const wrap = h('div.adv');
  wrap.appendChild(noteBar());
  const eventId = ctxRef.route.params.event || '';
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.debugTitle') }),
    h('span.meta', { text: t('advanced.debugNote') }),
    h('span.spacer'),
    eventId ? h('span.faint', { text: t('advanced.debugEventLabel') + ' ' + eventId })
      : null));
  const host = h('div', { id: 'debug-body' });
  section.appendChild(host);
  if (!eventId) {
    host.appendChild(emptyState({
      icon: 'bug', title: t('advanced.debugEmpty'),
      detail: t('events.debugInfo'), testid: 'debug-empty',
    }));
  } else {
    api.uiEventDetail(eventId).then((detail) => {
      const debug = detail && detail.debug;
      if (!debug) {
        host.replaceChildren(emptyState({
          icon: 'bug', title: t('advanced.debugEmpty'),
          testid: 'debug-empty',
        }));
        return;
      }
      const box = h('pre.debug-box', {
        'data-testid': 'debug-json',
        text: JSON.stringify(debug, null, 2),
      });
      host.appendChild(box);
      host.appendChild(h('div.row', { style: { marginTop: '10px' } },
        h('button.btn.sm', {
          type: 'button',
          onclick: async () => {
            try {
              await navigator.clipboard.writeText(JSON.stringify(debug, null, 2));
              toast(t('advanced.copied'));
            } catch (error) {
              toast(t('error.unreadable'), { tone: 'warn' });
            }
          },
        }, icon('copy', 'sm'), t('advanced.debugCopy'))));
    }).catch(() => {
      host.replaceChildren(emptyState({
        icon: 'bug', title: t('advanced.debugEmpty'), testid: 'debug-empty',
      }));
    });
  }
  wrap.appendChild(section);
  return wrap;
}

function legacySection() {
  const wrap = h('div.adv');
  wrap.appendChild(noteBar());
  const section = h('section');
  section.appendChild(h('div.sec-h', null,
    h('h2', { text: t('advanced.legacyTitle') }),
    h('span.meta', { text: t('advanced.legacyNote') })));
  const grid = h('div.legacy-grid');
  section.appendChild(grid);
  const card = (title, value, detail) => h('div.card.legacy-card', null,
    h('div.t', { text: title }),
    h('div.n', { text: value === null || value === undefined
      ? t('common.dash') : String(value) }),
    h('div.d', { text: detail }));
  api.legacyReview().then((payload) => {
    grid.appendChild(card(t('advanced.legacyReview'),
      (payload && payload.segments || []).length,
      t('advanced.legacyNote')));
  }).catch(() => {
    grid.appendChild(card(t('advanced.legacyReview'), null, t('common.unavailable')));
  });
  api.legacyPatterns().then((payload) => {
    const list = (payload && (payload.patterns || payload.entries)) || [];
    grid.appendChild(card(t('advanced.legacyPatterns'), list.length,
      t('advanced.legacyNote')));
  }).catch(() => {
    grid.appendChild(card(t('advanced.legacyPatterns'), null, t('common.unavailable')));
  });
  api.legacyEvents().then((payload) => {
    grid.appendChild(card(t('advanced.legacyEvents'),
      (payload && payload.events || []).length, t('advanced.legacyNote')));
  }).catch(() => {
    grid.appendChild(card(t('advanced.legacyEvents'), null, t('common.unavailable')));
  });
  wrap.appendChild(section);
  return wrap;
}

const RENDERERS = {
  status: statusSection,
  pipeline: pipelineSection,
  models: modelsSection,
  capabilities: capabilitiesSection,
  tasks: tasksSection,
  audit: auditSection,
  debug: debugSection,
  legacy: legacySection,
};

export async function mount(view, ctx) {
  ctxRef = ctx;
  mountSeq += 1;
  const seq = mountSeq;
  view.classList.remove('flush');
  const key = RENDERERS[ctx.route.id] ? ctx.route.id : 'status';
  // 复用设置壳：同一个 .split.settings + 同一份 sectionNav（「高级」选中）。
  // 此前这里自建 .split.advanced 与另一套侧栏，点进高级后大导航仍高亮
  // 「设置」、中间却换了壳，看起来像两个产品。
  // 动态导入：settings.js 与 main.js 互相引用，顶层静态导入会构成循环，
  // 模块求值顺序一变整张图都加载失败（表现为整页白屏）。
  const { sectionNav } = await import('./settings.js');
  const split = h('div.split.settings');
  split.appendChild(sectionNav('advanced', { advanced: true,
    navigate: (target) => ctx.navigate(target) }));
  hostRef = h('div', { id: 'advanced-body', 'data-ready': 'loading' });
  hostRef.appendChild(loadingState({ testid: 'advanced-loading' }));
  split.appendChild(hostRef);
  view.replaceChildren(split);

  const [healthPayload, metricsPayload, contributionPayload, usagePayload,
    settingsPayload] = await Promise.all([
    api.health().catch(() => null),
    api.layerMetrics().catch(() => null),
    api.layerContribution().catch(() => null),
    api.storageUsage().catch(() => null),
    api.settings().catch(() => null),
  ]);
  if (seq !== mountSeq) return null;
  health = healthPayload;
  metrics = metricsPayload;
  contribution = contributionPayload;
  usage = usagePayload;
  settingsData = settingsPayload;
  const body = hostRef;
  if (!body || !body.isConnected) return null;
  if (!healthPayload && !metricsPayload && !contributionPayload
      && !usagePayload && !settingsPayload) {
    // 连状态接口都读不到：给可重试的错误态，而不是一堆"未测"的假页面。
    body.replaceChildren(errorState({
      testid: 'advanced-error',
      onRetry: () => ctx.refresh(),
    }));
    setReady(body, 'error');
    return null;
  }
  // 标签在内容区顶部，与设置页的分区导航形成"一级侧栏 / 二级标签"的层级。
  body.replaceChildren(groupTabs(key), RENDERERS[key]());
  setReady(body, 'ready');
  return null;
}

export default { mount };
