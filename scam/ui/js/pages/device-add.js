// pages/device-add.js —— 添加摄像头向导（4 步：来源 → 连接测试 → 命名 → 完成）。
//
// 纪律：测试通过前「下一步」不可用；测试结果如实分项（不可达/账号/编码/超时），
// 成功时用后端返回的实时截图（数据 URL），不落盘、不拼路径。

import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { toast } from '../components/toast.js';
import { openDialog } from '../components/dialog.js';
import { clockSeconds } from '../lib/format.js';
import * as devicesPage from './devices.js';

const STEP_LABELS = ['stepSource', 'stepTest', 'stepName', 'stepDone'];

let ctxRef = null;
let step = 1;
let sourceKind = 'rtsp';
let sourceValue = '';
let testResult = null;
let testing = false;
let testController = null;
let testSeq = 0;
let nameValue = '';
let recordValue = false;
let created = null;

function stepHeader() {
  const bar = h('div.steps');
  STEP_LABELS.forEach((labelKey, index) => {
    const number = index + 1;
    const state = number < step ? 'done' : number === step ? 'cur' : '';
    const circle = h('span.c', null,
      number < step ? icon('check', 'sm') : String(number));
    const stepNode = h('div.step', { class: state || null },
      circle, h('span', { text: t(`devicesAdd.${labelKey}`) }));
    if (index < STEP_LABELS.length - 1) {
      stepNode.appendChild(h('span.ln'));
    }
    bar.appendChild(stepNode);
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
      'data-testid': `source-${option.key}`,
      onclick: () => {
        sourceKind = option.key;
        if (sourceKind === 'camera' && !String(sourceValue).trim()) {
          sourceValue = '0';
        }
        testResult = null;
        render();
      },
    }, h('span.k', null, icon(option.icon, 'sm'),
      t(`devicesAdd.${option.label}`)),
    h('span.d', { text: t(`devicesAdd.${option.hint}`) })));
  }
  return wrap;
}

function streamAdvanced() {
  // 协议参数收在 <details> 里：默认折叠，基础配置不增负担。
  const detected = detectStreamProtocol(sourceValue);
  // 只有 RTMP/SRT 能监听；HLS/HTTP-FLV 是纯拉流。
  // 与后端一致：给纯拉流协议配监听会**明确报错**，不静默降级。
  const supportsListen = detected === 'rtmp' || detected === 'srt';
  const pullOnly = detected === 'hls' || detected === 'http-flv';
  const wrap = h('details.adv', { style: { marginTop: '10px' } },
    h('summary', { style: { cursor: 'pointer' },
      text: t('devicesAdd.protocolAdvanced') }));
  const body = h('div', { style: { paddingTop: '8px' } });
  body.appendChild(h('div.hint', null,
    h('span', { text: t('devicesAdd.protocolRoleHint') })));
  if (detected) {
    body.appendChild(h('div.hint', null, h('span.mono', {
      text: detected + (supportsListen ? ' · listen-capable' : ' · pull-only'),
    })));
  }
  if (pullOnly) {
    // 纯拉流协议：说明为什么不能配监听，避免用户以为配错了。
    body.appendChild(h('div.hint', { style: { color: 'var(--warn, #b8860b)' } },
      icon('info', 'sm'),
      h('span', { text: t('devicesAdd.protocolPullOnly') })));
  }
  wrap.appendChild(body);
  return wrap;
}

function detectStreamProtocol(value) {
  const text = String(value || '').trim().toLowerCase();
  if (!text.includes('://')) return null;
  if (text.startsWith('rtsp://') || text.startsWith('rtsps://')) return 'rtsp';
  if (text.startsWith('rtmp://') || text.startsWith('rtmps://')) return 'rtmp';
  if (text.startsWith('srt://')) return 'srt';
  if (text.startsWith('http://') || text.startsWith('https://')) {
    const path = text.split('?')[0];
    if (path.endsWith('.m3u8') || path.includes('m3u8')) return 'hls';
    if (path.endsWith('.flv')) return 'http-flv';
  }
  return null;
}
function addressField() {
  const wrap = h('div');
  if (sourceKind === 'rtsp') {
    wrap.appendChild(h('span.label', { text: t('devicesAdd.addressLabel') }));
    const input = h('input', {
      type: 'text', value: sourceValue,
      placeholder: t('devicesAdd.addressPlaceholder'),
      'data-testid': 'source-address', spellcheck: 'false',
      oninput: (event) => { sourceValue = event.target.value; paintFooter(); },
    });
    wrap.appendChild(h('div.input', null, h('span.mono', null, input)));
    // 协议说明放行内提示（基础配置保持简洁）；角色等参数收进高级选项。
    wrap.appendChild(h('div.hint', { style: { marginTop: '8px' } },
      icon('lock', 'sm'), h('span', { text: t('devicesAdd.addressPrivacy') })));
    wrap.appendChild(h('div.hint', { style: { marginTop: '4px' } },
      icon('info', 'sm'), h('span', { text: t('devicesAdd.protocolHint') })));
    wrap.appendChild(streamAdvanced());
  } else if (sourceKind === 'file') {
    wrap.appendChild(h('span.label', { text: t('devicesAdd.fileLabel') }));
    const input = h('input', {
      type: 'text', value: sourceValue,
      placeholder: t('devicesAdd.filePlaceholder'),
      'data-testid': 'source-address',
      oninput: (event) => { sourceValue = event.target.value; paintFooter(); },
    });
    wrap.appendChild(h('div.input', null, h('span.mono', null, input)));
  } else {
    if (!String(sourceValue).trim()) sourceValue = '0';
    wrap.appendChild(h('span.label', { text: t('devicesAdd.localLabel') }));
    const input = h('input', {
      type: 'text', value: sourceValue,
      placeholder: t('devicesAdd.localPlaceholder'),
      'data-testid': 'source-address',
      oninput: (event) => { sourceValue = event.target.value; paintFooter(); },
    });
    wrap.appendChild(h('div.input', null, input));
    wrap.appendChild(h('div.row', { style: { marginTop: '8px', gap: '8px' } },
      ...[
        ['0', t('setup.localQuick0')],
        ['1', t('setup.localQuick1')],
      ].map(([idx, label]) => h('button.chip', {
        type: 'button',
        class: String(sourceValue).trim() === idx ? 'on' : null,
        onclick: () => { sourceValue = idx; render(); },
      }, label))));
    wrap.appendChild(h('div.hint', { style: { marginTop: '8px' } },
      icon('info', 'sm'), h('span', { text: t('devicesAdd.localHint') })));
  }
  return wrap;
}

function testPanel() {
  const wrap = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '10px' } });
  wrap.appendChild(h('span.label', { style: { margin: '0' },
    text: t('devicesAdd.testTitle') }));
  if (testing) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'test-progress' },
      icon('loader-circle', 'sm spin'),
      h('span', { text: t('devicesAdd.testing') })));
    // 等 15 秒也可能连错地址；给一个能停下来的出口，而不是只能等超时。
    wrap.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'test-cancel',
      onclick: () => cancelTest(),
    }, t('devicesAdd.testCancel')));
    return wrap;
  }
  if (!testResult) {
    // 纯空占位：不画示例画面，也不把提示文字压在假图上。
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'test-idle' },
      icon('scan-eye'),
      h('span.t', { text: t('devicesAdd.testIdleTitle') }),
      h('span', { text: t('devicesAdd.testIdle') })));
    wrap.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'test-start',
      onclick: () => runTest(),
    }, t('devicesAdd.testStart')));
    return wrap;
  }
  if (testResult && testResult.cancelled) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'test-cancelled' },
      icon('circle-pause'),
      h('span.t', { text: t('devicesAdd.testCancelled') }),
      h('span', { text: t('devicesAdd.testCancelledHint') })));
    wrap.appendChild(h('div.row', null,
      h('button.btn.sm', {
        type: 'button', 'data-testid': 'test-retest',
        onclick: () => runTest(),
      }, icon('refresh-cw', 'sm'), t('devicesAdd.testRetest'))));
    return wrap;
  }
  if (testResult.ok && testResult.screenshot) {
    const feed = h('div.feed');
    feed.appendChild(h('img', {
      src: `data:image/jpeg;base64,${testResult.screenshot}`,
      alt: '', style: { position: 'absolute', inset: '0', width: '100%',
        height: '100%', objectFit: 'cover' },
    }));
    feed.appendChild(h('div.ov.top', null, h('span.ts', {
      text: t('devicesAdd.shot', {
        time: clockSeconds(testResult.captured_at || Date.now() / 1000),
      }),
    })));
    wrap.appendChild(feed);
  } else if (!testResult.ok) {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'test-fail-placeholder' },
      icon('circle-x'),
      h('span.t', { text: t('devicesAdd.testFail') })));
  } else {
    wrap.appendChild(h('div.test-empty', { 'data-testid': 'test-no-shot' },
      icon('video-off'),
      h('span', { text: t('devicesAdd.shotMissing') })));
  }
  if (testResult.ok) {
    wrap.appendChild(h('div.ok-banner', { 'data-testid': 'test-ok' },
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
    const bad = h('div.bad-banner', { 'data-testid': 'test-fail' },
      icon('circle-x', 'sm'), h('div', null,
        h('div', { text: t('devicesAdd.testFail') }),
        h('ul', null, ...reasons)));
    wrap.appendChild(bad);
  }
  wrap.appendChild(h('div.row', null,
    h('button.btn.sm', {
      type: 'button', 'data-testid': 'test-retest',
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
    toast(t('devicesAdd.needAddress'), { tone: 'warn' });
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
    const result = await api.testCamera(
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

function namePanel() {
  const wrap = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '12px' } });
  wrap.appendChild(h('div', null,
    h('span.label', { text: t('devicesAdd.nameLabel') }),
    h('div.input', null, h('input', {
      type: 'text', value: nameValue,
      placeholder: t('devicesAdd.namePlaceholder'),
      'data-testid': 'camera-name', maxlength: '64',
      oninput: (event) => { nameValue = event.target.value; paintFooter(); },
    })),
    h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: t('devicesAdd.nameHint') })));
  wrap.appendChild(h('div.field-row', null,
    h('span.label', { style: { margin: '0' }, text: t('devicesAdd.recordLabel') }),
    h('button.switch', {
      type: 'button', class: recordValue ? 'on' : null, role: 'switch',
      'aria-checked': recordValue ? 'true' : 'false',
      'data-testid': 'camera-record',
      onclick: (event) => {
        recordValue = !recordValue;
        event.currentTarget.classList.toggle('on', recordValue);
        event.currentTarget.setAttribute('aria-checked',
          recordValue ? 'true' : 'false');
      },
    })));
  wrap.appendChild(h('div.hint', null, icon('info', 'sm'),
    h('span', { text: t('devicesAdd.recordHint') })));
  return wrap;
}

function donePanel() {
  return h('div', { style: { display: 'flex', flexDirection: 'column',
    alignItems: 'center', gap: '8px', padding: '20px 0' } },
  h('div', { style: { width: '44px', height: '44px', borderRadius: '50%',
    background: 'var(--ok-soft)', display: 'grid', placeItems: 'center',
    color: 'var(--ok)' } }, icon('check-check', 'lg')),
  h('div', { style: { fontWeight: '600' }, text: t('devicesAdd.doneTitle') }),
  h('div.faint', { style: { fontSize: '12px' },
    text: t('devicesAdd.doneHint', { name: nameValue || '—' }) }),
  created && created.camera && created.camera.restart_required === true
    ? h('div.hint', { 'data-testid': 'device-add-restart-hint' }, icon('info', 'sm'),
      h('span', { text: t('settings.restartRequired') }))
    : null);
}

let dialogRef = null;

function render() {
  const steps = document.getElementById('wizard-steps');
  if (steps) steps.replaceChildren(stepHeader());
  const host = document.getElementById('wizard-body');
  if (!host) return;
  host.replaceChildren();
  if (step === 1) {
    const col = h('div.col');
    col.appendChild(h('div', null,
      h('span.label', { text: t('devicesAdd.sourceLabel') }), sourceCards()));
    col.appendChild(addressField());
    col.appendChild(h('div.hint', null, icon('info', 'sm'),
      h('span', { text: t('devicesAdd.testHint') })));
    host.appendChild(h('div.wizard', null, col, testPanel()));
  } else if (step === 2) {
    const col = h('div.col');
    col.appendChild(h('div', null,
      h('span.label', { text: t('devicesAdd.sourceLabel') }), sourceCards()));
    col.appendChild(addressField());
    host.appendChild(h('div.wizard', null, col, testPanel()));
  } else if (step === 3) {
    host.appendChild(h('div.wizard', null, namePanel(), testPanel()));
  } else {
    host.appendChild(h('div.wizard', null, donePanel(), testPanel()));
  }
  paintFooter();
}

function paintFooter() {
  const footer = document.getElementById('wizard-footer');
  if (!footer) return;
  footer.replaceChildren();
  footer.appendChild(h('span.faint', { style: { fontSize: '12px' },
    text: t('devicesAdd.stepOf', { i: step, n: 4 }) }));
  footer.appendChild(h('span.spacer'));
  if (step > 1) {
    footer.appendChild(h('button.btn', {
      type: 'button', 'data-testid': 'wizard-back',
      onclick: () => { step -= 1; render(); },
    }, t('common.back')));
  }
  if (step < 4) {
    // 规格：连接测试通过前「下一步」不可用。第 1 步允许填完地址后开始测试，
    // 第 2 步必须等测试通过才能继续。
    const canNext = step === 1
      ? Boolean(String(sourceValue || '').trim())
      : step === 2 ? Boolean(testResult && testResult.ok)
        : step === 3 ? Boolean(String(nameValue || '').trim()) : true;
    const label = step === 1 ? t('devicesAdd.nextTest')
      : step === 2 ? t('devicesAdd.nextName') : t('common.next');
    footer.appendChild(h('button.btn.primary', {
      type: 'button',
      'data-testid': 'wizard-next',
      disabled: !canNext,
      onclick: () => next(),
    }, label));
  } else {
    footer.appendChild(h('button.btn.primary', {
      type: 'button', 'data-testid': 'wizard-done',
      onclick: () => {
        const route = ctxRef.route;
        if (dialogRef) dialogRef.close();
        ctxRef.navigate('#/devices');
      },
    }, t('devicesAdd.doneAction')));
  }
}

async function next() {
  if (step === 1) {
    if (!String(sourceValue || '').trim()) {
      toast(t('devicesAdd.needAddress'), { tone: 'warn' });
      return;
    }
    step = 2;
    render();
    await runTest();
    return;
  }
  if (step === 2) {
    if (!testResult || !testResult.ok) {
      toast(t('devicesAdd.needTest'), { tone: 'warn' });
      return;
    }
    step = 3;
    render();
    return;
  }
  if (step === 3) {
    if (!nameValue.trim()) {
      toast(t('devicesAdd.needName'), { tone: 'warn' });
      return;
    }
    try {
      const result = await api.createCamera({
        name: nameValue.trim(),
        source_kind: sourceKind,
        source: String(sourceValue || '').trim(),
        record_enabled: recordValue,
      });
      created = result;
      step = 4;
      render();
    } catch (error) {
      toast(error && error.message ? error.message : t('devicesAdd.saveFail'),
        { tone: 'danger' });
    }
  }
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  step = 1;
  testResult = null;
  created = null;
  sourceKind = 'rtsp';
  sourceValue = '';
  nameValue = '';
  recordValue = false;
  testing = false;
  testController = null;
  testSeq = 0;
  if (ctx.route.name === 'onboarding') {
    // 引导复用同一向导（全窗口版）：交给 onboarding 自己装配。
    return null;
  }
  view.classList.remove('flush');
  // 先把设备列表铺在下面（对话框背后是被遮住的真实设备页），
  // 对话框自己带标题、关闭按钮与步骤条。
  await devicesPage.mount(view, ctx);

  const bodyRoot = h('div.wiz', null,
    h('div', { id: 'wizard-steps' }),
    h('div.wiz-body', { id: 'wizard-body' }));
  const footer = h('div', {
    id: 'wizard-footer',
    style: { display: 'flex', alignItems: 'center', gap: '8px', width: '100%' },
  });
  const dialog = openDialog({
    title: t('devicesAdd.title'),
    testid: 'add-wizard',
    body: bodyRoot,
    bodyClass: 'wiz-mb',
    footer,
    onClose: () => { ctx.navigate('#/devices'); },
  });
  dialogRef = dialog;
  render();
  // 步骤条与第一步内容都在同一个同步任务里画完，再标 ready：不存在
  // "对话框已出现、步骤条还没画"的中间态。
  dialog.node.setAttribute('data-ready', 'ready');
  return () => {
    if (dialog && !dialog.closed) dialog.close(true);
    dialogRef = null;
  };
}

export default { mount };