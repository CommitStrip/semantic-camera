// theme.js —— 深色 / 浅色 / 跟随系统。
//
// 默认「跟随系统」：用 prefers-color-scheme 判定，并监听系统切换实时响应；
// 选择持久化在 localStorage（scam.ui.theme），与后端配置无关。

const KEY = 'scam.ui.theme';
const MODES = ['system', 'dark', 'light'];

const media = typeof window !== 'undefined' && window.matchMedia
  ? window.matchMedia('(prefers-color-scheme: light)')
  : null;

let mode = 'system';
const listeners = new Set();

export function readMode() {
  try {
    const stored = localStorage.getItem(KEY);
    if (MODES.includes(stored)) return stored;
  } catch (error) { /* 存储不可用时按默认 */ }
  return 'system';
}

function resolved(nextMode) {
  if (nextMode === 'dark' || nextMode === 'light') return nextMode;
  return media && media.matches ? 'light' : 'dark';
}

function apply() {
  const theme = resolved(mode);
  document.documentElement.setAttribute('data-theme', theme);
  document.documentElement.setAttribute('data-theme-mode', mode);
  // 让浏览器 UI（滚动条、表单控件）跟着变
  document.documentElement.style.colorScheme = theme;
  try {
    if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.theme) {
      window.webkit.messageHandlers.theme.postMessage({ mode, theme });
    }
  } catch (error) { /* 非 macOS 原生壳时忽略 */ }
  for (const listener of listeners) {
    try { listener({ mode, theme }); } catch (error) { console.warn(error); }
  }
  return theme;
}

export function getMode() { return mode; }

export function getTheme() { return resolved(mode); }

export function setMode(next) {
  if (!MODES.includes(next)) return getTheme();
  mode = next;
  try { localStorage.setItem(KEY, next); } catch (error) { /* 忽略 */ }
  return apply();
}

export function onThemeChange(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function initTheme() {
  mode = readMode();
  if (media) {
    const handler = () => { if (mode === 'system') apply(); };
    if (media.addEventListener) media.addEventListener('change', handler);
    else if (media.addListener) media.addListener(handler);
  }
  return apply();
}

export default { initTheme, setMode, getMode, getTheme, onThemeChange };
