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
let probingEngines = false;
let engineProbeResult = null;
let engineChannelInput = '';
let engineBaseInput = '';
let engineModelInput = '';
let localExpanded = false;
// 云端表单是否已展开：同意外发之后才展开配置项。
let cloudExpanded = false;
let localPathInput = '';
let localModelsCache = null;
let loadingLocalModels = false;
let restartingService = false;
let svgDraftOpen = false;

async function probeLocalEngines() {
  probingEngines = true;
  paintSection();
  try {
    engineProbeResult = await api.localEngines();
    const rec = engineProbeResult && engineProbeResult.recommended;
    if (rec) {
      engineChannelInput = rec.channel || 'ollama';
      engineBaseInput = rec.base_url || '';
      if (rec.model) engineModelInput = rec.model;
    }
  } catch (error) {
    engineProbeResult = { engines: [], any_available: false };
    toast(error && error.message ? error.message : t('error.unreadable'),
      { tone: 'warn' });
  } finally {
    probingEngines = false;
    paintSection();
  }
}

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

/**
 * 设置侧栏。高级页复用同一份侧栏（advanced=true 时「高级」为选中态），
 * 两个页面因此是同一个壳——不再各建一套 .split。
 *
 * 「高级」不再带 chevron：它不再是"跳到另一个壳"的入口，而是同一壳里的
 * 一个分区，和上面六个分区同级。
 */
export function sectionNav(current, { advanced = false, navigate } = {}) {
  const go = navigate || ((target) => ctxRef.navigate(target));
  const nav = h('nav.subnav', { 'data-testid': 'settings-nav' });
  for (const [key, labelKey, iconName] of SECTIONS) {
    nav.appendChild(h('button', {
      type: 'button',
      class: !advanced && current === key ? 'on' : null,
      'data-testid': `settings-nav-${key}`,
      onclick: () => go(`#/settings/${key}`),
    }, icon(iconName, 'sm'), h('span', { text: t(`settings.${labelKey}`) }),
    h('span.spacer')));
  }
  nav.appendChild(h('div.sep'));
  nav.appendChild(h('button', {
    type: 'button',
    class: advanced ? 'on' : null,
    'data-testid': 'settings-advanced',
    onclick: () => go('#/advanced/status'),
  }, icon('activity', 'sm'), h('span', { text: t('settings.navAdvanced') }),
  h('span.spacer')));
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
      disabled: restartingService,
      onclick: () => restartAnalysisService(),
    }, restartingService ? t('settings.restarting') : t('settings.restartNow')));
}

async function restartAnalysisService() {
  if (restartingService) return;
  restartingService = true;
  paintSection();
  try {
    await api.restartService();
    dirty = false;
    toast(t('settings.restartedOk'));
    await reload();
  } catch (error) {
    if (error && error.status === 503) {
      toast(t('settings.restartNoApi'), { tone: 'neutral' });
    } else {
      const reason = (error && error.message) || t('error.unreadable');
      toast(t('settings.restartFailed', { reason }), { tone: 'danger' });
    }
  } finally {
    restartingService = false;
    paintSection();
  }
}

async function saveSettings(patch) {
  try {
    const result = await api.saveSettings(patch);
    const live = result && result.restart_required === false;
    dirty = !live;
    if (patch && patch.l2) svgDraftOpen = false;
    toast(live ? t('settings.appliedLive') : t('settings.restartRequired'));
    await reload();
  } catch (error) {
    toast(error && error.message ? error.message : t('error.unreadable'),
      { tone: 'danger' });
  }
}

// 云端外发前的确认：说明会把画面发到所选服务、可能产生费用。
// 用户点"同意"才继续；点取消或按 Esc 什么都不改。
function cloudConsentDialog(onAgree) {
  // footer 必须在**创建时**就传进去：openDialog 在没拿到 footer 时会把
  // 它整体 hidden，之后再 appendChild 也仍然不可见——按钮就"消失"了。
  let dialog = null;
  dialog = openDialog({
    title: t('settings.consentTitle'),
    narrow: true,
    testid: 'cloud-consent-dialog',
    body: h('div', { style: { fontSize: '13px', lineHeight: '1.7' } }, [
      h('p', { style: { margin: '0 0 10px' }, text: t('settings.consentBody1') }),
      h('p', { style: { margin: '0 0 10px' }, text: t('settings.consentBody2') }),
      h('p', { style: { margin: '0', color: 'var(--muted)' },
        text: t('settings.consentBody3') }),
    ]),
    footer: [
      h('button.btn.sm', {
        type: 'button', 'data-testid': 'cloud-consent-cancel',
        onclick: () => dialog.close(),
      }, t('common.cancel')),
      h('button.btn.sm.primary', {
        type: 'button', 'data-testid': 'cloud-consent-agree',
        onclick: () => { dialog.close(); onAgree(); },
      }, t('settings.consentAgree')),
    ],
  });
  return dialog;
}

async function saveUnderstanding(mode, extra) {
  const l3 = { enabled: mode !== 'off', provider: mode === 'cloud' ? 'cloud' : 'local',
    ...(extra || {}) };
  try {
    const result = await api.saveConfig({ l3 });
    const live = result && result.restart_required === false;
    dirty = !live;
    localExpanded = false;
    cloudExpanded = false;
    toast(live ? t('settings.appliedLive') : t('settings.restartRequired'));
    await reload();
  } catch (error) {
    toast(error && error.message ? error.message : t('error.unreadable'),
      { tone: 'danger' });
  }
}

async function saveHotL3(l3) {
  try {
    const result = await api.saveConfig({ l3 });
    const live = result && result.restart_required === false;
    dirty = !live;
    if (l3 && l3.provider === 'local') localExpanded = false;
    toast(live ? t('settings.appliedLive') : t('settings.restartRequired'));
    await reload();
  } catch (error) {
    toast(error && error.message ? error.message : t('error.unreadable'),
      { tone: 'danger' });
  }
}

function hasSavedLocalConfig(data) {
  const ch = String((data && data.channel) || '').toLowerCase();
  if ((ch === 'ollama' || ch === 'local-api') && data.base_url && data.model) {
    return true;
  }
  return Boolean(data && data.model_path && String(data.model_path).trim());
}

async function loadLocalModelsOnce() {
  if (loadingLocalModels || localModelsCache !== null) return;
  loadingLocalModels = true;
  try {
    const res = await api.models();
    const seen = new Set();
    const items = [];
    for (const m of (res && res.models) || []) {
      if (m && m.installed && m.kind === 'vlm' && m.model_path && !seen.has(m.model_path)) {
        seen.add(m.model_path);
        items.push({ label: m.title || m.name || m.model_path, path: m.model_path });
      }
    }
    const scanned = (res && res.local_scanned && res.local_scanned.models) || [];
    for (const m of scanned) {
      if (m && m.path && !seen.has(m.path)) {
        seen.add(m.path);
        items.push({ label: m.name || m.path, path: m.path });
      }
    }
    localModelsCache = items;
  } catch (_error) {
    localModelsCache = [];
  } finally {
    loadingLocalModels = false;
    paintSection();
  }
}

/**
 * 高级选项容器：与同页「让 AI 先认识这个地方」用同一个折叠组件（details.fold），
 * 不再是自造的 details.adv-details——同一页不能并排两套折叠形态。
 *
 * 为什么收起：这些项配错后果不轻（协议选错=请求全失败、精度选错=加载失败），
 * 但默认值就是当前行为，多数人不需要动。
 * 字段整行铺开（不进 .fields 两列网格）：.fields 是给「服务商 | 密钥」这类
 * 成对字段用的，把整块高级项塞进半宽格子会让展开后显得局促。
 */
function advancedFold(key, fields) {
  const body = h('div.body');
  const stack = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '14px' } });
  for (const field of fields) if (field) stack.appendChild(field);
  body.appendChild(stack);
  return h('details.fold', { 'data-testid': `settings-${key}` },
    h('summary', null, icon('chevron-right', 'sm chev'),
      h('span', { style: { fontWeight: '600' },
        text: t('settings.advancedToggle') }),
      h('span.faint', { text: t('settings.advancedHint') })),
    body);
}

/** 下拉字段：沿用现有 .label + .input 结构，原生 select 落在 .input 内。 */
function selectField(label, testid, options, current, note, onPick) {
  // 不在 JS 里写一串内联样式：.input select 的形态写在 base.css，
  // 与同页其它 .input 内的原生控件共用同一套外观。
  const select = h('select', { 'data-testid': testid });
  // 第三位是 disabled：用来显示「存着但当前装不上」的值，
  // 让它可见、可解释，而不是假装有效或悄悄变成空选中。
  for (const [value, text, disabled] of options) {
    select.appendChild(h('option', { value, text,
      disabled: disabled ? true : null,
      selected: value === current ? 'selected' : null }));
  }
  select.value = current;
  select.addEventListener('change', () => onPick(select.value));
  return h('div', null,
    h('span.label', { text: label }),
    h('div.input', null, select),
    note ? h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: note }) : null);
}

/** 数字字段：失焦才提交，避免边输入边保存导致中间值被写进配置。 */
function numberField(label, testid, current, note, min, max, onCommit) {
  const input = h('input', {
    type: 'number', min: String(min), max: String(max),
    'data-testid': testid, value: String(current),
  });
  const commit = () => {
    const value = Number(input.value);
    if (!Number.isInteger(value) || value < min || value > max) {
      input.value = String(current);
      toast(t('error.unreadable'), { tone: 'danger' });
      return;
    }
    if (value !== current) onCommit(value);
  };
  input.addEventListener('blur', commit);
  return h('div', null,
    h('span.label', { text: label }),
    h('div.input', null, input),
    note ? h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: note }) : null);
}

/**
 * 精度档位：FP16 只在通用适配下提供。
 *
 * 为什么按通道区分而不是固定三档：专用适配的装载器只接受 float32/bfloat16，
 * 让它出现在选项里等于提供一条走不通的路。
 */
function dtypeOptions(channel, dtype) {
  const isHf = String(channel || 'transformers').toLowerCase() === 'hf-vlm';
  const options = [['float32', t('settings.dtypeFloat32')],
    ['bfloat16', t('settings.dtypeBfloat16')]];
  if (isHf) {
    options.push(['float16', t('settings.dtypeFloat16')]);
  } else if (dtype === 'float16') {
    // 配置里还存着 FP16、但通道已不是通用适配：这一档**不可选**，
    // 仍要显示出来并置灰——直接不列会让下拉回落到第一项（单精度），
    // 界面看起来"已经是 float32 了"，实际配置还是 float16，
    // 保存别的项时又原样写回去。置灰 + 说明才是如实状态。
    options.push(['float16', t('settings.dtypeFloat16Disabled'), true]);
  }
  return options;
}

/** 精度说明：当前存的 dtype 与通道不匹配时，明确说出来而不是假装有效。 */
function dtypeNote(channel, dtype) {
  const isHf = String(channel || 'transformers').toLowerCase() === 'hf-vlm';
  if (!isHf && dtype === 'float16') {
    return t('settings.dtypeFloat16NeedsHfVlm');
  }
  return isHf ? t('settings.localDtypeNoteHf') : t('settings.localDtypeNote');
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
  const localSelected = current === 'local' || localExpanded;
  const wrap = h('div.settings-form');
  wrap.appendChild(h('div', null,
    h('h2', { text: t('settings.understandingTitle') }),
    h('div.muted', { style: { fontSize: '13px', marginTop: '4px' },
      text: t('settings.understandingIntro') })));

  wrap.appendChild(h('div.label', { style: { marginTop: '4px', marginBottom: '-4px' },
    text: t('settings.groupModeTitle') }));

  const local = h('button.opt', {
    type: 'button',
    class: localSelected ? 'on' : null,
    'data-testid': 'understanding-local',
    onclick: () => {
      if (current === 'local') return;
      if (hasSavedLocalConfig(data)) {
        localExpanded = false;
        saveUnderstanding('local');
        return;
      }
      localExpanded = true;
      loadLocalModelsOnce();
      paintSection();
    },
  }, h('span.radio', { class: localSelected ? 'on' : null }),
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

  const isLocalEngineActive = current === 'local'
    && (data.channel === 'ollama' || data.channel === 'local-api');
  if (isLocalEngineActive && !engineBaseInput && data.base_url) {
    engineChannelInput = data.channel || 'ollama';
    engineBaseInput = data.base_url || '';
    engineModelInput = data.model || '';
  }

  // 本地的极速引擎、模型目录与高级项统一放在 localBody 下，未选本地时不占版面。
  if (localSelected) {
    const localBody = h('div', {
      'data-testid': 'understanding-local-body',
      style: { padding: '0 14px 14px 44px', marginTop: '-6px',
        display: 'flex', flexDirection: 'column', gap: '12px' },
    });
    if (isLocalEngineActive && data.model) {
      localBody.appendChild(h('div.row', { style: { gap: '8px', flexWrap: 'wrap' } },
        h('span.tag.ok', {
          text: t('settings.localModelEngineActiveHint', {
            channel: data.channel === 'ollama' ? 'Ollama' : 'llama.cpp',
            model: data.model,
          }),
        })));
    }

    const engineCardChildren = [
      h('div.sc-head', null, icon('cpu', 'sm'),
        h('span', { text: t('settings.localEngineTitle') }),
        h('span.spacer'),
        h('button.btn.sm', {
          type: 'button',
          'data-testid': 'probe-local-engines',
          disabled: probingEngines,
          onclick: () => probeLocalEngines(),
        }, icon('refresh-cw', 'sm'),
        probingEngines ? t('settings.localEngineDetecting')
          : t('settings.localEngineDetect'))),
      h('div.sc-hint', { text: t('settings.localEngineHint') }),
    ];
    if (isLocalEngineActive && data.model) {
      engineCardChildren.push(h('div.row', { style: { gap: '8px', flexWrap: 'wrap' } },
        h('span.tag.ok', {
          'data-testid': 'local-engine-active',
          text: t('settings.localEngineActive', {
            channel: data.channel === 'ollama' ? 'Ollama' : 'llama.cpp',
            model: data.model,
          }),
        })));
    }
    if (engineProbeResult && Array.isArray(engineProbeResult.engines)) {
      const avail = engineProbeResult.engines.filter((e) => e && e.available);
      if (!avail.length) {
        engineCardChildren.push(h('div.faint', {
          'data-testid': 'local-engine-none',
          style: { fontSize: '12px' },
          text: t('settings.localEngineNone'),
        }));
      } else {
        for (const eng of avail) {
          const models = Array.isArray(eng.models) ? eng.models : [];
          const row = h('div.row', { style: { gap: '6px', flexWrap: 'wrap' } },
            h('span.tag.ok', { text: t('settings.localEngineReady', { label: eng.label }) }));
          if (!models.length) {
            row.appendChild(h('span.faint', {
              style: { fontSize: '12px' },
              text: t('settings.localEngineNoModel'),
            }));
          } else {
            for (const m of models.slice(0, 6)) {
              row.appendChild(h('button.chip', {
                type: 'button',
                class: engineModelInput === m.name ? 'on' : null,
                onclick: () => {
                  engineChannelInput = eng.channel || 'ollama';
                  engineBaseInput = eng.base_url || '';
                  engineModelInput = m.name || '';
                  paintSection();
                },
              }, m.name));
            }
          }
          engineCardChildren.push(row);
        }
      }
    }
    const chSel = h('select', {
      'data-testid': 'local-engine-channel',
      onchange: (event) => {
        engineChannelInput = event.target.value;
        if (!engineBaseInput) {
          engineBaseInput = engineChannelInput === 'local-api'
            ? 'http://127.0.0.1:8080/v1' : 'http://127.0.0.1:11434/v1';
        }
      },
    },
    h('option', { value: 'ollama', selected: (engineChannelInput || 'ollama') === 'ollama',
      text: 'Ollama (:11434)' }),
    h('option', { value: 'local-api', selected: engineChannelInput === 'local-api',
      text: 'llama.cpp / llama-server (:8080)' }));
    const baseInput = h('input', {
      type: 'text',
      value: engineBaseInput || 'http://127.0.0.1:11434/v1',
      'data-testid': 'local-engine-base',
      spellcheck: 'false',
      oninput: (event) => { engineBaseInput = event.target.value; },
    });
    const modelInput = h('input', {
      type: 'text',
      value: engineModelInput,
      placeholder: 'qwen2.5vl:3b',
      'data-testid': 'local-engine-model',
      spellcheck: 'false',
      oninput: (event) => { engineModelInput = event.target.value; },
    });
    engineCardChildren.push(
      h('div.fields', null,
        h('div', null,
          h('span.label', { text: t('settings.localEngineBaseUrl') }),
          h('div.input.mono', null, baseInput)),
        h('div', null,
          h('span.label', { text: t('settings.localEngineModel') }),
          h('div.input.mono', null, modelInput))),
      h('div.row', { style: { gap: '10px', justifyContent: 'space-between', flexWrap: 'wrap' } },
        h('div.input', { style: { flex: '0 1 240px' } }, chSel),
        h('button.btn.sm.primary', {
          type: 'button',
          'data-testid': 'apply-local-engine',
          onclick: () => {
            const base = String(baseInput.value || '').trim();
            const model = String(modelInput.value || '').trim();
            if (!base || !model) {
              toast(t('settings.localEngineNeedModel'), { tone: 'warn' });
              return;
            }
            engineBaseInput = base;
            engineModelInput = model;
            saveHotL3({
              enabled: true,
              provider: 'local',
              channel: chSel.value || 'ollama',
              base_url: base,
              model,
            });
          },
        }, t('settings.localEngineUse'))));
    localBody.appendChild(h('div.card.settings-card', {
      'data-testid': 'settings-local-engine',
    }, ...engineCardChildren));

    localBody.appendChild(h('div.faint', {
      style: { fontSize: '12px', marginTop: '2px' },
      text: t('settings.localEngineDivider'),
    }));

    const pathEl = h('input', {
      type: 'text',
      value: localPathInput || data.model_path || '',
      placeholder: t('settings.localModelPathPlaceholder'),
      'data-testid': 'local-model-path',
      spellcheck: 'false',
      oninput: (event) => { localPathInput = event.target.value; },
    });
    const currentPath = () => String(
      (pathEl && pathEl.value) || localPathInput || data.model_path || '').trim();
    localBody.appendChild(h('div', null,
      h('span.label', { text: t('settings.localModelPathLabel') }),
      h('div.row', { style: { gap: '8px', alignItems: 'center' } },
        h('div.input.mono', { style: { flex: '1' } }, pathEl),
        h('button.btn.sm.primary', {
          type: 'button',
          'data-testid': 'local-model-apply',
          onclick: () => {
            const path = currentPath();
            if (!path) {
              toast(t('settings.localModelNeedPath'), { tone: 'warn' });
              return;
            }
            localPathInput = path;
            const ch = String(data.channel || 'transformers').toLowerCase();
            saveUnderstanding('local', {
              model_path: path,
              channel: ch === 'hf-vlm' ? 'hf-vlm' : 'transformers',
            });
          },
        }, t('settings.localModelApply'))),
      h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
        text: t('settings.localModelPathHint') })));
    if (Array.isArray(localModelsCache) && localModelsCache.length) {
      localBody.appendChild(h('div', { 'data-testid': 'local-discovered-models' },
        h('div.faint', { style: { fontSize: '12px', marginBottom: '6px' },
          text: t('settings.localModelDiscovered') }),
        h('div.row', { style: { gap: '6px', flexWrap: 'wrap' } },
          ...localModelsCache.slice(0, 8).map((item) => h('button.chip', {
            type: 'button',
            class: currentPath() === item.path ? 'on' : null,
            onclick: () => {
              localPathInput = item.path;
              paintSection();
            },
          }, item.label)))));
    }
    const saveLocalAdv = (patch) => {
      if (current === 'local') {
        saveUnderstanding('local', patch);
        return;
      }
      const path = currentPath();
      if (!path) {
        toast(t('settings.localModelNeedPath'), { tone: 'warn' });
        return;
      }
      saveUnderstanding('local', { model_path: path, ...patch });
    };
    localBody.appendChild(advancedFold('local-advanced', [
      selectField(t('settings.localChannel'), 'local-channel',
        [['transformers', t('settings.channelTransformers')],
         ['hf-vlm', t('settings.channelHfVlm')]],
        data.channel || 'transformers', t('settings.localChannelNote'),
        (value) => saveLocalAdv({ channel: value })),
      selectField(t('settings.localDtype'), 'local-dtype',
        dtypeOptions(data.channel, data.dtype),
        data.dtype || 'float32', dtypeNote(data.channel, data.dtype),
        (value) => saveLocalAdv({ dtype: value })),
    ]));
    wrap.appendChild(localBody);
  }

  // 云端卡片：按钮本身只装标题与说明；表单**移出按钮**，且只在选中云端时
  // 才展开（与本地那块同一写法）。
  // 此前表单写在 button.opt 内部，未选中云端时也铺开一整张表，而且去点
  // 下拉或展开折叠会被当成"选中云端"写进配置——没打算开云端的人也会被改。
  const cloud = h('button.opt', {
    type: 'button',
    class: (current === 'cloud' && !localExpanded) ? 'on' : null,
    'data-testid': 'understanding-cloud',
    onclick: () => {
      if (localExpanded && current === 'cloud') {
        localExpanded = false;
        paintSection();
        return;
      }
      localExpanded = false;
      // 云端会把画面发到外部服务、可能产生费用：点卡片**先确认**，
      // 同意之后才展开配置项。确认不看"以前同意过"——
      // 历史 consent 只说明当时那次同意过，不代表用户这次想开。
      // 同意时也不发请求：此刻地址与密钥都还没填，发了必然被后端拒绝；
      // 真正的落盘由展开后的「保存云端配置」一并提交。
      if (cloudExpanded) {
        cloudExpanded = false;
        paintSection();
        return;
      }
      cloudConsentDialog(() => {
        cloudExpanded = true;
        paintSection();
      });
    },
  }, h('span.radio', { class: (current === 'cloud' && !localExpanded) ? 'on' : null }),
  h('div', { style: { flex: '1' } },
    h('div.t', null, icon('cloud', 'sm'), t('settings.optionCloud')),
    h('div.d', { text: t('settings.optionCloudHint') })));
  wrap.appendChild(cloud);

  // 只有"本次点了卡片并同意"才展开。历史配置里 provider=cloud 不代表
  // 用户此刻要配云端——直接按配置展开，就又变成"一点就进去"了。
  if (cloudExpanded) {
    // 与本地高级项同样的缩进口径：贴住卡片左侧、按钮下方。
    const cloudBody = h('div', {
      style: { padding: '0 14px 14px 44px', marginTop: '-6px' },
    });
    const fields = h('div.fields');
    // 服务商当前是只读展示（切换服务商属功能范围，本轮不改）。
    // 去掉装饰性下箭头：它暗示"可以点"，点下去没反应比不显示更差；
    // 同页其它只读 .input（密钥状态、每小时次数）也都没有箭头。
    fields.appendChild(
      h('div', null, h('span.label', { text: t('settings.provider') }),
        h('div.input', null, h('span', {
          text: data.model ? providerLabel(data.model) : '—',
        }), h('span.spacer')),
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
        }), h('span.spacer'), h('span.faint', { text: t('settings.limitUnit') }))));
    cloudBody.appendChild(fields);
    // 高级项整行铺开、放在 .fields 网格之外：网格是给成对字段用的，
    // 塞进去会被挤在第三行左半格，展开后又在内层排两列，很局促。
    cloudBody.appendChild(advancedFold('cloud-advanced', [
      selectField(t('settings.protocol'), `cloud-protocol`,
        [['openai', t('settings.protocolOpenai')],
         ['anthropic', t('settings.protocolAnthropic')],
         ['gemini', t('settings.protocolGemini')]],
        data.protocol || 'openai', t('settings.protocolNote'),
        (value) => saveUnderstanding('cloud', { protocol: value })),
      numberField(t('settings.retryTimes'), 'cloud-retry-times',
        data.max_attempts || 1, t('settings.retryTimesNote'), 1, 10,
        (value) => saveUnderstanding('cloud', { max_attempts: value })),
      numberField(t('settings.retryCap') + '（' + t('settings.retryCapUnit') + '）',
        'cloud-retry-cap', data.retry_after_cap || 30, t('settings.retryCapNote'),
        0, 300, (value) => saveUnderstanding('cloud', { retry_after_cap: value })),
    ]));
    cloudBody.appendChild(h('div.row', {
      style: { alignItems: 'flex-start', marginTop: '14px', fontSize: '13px' },
    },
    h('span.cb', { class: data.consent ? null : 'off' },
      data.consent ? icon('check', 'sm') : null),
    h('span', null, t('settings.consent'),
      h('span.faint', { text: ` ${t('settings.consentOnce')}` }))));
    // 同意之后才让用户填服务地址 / 模型 / 密钥：没有这三项，
    // 云端配置就算"已同意"也保存不成（后端会判配置不完整）。
    const baseInput = h('input', { type: 'text', value: data.base_url || '',
      placeholder: 'https://api.example.com/v1',
      'data-testid': 'cloud-base-url', spellcheck: 'false' });
    const modelInput = h('input', { type: 'text', value: data.model || '',
      placeholder: '模型名称',
      'data-testid': 'cloud-model', spellcheck: 'false' });
    const keyInput = h('input', { type: 'password', value: '',
      placeholder: data.key_saved ? t('settings.apiKeyReplace')
        : t('settings.apiKeyMissing'),
      'data-testid': 'cloud-api-key', autocomplete: 'off', spellcheck: 'false' });
    cloudBody.appendChild(h('div', { style: { marginTop: '12px' } }, [
      h('div', null,
        h('span.label', { text: t('settings.cloudBaseUrl') }),
        h('div.input.mono', null, baseInput)),
      h('div', { style: { marginTop: '8px' } },
        h('span.label', { text: t('settings.cloudModel') }),
        h('div.input.mono', null, modelInput)),
      h('div', { style: { marginTop: '8px' } },
        h('span.label', { text: t('settings.apiKey') }),
        h('div.input', null, keyInput)),
      h('div.row', { style: { justifyContent: 'flex-end', marginTop: '12px' } },
        h('button.btn.sm.primary', {
          type: 'button', 'data-testid': 'cloud-save',
          onclick: () => {
            const base = String(baseInput.value || '').trim();
            const model = String(modelInput.value || '').trim();
            const key = String(keyInput.value || '').trim();
            if (!base || !model) {
              toast(t('settings.cloudNeedFields'), { tone: 'warn' });
              return;
            }
            if (!data.key_saved && !key) {
              toast(t('settings.cloudNeedKey'), { tone: 'warn' });
              return;
            }
            const patch = { base_url: base, model, vision_capable: true,
              image_upload_consent: true };
            if (key) patch.api_key = key;
            saveUnderstanding('cloud', patch);
          },
        }, t('settings.cloudSave'))),
    ]));
    wrap.appendChild(cloudBody);
  }

  wrap.appendChild(h('button.opt', {
    type: 'button',
    class: (current === 'off' && !localExpanded) ? 'on' : null,
    'data-testid': 'understanding-off',
    onclick: () => {
      localExpanded = false;
      cloudExpanded = false;
      saveUnderstanding('off');
    },
  }, h('span.radio', { class: (current === 'off' && !localExpanded) ? 'on' : null }),
  h('div', null,
    h('div.t', null, icon('circle-pause', 'sm'), t('settings.optionOff')),
    h('div.d', { text: t('settings.optionOffHint') }))));

  // 分析与合并：收拢成一张清晰的卡片，去除零散卡片堆叠。
  wrap.appendChild(h('div.label', { style: { marginTop: '8px', marginBottom: '-4px' },
    text: t('settings.groupBehaviorTitle') }));

  const speedFrames = Number(data.onset_frames) || 3;
  const rawMergeMode = String(
    (viewData && viewData.events && viewData.events.merge_mode) || 'auto').toLowerCase();
  const mergeMode = ['auto', 'rule', 'off'].includes(rawMergeMode) ? rawMergeMode : 'auto';
  const mergeNoteKey = mergeMode === 'off' ? 'mergeOffNote'
    : (mergeMode === 'rule' ? 'mergeRuleNote' : 'mergeAutoNote');

  wrap.appendChild(h('div.card.settings-card', {
    'data-testid': 'settings-behavior',
  },
  h('div', { 'data-testid': 'settings-speed',
    style: { display: 'flex', flexDirection: 'column', gap: '8px' } },
  h('div.sc-head', null, icon('zap', 'sm'),
    h('span', { text: t('settings.speedTitle') })),
  h('div.sc-hint', { text: t('settings.speedHint') }),
  h('div.radio-row', null,
    ...[
      [1, 'speedFast'],
      [2, 'speedBalanced'],
      [3, 'speedFull'],
    ].map(([frames, key]) => h('button.chip', {
      type: 'button',
      class: speedFrames === frames ? 'on' : null,
      'data-testid': `settings-speed-${frames}`,
      onclick: () => saveHotL3({ onset_frames: frames }),
    }, t(`settings.${key}`))))),
  h('div', { style: { borderTop: '1px solid var(--border-subtle)', paddingTop: '12px',
    display: 'flex', flexDirection: 'column', gap: '8px' },
  'data-testid': 'settings-merge-gap' },
  h('div.sc-head', null, icon('list-video', 'sm'),
    h('span', { text: t('settings.mergeTitle') })),
  h('div.sc-hint', { text: t('settings.mergeHint') }),
  h('div.radio-row', null,
    ...[
      ['auto', 'mergeAuto'],
      ['rule', 'mergeRule'],
      ['off', 'mergeOff'],
    ].map(([modeVal, key]) => h('button.chip', {
      type: 'button',
      class: mergeMode === modeVal ? 'on' : null,
      'data-testid': `settings-merge-${modeVal}`,
      onclick: () => saveSettings({ events: { merge_mode: modeVal } }),
    }, t(`settings.${key}`)))),
  h('div.faint', { style: { fontSize: '12px' },
    text: t(`settings.${mergeNoteKey}`) })),
  h('div', { style: { borderTop: '1px solid var(--border-subtle)', paddingTop: '12px',
    display: 'flex', alignItems: 'center', gap: '12px' } },
  h('div', { style: { flex: '1', minWidth: '0' } },
    h('div.sc-head', null, icon('grid-2x2', 'sm'),
      h('span', { text: t('settings.compactionTitle') })),
    h('div.sc-hint', { text: t('settings.compactionHint') })),
  h('button.switch', {
    type: 'button',
    class: data.compaction_enabled ? 'on' : null,
    role: 'switch',
    'data-testid': 'settings-compaction-toggle',
    'aria-checked': data.compaction_enabled ? 'true' : 'false',
    onclick: () => saveSettings({
      understanding: { compaction_enabled: !data.compaction_enabled },
    }),
  })),
  h('div', { style: { borderTop: '1px solid var(--border-subtle)', paddingTop: '12px',
    display: 'flex', alignItems: 'center', gap: '12px' } },
  h('div', { style: { flex: '1', minWidth: '0' } },
    h('div.sc-head', null, icon('activity', 'sm'),
      h('span', { text: t('settings.incrementalTitle') })),
    h('div.sc-hint', { text: t('settings.incrementalHint') })),
  h('button.switch', {
    type: 'button',
    class: (data.incremental_enabled && data.narrative_enabled) ? 'on' : null,
    role: 'switch',
    'data-testid': 'settings-incremental-toggle',
    'aria-checked': (data.incremental_enabled && data.narrative_enabled) ? 'true' : 'false',
    onclick: () => {
      const next = !(data.incremental_enabled && data.narrative_enabled);
      saveSettings({
        understanding: { incremental_enabled: next, narrative_enabled: next },
      });
    },
  }))));

  // 场景与增强：场景关注重点 + 按需展开的视觉结构增强 + 折叠的场景基线。
  wrap.appendChild(h('div.label', { style: { marginTop: '8px', marginBottom: '-4px' },
    text: t('settings.groupSceneTitle') }));

  const policy = (data && data.policy) || {};
  const noteInput = h('input', {
    type: 'text',
    value: policy.venue_note || '',
    maxlength: '200',
    placeholder: t('settings.focusNotePlaceholder'),
    'data-testid': 'settings-focus-note',
  });
  const reqArea = h('textarea', {
    rows: '2',
    placeholder: t('settings.focusItemsPlaceholder'),
    'data-testid': 'settings-focus-items',
    style: { resize: 'vertical' },
  });
  reqArea.value = Array.isArray(policy.requirements)
    ? policy.requirements.join('\n') : '';
  const scenarioPresets = [
    ['entrance', 'scenarioEntrance', 'scenarioEntranceName', 'scenarioEntranceFocus'],
    ['indoor', 'scenarioIndoor', 'scenarioIndoorName', 'scenarioIndoorFocus'],
    ['shop', 'scenarioShop', 'scenarioShopName', 'scenarioShopFocus'],
    ['general', 'scenarioGeneral', 'scenarioGeneralName', 'scenarioGeneralFocus'],
  ];
  wrap.appendChild(h('div.card.settings-card', {
    'data-testid': 'settings-scenario',
  },
  h('div.sc-head', null, icon('scan-eye', 'sm'),
    h('span', { text: t('settings.scenarioTitle') })),
  h('div.sc-hint', { text: t('settings.scenarioHint') }),
  h('div.row', { style: { flexWrap: 'wrap', gap: '8px' } },
    ...scenarioPresets.map(([key, labelKey, nameKey, focusKey]) => h('button.chip', {
      type: 'button',
      'data-testid': `settings-scenario-${key}`,
      onclick: () => {
        noteInput.value = t(`setup.${nameKey}`);
        reqArea.value = t(`setup.${focusKey}`);
      },
    }, t(`setup.${labelKey}`)))),
  h('div', null,
    h('span.label', { text: t('settings.focusNoteLabel') }),
    h('div.input', null, noteInput)),
  h('div', null,
    h('span.label', { text: t('settings.focusItemsLabel') }),
    h('div.input.textarea-box', null, reqArea)),
  h('div.row', null,
    h('span.spacer'),
    h('button.btn.primary.sm', {
      type: 'button',
      'data-testid': 'settings-focus-save',
      onclick: () => {
        const note = noteInput.value.trim();
        const reqs = reqArea.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
        const nextPolicy = { role: 'generic' };
        if (note) nextPolicy.venue_note = note;
        if (reqs.length) nextPolicy.requirements = reqs;
        saveHotL3({ policy: nextPolicy });
      },
    }, t('settings.focusSave')))));

  const l2 = (viewData && viewData.l2) || {};
  const l2On = l2.enabled === true;
  const l2Expanded = l2On || svgDraftOpen;
  const l2Mode = l2.output_mode || 'both';
  const l2BaseInput = h('input', {
    type: 'text',
    value: l2.base_url || 'http://127.0.0.1:8000/v1',
    'data-testid': 'svg-enhance-base',
    spellcheck: 'false',
  });
  const l2ModelInput = h('input', {
    type: 'text',
    value: l2.model || 'baidu/Unlimited-SVG',
    'data-testid': 'svg-enhance-model',
    spellcheck: 'false',
  });
  const svgCardChildren = [
    h('div.sc-head', null, icon('cpu', 'sm'),
      h('span', { text: t('settings.svgEnhanceTitle') }),
      h('span.spacer'),
      h('button.switch', {
        type: 'button',
        class: l2On ? 'on' : null,
        role: 'switch',
        'data-testid': 'svg-enhance-toggle',
        'aria-checked': l2On ? 'true' : 'false',
        onclick: () => {
          if (l2On) {
            svgDraftOpen = false;
            saveSettings({ l2: { enabled: false } });
            return;
          }
          const savedBase = String(l2.base_url || '').trim();
          if (!savedBase) {
            svgDraftOpen = !svgDraftOpen;
            paintSection();
            return;
          }
          const model = String(l2.model || 'baidu/Unlimited-SVG').trim()
            || 'baidu/Unlimited-SVG';
          saveSettings({
            l2: {
              enabled: true,
              backend: 'unlimited-svg',
              base_url: savedBase,
              model,
              output_mode: l2Mode,
            },
          });
        },
      })),
    h('div.sc-hint', { text: t('settings.svgEnhanceHint') }),
  ];
  // 与 L3 同构的三选项：云端 / 本地 / 不配置。用户自己决定 L2 走哪条路，
  // 不必去猜 base_url 和 model_path 该填哪个。
  const l2Provider = String(l2.provider || '').toLowerCase()
    || (l2.model_path ? 'local' : (l2.base_url ? 'cloud' : ''));
  const l2PathInput = h('input', {
    type: 'text',
    value: l2.model_path || '',
    placeholder: t('settings.svgLocalPathPlaceholder'),
    'data-testid': 'svg-enhance-path',
    spellcheck: 'false',
  });
  const providerRow = h('div', null,
    h('span.label', { text: t('settings.svgProvider') }),
    h('div.radio-row', null,
      ...[
        ['cloud', 'svgProviderCloud'],
        ['local', 'svgProviderLocal'],
        ['off', 'svgProviderOff'],
      ].map(([pv, key]) => h('button.chip', {
        type: 'button',
        class: l2Provider === pv ? 'on' : null,
        'data-testid': `svg-provider-${pv}`,
        onclick: () => {
          // 只切模式，不立即保存：让用户填完对应字段再一起提交。
          saveSettings({
            l2: {
              enabled: pv !== 'off',
              backend: 'unlimited-svg',
              provider: pv,
              base_url: pv === 'cloud'
                ? (String(l2BaseInput.value || '').trim()
                   || 'http://127.0.0.1:8000/v1')
                : (pv === 'off' ? '' : (l2.base_url || '')),
              model_path: pv === 'local'
                ? String(l2PathInput.value || '').trim()
                : '',
              model: String(l2ModelInput.value || '').trim()
                || 'baidu/Unlimited-SVG',
              output_mode: l2Mode,
            },
          });
        },
      }, t(`settings.${key}`)))));
  if (l2Expanded) {
    svgCardChildren.push(
      providerRow,
      h('div', null,
        h('span.label', { text: t('settings.svgEnhanceMode') }),
        h('div.radio-row', null,
          ...[
            ['both', 'svgModeBoth'],
            ['structured', 'svgModeStructured'],
            ['rendered', 'svgModeRendered'],
          ].map(([modeVal, key]) => h('button.chip', {
            type: 'button',
            class: l2Mode === modeVal ? 'on' : null,
            'data-testid': `svg-mode-${modeVal}`,
            onclick: () => saveSettings({
              l2: {
                enabled: l2On,
                backend: 'unlimited-svg',
                base_url: String(l2BaseInput.value || '').trim(),
                model: String(l2ModelInput.value || '').trim() || 'baidu/Unlimited-SVG',
                output_mode: modeVal,
              },
            }),
          }, t(`settings.${key}`))))),
      // 只显示当前模式要填的字段：云端填地址、本地填目录，避免用户
      // 面对两个都看不懂的输入框。
      l2Provider === 'cloud'
        ? h('div.fields', null,
            h('div', null,
              h('span.label', { text: t('settings.svgEnhanceBaseUrl') }),
              h('div.input.mono', null, l2BaseInput)),
            h('div', null,
              h('span.label', { text: t('settings.svgEnhanceModel') }),
              h('div.input.mono', null, l2ModelInput)),
            // 云端服务没有密钥就等于没配：与画面理解那块同一套做法，
            // 密钥只进本机密钥存储，档案里留引用名。
            h('div', null,
              h('span.label', { text: t('settings.apiKey') }),
              h('div.input', null,
                h('span.tag', { class: l2.key_saved ? 'ok' : 'neutral' },
                  l2.key_saved ? t('settings.apiKeySaved')
                    : t('settings.apiKeyMissing')),
                h('span.spacer'),
                h('input', {
                  type: 'password',
                  placeholder: t('settings.apiKeyPlaceholder'),
                  'data-testid': 'svg-enhance-key',
                  autocomplete: 'off',
                  spellcheck: 'false',
                })),
              h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
                text: t('settings.apiKeyNote') })))
        : (l2Provider === 'local'
          ? h('div', null,
              h('div.fields', null,
                h('div', null,
                  h('span.label', { text: t('settings.svgLocalPath') }),
                  h('div.input.mono', null, l2PathInput))),
              // 已发现的本机模型直接点选，不用手敲路径。
              (Array.isArray(localModelsCache) && localModelsCache.length)
                ? h('div', { 'data-testid': 'svg-discovered-models',
                    style: { marginTop: '8px' } },
                    h('div.faint', { style: { fontSize: '12px',
                      marginBottom: '6px' },
                      text: t('settings.localModelDiscovered') }),
                    h('div.row', { style: { gap: '6px', flexWrap: 'wrap' } },
                      ...localModelsCache.slice(0, 8).map((item) => h('button.chip', {
                        type: 'button',
                        class: String(l2PathInput.value || '') === item.path ? 'on' : null,
                        'data-testid': 'svg-pick-model',
                        onclick: () => {
                          l2PathInput.value = item.path;
                          paintSection();
                        },
                      }, item.label))))
                : null)
          : h('div.faint', { style: { fontSize: '12px' },
              text: t('settings.svgProviderOffHint') })),
      h('div.row', { style: { justifyContent: 'flex-end' } },
        h('button.btn.sm.primary', {
          type: 'button',
          'data-testid': 'save-svg-enhance',
          onclick: () => {
            const model = String(l2ModelInput.value || '').trim()
              || 'baidu/Unlimited-SVG';
            const patch = { enabled: true, backend: 'unlimited-svg',
              output_mode: l2Mode };
            if (l2Provider === 'cloud') {
              const base = String(l2BaseInput.value || '').trim();
              if (!base) {
                toast(t('settings.svgEnhanceNeedAddress'), { tone: 'warn' });
                return;
              }
              patch.provider = 'cloud';
              patch.base_url = base;
              patch.model = model;
              const keyInput = document.querySelector(
                "[data-testid='svg-enhance-key']");
              if (keyInput && String(keyInput.value || '').trim()) {
                patch.api_key = String(keyInput.value).trim();
              }
            } else if (l2Provider === 'local') {
              const path = String(l2PathInput.value || '').trim();
              if (!path) {
                toast(t('settings.svgLocalPath'), { tone: 'warn' });
                return;
              }
              patch.provider = 'local';
              patch.model_path = path;
            } else {
              toast(t('settings.svgProvider'), { tone: 'warn' });
              return;
            }
            saveSettings({ l2: patch });
          },
        }, t('settings.svgEnhanceSave'))));
  }
  wrap.appendChild(h('div.card.settings-card', {
    'data-testid': 'settings-svg-enhance',
  }, ...svgCardChildren));

  wrap.appendChild(h('details.fold', null,
    h('summary', null, icon('chevron-right', 'sm chev'),
      h('span', { style: { fontWeight: '600' },
        text: t('settings.baselineTitle') }),
      h('span.faint', { text: t('settings.baselineHint') })),
    h('div.body', null, h('div.faint', { style: { fontSize: '12px' },
      text: t('settings.baselineEmpty') }))));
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
  const desktopSupported = notify.desktop_supported !== false;
  const desktopOn = notify.desktop === true;
  const wrap = h('div.settings-form');
  wrap.appendChild(h('h2', { text: t('settings.notifyTitle') }));
  wrap.appendChild(h('div.field-row', null,
    h('div', null,
      h('span.label', { style: { margin: '0' },
        text: t('settings.desktopNotify') }),
      h('span.faint', { style: { fontSize: '12px' },
        text: desktopOn ? t('settings.desktopNotifyHintOn')
          : t('settings.desktopNotifyHint') })),
    desktopSupported
      ? h('button.switch', {
        type: 'button',
        class: desktopOn ? 'on' : null,
        role: 'switch',
        'data-testid': 'desktop-notify-toggle',
        'aria-checked': desktopOn ? 'true' : 'false',
        onclick: () => saveSettings({ notify: { desktop: !desktopOn } }),
      })
      : h('span.tag.neutral', { text: t('settings.desktopNotifyOff') })));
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
          'data-testid': 'send-test-notify',
          onclick: async () => {
            try {
              const res = await api.testNotify();
              toast(res && res.ok ? t('settings.sendTestDone')
                : t('settings.sendTestFailed'),
              { tone: res && res.ok ? 'ok' : 'warn' });
            } catch (error) {
              toast(error && error.message ? error.message
                : t('settings.sendTestFailed'), { tone: 'danger' });
            }
          },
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
  const general = (viewData && viewData.general) || {};
  const autostartSupported = general.autostart_supported === true;
  const autostartOn = general.autostart === true;
  wrap.appendChild(h('div.field-row', null,
    h('div', null,
      h('span.label', { style: { margin: '0' }, text: t('settings.autostart') }),
      h('span.faint', { style: { fontSize: '12px' },
        text: autostartOn ? t('settings.autostartHintOn')
          : t('settings.autostartHint') })),
    autostartSupported
      ? h('button.switch', {
        type: 'button',
        class: autostartOn ? 'on' : null,
        role: 'switch',
        'data-testid': 'autostart-toggle',
        'aria-checked': autostartOn ? 'true' : 'false',
        onclick: () => saveSettings({ general: { autostart: !autostartOn } }),
      })
      : h('span.tag.neutral', { text: t('settings.desktopNotifyOff') })));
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
  const [settingsRes, healthRes, configRes] = await Promise.allSettled([
    api.settings(),
    api.health(),
    api.config(),
  ]);
  if (seq !== mountSeq) return;
  if (settingsRes.status === 'fulfilled') {
    viewData = settingsRes.value;
  } else {
    viewData = null;
    loadFailed = true;
  }
  healthData = healthRes.status === 'fulfilled' ? healthRes.value : null;
  localUnderstanding = (configRes.status === 'fulfilled'
    && configRes.value && configRes.value.local_understanding) || null;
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
  if (lastSection !== null && lastSection !== section) {
    dirty = false;
    localExpanded = false;
    svgDraftOpen = false;
  }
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
