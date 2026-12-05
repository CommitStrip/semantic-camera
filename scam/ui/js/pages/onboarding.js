// pages/onboarding.js —— 首次启动引导（全窗口）。
//
// 欢迎 → 添加摄像头（复用设备页的添加向导）→ 画面理解 → 录像 → 完成。
// 每步都可以跳过；不要求先建立场景基线。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { toast } from '../components/toast.js';

const KEY = 'scam.ui.onboarding.done';
const STEP_LABELS = ['stepWelcome', 'stepAdd', 'stepUnderstanding',
  'stepRecording', 'stepDone'];

let ctxRef = null;
let step = 0;

function markDone() {
  try { localStorage.setItem(KEY, '1'); } catch (error) { /* 忽略 */ }
}

function stepBar() {
  const bar = h('div.ob-steps', { 'data-testid': 'onboarding-steps' });
  STEP_LABELS.forEach((key, index) => {
    const state = index < step ? 'done' : index === step ? 'cur' : '';
    bar.appendChild(h('div.ob-step', { class: state || null },
      h('span.c', { text: index < step ? '✓' : String(index + 1) }),
      h('span', { text: t(`onboarding.${key}`) }),
      index < STEP_LABELS.length - 1 ? h('span.ln') : null));
  });
  return bar;
}

function previewPanel() {
  const grid = h('div.ob-preview-grid');
  const items = [
    ['ob-shot wide', 'onboarding.previewLive'],
    ['ob-shot', 'onboarding.previewEvent'],
    ['ob-shot', 'onboarding.previewEvent'],
    ['ob-shot', 'onboarding.previewPlayback'],
  ];
  for (const [className, key] of items) {
    grid.appendChild(h('div', { class: className },
      h('div.scene'),
      h('span.tag', { text: t(key) })));
  }
  return h('div.ob-preview', { 'data-testid': 'onboarding-preview' },
    h('div.ob-preview-head', null,
      icon('monitor', 'sm'),
      h('span', { text: t('onboarding.previewTitle') }),
      h('span.spacer'),
      h('span.faint', { style: { fontSize: '11px' },
        text: t('onboarding.previewHint') })),
    grid,
    h('div.ob-preview-foot', { text: t('onboarding.previewNote') }));
}

function bodyFor(index) {
  if (index === 0) {
    return h('div.ob-pane.welcome', null,
      h('div', null,
        h('h2', { style: { fontSize: '22px' },
          text: t('onboarding.welcomeTitle') }),
        h('div.muted', { text: t('onboarding.welcomeHint') }),
        h('ul.ob-list', null,
          h('li', { text: t('onboarding.welcomeBullet1') }),
          h('li', { text: t('onboarding.welcomeBullet2') }),
          h('li', { text: t('onboarding.welcomeBullet3') }),
          h('li', { text: t('onboarding.welcomeBullet4') })),
        h('div.hint', null, icon('info', 'sm'),
          h('span', { text: t('onboarding.welcomeNote') }))),
      previewPanel());
  }
  if (index === 1) {
    return h('div.ob-pane', null,
      h('h2', { style: { fontSize: '18px' }, text: t('onboarding.stepAdd') }),
      h('div.muted', { style: { fontSize: '13px' },
        text: t('onboarding.addHint') }),
      h('button.btn.primary', {
        type: 'button', 'data-testid': 'onboarding-add',
        onclick: () => {
          markDone();
          ctxRef.navigate('#/devices/add');
        },
      }, icon('plus', 'sm'), t('devices.add')));
  }
  if (index === 2) {
    const cards = h('div', { style: { display: 'flex', flexDirection: 'column',
      gap: '10px' } });
    for (const [mode, titleKey, hintKey] of [
      ['local', 'optionLocal', 'optionLocalHint'],
      ['cloud', 'optionCloud', 'optionCloudHint'],
      ['off', 'optionOff', 'optionOffHint'],
    ]) {
      cards.appendChild(h('button.opt', {
        type: 'button',
        'data-testid': `onboarding-${mode}`,
        onclick: async () => {
          try {
            await api.saveConfig({
              l3: {
                enabled: mode !== 'off',
                provider: mode === 'cloud' ? 'cloud' : 'local',
              },
            });
            toast(t('settings.restartRequired'));
            next();
          } catch (error) {
            toast(t('error.unreadable'), { tone: 'danger' });
          }
        },
      }, h('span.radio'), h('div', { style: { flex: '1' } },
        h('div.t', null, icon(mode === 'cloud' ? 'cloud' : mode === 'off'
          ? 'circle-pause' : 'monitor', 'sm'), t(`settings.${titleKey}`)),
        h('div.d', { text: t(`settings.${hintKey}`) }))));
    }
    return h('div.ob-pane', null,
      h('h2', { style: { fontSize: '18px' },
        text: t('onboarding.stepUnderstanding') }),
      cards);
  }
  if (index === 3) {
    return h('div.ob-pane', null,
      h('h2', { style: { fontSize: '18px' }, text: t('onboarding.stepRecording') }),
      h('div.field-row', null,
        h('span.label', { style: { margin: '0' },
          text: t('onboarding.recordLabel') }),
        h('button.switch', {
          type: 'button', role: 'switch', 'aria-checked': 'true',
          'data-testid': 'onboarding-record',
          onclick: async (event) => {
            const nextValue = !event.currentTarget.classList.contains('on');
            event.currentTarget.classList.toggle('on', nextValue);
            event.currentTarget.setAttribute('aria-checked',
              nextValue ? 'true' : 'false');
            try {
              await api.saveSettings({ storage: { record_enabled: nextValue } });
              toast(t('settings.restartRequired'));
            } catch (error) {
              toast(t('error.unreadable'), { tone: 'warn' });
            }
          },
        })),
      h('div.hint', null, icon('info', 'sm'),
        h('span', { text: t('onboarding.recordHint') })));
  }
  return h('div.ob-pane', null,
    h('h2', { style: { fontSize: '18px' }, text: t('onboarding.doneTitle') }),
    h('div.muted', { text: t('onboarding.doneHint') }));
}

function next() {
  step += 1;
  render();
}

function render() {
  const stepsHost = document.getElementById('onboarding-steps');
  if (stepsHost) stepsHost.replaceChildren(stepBar());
  const host = document.getElementById('onboarding-body');
  if (!host) return;
  host.replaceChildren(bodyFor(step));
  const foot = document.getElementById('onboarding-foot');
  if (!foot) return;
  foot.replaceChildren();
  if (step === 0) {
    foot.appendChild(h('button.btn.primary', {
      type: 'button', 'data-testid': 'onboarding-start',
      onclick: () => next(),
    }, t('onboarding.start')));
  } else if (step < 4) {
    foot.appendChild(h('button.btn.ghost', {
      type: 'button', 'data-testid': 'onboarding-skip',
      onclick: () => next(),
    }, t('onboarding.skip')));
    foot.appendChild(h('span.spacer'));
    foot.appendChild(h('button.btn.primary', {
      type: 'button', 'data-testid': 'onboarding-next',
      onclick: () => next(),
    }, t('common.next')));
  } else {
    foot.appendChild(h('button.btn.primary', {
      type: 'button', 'data-testid': 'onboarding-finish',
      onclick: () => {
        markDone();
        ctxRef.navigate('#/home');
      },
    }, t('onboarding.doneAction')));
  }
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  step = 0;
  view.classList.remove('flush');
  const card = h('div.card', {
    'data-testid': 'onboarding', 'data-ready': 'loading',
  },
    h('div.ob-head', null,
      h('div', null,
        h('h2', { text: t('onboarding.setupTitle') }),
        h('div.faint', { style: { fontSize: '12px' },
          text: t('app.name') }))),
    h('div', { id: 'onboarding-steps' }),
    h('div.ob-body', { id: 'onboarding-body' }),
    h('div.ob-foot', { id: 'onboarding-foot' }));
  view.replaceChildren(h('div.onboarding', null, card));
  render();
  setReady(card, 'ready');
  return null;
}

export default { mount };
