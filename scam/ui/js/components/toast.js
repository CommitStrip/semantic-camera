// toast.js —— 右下角提示（4 秒自动消失）。
import { h, icon } from '../lib/dom.js';

const HOST_ID = 'toast-stack';
const ICONS = { ok: 'circle-check', danger: 'circle-x', warn: 'circle-alert' };

function host() {
  let node = document.getElementById(HOST_ID);
  if (!node) {
    node = h('div.toast-stack', { id: HOST_ID, role: 'status', 'aria-live': 'polite' });
    document.body.appendChild(node);
  }
  return node;
}

export function toast(message, { tone = 'ok', timeout = 4000 } = {}) {
  const node = h('div.toast', { class: tone, 'data-testid': 'toast' },
    icon(ICONS[tone] || 'info', 'sm'),
    h('span', { text: String(message || '') }));
  host().appendChild(node);
  const remove = () => {
    if (node.parentNode) node.parentNode.removeChild(node);
  };
  setTimeout(remove, Math.max(800, timeout));
  node.addEventListener('click', remove);
  return remove;
}

export default { toast };
