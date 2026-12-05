// drawer.js —— 右侧 480px 抽屉（焦点陷阱 + Esc 关闭 + 关闭后恢复焦点）。
import { h, icon, trapFocus } from '../lib/dom.js';
import { t } from '../copy.js';

let activeStack = [];

function close(ticket, fromHistory = false) {
  if (!ticket || ticket.closed) return;
  ticket.closed = true;
  activeStack = activeStack.filter((item) => item !== ticket);
  if (ticket.release) ticket.release();
  if (ticket.scrim && ticket.scrim.parentNode) {
    ticket.scrim.parentNode.removeChild(ticket.scrim);
  }
  if (ticket.node && ticket.node.parentNode) {
    ticket.node.parentNode.removeChild(ticket.node);
  }
  document.removeEventListener('keydown', ticket.onKey, true);
  if (ticket.previous && ticket.previous.focus) {
    try { ticket.previous.focus(); } catch (error) { /* 元素已移除 */ }
  }
  if (!fromHistory && typeof ticket.onClose === 'function') ticket.onClose();
}

export function closeDrawer() {
  const last = activeStack[activeStack.length - 1];
  if (last) close(last);
}

/**
 * 打开抽屉。
 * @param {{title: string, render: Function, onClose?: Function,
 *          testid?: string}} options
 */
export function openDrawer(options) {
  const opts = options || {};
  const portal = document.getElementById('portal') || document.body;
  const previous = document.activeElement;
  const scrim = h('div.scrim', { 'data-testid': 'drawer-scrim' });
  const body = h('div.db');
  const titleId = `drawer-title-${Date.now()}`;
  const closeBtn = h('button.icon-btn', {
    type: 'button', 'aria-label': t('common.close'), 'data-testid': 'drawer-close',
    onclick: () => close(ticket),
  }, icon('x'));
  const head = h('div.dh', null,
    h('h2', { id: titleId }, opts.title || ''),
    h('span.spacer'),
    closeBtn);
  const node = h('aside.drawer', {
    role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId,
    'data-testid': opts.testid || 'drawer',
  }, head, body);
  const ticket = {
    node, scrim, previous, closed: false,
    onClose: opts.onClose,
    onKey: (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        close(ticket);
      }
    },
  };
  scrim.addEventListener('click', () => close(ticket));
  document.addEventListener('keydown', ticket.onKey, true);
  portal.appendChild(scrim);
  portal.appendChild(node);
  activeStack.push(ticket);
  ticket.release = trapFocus(node);
  if (typeof opts.render === 'function') opts.render(body, ticket);
  return ticket;
}

export default { openDrawer, closeDrawer };
