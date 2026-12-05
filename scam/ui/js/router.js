// router.js —— hash 路由（无依赖）。
//
// 路由形态：#/home、#/events/:id、#/playback?camera=&day=&t=、
// #/devices/add、#/settings/:section、#/advanced/:group。
// 筛选与选择写进 query（可分享、可回退），偏好只进 localStorage（scam.ui.*）。

const listeners = new Set();
let current = null;

function splitHash(hash) {
  const raw = String(hash || '').replace(/^#/, '');
  const [pathPart, queryPart] = raw.split('?');
  const segments = pathPart.split('/').filter(Boolean);
  const query = new URLSearchParams(queryPart || '');
  return { segments, query, path: pathPart || '/' };
}

/** 把 query 序列化成字符串（数组值重复键）。 */
export function buildQuery(params, base = '') {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined || value === '') continue;
    if (Array.isArray(value)) value.forEach((item) => search.append(key, item));
    else search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `${base}?${text}` : base;
}

export function parse(hash) {
  const { segments, query, path } = splitHash(hash);
  const name = segments[0] || 'home';
  const params = Object.fromEntries(query.entries());
  return {
    name,
    id: segments[1] || null,
    params,
    query,
    path,
    segments,
  };
}

export function currentRoute() { return current; }

export function navigate(target) {
  const next = String(target || '').startsWith('#') ? String(target) : `#${target}`;
  if (window.location.hash === next) {
    handle();
    return;
  }
  window.location.hash = next;
}

export function replace(target) {
  const next = String(target || '').startsWith('#') ? String(target) : `#${target}`;
  const url = `${window.location.pathname}${window.location.search}${next}`;
  window.history.replaceState(null, '', url);
  handle();
}

/**
 * 只改地址栏、不触发重渲染（列表里选中一条事件时用）：
 * 深链仍可分享/可回退，但不会把整页重建、丢失滚动位置。
 */
export function setHashSilently(target) {
  const next = String(target || '').startsWith('#') ? String(target) : `#${target}`;
  if (window.location.hash === next) return;
  window.history.replaceState(null, '', next);
  current = parse(next);
}

export function route(name, id, params) {
  let path = `#/${name}`;
  if (id) path += `/${encodeURIComponent(id)}`;
  return buildQuery(params, path);
}

export function onRoute(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function handle() {
  current = parse(window.location.hash);
  for (const listener of listeners) {
    try { listener(current); } catch (error) { console.error(error); }
  }
}

export function startRouter() {
  window.addEventListener('hashchange', handle);
  handle();
}

export default { parse, navigate, replace, route, onRoute, startRouter,
  currentRoute, buildQuery, setHashSilently };
