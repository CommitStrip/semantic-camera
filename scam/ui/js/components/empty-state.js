// empty-state.js —— 圆形图标 + 一句事实 + 一句说明 + 一个动作。
import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';

/**
 * @param {{icon?: string, title: string, detail?: string,
 *          action?: {label: string, onClick: Function},
 *          testid?: string, inline?: boolean}} options
 */
export function emptyState(options) {
  const opts = options || {};
  const node = h('div.empty', { 'data-testid': opts.testid || 'empty-state' });
  if (opts.icon !== null) {
    node.appendChild(h('div.ic', null, icon(opts.icon || 'info')));
  }
  node.appendChild(h('div.t', { text: opts.title }));
  if (opts.detail) node.appendChild(h('div.d', { text: opts.detail }));
  if (opts.action) {
    node.appendChild(h('button.btn.sm', {
      type: 'button',
      style: { marginTop: '6px' },
      'data-testid': 'empty-action',
      onclick: opts.action.onClick,
    }, opts.action.label));
  }
  return node;
}

/** 加载中占位：数据没到时页面/区块显示这句，而不是一块空白。 */
export function loadingState(options) {
  const opts = options || {};
  return h('div.empty', {
    'data-testid': opts.testid || 'loading-state',
    'data-loading': 'true',
  },
  h('div.ic', null, icon('loader-circle', 'spin')),
  h('div.t', { text: opts.title || t('common.loading') }),
  opts.detail ? h('div.d', { text: opts.detail }) : null);
}

/** 读取失败占了本该有内容的位置：说明事实 + 一个真的能重试的动作。 */
export function errorState(options) {
  const opts = options || {};
  return emptyState({
    icon: 'circle-alert',
    title: opts.title || t('error.unreadable'),
    detail: opts.detail || t('error.unreadableHint'),
    action: opts.onRetry
      ? { label: opts.label || t('common.retry'), onClick: opts.onRetry }
      : null,
    testid: opts.testid || 'load-error',
  });
}

export default { emptyState, loadingState, errorState };
