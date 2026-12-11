// pages/setup.js —— 配置模式（首次配置 / 配置恢复）的全窗口引导。
//
// 流程：选择来源 → 填写连接 → 连接测试（带截图）→ 画面理解 → 保存。
// 纪律：
// - 只依赖配置模式自己的接口（/api/mode、/api/setup/*），不碰主服务接口，
//   也不建立 SSE；
// - 摄像头只填显示名，内部 id 由后端生成；
// - 检测模型路径收进「高级选项」，默认用发行包内置模型；没有模型时如实
//   进入只预览，不假装能提醒；
// - 保存成功后轮询交接状态，在同一个浏览器窗口跳到主界面。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { toast } from '../components/toast.js';
import { banner } from '../components/banner.js';
import { emptyState } from '../components/empty-state.js';
import { clockSeconds } from '../lib/format.js';

const STEP_KEYS = ['stepSource', 'stepConnection', 'stepTest',
  'stepUnderstanding', 'stepSave'];
// 页面等待主界面就绪的上限；到时进入手动重试状态。
// 可用 localStorage 覆盖，供验收用可控时限缩短等待。
const HANDOFF_TIMEOUT_MS = (() => {
  try {
    const v = Number(window.localStorage.getItem('setup.handoffTimeoutMs'));
    if (Number.isFinite(v) && v > 0) return v;
  } catch (error) { /* 忽略：无 localStorage 时用默认值 */ }
  return 60000;
})();
// 单次 handoff 查询上限（第 39 轮）：请求挂起不能拖住页面状态。
const AUTO_QUERY_TIMEOUT_MS = 3000;
const MANUAL_QUERY_TIMEOUT_MS = 5000;

let ctxRef = null;
let info = null;
let loadError = null;
let step = 1;
let sourceKind = 'rtsp';
let sourceValue = '';
let nameValue = '';
let detectorModel = '';
// 第 46 轮：检测类别。留空 = 沿用权重默认（新建时为 person），
// 显式填写时按「权重支持集」由后端校验，不合法会拒绝保存。
let detectorClasses = '';
// 第 47 轮：保存后后端返回的逐相机运行可用性（保存成功 != 可运行）。
let detectorReadiness = [];
let monitorOnly = true;
let testResult = null;
let testing = false;
let testController = null;
let testSeq = 0;
let understanding = 'off';
let localPath = '';
let cloudProvider = '';
let cloudBase = '';
let cloudModel = '';
let cloudKey = '';
let cloudFallback = '';
let cloudMaxHour = '';
let cloudMaxDay = '';
let cloudVision = false;
let cloudConsent = false;
let recordValue = false;
let venueRecordValue = false;
let retentionDays = 30;
let saving = false;
let saveError = '';
let saved = false;
let handoffTimedOut = false;
let handoffManualError = '';
let handoffTimer = null;
let handoffDeadline = null;   // 独立于请求的等待期限计时器
let handoffSeq = 0;           // 每轮自动查询的代号：迟到结果据此丢弃
let handoffManualBusy = false;

function clearHandoffTimer() {
  if (handoffTimer) {
    clearTimeout(handoffTimer);
    handoffTimer = null;
  }
  if (handoffDeadline) {
    clearTimeout(handoffDeadline);
    handoffDeadline = null;
  }
  // 代号递增：任何在途查询的迟到结果都会被丢弃。
  handoffSeq += 1;
}

function presetList() {
  return Array.isArray(info && info.presets) ? info.presets : [];
}

function presetOf(id) {
  return presetList().find((item) => item.id === id) || null;
}

function applyPreset(id) {
  const preset = presetOf(id);
  if (!preset) return;
  cloudProvider = id;
  cloudBase = preset.base_url || '';
  cloudModel = preset.model || '';
}

function resetFromInfo() {
  const prefill = (info && info.prefill) || {};
  sourceKind = prefill.source_kind || 'rtsp';
  sourceValue = prefill.source || '';
  nameValue = prefill.name || '';
  // 第 38 轮：编辑模式从**相机现有配置**回填检测模型与预览状态。
  // 此前一律用随包默认模型填充：相机用自定义模型时，只改名保存就会
  // 把模型换成默认；环境没有随包模型时会提交仅预览，直接关掉检测。
  // 首次配置（无 prefill.detector_model）仍用随包默认。
  if (prefill.monitor_only) {
    detectorModel = '';
    monitorOnly = true;
  } else if (prefill.detector_model) {
    detectorModel = prefill.detector_model;
    // 编辑既有相机：把已保存的类别回填成可编辑文本。
    if (Array.isArray(prefill.detector_classes)) {
      detectorClasses = prefill.detector_classes.join(', ');
    }
    monitorOnly = false;
  } else {
    detectorModel = (info && info.default_model) || '';
    monitorOnly = !detectorModel;
  }
  if (sourceKind === 'camera' && !String(sourceValue).trim()) sourceValue = '0';
  understanding = prefill.l3_enabled
    ? (prefill.l3_provider === 'cloud' ? 'cloud' : 'local') : 'off';
  localPath = prefill.l3_model_path || '';
  cloudProvider = prefill.l3_provider === 'cloud' ? 'custom' : '';
  cloudBase = prefill.cloud_base_url || '';
  cloudModel = prefill.cloud_model || '';
  cloudKey = '';
  cloudFallback = prefill.cloud_fallback_model || '';
  cloudMaxHour = prefill.cloud_max_hour === undefined
    || prefill.cloud_max_hour === null ? '' : String(prefill.cloud_max_hour);
  cloudMaxDay = prefill.cloud_max_day === undefined
    || prefill.cloud_max_day === null ? '' : String(prefill.cloud_max_day);
  cloudVision = prefill.can_vision === true;
  cloudConsent = false;
  const presets = presetList();
  if (understanding === 'cloud' && !cloudBase && presets.length) {
    applyPreset(presets[0].id);
    cloudBase = prefill.cloud_base_url || cloudBase;
    cloudModel = prefill.cloud_model || cloudModel;
  }
  // 第 38 轮：recordValue 表示**单路相机**录像；场所级开关单独记录，
  // 保存时按各自归属提交——不再拿相机值去驱动场所开关。
  recordValue = prefill.record_enabled === true
    && info.ffmpeg_available !== false;
  venueRecordValue = prefill.venue_record_enabled === true
    && info.ffmpeg_available !== false;
  const days = Number(prefill.record_retention_days);
  retentionDays = Number.isFinite(days) && days >= 0 ? days : 30;
}

function helpRow(iconName, text) {
  return h('div.hint', null, icon(iconName, 'sm'), h('span', { text }));
}

function stepBar() {
  const bar = h('div.steps', { 'data-testid': 'setup-steps' });
  STEP_KEYS.forEach((key, index) => {
    const number = index + 1;
    const state = number < step ? 'done' : number === step ? 'cur' : '';
    const node = h('div.step', { class: state || null,
      'data-testid': `setup-step-${number}` },
    h('span.c', null, number < step ? icon('check', 'sm') : String(number)),
    h('span', { text: t(`setup.${key}`) }));
    if (index < STEP_KEYS.length - 1) node.appendChild(h('span.ln'));
    bar.appendChild(node);
  });
  return bar;
}

function sourceCards() {
  const wrap = h('div.srcs');
  const options = [
    { key: 'rtsp', icon: 'cctv', label: 'sourceNetwork', hint: 'sourceNetworkHint' },
    { key: 'camera', icon: 'camera', label: 'sourceLocal', hint: 'sourceLocalHint' },
    { key: 'file', icon: 'file-video', label: 'sourceFile', hint: 'sourceFileHint' },
  ];
  for (const option of options) {
    wrap.appendChild(h('button.src', {
      type: 'button',
      class: sourceKind === option.key ? 'on' : null,
      'data-testid': `setup-source-${option.key}`,
      onclick: () => {
        sourceKind = option.key;
        testResult = null;
        if (sourceKind === 'camera' && !String(sourceValue).trim()) {
          sourceValue = '0';
        }
        render();
      },
    }, h('span.k', null, icon(option.icon, 'sm'),
      t(`devicesAdd.${option.label}`)),
    h('span.d', { text: t(`devicesAdd.${option.hint}`) })));
  }
  return wrap;
}

function sourceLabel() {
  if (sourceKind === 'camera') return t('devicesAdd.localLabel');
  if (sourceKind === 'file') return t('devicesAdd.fileLabel');
  return t('devicesAdd.addressLabel');
}

function sourcePlaceholder() {
  if (sourceKind === 'camera') return t('devicesAdd.localPlaceholder');
  if (sourceKind === 'file') return t('devicesAdd.filePlaceholder');
  return t('devicesAdd.addressPlaceholder');
}

function addressField() {
  const wrap = h('div');
  wrap.appendChild(h('span.label', { text: sourceLabel() }));
  const input = h('input', {
    type: 'text',
    value: sourceValue,
    placeholder: sourcePlaceholder(),
    'data-testid': 'setup-source',
    spellcheck: 'false',
    autocomplete: 'off',
    oninput: (event) => {
      sourceValue = event.target.value;
      testResult = null;
      paintFooter();
    },
  });
  wrap.appendChild(h('div.input', { class: 'mono' }, input));
  if (sourceKind === 'rtsp') {
    wrap.appendChild(helpRow('lock', t('devicesAdd.addressPrivacy')));
  } else if (sourceKind === 'camera') {
    wrap.appendChild(helpRow('info', t('devicesAdd.localHint')));
  }
  return wrap;
}

function nameField() {
  return h('div', null,
    h('span.label', { text: t('setup.nameLabel') }),
    h('div.input', null, h('input', {
      type: 'text',
      value: nameValue,
      maxlength: '64',
      placeholder: t('setup.namePlaceholder'),
      'data-testid': 'setup-name',
      autocomplete: 'off',
      oninput: (event) => {
        nameValue = event.target.value;
        paintFooter();
      },
    })),
    h('div.hint', null, icon('info', 'sm'),
      h('span', { text: t('setup.nameHint') })));
}

function advancedBox() {
  const modelInput = h('input', {
    type: 'text',
    value: detectorModel,
    placeholder: t('setup.detectorLabel'),
    'data-testid': 'setup-detector',
    spellcheck: 'false',
    autocomplete: 'off',
    disabled: monitorOnly,
    oninput: (event) => { detectorModel = event.target.value; },
  });
  const builtin = info.default_model && !monitorOnly;
  return h('details.fold', { 'data-testid': 'setup-advanced' },
    h('summary', null, icon('chevron-right', 'sm chev'),
      h('span', { style: { fontWeight: '600' },
        text: t('setup.advancedTitle') }),
      h('span.faint', { text: t('setup.advancedHint') })),
    h('div.body', null,
      h('div', null,
        h('span.label', { text: t('setup.detectorLabel') }),
        h('div.input', { class: 'mono' }, modelInput),
        h('div.hint', null, icon('info', 'sm'),
          h('span', { text: builtin ? t('setup.detectorBuiltin')
            : t('setup.detectorHint') }))),
      // 第 46 轮：检测类别。留空 = 沿用权重默认；显式填写由后端
      // 按权重支持集校验（不支持的类别会被拒绝，不会静默保留）。
      h('div', null,
        h('span.label', { text: t('setup.detectorClassesLabel') }),
        h('div.input', { class: 'mono' }, h('input', {
          type: 'text',
          value: detectorClasses,
          placeholder: t('setup.detectorClassesPlaceholder'),
          'data-testid': 'setup-detector-classes',
          spellcheck: 'false',
          autocomplete: 'off',
          disabled: monitorOnly,
          oninput: (event) => {
            detectorClasses = event.target.value;
          },
        })),
        h('div.hint', null, h('span', {
          text: t('setup.detectorClassesHint'),
        }))),
      // L2 能力边界：非人物对象能进 L3 材料，但关系不分析。
      h('div.hint', null, icon('info', 'sm'),
        h('span', { text: t('setup.l2ScopeNotice') })),
      h('label.setup-check', null,
        h('input', {
          type: 'checkbox',
          checked: monitorOnly,
          'data-testid': 'setup-monitor-only',
          onchange: (event) => {
            monitorOnly = event.target.checked;
            if (monitorOnly) detectorModel = '';
            // 第 38 轮：取消预览时优先回到相机原有模型，其次随包默认。
            else if (((info && info.prefill) || {}).detector_model)
              detectorModel = info.prefill.detector_model;
            else if (info.default_model) detectorModel = info.default_model;
            render();
          },
        }),
        h('span', { text: t('setup.monitorOnly') })),
      h('div.hint', null, h('span', { text: t('setup.monitorOnlyHint') }))));
}

function testPanel() {
  const wrap = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '10px' } });
  wrap.appendChild(h('span.label', { style: { margin: '0' },
    text: t('devicesAdd.testTitle') }));
  if (testing) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'setup-test-progress' },
      icon('loader-circle', 'sm spin'),
      h('span', { text: t('setup.testAuto') })));
    wrap.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'setup-test-cancel',
      onclick: () => cancelTest(),
    }, t('devicesAdd.testCancel')));
    return wrap;
  }
  if (!testResult) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'setup-test-idle' },
      icon('scan-eye'),
      h('span.t', { text: t('setup.testTitle') }),
      h('span', { text: t('setup.testIntro') })));
    wrap.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'setup-test-start',
      onclick: () => runTest(),
    }, t('devicesAdd.testStart')));
    return wrap;
  }
  if (testResult.cancelled) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'setup-test-cancelled' },
      icon('circle-pause'),
      h('span.t', { text: t('devicesAdd.testCancelled') }),
      h('span', { text: t('devicesAdd.testCancelledHint') })));
    wrap.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'setup-test-retest',
      onclick: () => runTest(),
    }, icon('refresh-cw', 'sm'), t('devicesAdd.testRetest')));
    return wrap;
  }
  if (testResult.ok && testResult.screenshot) {
    const feed = h('div.feed');
    feed.appendChild(h('img', {
      src: `data:image/jpeg;base64,${testResult.screenshot}`,
      alt: '',
      'data-testid': 'setup-test-shot',
      style: { position: 'absolute', inset: '0', width: '100%',
        height: '100%', objectFit: 'cover' },
    }));
    feed.appendChild(h('div.ov.top', null, h('span.ts', {
      text: t('devicesAdd.shot', {
        time: clockSeconds(testResult.captured_at || Date.now() / 1000),
      }),
    })));
    wrap.appendChild(feed);
  } else if (!testResult.ok) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'setup-test-fail' },
      icon('circle-x'),
      h('span.t', { text: t('devicesAdd.testFail') })));
  } else {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'setup-test-no-shot' },
      icon('video-off'),
      h('span', { text: t('devicesAdd.shotMissing') })));
  }
  if (testResult.ok) {
    wrap.appendChild(h('div.ok-banner', { 'data-testid': 'setup-test-ok' },
      icon('circle-check', 'sm'),
      testResult.width && testResult.height
        ? t('devicesAdd.testOk', { w: testResult.width, h: testResult.height })
        : t('devicesAdd.testOkNoResolution')));
  } else {
    const reasons = (testResult.reasons || []).map((reason) => {
      const key = {
        unreachable: 'reasonUnreachable', auth: 'reasonAuth',
        encoding: 'reasonEncoding', timeout: 'reasonTimeout',
        unsupported: 'reasonUnsupported', file_missing: 'reasonUnreachable',
      }[reason] || 'reasonUnreachable';
      return h('li', { text: t(`devicesAdd.${key}`) });
    });
    wrap.appendChild(h('div.bad-banner', { 'data-testid': 'setup-test-bad' },
      icon('circle-x', 'sm'), h('div', null,
        h('div', { text: t('devicesAdd.testFail') }),
        h('ul', null, ...reasons))));
  }
  wrap.appendChild(h('div.row', null,
    h('button.btn.sm', {
      type: 'button', 'data-testid': 'setup-test-retest',
      onclick: () => runTest(),
    }, icon('refresh-cw', 'sm'), t('devicesAdd.testRetest')),
  h('span.faint', { style: { fontSize: '12px' },
    text: t('devicesAdd.testDuration', {
      n: ((testResult.elapsed_ms || 0) / 1000).toFixed(1),
    }) })));
  return wrap;
}

async function runTest() {
  const value = String(sourceValue || '').trim();
  if (!value) {
    toast(t('setup.needSource'), { tone: 'warn' });
    return;
  }
  testSeq += 1;
  const seq = testSeq;
  if (testController) {
    try { testController.abort(); } catch (error) { /* 忽略 */ }
  }
  testController = new AbortController();
  testing = true;
  testResult = null;
  render();
  try {
    const result = await api.setupTest(
      { source_kind: sourceKind, source: value },
      { signal: testController.signal });
    if (seq !== testSeq) return;
    testResult = result;
  } catch (error) {
    if (seq !== testSeq) return;
    if (error && error.name === 'AbortError') {
      testResult = { ok: false, cancelled: true, reasons: [] };
    } else {
      testResult = { ok: false, reasons: ['unreachable'] };
    }
  }
  if (seq !== testSeq) return;
  testing = false;
  testController = null;
  render();
}

function cancelTest() {
  testSeq += 1;
  if (testController) {
    try { testController.abort(); } catch (error) { /* 忽略 */ }
  }
  testController = null;
  testing = false;
  testResult = { ok: false, cancelled: true, reasons: [] };
  render();
}

function maskSource(value) {
  return String(value || '').replace(/\/\/([^/@]+)@/, '//***@');
}

function understandingCard(mode, iconName, titleKey, hintKey, extra) {
  const on = understanding === mode;
  const select = () => {
    understanding = mode;
    if (mode === 'cloud' && !cloudBase && presetList().length) {
      applyPreset(presetList()[0].id);
    }
    render();
  };
  return h('div.opt', {
    class: on ? 'on' : null,
    role: 'radio',
    tabindex: '0',
    'aria-checked': on ? 'true' : 'false',
    'data-testid': `setup-understanding-${mode}`,
    onclick: select,
    onkeydown: (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      select();
    },
  }, h('span.radio', { class: on ? 'on' : null }),
  h('div', { style: { flex: '1', minWidth: '0' } },
    h('div.t', null, icon(iconName, 'sm'), t(`setup.${titleKey}`)),
    h('div.d', { text: t(`setup.${hintKey}`) }),
    extra || null));
}

function localFields() {
  return h('div', { style: { marginTop: '12px' },
    onclick: (event) => event.stopPropagation() },
  h('span.label', { text: t('setup.localPathLabel') }),
  h('div.input', { class: 'mono' }, h('input', {
    type: 'text', value: localPath,
    placeholder: t('setup.localPathPlaceholder'),
    'data-testid': 'setup-local-path', spellcheck: 'false',
    oninput: (event) => { localPath = event.target.value; paintFooter(); },
  })),
  h('div.hint', null, icon('info', 'sm'),
    h('span', { text: t('setup.localPathHint') })));
}

function cloudFields() {
  const presets = presetList();
  const select = h('select', {
    'data-testid': 'setup-cloud-provider',
    onchange: (event) => {
      applyPreset(event.target.value);
      render();
    },
  }, ...presets.map((preset) => h('option', {
    value: preset.id, text: preset.label,
    selected: preset.id === cloudProvider,
  })));
  if (!cloudProvider && presets.length) select.value = presets[0].id;
  const field = (label, testid, value, oninput, options = {}) => h('div', null,
    h('span.label', { text: label }),
    h('div.input', { class: options.mono ? 'mono' : null },
      h('input', {
        type: options.password ? 'password' : 'text',
        value,
        placeholder: options.placeholder || '',
        'data-testid': testid,
        autocomplete: 'off',
        spellcheck: 'false',
        oninput,
      })));
  const keyNote = (info && info.prefill && info.prefill.key_saved)
    ? h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: t('setup.cloudKeySaved') })
    : h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: t('setup.cloudKeyNote') });
  return h('div', { style: { marginTop: '12px' },
    onclick: (event) => event.stopPropagation() },
  h('div.fields', null,
    h('div', null, h('span.label', { text: t('setup.cloudProvider') }),
      h('div.input', null, select)),
    field(t('setup.cloudModel'), 'setup-cloud-model', cloudModel,
      (event) => { cloudModel = event.target.value; paintFooter(); })),
  h('div.fields', null,
    field(t('setup.cloudBaseUrl'), 'setup-cloud-base', cloudBase,
      (event) => { cloudBase = event.target.value; paintFooter(); },
      { mono: true, placeholder: 'https://' }),
    h('div', null, h('span.label', { text: t('setup.cloudKey') }),
      h('div.input', null, h('input', {
        type: 'password', value: cloudKey,
        placeholder: t('setup.cloudKeyPlaceholder'),
        'data-testid': 'setup-cloud-key', autocomplete: 'off',
        oninput: (event) => { cloudKey = event.target.value; paintFooter(); },
      })),
      keyNote)),
  (presetOf(cloudProvider) || {}).vision === 'unverified'
    ? h('div.hint', { style: { marginTop: '8px' } },
      icon('triangle-alert', 'sm'),
      h('span', { text: t('setup.cloudUnverified') }))
    : null,
  h('div.faint', { style: { fontSize: '12px', marginTop: '8px' },
    text: t('setup.cloudNote', {
      date: (info && info.preset_verified_at) || t('common.dash'),
    }) }),
  h('details.fold', { style: { marginTop: '10px' } },
    h('summary', null, icon('chevron-right', 'sm chev'),
      h('span', { style: { fontWeight: '600' },
        text: t('setup.cloudAdvanced') })),
    h('div.body', null,
      field(t('setup.cloudFallback'), 'setup-cloud-fallback', cloudFallback,
        (event) => { cloudFallback = event.target.value; paintFooter(); },
        { mono: true }),
      h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
        text: t('setup.cloudFallbackHint') }),
      h('div.fields', null,
        field(t('setup.cloudMaxHour'), 'setup-cloud-max-hour', cloudMaxHour,
          (event) => { cloudMaxHour = event.target.value; paintFooter(); }),
        field(t('setup.cloudMaxDay'), 'setup-cloud-max-day', cloudMaxDay,
          (event) => { cloudMaxDay = event.target.value; paintFooter(); })))),
  h('label.setup-check', null,
    h('input', {
      type: 'checkbox', checked: cloudVision,
      'data-testid': 'setup-cloud-vision',
      onchange: (event) => { cloudVision = event.target.checked; paintFooter(); },
    }),
    h('span', { text: t('setup.cloudVision') })),
  h('label.setup-check', null,
    h('input', {
      type: 'checkbox', checked: cloudConsent,
      'data-testid': 'setup-cloud-consent',
      onchange: (event) => { cloudConsent = event.target.checked; paintFooter(); },
    }),
    h('span', { text: t('setup.cloudConsent') })));
}

function understandingPane() {
  return h('div', { 'data-testid': 'setup-step-body-understanding' },
    h('h3', { style: { fontSize: '16px', fontWeight: '600' },
      text: t('setup.understandingTitle') }),
    h('div.muted', { style: { fontSize: '13px', margin: '4px 0 12px' },
      text: t('setup.understandingIntro') }),
    h('div', { style: { display: 'flex', flexDirection: 'column',
      gap: '10px' } },
    understandingCard('local', 'monitor', 'optionLocal', 'optionLocalHint',
      understanding === 'local' ? localFields() : null),
    understandingCard('cloud', 'cloud', 'optionCloud', 'optionCloudHint',
      understanding === 'cloud' ? cloudFields() : null),
    understandingCard('off', 'circle-pause', 'optionOff', 'optionOffHint')));
}

function understoodLabel() {
  if (understanding === 'local') return t('setup.optionLocal');
  if (understanding === 'cloud') return t('setup.optionCloud');
  return t('setup.optionOff');
}

function recordBlock() {
  const unavailable = !info || info.ffmpeg_available === false;
  const block = h('div', { style: { marginTop: '16px' } },
    h('div.field-row', null,
      h('span.label', { style: { margin: '0' }, text: t('setup.recordLabel') }),
      h('button.switch', {
        type: 'button',
        class: recordValue ? 'on' : null,
        role: 'switch',
        disabled: unavailable,
        'aria-checked': recordValue ? 'true' : 'false',
        'data-testid': 'setup-record',
        onclick: (event) => {
          recordValue = !recordValue;
          event.currentTarget.classList.toggle('on', recordValue);
          event.currentTarget.setAttribute('aria-checked',
            recordValue ? 'true' : 'false');
          render();
        },
      })),
    unavailable
      ? helpRow('triangle-alert', t('setup.recordUnavailable'))
      : helpRow('info', t('setup.recordHint')));
  if (recordValue) {
    block.appendChild(h('div', { style: { marginTop: '12px' } },
      h('span.label', { text: t('setup.retentionLabel') }),
      h('div.input', { style: { width: '160px' } }, h('input', {
        type: 'number', min: '0', max: '3650',
        value: String(retentionDays),
        'data-testid': 'setup-retention',
        oninput: (event) => {
          const value = Number(event.target.value);
          retentionDays = Number.isFinite(value) ? value : 0;
          paintFooter();
        },
      })),
      h('div.hint', null, icon('info', 'sm'),
        h('span', { text: t('setup.retentionHint') }))));
  }
  return block;
}

function summaryRow(label, value) {
  return h('div.row', null,
    h('span.k', { text: label }),
    h('span.v', { text: value }));
}

function savePane() {
  const source = `${t(`devicesAdd.${sourceKind === 'camera' ? 'sourceLocal'
    : sourceKind === 'file' ? 'sourceFile' : 'sourceNetwork'}`)} · ${maskSource(sourceValue)}`;
  const recording = recordValue
    ? t('setup.summaryRecordingOn', { n: retentionDays })
    : t('setup.summaryRecordingOff');
  return h('div', { 'data-testid': 'setup-step-body-save' },
    h('h3', { style: { fontSize: '16px', fontWeight: '600' },
      text: t('setup.saveTitle') }),
    h('div.muted', { style: { fontSize: '13px', margin: '4px 0 12px' },
      text: t('setup.saveIntro') }),
    h('div.setup-summary', { 'data-testid': 'setup-summary' },
      summaryRow(t('setup.summaryName'), nameValue.trim() || t('setup.unnamed')),
      summaryRow(t('setup.summarySource'), source),
      summaryRow(t('setup.summaryUnderstanding'), understoodLabel()),
      summaryRow(t('setup.summaryRecording'), recording)),
    saveError ? h('div.bad-banner', { style: { marginTop: '14px' },
      'data-testid': 'setup-save-error' },
    icon('circle-x', 'sm'), h('div', { text: saveError })) : null,
    recordBlock());
}

function savedPane() {
  const url = info && info.next_url;
  return h('div', { 'data-testid': 'setup-saved',
    style: { display: 'flex', flexDirection: 'column', alignItems: 'center',
      gap: '10px', padding: '36px 0' } },
  h('div', {
    style: { width: '48px', height: '48px', borderRadius: '50%',
      background: 'var(--ok-soft)', display: 'grid', placeItems: 'center',
      color: 'var(--ok)' },
  }, icon('check-check', 'lg')),
  h('div', { style: { fontWeight: '600', fontSize: '16px' },
    text: t('setup.savedTitle') }),
  h('div.faint', {
    text: !url ? t('setup.savedClose')
      : handoffTimedOut ? t('setup.savedWaiting') : t('setup.savedHint'),
  }),
  // 第 47 轮：保存成功不等于检测已就绪。逐相机说明当前处于哪一态，
  // 未验证/不可用时给明确原因，避免用户以为“已保存=会告警”。
  detectorReadiness.length
    ? h('div', { 'data-testid': 'setup-detector-readiness',
      style: { width: '100%', maxWidth: '560px', display: 'flex',
        flexDirection: 'column', gap: '6px', marginTop: '6px' } },
      ...detectorReadiness.map((row) => h('div', {
        'data-testid': 'setup-detector-readiness-row',
        'data-state': row.state || 'unknown',
        style: { fontSize: '12px', lineHeight: '1.5',
          color: row.ready ? 'var(--ok)' : 'var(--danger)' },
      }, [
        h('span', { style: { fontWeight: '600' },
          text: (row.camera || '') + '：' }),
        h('span', { text: row.message || '' }),
        row.ready && row.scope && row.scope !== row.message
          ? h('div.faint', { text: row.scope }) : null,
      ])))
    : null,
  url && !handoffTimedOut
    ? h('div.test-empty', null, icon('loader-circle', 'sm spin'),
      h('span', { text: t('setup.savedHint') })) : null,
  url && handoffTimedOut
    ? h('button.btn.primary', {
      type: 'button', 'data-testid': 'setup-enter-now',
      // 第 38 轮：手动进入也必须点击时重查 /api/setup/handoff，
      // 只在本次实例 ready=true 时用返回的地址导航（旧实现用缓存
      // 的 info.next_url，候选端口被占用时会带用户进占用方）。
      onclick: () => enterMainNow(),
    }, icon('arrow-right', 'sm'), t('setup.enterNow'))
    : null,
  handoffManualError ? h('div.faint', {
    style: { color: 'var(--danger)' },
    text: handoffManualError }) : null);
}

function bodyFor() {
  if (saved) return savedPane();
  if (loadError) {
    return emptyState({
      icon: 'circle-alert',
      title: t('error.unreadable'),
      detail: t('error.unreadableHint'),
      action: { label: t('common.retry'), onClick: () => ctxRef.refresh() },
      testid: 'setup-error',
    });
  }
  if (step === 1) {
    return h('div', { 'data-testid': 'setup-step-body-source' },
      h('span.label', { text: t('setup.sourceTitle') }),
      sourceCards(),
      h('div.hint', null, icon('info', 'sm'),
        h('span', { text: t('setup.sourceHint') })));
  }
  if (step === 2) {
    return h('div.wizard', { 'data-testid': 'setup-step-body-connection' },
      h('div.col', null, nameField(), addressField(), advancedBox()),
      testPanel());
  }
  if (step === 3) {
    return h('div.wizard', { 'data-testid': 'setup-step-body-test' },
      h('div.col', null,
        h('span.label', { text: t('setup.testTitle') }),
        h('div.muted', { style: { fontSize: '13px' },
          text: t('setup.testIntro') }),
        h('div.setup-summary', null,
          summaryRow(t('setup.summaryName'),
            nameValue.trim() || t('setup.unnamed')),
          summaryRow(t('setup.summarySource'),
            `${sourceLabel()} · ${maskSource(sourceValue)}`))),
      testPanel());
  }
  if (step === 4) return understandingPane();
  return savePane();
}

function canLeaveStep() {
  if (step === 1) return true;
  if (step === 2) {
    return Boolean(String(nameValue || '').trim()
      && String(sourceValue || '').trim());
  }
  if (step === 3) return Boolean(testResult && testResult.ok);
  if (step === 4) {
    if (understanding === 'off') return true;
    if (understanding === 'local') return Boolean(localPath.trim());
    const hasKey = Boolean(cloudKey.trim())
      || Boolean(info && info.prefill && info.prefill.key_saved);
    return Boolean(cloudBase.trim().startsWith('https://')
      && cloudModel.trim() && hasKey && cloudVision && cloudConsent);
  }
  return true;
}

function saveDisabled() {
  return saving || !canLeaveStep();
}

function paintFooter() {
  const foot = document.getElementById('setup-foot');
  if (!foot) return;
  foot.replaceChildren();
  if (saved) {
    foot.appendChild(h('span.spacer'));
    if (info && info.next_url && handoffTimedOut) {
      foot.appendChild(h('button.btn.primary', {
        type: 'button', 'data-testid': 'setup-enter-now-foot',
        // 第 38 轮：与保存页同一入口逻辑，点击时重查。
        onclick: () => enterMainNow(),
      }, t('setup.enterNow')));
    }
    return;
  }
  foot.appendChild(h('span.faint', { style: { fontSize: '12px' },
    text: t('setup.stepOf', { i: step, n: STEP_KEYS.length }) }));
  foot.appendChild(h('span.spacer'));
  if (step > 1) {
    foot.appendChild(h('button.btn', {
      type: 'button', 'data-testid': 'setup-back',
      disabled: saving,
      onclick: () => { step -= 1; render(); },
    }, t('setup.back')));
  }
  if (step < STEP_KEYS.length) {
    foot.appendChild(h('button.btn.primary', {
      type: 'button', 'data-testid': 'setup-next',
      disabled: !canLeaveStep(),
      onclick: () => next(),
    }, step === 2 ? t('devicesAdd.nextTest') : t('common.next')));
  } else {
    foot.appendChild(h('button.btn.primary', {
      type: 'button', 'data-testid': 'setup-save',
      disabled: saveDisabled(),
      onclick: () => save(),
    }, saving ? t('setup.saving') : t('setup.save')));
  }
}

function next() {
  if (!canLeaveStep()) {
    if (step === 2) {
      toast(String(nameValue || '').trim() ? t('setup.needSource')
        : t('setup.needName'), { tone: 'warn' });
    } else if (step === 3) toast(t('setup.needTest'), { tone: 'warn' });
    else if (step === 4 && understanding === 'local') {
      toast(t('setup.needLocalPath'), { tone: 'warn' });
    } else if (step === 4) toast(t('setup.needCloud'), { tone: 'warn' });
    return;
  }
  if (step === 2) {
    step = 3;
    render();
    runTest();
    return;
  }
  step = Math.min(STEP_KEYS.length, step + 1);
  render();
}

function l3Payload() {
  if (understanding === 'off') return { enabled: false };
  if (understanding === 'local') {
    return { enabled: true, provider: 'local', model_path: localPath.trim() };
  }
  const payload = {
    enabled: true,
    provider: 'cloud',
    base_url: cloudBase.trim(),
    model: cloudModel.trim(),
    vision_capable: cloudVision,
    image_upload_consent: cloudConsent,
  };
  if (cloudKey.trim()) payload.api_key = cloudKey.trim();
  if (cloudFallback.trim()) payload.model_path = cloudFallback.trim();
  if (cloudMaxHour.trim()) {
    payload.cloud_max_calls_per_hour = cloudMaxHour.trim();
  }
  if (cloudMaxDay.trim()) {
    payload.cloud_max_calls_per_day = cloudMaxDay.trim();
  }
  return payload;
}

function savePayload() {
  const model = monitorOnly ? '' : String(detectorModel || '').trim();
  // 第 46 轮：类别按逗号/顿号/空白切分；空值不提交，让后端沿用默认。
  const classList = monitorOnly ? [] : String(detectorClasses || '')
    .split(/[,，、\s]+/).map((s) => s.trim()).filter(Boolean);
  const payload = {
    name: String(nameValue || '').trim(),
    source_kind: sourceKind,
    source: String(sourceValue || '').trim(),
    detector_model: model,
    ...(classList.length ? { detector_classes: classList } : {}),
    monitor_only: !model,
    record_enabled: recordValue,
    venue_record_enabled: venueRecordValue,
    record_retention_days: Math.max(0, Math.min(3650,
      Number(retentionDays) || 0)),
    l3: l3Payload(),
  };
  const prefill = (info && info.prefill) || {};
  if (prefill.camera_id) payload.camera_id = prefill.camera_id;
  return payload;
}

async function save() {
  if (saving) return;
  saving = true;
  saveError = '';
  render();
  try {
    const savedResult = await api.setupSave(savePayload());
    detectorReadiness = (savedResult && savedResult.detector) || [];
    saved = true;
    saving = false;
    render();
    startHandoff();
  } catch (error) {
    saving = false;
    const status = error && error.status;
    if (status === 403) saveError = t('setup.errorSession');
    else if (status === 409) saveError = t('setup.errorExists');
    else if (error && error.message && !/^HTTP \d+$/.test(error.message)) {
      saveError = error.message;
    } else saveError = t('setup.errorGeneric');
    render();
  }
}

// 第 38/39 轮：手动「立即进入」的唯一实现——两个按钮共用。
//
// 第 39 轮要点：查询必须有时限。此前直接 await 无超时的请求，
// 临时服务挂起时按钮点了没反应、也不显示失败，用户只能干等。
async function enterMainNow() {
  if (handoffManualBusy) return;
  handoffManualBusy = true;
  handoffManualError = '';
  render();
  try {
    const state = await api.setupHandoff(MANUAL_QUERY_TIMEOUT_MS);
    if (state && state.ready === true && state.url) {
      window.location.replace(state.url);
      return;
    }
    if (state && state.expired === true) {
      handoffManualError = t('setup.handoffExpired');
    } else {
      handoffManualError = t('setup.notReadyYet');
    }
  } catch (error) {
    handoffManualError = error && error.timeout
      ? t('setup.handoffQueryTimeout')
      : t('setup.handoffQueryFailed');
  } finally {
    handoffManualBusy = false;
    render();   // 允许用户再次点击重试
  }
}

function startHandoff() {
  const url = info && info.next_url;
  if (!url) return;
  clearHandoffTimer();
  // 第 39 轮：等待期限用**独立计时器**，不依赖某次请求何时返回。
  // 此前只有 await 返回后才比较 60 秒，请求挂起时页面永远停在等待。
  handoffSeq += 1;
  const mySeq = handoffSeq;
  handoffDeadline = setTimeout(() => {
    handoffDeadline = null;
    if (mySeq !== handoffSeq) return;   // 已被手动入口接管
    handoffTimedOut = true;
    render();
  }, HANDOFF_TIMEOUT_MS);
  const tick = async () => {
    handoffTimer = null;
    if (mySeq !== handoffSeq || handoffTimedOut) return;
    try {
      // 每次查询都设上限：挂起请求不会拖住 tick 链条。
      const state = await api.setupHandoff(AUTO_QUERY_TIMEOUT_MS);
      // 迟到结果：已进入手动状态则忽略，绝不再自动跳转。
      if (mySeq !== handoffSeq || handoffTimedOut) return;
      if (state && state.ready && state.url) {
        window.location.replace(state.url);
        return;
      }
    } catch (error) { /* 临时服务可能已关闭；到期后给手动入口 */ }
    if (mySeq !== handoffSeq || handoffTimedOut) return;
    handoffTimer = setTimeout(tick, 500);
  };
  handoffTimer = setTimeout(tick, 300);
}

async function openFolder() {
  try {
    const result = await api.setupOpenFolder();
    if (result && result.ok) toast(t('setup.folderOpened'));
    else toast(t('setup.folderFailed'), { tone: 'warn' });
  } catch (error) {
    toast(t('setup.folderFailed'), { tone: 'warn' });
  }
}

function renderBanners() {
  const host = document.getElementById('setup-banners');
  if (!host || !info) return;
  host.replaceChildren();
  if (info.recovery) {
    host.appendChild(banner({
      tone: 'warn',
      icon: 'triangle-alert',
      message: t('setup.recoveryBody'),
      actions: info.config_dir_available ? [{
        label: t('setup.openFolder'),
        onClick: () => openFolder(),
        testid: 'setup-open-folder',
      }] : [],
      testid: 'setup-recovery',
    }));
  }
  if (info.ffmpeg_available === false) {
    host.appendChild(banner({
      tone: 'warn',
      icon: 'video-off',
      message: `${t('setup.ffmpegTitle')} ${t('setup.ffmpegBody')}`,
      testid: 'setup-ffmpeg',
    }));
  }
}

function render() {
  const steps = document.getElementById('setup-steps');
  if (steps) steps.replaceChildren(stepBar());
  const body = document.getElementById('setup-body');
  if (body) body.replaceChildren(bodyFor());
  renderBanners();
  paintFooter();
  const card = document.querySelector('[data-testid="setup"]');
  if (card) setReady(card, loadError && !info ? 'error' : 'ready');
}

export function modeInfo() {
  return info;
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  clearHandoffTimer();
  info = null;
  loadError = null;
  step = 1;
  testResult = null;
  testing = false;
  testController = null;
  testSeq = 0;
  saving = false;
  saveError = '';
  saved = false;
  handoffTimedOut = false;
  try {
    info = await api.setupMode();
  } catch (error) {
    info = null;
    loadError = error;
  }
  if (info) resetFromInfo();
  const card = h('div.setup-card', {
    'data-testid': 'setup',
    'data-ready': 'loading',
    'data-mode': 'setup',
  },
  h('div.setup-head', null,
    h('h2', {
      text: !info ? t('setup.title')
        : info.recovery ? t('setup.recoveryTitle')
          : info.reconfigure ? t('setup.reconfigureTitle') : t('setup.title'),
    }),
    h('div.sub', {
      text: info && info.reconfigure ? t('setup.reconfigureSubtitle')
        : t('setup.subtitle'),
    })),
  h('div.setup-banners', { id: 'setup-banners' }),
  h('div', { id: 'setup-steps' }),
  h('div.setup-body', { id: 'setup-body' }),
  h('div.setup-foot', { id: 'setup-foot' }));
  view.replaceChildren(h('div.setup-shell', null, card));
  render();
  return () => {
    clearHandoffTimer();
    if (testController) {
      try { testController.abort(); } catch (error) { /* 忽略 */ }
    }
  };
}

export default { mount, modeInfo };
