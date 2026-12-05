// search-box.js —— 顶栏一句话搜索（36px 高，Ctrl+K 聚焦）。
import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';
import { navigate, buildQuery } from '../router.js';

let bound = false;

export function focusSearch() {
  const input = document.querySelector('[data-testid="search-input"]');
  if (input) {
    input.focus();
    input.select();
  }
}

function submit(value) {
  const text = String(value || '').trim();
  if (!text) return;
  navigate(buildQuery({ q: text }, '#/events'));
}

/**
 * @param {{placeholder?: string, onSubmit?: Function, value?: string,
 *          id?: string}} options
 */
export function searchBox(options) {
  const opts = options || {};
  const input = h('input', {
    type: 'search',
    id: opts.id || 'global-search',
    'data-testid': 'search-input',
    'aria-label': t('search.placeholder'),
    placeholder: opts.placeholder || t('search.placeholder'),
    value: opts.value || '',
    autocomplete: 'off',
    onkeydown: (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        if (typeof opts.onSubmit === 'function') opts.onSubmit(input.value);
        else submit(input.value);
      } else if (event.key === 'Escape') {
        input.value = '';
        input.blur();
      }
    },
  });
  const box = h('div.search', { role: 'search' }, icon('search'), input,
    h('span.kbd', { text: t('search.hint') }));
  box.addEventListener('click', (event) => {
    if (event.target !== input) input.focus();
  });
  if (!bound) {
    bound = true;
    document.addEventListener('keydown', (event) => {
      const key = String(event.key || '').toLowerCase();
      if ((event.ctrlKey || event.metaKey) && key === 'k') {
        event.preventDefault();
        focusSearch();
      }
    });
  }
  return box;
}

export default { searchBox, focusSearch };
