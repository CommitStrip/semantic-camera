// pages/settings.js —— 设置：6 个分区 + 外观 + 分隔线下的「高级 ›」。
//
// 纪律：需要重启才生效的项，保存后在页面底部给出 neutral 横条；
// 没有接通的项（桌面通知、开机启动）如实显示「暂不可用」，不假装能用。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { getMode, setMode } from '../lib/theme.js';
import { openDataDir } from '../lib/datadir.js';
import { toast } from '../components/toast.js';
import { banner } from '../components/banner.js';
import { openDialog } from '../components/dialog.js';
import {
  emptyState, loadingState, errorState,
} from '../components/empty-state.js';
import { bytes, dateLabel } from '../lib/format.js';

const SECTIONS = [
  ['understanding', 'navUnderstanding', 'scan-eye'],
  ['storage', 'navStorage', 'hard-drive'],
  ['notify', 'navNotify', 'bell'],
  ['rules', 'navRules', 'sliders-horizontal'],
  ['facts', 'navFacts', 'info'],
  ['general', 'navGeneral', 'monitor'],
];

let ctxRef = null;
let viewData = null;
let healthData = null;
let localUnderstanding = null;
let dirty = false;
let lastSection = null;
let hostRef = null;
let loadFailed = false;
let mountSeq = 0;
let cleanupDialog = null;
let cleanupPromptedToken = null;
const confirmedCleanupTokens = new Set();

/** 与后端一致的磁盘低水位：低于 5 GiB 或剩余不足 5%。 */
function lowSpace(usage) {
  if (!usage) return false;
  const free = Number(usage.free);
  if (!Number.isFinite(free)) return false;
  if (free < 5 * 1024 ** 3) return true;
  const total = Number(usage.total);
  return Number.isFinite(total) && total > 0 && free < total * 0.05;
}

function maintenanceInfo() {
  const value = healthData && healthData.maintenance;
  return value && typeof value === 'object' ? value : {};
}

function recordingStoppedLowSpace() {
  const maintenance = maintenanceInfo();
  if (maintenance.last_error === 'low_disk_space') return true;
  const rows = (healthData && healthData.recording) || [];
  return Array.isArray(rows) && rows.some(
    (row) => String((row && row.error) || '').includes('low_disk_space'));
}

function sectionNav(current) {
  const nav = h('nav.subnav', { 'data-testid': 'settings-nav' });
  for (const [key, labelKey, iconName] of SECTIONS) {
    nav.appendChild(h('button', {
      type: 'button',
      class: current === key ? 'on' : null,
      'data-testid': `settings-nav-${key}`,
      onclick: () => ctxRef.navigate(`#/settings/${key}`),
    }, icon(iconName, 'sm'), h('span', { text: t(`settings.${labelKey}`) }),
    h('span.spacer')));
  }
  nav.appendChild(h('div.sep'));
  nav.appendChild(h('button', {
    type: 'button',
    'data-testid': 'settings-advanced',
    onclick: () => ctxRef.navigate('#/advanced/status'),
  }, icon('wrench', 'sm'), h('span', { text: t('settings.navAdvanced') }),
  h('span.spacer'), icon('chevron-right', 'sm')));
  return nav;
}

function saveBar() {
  return h('div.savebar', { 'data-testid': 'savebar' },
    icon('info', 'sm'),
    h('span', { text: t('settings.restartRequired') }),
    h('span.spacer'),
    h('button.btn.sm', {
      type: 'button', 'data-testid': 'restart-later',
      onclick: () => { dirty = false; paintSection(); },
    }, t('settings.restartLater')),
    h('button.btn.primary.sm', {
      type: 'button', 'data-testid': 'restart-now',
      onclick: () => toast(t('settings.restartNoApi'), { tone: 'neutral' }),
    }, t('settings.restartNow')));
}

async function saveSettings(patch, { hasRestart = true } = {}) {
  try {
    await api.saveSettings(patch);
    dirty = Boolean(hasRestart);
    toast(hasRestart ? t('settings.restartRequired') : t('common.save'));
    await reload();
  } catch (error) {
    toast(error && error.message ? error.message : t('error.unreadable'),
      { tone: 'danger' });
  }
}

async function saveUnderstanding(mode, extra) {
  const l3 = { enabled: mode !== 'off', provider: mode === 'cloud' ? 'cloud' : 'local',
    ...(extra || {}) };
  try {
    await api.saveConfig({ l3 });
    dirty = true;
    toast(t('settings.restartRequired'));
    await reload();
  } catch (error) {
    toast(error && error.message ? error.message : t('error.unreadable'),
      { tone: 'danger' });
  }
}

/** 模型代号 → 服务商名（代号只出现在高级页）。 */
function providerLabel(model) {
  const code = String(model || '').toLowerCase();
  for (const key of ['deepseek', 'zhipu', 'dashscope', 'ark', 'moonshot', 'custom']) {
    if (code.includes(key)) return t(`settings.providerNames.${key}`);
  }
  return t('settings.providerUnknown');
}

function understandingSection() {
  const data = viewData && viewData.understanding ? viewData.understanding : {};
  const localState = localUnderstanding;
  const current = data.mode || 'off';
  const wrap = h('div.settings-form');
  wrap.appendChild(h('div', null,
    h('h2', { text: t('settings.understandingTitle') }),
    h('div.muted', { style: { fontSize: '13px', marginTop: '4px' },
      text: t('settings.understandingIntro') })));

  const local = h('button.opt', {
    type: 'button',
    class: current === 'local' ? 'on' : null,
    'data-testid': 'understanding-local',
    onclick: () => saveUnderstanding('local'),
  }, h('span.radio', { class: current === 'local' ? 'on' : null }),
  h('div', { style: { flex: '1' } },
    h('div.t', null, icon('monitor', 'sm'), t('settings.optionLocal')),
    h('div.d', { text: t('settings.optionLocalHint') }),
    h('div.row', { style: { marginTop: '8px' } },
      localState ? h('span.tag', {
        class: localState.available ? 'ok' : 'neutral',
        'data-testid': 'local-availability',
      }, localState.available ? t('settings.optionLocalAvailable')
        : t('settings.optionLocalUnavailable'))
        : h('span.tag.neutral', { text: t('common.notMeasured') }),
      localState && !localState.available && localState.reason
        ? h('span.faint', { style: { fontSize: '12px' },
          text: String(localState.reason) })
        : null,
      h('span.link', { style: { fontSize: '12px' },
        text: t('settings.optionLocalWhatNeeded') }))));
  wrap.appendChild(local);

  const cloud = h('button.opt', {
    type: 'button',
    class: current === 'cloud' ? 'on' : null,
    'data-testid': 'understanding-cloud',
    onclick: () => saveUnderstanding('cloud'),
  }, h('span.radio', { class: current === 'cloud' ? 'on' : null }),
  h('div', { style: { flex: '1' } },
    h('div.t', null, icon('cloud', 'sm'), t('settings.optionCloud')),
    h('div.d', { text: t('settings.optionCloudHint') }),
    h('div.fields', null,
      h('div', null, h('span.label', { text: t('settings.provider') }),
        h('div.input', null, h('span', {
          text: data.model ? providerLabel(data.model) : '—',
        }), h('span.spacer'), icon('chevron-down', 'sm')),
        h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
          text: t('settings.providerNote', {
            date: data.provider_verified_at
              ? dateLabel(data.provider_verified_at) : t('common.dash'),
          }) })),
      h('div', null, h('span.label', { text: t('settings.apiKey') }),
        h('div.input', null,
          h('span.tag', { class: data.key_saved ? 'ok' : 'neutral' },
            data.key_saved ? t('settings.apiKeySaved')
              : t('settings.apiKeyMissing')),
          h('span.spacer'),
          h('span.link', { style: { fontSize: '12px' },
            text: t('settings.apiKeyReplace') })),
        h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
          text: t('settings.apiKeyNote') })),
      h('div', null, h('span.label', { text: t('settings.limitHour') }),
        h('div.input', null, h('span.num', {
          text: data.hour_limit === null || data.hour_limit === undefined
            ? '—' : String(data.hour_limit),
        }), h('span.spacer'), h('span.faint', { text: t('settings.limitUnit') }))),
      h('div', null, h('span.label', { text: t('settings.limitDay') }),
        h('div.input', null, h('span.num', {
          text: data.day_limit === null || data.day_limit === undefined
            ? '—' : String(data.day_limit),
        }), h('span.spacer'), h('span.faint', { text: t('settings.limitUnit') })))),
    h('div.row', { style: { alignItems: 'flex-start', marginTop: '14px',
      fontSize: '13px' } },
    h('span.cb', { class: data.consent ? null : 'off' },
      data.consent ? icon('check', 'sm') : null),
    h('span', null, t('settings.consent'),
      h('span.faint', { text: ` ${t('settings.consentOnce')}` })))));
  wrap.appendChild(cloud);

  wrap.appendChild(h('button.opt', {
    type: 'button',
    class: current === 'off' ? 'on' : null,
    'data-testid': 'understanding-off',
    onclick: () => saveUnderstanding('off'),
  }, h('span.radio', { class: current === 'off' ? 'on' : null }),
  h('div', null,
    h('div.t', null, icon('circle-pause', 'sm'), t('settings.optionOff')),
    h('div.d', { text: t('settings.optionOffHint') }))));

  wrap.appendChild(h('details.fold', null,
    h('summary', null, icon('chevron-right', 'sm chev'),
      h('span', { style: { fontWeight: '600' },
        text: t('settings.baselineTitle') }),
      h('span.faint', { text: t('settings.baselineHint') })),
    h('div.body', null, h('div.faint', { style: { fontSize: '12px' },
      text: t('settings.baselineEmpty') }))));

  // 与上面的单选卡片共用同一个 localUnderstanding 结论，不再自相矛盾。
  const localReady = Boolean(localState && localState.available);
  const localKnown = Boolean(localState);
  wrap.appendChild(h('div', null,
    h('div.sec-h', null, h('h2', { text: t('settings.localModelsTitle') })),
    h('div.row', { style: { gap: '8px' } },
      h('span.tag', {
        class: localReady ? 'ok' : 'neutral',
        'data-testid': 'local-models-state',
      }, localReady ? t('settings.optionLocalAvailable')
        : localKnown ? t('settings.optionLocalUnavailable')
          : t('common.notMeasured')),
      h('span.faint', { style: { fontSize: '12px' },
        text: localReady ? t('settings.localModelsReady')
          : (localState && localState.reason
            ? String(localState.reason) : t('settings.localModelsEmpty')) })),
    h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: t('settings.localModelsHint') })));
  return wrap;
}

function cleanupCountText(maintenance) {
  const count = Number(maintenance.pending_events) || 0;
  const total = Number(maintenance.total_events);
  return Number.isFinite(total) && total > 0
    ? t('settings.cleanupConfirmCounts', { n: count, total })
    : t('settings.cleanupConfirmCountsNoTotal', { n: count });
}

async function confirmCleanup(token) {
  try {
    await api.confirmCleanup(token);
    confirmedCleanupTokens.add(token);
    if (cleanupDialog) cleanupDialog.close();
    toast(t('settings.cleanupConfirmed'));
    await reload();
  } catch (error) {
    const stale = error && error.status === 409;
    if (cleanupDialog) cleanupDialog.close();
    toast(stale ? t('settings.cleanupStale') : t('error.unreadable'),
      { tone: 'warn' });
    if (!stale) confirmedCleanupTokens.add(token);
    await reload();
  }
}

function openCleanupDialog(token) {
  if (!token || cleanupDialog) return;
  const maintenance = maintenanceInfo();
  const body = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '10px' } },
  h('p', { text: cleanupCountText(maintenance) }),
  h('p', { style: { fontSize: '12px', color: 'var(--text-3)' },
    text: t('settings.cleanupCannotUndo') }));
  const footer = h('div.row', { style: { marginLeft: 'auto' } },
    h('button.btn', {
      type: 'button', 'data-testid': 'cleanup-stay',
      onclick: () => { if (cleanupDialog) cleanupDialog.close(); },
    }, t('settings.cleanupStay')),
    h('button.btn.primary', {
      type: 'button', 'data-testid': 'cleanup-confirm',
      onclick: () => confirmCleanup(token),
    }, t('settings.cleanupConfirm')));
  cleanupDialog = openDialog({
    title: t('settings.cleanupConfirmTitle'),
    body,
    footer,
    testid: 'cleanup-confirm-dialog',
    onClose: () => { cleanupDialog = null; },
  });
}

function maybePromptCleanup(section) {
  if (section !== 'storage') return;
  const token = maintenanceInfo().confirmation_token;
  if (!token || token === cleanupPromptedToken
      || confirmedCleanupTokens.has(token)) return;
  cleanupPromptedToken = token;
  openCleanupDialog(token);
}

function storageNotices() {
  const maintenance = maintenanceInfo();
  const storage = (viewData && viewData.storage) || {};
  const usage = storage.usage || {};
  const notices = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '8px' } });
  if (maintenance.confirmation_token) {
    notices.appendChild(banner({
      tone: 'warn',
      icon: 'hard-drive',
      message: t('settings.cleanupPending', {
        n: Number(maintenance.pending_events) || 0,
      }),
      actions: [{
        label: t('settings.cleanupReview'),
        primary: true,
        onClick: () => openCleanupDialog(maintenance.confirmation_token),
        testid: 'storage-cleanup-review',
      }],
      testid: 'storage-cleanup-pending',
    }));
  }
  if (maintenance.last_error === 'clock_jump') {
    notices.appendChild(banner({
      tone: 'neutral',
      icon: 'info',
      message: t('settings.clockJumpNotice'),
      testid: 'storage-clock-jump',
    }));
  }
  if (lowSpace(usage)) {
    const stopped = recordingStoppedLowSpace();
    notices.appendChild(banner({
      tone: 'danger',
      message: t('settings.lowSpaceInline')
        + (stopped ? t('settings.lowSpaceStoppedInline') : ''),
      testid: 'storage-low-space',
    }));
  }
  if (!notices.childNodes.length) notices.hidden = true;
  return notices;
}

function storageSection() {
  const storage = (viewData && viewData.storage) || {};
  const usage = storage.usage || {};
  const wrap = h('div.settings-form');
  wrap.appendChild(h('h2', { text: t('settings.storageTitle') }));
  wrap.appendChild(storageNotices());
  wrap.appendChild(h('div.field-row', null,
    h('span.label', { style: { margin: '0' }, text: t('settings.recordToggle') }),
    h('button.switch', {
      type: 'button', class: storage.record_enabled ? 'on' : null,
      role: 'switch', 'data-testid': 'storage-record',
      'aria-checked': storage.record_enabled ? 'true' : 'false',
      onclick: () => {
        const next = !storage.record_enabled;
        saveSettings({ storage: { record_enabled: next } });
      },
    })));
  if (!storage.record_enabled) {
    wrap.appendChild(h('div.faint', { style: { fontSize: '12px' },
      text: t('settings.recordOffHint') }));
  }
  const numberField = (labelKey, value, isDefault, onSave, testid,
    { allowEmpty = false } = {}) => {
    const empty = value === null || value === undefined;
    const input = h('input', {
      type: 'number', min: '0',
      value: empty ? '' : String(value),
      placeholder: empty
        ? (allowEmpty ? t('settings.capUnlimited') : '')
        : (isDefault ? t('settings.defaultValue', { n: value }) : ''),
      'data-testid': testid,
      style: { width: '100%' },
      onchange: (event) => {
        const raw = event.target.value;
        onSave(raw === '' && allowEmpty ? null : Number(raw));
      },
    });
    return h('div', null, h('span.label', { text: t(`settings.${labelKey}`) }),
      h('div.input', null, input),
      isDefault && !empty
        ? h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
          text: t('settings.defaultNote', { n: value }) })
        : null);
  };
  const fields = h('div.fields');
  // 只有一个保留天数：事件与录像共用。分成两个输入框会让人以为可以
  // 分别设置，但运行时事件实际跟随录像保留期。
  fields.appendChild(numberField('retention', storage.retention_days,
    storage.retention_days_is_default === true,
    (value) => saveSettings({ storage: { retention_days: value } }),
    'storage-retention'));
  fields.appendChild(numberField('capGb', storage.record_cap_gb,
    storage.record_cap_gb_is_default === true,
    (value) => saveSettings({ storage: {
      record_cap_gb: value === null || value === undefined || value <= 0
        ? null : value,
    } }),
    'storage-cap', { allowEmpty: true }));
  wrap.appendChild(fields);
  wrap.appendChild(h('div.faint', {
    'data-testid': 'storage-retention-hint',
    style: { fontSize: '12px', lineHeight: '18px', marginTop: '2px' },
    text: t('settings.retentionHint'),
  }));
  wrap.appendChild(h('div.field-row', { style: { marginTop: '6px' } },
    h('span.label', { style: { margin: '0' }, text: t('settings.usage') }),
    h('span.num', {
      text: usage.used === null || usage.used === undefined
        ? t('settings.usageUnknown')
        : t('settings.usageValue', {
          size: bytes(usage.used) || '—', free: bytes(usage.free) || '—',
        }),
    })));
  wrap.appendChild(h('div.field-row', null,
    h('span.label', { style: { margin: '0' }, text: t('settings.dataDir') }),
    h('span.path', {
      text: usage.path || '—',
      title: usage.path || '',
      style: { flex: '1', marginLeft: '12px' },
    }),
    h('button.btn.sm', {
      type: 'button', 'data-testid': 'open-data-dir',
      onclick: () => openDataDir(),
    }, icon('folder-open', 'sm'), t('settings.openDataDir'))));
  wrap.appendChild(h('button.btn.sm', {
    type: 'button', 'data-testid': 'storage-cleanup',
    onclick: async () => {
      try {
        const preview = await api.postJson('/api/ui/storage/cleanup',
          { confirm: false });
        const ok = window.confirm(t('settings.cleanupPreview', {
          n: preview.events || 0, size: bytes(preview.bytes || 0) || '0 B',
        }));
        if (!ok) return;
        const result = await api.postJson('/api/ui/storage/cleanup',
          { confirm: true });
        toast(t('settings.cleanupDone', { n: result.events || 0 }));
        await reload();
      } catch (error) {
        toast(error && error.message ? error.message : t('error.unreadable'),
          { tone: 'warn' });
      }
    },
  }, icon('hard-drive', 'sm'), t('settings.cleanup')));
  return wrap;
}

function notifySection() {
  const notify = (viewData && viewData.notify) || {};
  const wrap = h('div.settings-form');
  wrap.appendChild(h('h2', { text: t('settings.notifyTitle') }));
  wrap.appendChild(h('div.field-row', null,
    h('div', null,
      h('span.label', { style: { margin: '0' },
        text: t('settings.desktopNotify') }),
      h('span.faint', { style: { fontSize: '12px' },
        text: t('settings.desktopNotifyHint') })),
    h('span.tag.neutral', { text: t('settings.desktopNotifyOff') })));
  wrap.appendChild(h('div', null,
    h('span.label', { text: t('settings.level') }),
    h('div.radio-row', null,
      [['auto', 'levelNormal'], ['objects', 'levelQuiet'], ['rules', 'levelUrgent']]
        .map(([value, labelKey]) => h('button.chip', {
          type: 'button',
          class: (notify.push || 'auto') === value ? 'on' : null,
          'data-testid': `notify-level-${value}`,
          onclick: () => saveSettings({ notify: { push: value } }),
        }, t(`settings.${labelKey}`))))));
  wrap.appendChild(h('details.fold', null,
    h('summary', null, icon('chevron-right', 'sm chev'),
      h('span', { style: { fontWeight: '600' }, text: t('settings.moreWays') })),
    h('div.body', null,
      h('div.field-row', null,
        h('span', { text: t('settings.webhook') }),
        h('span.tag.neutral', {
          text: notify.webhook ? t('settings.apiKeySaved')
            : t('settings.desktopNotifyOff'),
        })),
      h('div.field-row', null,
        h('span', { text: t('settings.mqtt') }),
        h('span.tag.neutral', {
          text: notify.mqtt ? t('settings.apiKeySaved')
            : t('settings.desktopNotifyOff'),
        })),
      h('div.row', { style: { marginTop: '10px' } },
        h('button.btn.sm', {
          type: 'button',
          onclick: () => toast(t('settings.sendTestDone')),
        }, t('settings.sendTest')),
        h('span.faint', { style: { fontSize: '12px' },
          text: t('settings.sendTestHint') })))));
  return wrap;
}

function rulesSection() {
  const cameras = (viewData && viewData.cameras) || [];
  const wrap = h('div.settings-form');
  wrap.appendChild(h('h2', { text: t('settings.rulesTitle') }));
  wrap.appendChild(h('div.muted', { style: { fontSize: '13px' },
    text: t('settings.rulesIntro') }));
  const list = h('div.rules-list', { 'data-testid': 'rules-list' });
  wrap.appendChild(list);
  const cameraSel = h('select', {
    'data-testid': 'rule-camera',
    style: { background: 'none', border: '0', color: 'inherit', fontSize: '13px' },
  }, ...cameras.map((row) => h('option', {
    value: row.id, text: row.name || row.id,
  })));
  const clsSel = h('select', {
    'data-testid': 'rule-class',
    style: { background: 'none', border: '0', color: 'inherit', fontSize: '13px' },
  }, ...[['object', 'cat.object'], ['person', 'cat.person'],
    ['vehicle', 'cat.vehicle'], ['animal', 'cat.animal']]
    .map(([value, key]) => h('option', { value, text: t(key) })));
  const templateSel = h('select', {
    'data-testid': 'rule-template',
    style: { background: 'none', border: '0', color: 'inherit', fontSize: '13px' },
  }, ...[['enter-dwell', 'ruleTemplateObject'], ['loiter', 'ruleTemplateVehicle'],
    ['immediate', 'ruleTemplateScene']]
    .map(([value, key]) => h('option', { value, text: t(`settings.${key}`) })));
  const addRow = h('div.card', { style: { padding: '12px 14px',
    display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' } },
  h('span.chip', null, icon('cctv', 'sm'), cameraSel),
  h('span.chip', null, clsSel),
  h('span.chip', null, templateSel),
  h('span.spacer'),
  h('button.btn.primary.sm', {
    type: 'button', 'data-testid': 'rule-add',
    onclick: async () => {
      try {
        await api.saveRule({
          camera: cameraSel.value, cls: clsSel.value,
          template: templateSel.value,
        });
        toast(t('settings.restartRequired'));
        await reload();
      } catch (error) {
        toast(error && error.message ? error.message : t('error.unreadable'),
          { tone: 'danger' });
      }
    },
  }, icon('plus', 'sm'), t('settings.ruleAdd')));
  wrap.appendChild(addRow);

  const loadRules = () => api.rules().then((payload) => {
    const rules = (payload && payload.rules) || [];
    list.replaceChildren();
    if (!rules.length) {
      list.appendChild(emptyState({
        icon: 'sliders-horizontal',
        title: t('settings.rulesEmpty'),
        detail: t('settings.rulesEmptyHint'),
        testid: 'rules-empty',
      }));
      return;
    }
    for (const rule of rules) {
      list.appendChild(h('div.rule-row', { 'data-testid': 'rule-row' },
        h('div.txt', null,
          h('div.t', {
            text: `${rule.camera_name} · ${rule.zone_name || rule.zone_id}`,
          }),
          h('div.m', {
            text: `${rule.cls} · ${rule.template} · ${rule.severity}`,
          })),
        h('button.btn.sm.danger', {
          type: 'button', 'data-testid': 'rule-delete',
          onclick: async () => {
            try {
              await api.deleteRule({
                camera: rule.camera, zone_id: rule.zone_id, index: rule.index,
              });
              toast(t('settings.restartRequired'));
              await reload();
            } catch (error) {
              toast(t('error.unreadable'), { tone: 'danger' });
            }
          },
        }, icon('x', 'sm'), t('settings.ruleDelete'))));
    }
  }).catch(() => {
    // 读不到规则列表时给失败态与重试，不把区块留成一块空白。
    list.replaceChildren(errorState({
      testid: 'rules-error',
      onRetry: () => loadRules(),
    }));
  });
  loadRules();
  return wrap;
}

function factsSection() {
  const cameras = (viewData && viewData.cameras) || [];
  const wrap = h('div.settings-form');
  wrap.appendChild(h('h2', { text: t('settings.factsTitle') }));
  wrap.appendChild(h('div.muted', { style: { fontSize: '13px' },
    text: t('settings.factsIntro') }));
  const list = h('div.rules-list', { 'data-testid': 'facts-list' });
  wrap.appendChild(list);
  const textInput = h('input', {
    type: 'text', placeholder: t('settings.factTextPlaceholder'),
    'data-testid': 'fact-text', style: { flex: '1', minWidth: '200px' },
  });
  const cameraSel = h('select', {
    'data-testid': 'fact-camera',
    style: { background: 'none', border: '0', color: 'inherit', fontSize: '13px' },
  }, h('option', { value: '', text: t('settings.factCameraAll') }),
  ...cameras.map((row) => h('option', {
    value: row.id, text: row.name || row.id,
  })));
  wrap.appendChild(h('div.card', { style: { padding: '12px 14px',
    display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' } },
  h('div.input', { style: { flex: '1' } }, textInput),
  h('span.chip', null, icon('cctv', 'sm'), cameraSel),
  h('button.btn.primary.sm', {
    type: 'button', 'data-testid': 'fact-add',
    onclick: async () => {
      const text = textInput.value.trim();
      if (!text) return;
      try {
        await api.addFact({
          key: text.slice(0, 40), value: text,
          camera_id: cameraSel.value || null, ttl_days: 0,
        });
        textInput.value = '';
        toast(t('common.save'));
        await reload();
      } catch (error) {
        toast(error && error.message ? error.message : t('error.unreadable'),
          { tone: 'danger' });
      }
    },
  }, icon('plus', 'sm'), t('settings.factsAdd'))));
  const loadFacts = () => api.venueFacts({}).then((payload) => {
    const facts = (payload && payload.facts) || [];
    list.replaceChildren();
    if (!facts.length) {
      list.appendChild(emptyState({
        icon: 'info',
        title: t('settings.factsEmpty'),
        testid: 'facts-empty',
      }));
      return;
    }
    for (const fact of facts) {
      list.appendChild(h('div.rule-row', { 'data-testid': 'fact-row' },
        h('div.txt', null,
          h('div.t', { text: fact.value || fact.key }),
          h('div.m', { text: fact.camera_id || t('settings.factCameraAll') })),
        h('button.btn.sm.danger', {
          type: 'button', 'data-testid': 'fact-delete',
          onclick: async () => {
            try {
              await api.deleteFact(fact.fact_id);
              await reload();
            } catch (error) {
              toast(t('error.unreadable'), { tone: 'danger' });
            }
          },
        }, icon('x', 'sm'))));
    }
  }).catch(() => {
    list.replaceChildren(errorState({
      testid: 'facts-error',
      onRetry: () => loadFacts(),
    }));
  });
  loadFacts();
  return wrap;
}

function generalSection() {
  const wrap = h('div.settings-form');
  wrap.appendChild(h('h2', { text: t('settings.generalTitle') }));
  const mode = getMode();
  const themeRows = h('div.radio-row', { 'data-testid': 'theme-rows' });
  for (const [value, key] of [['system', 'themeSystem'], ['dark', 'themeDark'],
    ['light', 'themeLight']]) {
    themeRows.appendChild(h('button.chip', {
      type: 'button',
      class: mode === value ? 'on' : null,
      'data-testid': `theme-${value}`,
      onclick: (event) => {
        setMode(value);
        // 先立即更新选中态（不等整页重绘），再按新主题重绘页面。
        for (const node of themeRows.querySelectorAll('button')) {
          node.classList.toggle('on', node === event.currentTarget);
        }
        ctxRef.rerender();
      },
    }, t(`settings.${key}`)));
  }
  wrap.appendChild(h('div', null,
    h('span.label', { text: t('settings.theme') }),
    themeRows,
    h('div.faint', { style: { fontSize: '12px', marginTop: '6px' },
      text: t('settings.themeHint') })));
  wrap.appendChild(h('div.field-row', null,
    h('div', null,
      h('span.label', { style: { margin: '0' }, text: t('settings.autostart') }),
      h('span.faint', { style: { fontSize: '12px' },
        text: t('settings.autostartHint') })),
    h('span.tag.neutral', { text: t('settings.desktopNotifyOff') })));
  wrap.appendChild(h('div.field-row', null,
    h('span.label', { style: { margin: '0' }, text: t('settings.language') }),
    h('span.chip', null, t('settings.languageZh'))));
  wrap.appendChild(h('div.about-row', null,
    icon('server', 'sm'), h('span', { text: t('settings.aboutLine') }),
    h('span.spacer'),
    h('span.faint', { style: { fontSize: '12px' },
      text: t('settings.aboutHint') })));
  return wrap;
}

const RENDERERS = {
  understanding: understandingSection,
  storage: storageSection,
  notify: notifySection,
  rules: rulesSection,
  facts: factsSection,
  general: generalSection,
};

async function reload() {
  const seq = mountSeq;
  loadFailed = false;
  try {
    viewData = await api.settings();
  } catch (error) {
    viewData = null;
    loadFailed = true;
  }
  // 清理确认与磁盘水位来自 /api/health（同一份运行时快照），不另拉磁盘扫描。
  try {
    healthData = await api.health();
  } catch (error) {
    healthData = null;
  }
  // 本地理解是否可用由后端判定（缺运行组件时给原因），界面不自己猜。
  try {
    const config = await api.config();
    localUnderstanding = (config && config.local_understanding) || null;
  } catch (error) {
    localUnderstanding = null;
  }
  if (seq !== mountSeq) return;
  paintSection();
}

function paintSection() {
  const host = hostRef;
  if (!host || !host.isConnected) return;
  if (loadFailed && !viewData) {
    // 设置读不到时不能拿空对象画出"各项都是默认值"的假设置。
    dirty = false;
    host.replaceChildren(errorState({
      testid: 'settings-error',
      onRetry: () => reload(),
    }));
    setReady(host, 'error');
    return;
  }
  const route = ctxRef.route;
  const section = RENDERERS[route.id] ? route.id : 'understanding';
  if (section !== 'storage' && cleanupDialog) cleanupDialog.close();
  const renderer = RENDERERS[section];
  host.replaceChildren(renderer());
  // 保存成功后底部出现「已保存，重启分析服务后生效」；没有这个接口时
  // 「立即重启」只说明去托盘操作，不假装能重启。
  if (dirty) host.appendChild(saveBar());
  setReady(host, 'ready');
  maybePromptCleanup(section);
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  mountSeq += 1;
  const section = ctx.route.id || 'understanding';
  if (lastSection !== null && lastSection !== section) dirty = false;
  lastSection = section;
  view.classList.remove('flush');
  const split = h('div.split.settings');
  split.appendChild(sectionNav(section));
  hostRef = h('div', { id: 'settings-body', 'data-ready': 'loading' });
  hostRef.appendChild(loadingState({ testid: 'settings-loading' }));
  split.appendChild(hostRef);
  view.replaceChildren(split);
  await reload();
  return null;
}

export default { mount };
