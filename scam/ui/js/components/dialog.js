// dialog.js —— 模态对话框（820 宽 / 520 窄），焦点陷阱 + Esc 关闭。
import { h, icon, trapFocus } from '../lib/dom.js';
import { t } from '../copy.js';

/**
 * @param {{title: string, body?: Node|Node[], footer?: Node|Node[],
 *          narrow?: boolean, onClose?: Function, testid?: string,
 *          dismissible?: boolean}} options
 * @returns {{node: Node, body: Node, footer: Node, close: Function}}
 */
export function openDialog(options) {
  const opts = options || {};
  const portal = document.getElementById('portal') || document.body;
  const previous = document.activeElement;
  const body = h('div.mb', { class: opts.bodyClass || null });
  const footer = h('div.mf');
  const titleId = `dialog-title-${Date.now()}`;
  const dismissible = opts.dismissible !== false;
  const closeBtn = h('button.icon-btn.sm', {
    type: 'button', 'aria-label': t('common.close'), 'data-testid': 'dialog-close',
    onclick: () => ticket.close(),
  }, icon('x'));
  const head = h('div.mh', null, h('h2', { id: titleId }, opts.title || ''),
    h('span.spacer'), dismissible ? closeBtn : null);
  const node = h('div.dialog', {
    class: opts.narrow ? 'narrow' : null,
    role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId,
    'data-testid': opts.testid || 'dialog',
  }, head, body, footer);
  const scrim = h('div.scrim', { 'data-testid': 'dialog-scrim' });
  const ticket = {
    node, body, footer, previous, closed: false,
    close(fromHistory = false) {
      if (ticket.closed) return;
      ticket.closed = true;
      if (ticket.release) ticket.release();
      document.removeEventListener('keydown', onKey, true);
      if (scrim.parentNode) scrim.parentNode.removeChild(scrim);
      if (node.parentNode) node.parentNode.removeChild(node);
      if (previous && previous.focus) {
        try { previous.focus(); } catch (error) { /* 已移除 */ }
      }
      if (!fromHistory && typeof opts.onClose === 'function') opts.onClose();
    },
  };
  function onKey(event) {
    if (event.key === 'Escape' && dismissible) {
      event.preventDefault();
      ticket.close();
    }
  }
  if (dismissible) scrim.addEventListener('click', () => ticket.close());
  document.addEventListener('keydown', onKey, true);
  if (Array.isArray(opts.body)) opts.body.forEach((child) => body.appendChild(child));
  else if (opts.body) body.appendChild(opts.body);
  if (Array.isArray(opts.footer)) opts.footer.forEach((child) => footer.appendChild(child));
  else if (opts.footer) footer.appendChild(opts.footer);
  else footer.hidden = true;
  portal.appendChild(scrim);
  portal.appendChild(node);
  ticket.release = trapFocus(node);
  return ticket;
}

export default { openDialog };
