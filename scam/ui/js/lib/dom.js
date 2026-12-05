// dom.js —— 极简 DOM 构建与图标引用（无框架、无构建链）。

/** 创建元素：h('div.card', {attrs}, ...children)
 *
 * spec 支持 `tag#id.class` 写法（`div#home-grid`、`div#x.y`）：
 * 先按 `.` 拆类名，再从标签段里拆 `#id`。早期版本把整段当标签名，
 * 浏览器不报错但元素没有 id，随后 getElementById 全部拿空。
 */
export function h(spec, attrs, ...children) {
  const [tagPart, ...classes] = String(spec).split('.');
  const [tag, id] = tagPart.split('#');
  const el = document.createElement(tag || 'div');
  if (id) el.id = id;
  if (classes.length) el.className = classes.join(' ');
  if (attrs && typeof attrs === 'object' && !(attrs instanceof Node) &&
      !Array.isArray(attrs)) {
    applyAttrs(el, attrs);
  } else if (attrs !== undefined && attrs !== null) {
    children.unshift(attrs);
  }
  append(el, children);
  return el;
}

const SVG_NS = 'http://www.w3.org/2000/svg';

function applyAttrs(el, attrs) {
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') { el.className = [el.className, value].filter(Boolean).join(' '); }
    else if (key === 'text') { el.textContent = String(value); }
    else if (key === 'html') { el.innerHTML = value; }
    else if (key === 'style' && typeof value === 'object') {
      for (const [prop, val] of Object.entries(value)) {
        if (val === null || val === undefined) continue;
        // 组件里写的是驼峰（flexDirection / minHeight），而 CSSStyleDeclaration
        // 的 setProperty 只认 kebab-case（flex-direction / min-height）。
        // 早期版本直接透传驼峰，约 126 处样式被浏览器静默忽略，页面布局整体塌掉。
        // 这里统一转成 kebab；`--变量` 原样保留（自定义属性区分大小写）。
        const name = prop.startsWith('--')
          ? prop
          : prop.replace(/[A-Z]/g, (ch) => `-${ch.toLowerCase()}`);
        el.style.setProperty(name, String(val));
      }
    } else if (key === 'dataset' && typeof value === 'object') {
      for (const [prop, val] of Object.entries(value)) {
        if (val !== null && val !== undefined) el.dataset[prop] = String(val);
      }
    } else if (key.startsWith('on') && typeof value === 'function') {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) { el.setAttribute(key, ''); }
    else { el.setAttribute(key, String(value)); }
  }
}

function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

/** 图标：<svg class="i"><use href="#i-name"/></svg> */
export function icon(name, extra = '') {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', `i ${extra}`.trim());
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', `#i-${name}`);
  svg.appendChild(use);
  return svg;
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
  return node;
}

/**
 * 显式就绪标记：loading | ready | error。
 *
 * 页面/区块在数据到达前先画「正在读取…」，数据到达后一次性同步替换内容并置
 * ready；失败时置 error 并画读取失败空态。验收脚本只等这个属性，不猜时间、
 * 不固定 sleep，也不会读到「已经清空、还没填上」的中间态。
 */
export function setReady(node, state = 'ready') {
  if (!node) return null;
  node.setAttribute('data-ready', String(state));
  return node;
}

export function mount(node, ...children) {
  clear(node);
  append(node, children);
  return node;
}

export function qs(selector, root = document) {
  return root.querySelector(selector);
}

export function qsa(selector, root = document) {
  return Array.from(root.querySelectorAll(selector));
}

/** 点击外部关闭（用于弹层）。返回解绑函数。 */
export function onOutsideClick(node, handler) {
  const listener = (event) => {
    if (!node.contains(event.target)) handler(event);
  };
  document.addEventListener('mousedown', listener, true);
  return () => document.removeEventListener('mousedown', listener, true);
}

/** 把焦点限制在容器内（抽屉/对话框焦点陷阱）。返回解绑函数。 */
export function trapFocus(container) {
  const selector = 'a[href],button:not([disabled]),input:not([disabled]),' +
    'select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
  const onKey = (event) => {
    if (event.key !== 'Tab') return;
    const items = Array.from(container.querySelectorAll(selector))
      .filter((node) => node.offsetParent !== null || node === document.activeElement);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault(); last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault(); first.focus();
    }
  };
  container.addEventListener('keydown', onKey);
  const focusables = container.querySelectorAll(selector);
  if (focusables.length) focusables[0].focus();
  return () => container.removeEventListener('keydown', onKey);
}

/** 高亮命中词（搜索结果用）：纯文本节点，不解析 HTML。 */
export function highlight(text, term) {
  const fragment = document.createDocumentFragment();
  const source = String(text || '');
  const needle = String(term || '').trim();
  if (!needle) { fragment.appendChild(document.createTextNode(source)); return fragment; }
  const lower = source.toLowerCase();
  const target = needle.toLowerCase();
  let index = 0;
  while (index < source.length) {
    const hit = lower.indexOf(target, index);
    if (hit < 0) { fragment.appendChild(document.createTextNode(source.slice(index))); break; }
    if (hit > index) fragment.appendChild(document.createTextNode(source.slice(index, hit)));
    const mark = document.createElement('mark');
    mark.textContent = source.slice(hit, hit + needle.length);
    fragment.appendChild(mark);
    index = hit + needle.length;
  }
  return fragment;
}
