// banner.js —— 页内横条（warn / danger / neutral），左图标 + 一句话 + 右侧动作。
import { h, icon } from '../lib/dom.js';

const ICONS = { warn: 'triangle-alert', danger: 'hard-drive', neutral: 'info' };

/**
 * @param {{tone?: string, icon?: string, message: string, actions?: Array,
 *          testid?: string, live?: boolean}} options
 * actions: [{label, onClick, primary?, testid?}]
 */
export function banner(options) {
  const opts = options || {};
  const tone = opts.tone || 'neutral';
  const node = h('div.banner', {
    class: tone,
    role: opts.live ? 'status' : 'alert',
    'aria-live': opts.live ? 'polite' : 'assertive',
    'data-testid': opts.testid || 'banner',
    'data-tone': tone,
  });
  node.appendChild(icon(opts.icon || ICONS[tone] || 'info'));
  node.appendChild(h('span.msg', { text: opts.message }));
  node.appendChild(h('span.spacer'));
  for (const action of opts.actions || []) {
    node.appendChild(h('button.btn.sm', {
      type: 'button',
      class: action.primary ? 'primary' : null,
      'data-testid': action.testid || 'banner-action',
      onclick: action.onClick,
    }, action.label));
  }
  return node;
}

export default { banner };
