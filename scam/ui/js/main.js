// main.js —— 应用装配：主题 → 图标 sprite → 导航/顶栏 → 路由 → 页面。
//
// 全站只有这里持有 shell 与全局状态；页面模块拿到 ctx，自己不碰 DOM 之外
// 的全局资源，也不自己发起 SSE 连接。

import { h, icon, mount } from './lib/dom.js';
import { initTheme } from './lib/theme.js';
import { startRouter, onRoute, currentRoute, navigate } from './router.js';
import {
  state, subscribe, bootstrap, probeReady, refreshHealth, refreshSummary,
  refreshCameras, cameraCounts, resumeIfVisible, connectStream,
  disconnectStream,
} from './store.js';
import { renderNavRail } from './components/nav-rail.js';
import { renderTopbar } from './components/topbar.js';
import { banner } from './components/banner.js';
import { toast } from './components/toast.js';
import { emptyState } from './components/empty-state.js';
import { bytes } from './lib/format.js';
import { t } from './copy.js';

import * as home from './pages/home.js';
import * as events from './pages/events.js';
import * as playback from './pages/playback.js';
import * as devices from './pages/devices.js';
import * as deviceAdd from './pages/device-add.js';
import * as settings from './pages/settings.js';
import * as advanced from './pages/advanced.js';
import * as onboarding from './pages/onboarding.js';
import * as setupPage from './pages/setup.js';

const PAGES = {
  home, events, playback, devices, 'device-add': deviceAdd, settings,
  advanced, onboarding, setup: setupPage,
};

//: 事件类推送：首页与事件页据此增量刷新。
//: 建/关/推进/更新都是"某条事件变了"，三个页面都要收到；
//: 漏掉 event_advanced 会让长事件在闭合前完全不刷新（推进被静默丢弃）。
const EVENT_STREAM_TYPES = new Set([
  'event_opened', 'event_closed', 'event_updated', 'event_advanced',
]);

//: 配置模式（首次配置 / 配置恢复）：同一套前端，不显示导航、不连 SSE、
//: 也不依赖只有主服务才有的接口。
const SETUP_MODE = document.documentElement.dataset.mode === 'setup';

const rail = document.getElementById('rail');
const topbar = document.getElementById('topbar');
const view = document.getElementById('view');

let cleanup = null;
let lastRoute = null;
// 渲染串行化：同一时刻只有一轮渲染在写 DOM；期间到来的请求合并成"最后一次"。
let rendering = false;
let queuedRender = null;
// 已经画好的路由签名。重复请求同一路由直接跳过，不"先清空再等数据"。
let renderedSignature = null;
const bannersHost = h('div.banners', { id: 'banners', 'data-testid': 'banners' });

function routeKey(route) {
  if (route.name === 'devices' && route.id === 'add') return 'device-add';
  if (route.name === 'onboarding') return 'onboarding';
  return route.name;
}

/** 页面上下文：路由、刷新入口、横幅与提示。 */
function makeContext(route) {
  return {
    route,
    navigate,
    // 用户主动重试：强制重画当前页（普通重复请求会被路由签名去重）。
    refresh: () => renderRoute(route, { force: true }),
    rerender: () => renderRoute(route, { force: true }),
    toast,
    repaintTopbar,
    refreshCameras,
    refreshSummary,
    refreshHealth,
  };
}

/** 路由签名：页面模块 + 路径 + 查询参数。 */
function routeSignature(route) {
  return [
    routeKey(route),
    route.path || '',
    JSON.stringify(route.params || {}),
  ].join('|');
}

function repaintTopbar() {
  if (SETUP_MODE) return;
  const route = currentRoute() || { name: 'home' };
  const pending = state.summary && state.summary.pending;
  renderTopbar(topbar, {
    route,
    searchValue: route.params ? route.params.q : '',
    pendingCount: Number.isFinite(Number(pending)) ? Number(pending) : 0,
    onSearch: (value) => {
      const text = String(value || '').trim();
      if (!text) return;
      navigate(`#/events?q=${encodeURIComponent(text)}`);
    },
  });
}

/** 全局横幅：断连 / 数据过期 / 磁盘满 / 需重启。 */
function bannerHost() {
  // 各页面 mount 时会 view.replaceChildren(...)，把横幅宿主一起换掉；
  // 这里在需要时重新挂回内容区顶部，否则断线横条永远看不见。
  let host = document.getElementById('banners');
  if (!host) {
    host = bannersHost;
    if (view) view.prepend(host);
  }
  return host;
}

function repaintBanners() {
  if (SETUP_MODE) return;
  const host = bannerHost();
  if (!host) return;
  host.replaceChildren();
  // 'lost' 来自普通接口失败，'reconnecting'/'closed' 来自 SSE；
  // 三种都说明"下面是断开前的内容"，必须让用户看见。
  // 'unavailable' 表示推送通道从一开始就没建立（例如 /api/stream 503）：
  // 页面内容仍然有效，只是不会自动更新，文案要如实这么说。
  const unavailable = state.ready === 'ready' &&
    state.connection === 'unavailable';
  const lost = state.ready === 'ready' &&
    !unavailable &&
    (state.connection === 'lost' || state.connection === 'reconnecting' ||
      state.connection === 'closed');
  if (unavailable) {
    host.appendChild(banner({
      tone: 'warn',
      icon: 'triangle-alert',
      message: t('error.streamUnavailable'),
      live: true,
      actions: [{ label: t('error.retryNow'), onClick: () => {
        bootstrap();
      }, primary: false, testid: 'banner-retry' }],
      testid: 'banner-disconnected',
    }));
  }
  if (lost) {
    host.appendChild(banner({
      tone: 'warn',
      icon: 'triangle-alert',
      message: t('error.disconnected', { n: state.reconnectIn || 10 }),
      live: true,
      actions: [{ label: t('error.retryNow'), onClick: () => {
        bootstrap();
      }, primary: false, testid: 'banner-retry' }],
      testid: 'banner-disconnected',
    }));
  }
  if (state.diskFull) {
    host.appendChild(banner({
      tone: 'danger',
      message: t('error.diskFull'),
      actions: [
        { label: t('error.openDataDir'), onClick: () => {
          navigate('#/settings/storage');
        }, primary: false },
        { label: t('error.cleanupSettings'), onClick: () => {
          navigate('#/settings/storage');
        }, primary: true },
      ],
      testid: 'banner-disk',
    }));
  }
  if (state.storageLowSpace) {
    const free = state.storageUsage && state.storageUsage.free;
    const message = t('error.lowSpace', {
      free: Number.isFinite(Number(free)) ? bytes(free) : '—',
    }) + (state.recordingStoppedLowSpace
      ? t('error.lowSpaceRecordingStopped') : '');
    host.appendChild(banner({
      tone: 'danger',
      message,
      actions: [
        { label: t('error.cleanupSettings'), onClick: () => {
          navigate('#/settings/storage');
        }, primary: true, testid: 'banner-low-space-action' },
      ],
      testid: 'banner-low-space',
    }));
  }
  if (state.stale === true) {
    host.appendChild(banner({
      tone: 'warn',
      icon: 'refresh-cw',
      message: t('error.stale', { n: state.staleMinutes || 1 }),
      actions: [{ label: t('common.retry'), onClick: () => refresh(lastRoute),
        primary: false }],
      testid: 'banner-stale',
    }));
  }
}

function renderShell(route) {
  renderNavRail(rail);
  repaintTopbar();
  // 页面会往内容区加自己的布局类（flush / grid2）；切换页面时先复位，
  // 否则从首页进回放会残留 overflow:hidden 之类的样式。
  view.className = 'content';
  view.replaceChildren();
  view.appendChild(bannersHost);
  const host = document.getElementById('banners');
  if (host) host.replaceChildren();
}

function statePage(kind) {
  const wrap = h('div.state-page', { 'data-testid': `state-${kind}` });
  if (kind === 'starting') {
    wrap.appendChild(h('div.inner', null,
      h('div.t', { text: t('app.starting') }),
      h('div.bar', null, h('i')),
      h('div.d', { text: t('app.startingHint') })));
  } else {
    const isDb = kind === 'unavailable';
    wrap.appendChild(h('div.inner', null,
      h('div.ic', { style: { width: '48px', height: '48px', borderRadius: '50%',
        background: 'var(--danger-soft)', display: 'grid',
        placeItems: 'center', color: 'var(--danger)' } }, icon('server', 'lg')),
      h('div.t', { text: isDb ? t('error.dbUnavailable')
        : t('error.backendDown') }),
      h('div.d', { text: isDb ? t('error.dbUnavailableHint')
        : t('error.backendDownHint') }),
      h('button.btn', {
        type: 'button', style: { marginTop: '6px' },
        'data-testid': 'retry-connect',
        onclick: () => { bootstrap(); },
      }, icon('refresh-cw', 'sm'), t('common.retry'))));
  }
  return wrap;
}

/**
 * 请求渲染当前路由。
 *
 * - 同一时刻只允许一轮渲染写 DOM（页面 mount 里有 await，不能并发 clear/fill）。
 * - 进行中到来的请求合并成最后一次，等本轮结束再执行，绝不静默丢弃。
 * - 同一路由已经画好时直接跳过：启动时 ready 回调与 boot 末尾都会请求渲染，
 *   以前第二次会把刚画好的页面清空再重新请求，窗口期内就是一块空白。
 */
async function renderRoute(route, options = {}) {
  if (!route) return;
  const request = { route, force: options.force === true };
  if (rendering) {
    if (queuedRender) {
      queuedRender.route = route;
      queuedRender.force = queuedRender.force || request.force;
    } else {
      queuedRender = request;
    }
    return;
  }
  rendering = true;
  try {
    let next = request;
    while (next) {
      queuedRender = null;
      await renderOnce(next.route, next.force);
      next = queuedRender;
    }
  } finally {
    rendering = false;
  }
}

async function renderOnce(route, force) {
  if (SETUP_MODE) {
    await renderSetup(route, force);
    return;
  }
  const signature = routeSignature(route);
  if (!force && state.ready === 'ready' && signature === renderedSignature
      && view && view.dataset.ready === 'ready') {
    lastRoute = route;
    return;
  }
  disposePage();
  lastRoute = route;
  renderedSignature = null;
  renderShell(route);
  view.dataset.page = routeKey(route);
  // 数据未到之前，验收脚本与用户看到的都是显式状态，而不是"空 = 好"。
  view.dataset.ready = 'loading';
  if (state.ready === 'down') {
    view.dataset.ready = 'error';
    view.appendChild(statePage('down'));
    repaintBanners();
    return;
  }
  // 第 30 轮：数据库已知不可用不是"正在启动"。
  // 明确说明原因并给重试入口，而不是让用户干等一条不会走的进度条。
  if (state.ready === 'unavailable') {
    view.dataset.ready = 'error';
    view.appendChild(statePage('unavailable'));
    repaintBanners();
    return;
  }
  if (state.ready === 'starting' || state.ready === 'unknown') {
    // 启动中：仍是 loading；就绪后 ready 订阅会重画整页。
    view.appendChild(statePage('starting'));
    const timer = setInterval(async () => {
      const status = await probeReady();
      if (status === 'ready') {
        clearInterval(timer);
        await bootstrap();
        renderRoute(currentRoute() || route, { force: true });
      }
    }, 1000);
    cleanup = () => clearInterval(timer);
    return;
  }
  const key = routeKey(route);
  const page = PAGES[key] || PAGES.home;
  if (!PAGES[key]) navigate('#/home');
  try {
    const result = await page.mount(view, makeContext(route));
    cleanup = typeof result === 'function' ? result : null;
    renderedSignature = signature;
    view.dataset.ready = 'ready';
    repaintBanners();
  } catch (error) {
    // 页面自己抛错也必须给用户一个可重试的错误态，而不是空白内容区。
    console.error(error);
    view.replaceChildren();
    view.appendChild(emptyState({
      icon: 'circle-alert',
      title: t('error.unreadable'),
      detail: t('error.unreadableHint'),
      action: { label: t('common.retry'),
        onClick: () => renderRoute(route, { force: true }) },
      testid: 'page-error',
    }));
    view.dataset.ready = 'error';
    repaintBanners();
  }
}

/** 配置模式只渲染 setup 页：不查就绪、不拉相机/摘要、不连推送。 */
async function renderSetup(route, force) {
  if (!route || route.name !== 'setup') {
    navigate('#/setup');
    return;
  }
  if (!force && renderedSignature === 'setup'
      && view && view.dataset.ready === 'ready') {
    lastRoute = route;
    return;
  }
  disposePage();
  lastRoute = route;
  renderedSignature = null;
  view.className = 'content setup-content';
  view.replaceChildren();
  view.dataset.page = 'setup';
  view.dataset.ready = 'loading';
  try {
    const result = await setupPage.mount(view, makeContext(route));
    cleanup = typeof result === 'function' ? result : null;
    renderedSignature = 'setup';
    view.dataset.ready = 'ready';
  } catch (error) {
    console.error(error);
    view.replaceChildren(emptyState({
      icon: 'circle-alert',
      title: t('error.unreadable'),
      detail: t('error.unreadableHint'),
      action: { label: t('common.retry'),
        onClick: () => renderRoute(route, { force: true }) },
      testid: 'page-error',
    }));
    view.dataset.ready = 'error';
  }
}

function disposePage() {
  if (typeof cleanup === 'function') {
    try { cleanup(); } catch (error) { console.error(error); }
  }
  cleanup = null;
}

async function refresh(route) {
  if (!route) return;
  renderRoute(route, { force: true });
}

async function loadSprite() {
  const host = document.getElementById('sprite-host');
  if (!host) return;
  let controller = null;
  let timer = null;
  try {
    if (typeof AbortController !== 'undefined') {
      controller = new AbortController();
      timer = setTimeout(() => { try { controller.abort(); } catch (e) {} }, 3000);
    }
    const response = await fetch('assets/icons.svg', {
      cache: 'no-store',
      signal: controller ? controller.signal : undefined,
    });
    if (!response.ok) return;
    const text = await response.text();
    host.innerHTML = text;
  } catch (error) {
    console.warn('[icons] sprite 加载失败，界面使用文字标签', error);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function onStream(payload) {
  const type = payload && payload.type;
  if (!type) return;
  if (lastRoute && lastRoute.name === 'settings') return;
  if (lastRoute && lastRoute.name === 'advanced') return;
  refreshSummary({ quiet: true });
  if (EVENT_STREAM_TYPES.has(type)) {
    if (lastRoute && lastRoute.name === 'home') {
      const page = PAGES.home;
      if (page && typeof page.onStream === 'function') page.onStream(payload);
    }
    if (lastRoute && lastRoute.name === 'events') {
      const page = PAGES.events;
      if (page && typeof page.onStream === 'function') page.onStream(payload);
    }
  }
}

function refreshPageFromStream() {
  const route = lastRoute || currentRoute();
  if (!route) return;
  const page = PAGES[routeKey(route)];
  if (page && typeof page.onStream === 'function') page.onStream({ type: 'refresh' });
  repaintTopbar();
}

function wireStore() {
  subscribe('ready', () => {
    renderRoute(currentRoute() || { name: 'home' });
  });
  subscribe('connection', () => { repaintTopbar(); repaintBanners(); });
  subscribe('health', () => { repaintTopbar(); repaintBanners(); });
  subscribe('summary', () => { repaintTopbar(); });
  subscribe('cameras', () => { repaintTopbar(); });
  subscribe('stream', onStream);
  // 后端换了一个进程（boot_id 变了）：去重表已清空，当前页整页重拉。
  subscribe('reset', () => {
    refreshSummary({ quiet: true });
    renderRoute(currentRoute() || lastRoute || { name: 'home' }, { force: true });
  });
  // 断线后重新连上：哪怕没有新推送，也要把当前页的数据补回来。
  subscribe('reopen', () => {
    refreshSummary({ quiet: true });
    refreshPageFromStream();
  });
}

async function boot() {
  window.__uiBooted = true;
  loadSprite();
  initTheme();
  if (SETUP_MODE) {
    // 配置模式：路由直接进入首次引导，不装配主服务的 store / SSE / 定时器。
    const app = document.getElementById('app');
    if (app) app.classList.add('setup-mode');
    document.body.classList.add('setup-mode');
    onRoute(renderRoute);
    if (!window.location.hash || window.location.hash === '#/'
        || window.location.hash === '#') {
      window.history.replaceState(null, '', '#/setup');
    }
    startRouter();
    return;
  }
  wireStore();
  onRoute(renderRoute);
  startRouter();
  // 高级页快捷键：Ctrl+Shift+D（熟手排障入口；页内提示条也写着它）。
  document.addEventListener('keydown', (event) => {
    const key = String(event.key || '').toLowerCase();
    if (event.ctrlKey && event.shiftKey && key === 'd') {
      event.preventDefault();
      navigate('#/advanced/status');
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    // 恢复可见只补数据，不重建整页：整页重建会把内容区先清空再等接口，
    // 用户（以及验收脚本）都可能正好看到那块空白。需要自刷新的页面自己实现
    // onVisible（首页重新开始轮询），其余页面保持已有内容。
    resumeIfVisible();
    repaintTopbar();
    const route = currentRoute() || lastRoute;
    if (!route) return;
    const page = PAGES[routeKey(route)];
    if (page && typeof page.onVisible === 'function') {
      try { page.onVisible(); } catch (error) { console.error(error); }
    }
  });
  await bootstrap();
  // 首次就绪前 renderRoute 会显示启动页；就绪后 ready 回调重绘。
  if (state.ready === 'ready') {
    const firstRun = (() => {
      try { return localStorage.getItem('scam.ui.onboarding.done') !== '1'; }
      catch (error) { return false; }
    })();
    const noCamera = (state.cameras || []).length === 0;
    const route = currentRoute() || { name: 'home' };
    if (firstRun && noCamera && route.name === 'home') {
      navigate('#/onboarding');
      return;
    }
    renderRoute(route);
  }
  // 20 秒一次轻量状态刷新（SSE 之外的兜底）。
  setInterval(() => {
    if (document.visibilityState !== 'visible') return;
    refreshHealth({ quiet: true });
  }, 20000);
}

//: 供浏览器验收与测试读取的稳定接口（页面不依赖它工作）。
window.__ui = {
  mode: SETUP_MODE ? 'setup' : 'app',
  get route() { return currentRoute(); },
  state,
  copy: t,
  navigate,
  setupInfo: () => setupPage.modeInfo(),
  rerender: () => renderRoute(currentRoute() || { name: 'home' }, { force: true }),
  // 验收/排障用：显式断开与重连推送流（页面本身不依赖）。
  disconnect: () => disconnectStream(),
  connect: () => connectStream(),
  resume: () => resumeIfVisible(),
};

boot().catch((error) => {
  console.error(error);
  const host = document.getElementById('view');
  if (host) {
    host.replaceChildren(emptyState({
      icon: 'circle-alert',
      title: t('error.unreadable'),
      detail: t('error.unreadableHint'),
      action: { label: t('common.retry'), onClick: () => window.location.reload() },
    }));
  }
});
