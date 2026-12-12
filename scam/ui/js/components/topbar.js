// topbar.js —— 顶栏：标题（高级页为面包屑）/ 一句话搜索 / 状态胶囊 / 通知。
import { h, icon, onOutsideClick } from '../lib/dom.js';
import { t } from '../copy.js';
import { cameraStatusOf, statusPill } from '../lib/states.js';
import { state, cameraCounts } from '../store.js';
import { searchBox } from './search-box.js';
import { toast } from './toast.js';
import { openDataDir } from '../lib/datadir.js';
import { navigate } from '../router.js';

//: 各页标题（高级页替换为面包屑）。
const TITLES = {
  home: 'nav.home',
  events: 'nav.events',
  playback: 'nav.playback',
  devices: 'nav.devices',
  settings: 'nav.settings',
  advanced: 'advanced.title',
};

let capsulePopover = null;
let bellPopover = null;

function closePopovers() {
  if (capsulePopover) { capsulePopover.remove(); capsulePopover = null; }
  if (bellPopover) { bellPopover.remove(); bellPopover = null; }
  document.removeEventListener('mousedown', onDocumentDown, true);
}

function onDocumentDown(event) {
  if (event.target.closest('.popover') || event.target.closest('[data-popover-anchor]')) {
    return;
  }
  closePopovers();
}

function registerPopover(node) {
  document.addEventListener('mousedown', onDocumentDown, true);
  return node;
}

function statusText() {
  const counts = cameraCounts();
  const runtime = state.health && state.health.runtime;
  let paused = false;
  if (runtime && typeof runtime === 'object') {
    const rows = Array.isArray(runtime.cameras) ? runtime.cameras : [];
    paused = rows.length > 0 && rows.every((row) => row.enabled === false ||
      row.state === 'disabled');
  }
  return statusPill({
    service: state.ready === 'ready' ? 'ok'
      : state.ready === 'starting' ? 'starting' : 'down',
    reconnecting: state.connection === 'reconnecting',
    diskFull: state.diskFull,
    paused,
    total: counts.total,
    online: counts.online,
    // 第 49 轮：检测故障相机不计入正常值守，顶栏要据此降级。
    detectorDown: counts.detectorDown,
  });
}

function capsuleClick(anchor) {
  if (capsulePopover) { closePopovers(); return; }
  closePopovers();
  const counts = cameraCounts();
  const runtime = state.health && state.health.runtime;
  const rows = runtime && Array.isArray(runtime.cameras) ? runtime.cameras : [];
  const popover = h('div.popover', {
    'data-testid': 'status-popover',
    style: { minWidth: '268px' },
  });
  popover.appendChild(h('div', {
    style: { padding: '6px 10px 8px', fontSize: '12px',
      color: 'var(--text-3)' },
    text: statusText().text,
  }));
  for (const row of rows.slice(0, 8)) {
    const name = row.name || row.camera || row.camera_id || '';
    // 第 49 轮：与首页/设备页同一判断。此前只看 online，检测故障
    // 会被显示成"未连接"——那是两回事，会误导排查方向。
    const st = cameraStatusOf(row);
    const dotClass = st === 'online' ? null
      : st === 'stalled' || st === 'detector_unavailable' ? 'warn'
      : st === 'disabled' ? 'neutral' : 'danger';
    const metaText = st === 'online' ? t('state.camera.online')
      : st === 'detector_unavailable'
        ? t('state.camera.detectorUnavailable')
      : st === 'stalled' ? t('state.camera.stalled',
                              { n: row.stalled_seconds || 0 })
      : st === 'disabled' ? t('state.camera.disabled')
      : t('state.camera.offline');
    popover.appendChild(h('div.item', null,
      h('span.dot', { class: dotClass }),
      h('span.truncate', { text: name }),
      h('span.meta', { text: metaText })));
  }
  if (!rows.length) {
    popover.appendChild(h('div.item', { text: `${counts.online}/${counts.total}` }));
  }
  popover.appendChild(h('div.sep'));
  popover.appendChild(h('button.item', {
    type: 'button', 'data-testid': 'run-details',
    onclick: () => { closePopovers(); navigate('#/advanced/status'); },
  }, icon('activity', 'sm'), t('advanced.navStatus'),
  h('span.meta', null, icon('chevron-right', 'sm'))));
  popover.appendChild(h('button.item', {
    type: 'button',
    onclick: () => { closePopovers(); navigate('#/settings/general'); },
  }, icon('settings', 'sm'), t('settings.title')));
  const rect = anchor.getBoundingClientRect();
  popover.style.top = `${rect.bottom + 6}px`;
  popover.style.right = `${Math.max(12, window.innerWidth - rect.right)}px`;
  document.getElementById('portal').appendChild(popover);
  capsulePopover = registerPopover(popover);
}

function bellClick(anchor) {
  if (bellPopover) { closePopovers(); return; }
  closePopovers();
  const popover = h('div.popover', {
    'data-testid': 'notification-popover',
    style: { minWidth: '320px', maxWidth: '400px' },
  });
  popover.appendChild(h('div', {
    style: { padding: '6px 10px 8px', fontWeight: '600' },
    text: t('nav.events'),
  }));
  const list = state.notifications || [];
  if (!list.length) {
    popover.appendChild(h('div.item', { text: t('home.attentionNone') }));
  } else {
    for (const item of list.slice(0, 6)) {
      popover.appendChild(h('button.item', {
        type: 'button',
        onclick: () => {
          closePopovers();
          if (item.event_id) navigate(`#/events/${encodeURIComponent(item.event_id)}`);
        },
      }, h('span.dot', { class: item.pending ? 'warn' : 'info' }),
      h('span.truncate', { text: item.text || '' }),
      // 第 28 轮：门控时明确标“尚未正式发布”，不能看起来像正式告警。
      item.gate && item.gate.gated === true
        ? h('span.gate-badge', {
          'data-testid': 'bell-gate',
          'data-gate-state': 'gated',
          text: t('events.gateNotPublished'),
          title: t('events.gateNotPublishedNote'),
        })
        : null,
      h('span.meta', { text: item.time || '' })));
    }
  }
  popover.appendChild(h('div.sep'));
  popover.appendChild(h('button.item', {
    type: 'button',
    onclick: () => { closePopovers(); navigate('#/events?status=attention'); },
  }, t('home.attentionMore'), h('span.meta', null, icon('chevron-right', 'sm'))));
  const rect = anchor.getBoundingClientRect();
  popover.style.top = `${rect.bottom + 6}px`;
  popover.style.right = `${Math.max(12, window.innerWidth - rect.right)}px`;
  document.getElementById('portal').appendChild(popover);
  bellPopover = registerPopover(popover);
}

async function copyDiagnostics() {
  // 复制出去的内容会被贴到 issue / 群里，**默认脱敏**：
  // 本机页面仍显示真实路径（便于用户认来源），但复制的副本不含
  // 用户名、绝对路径、URL 凭据与查询串、路径令牌。
  // 脱敏由后端 redact_payload 统一提供，前端不重复实现。
  const health = (state.health && typeof state.health === 'object')
    ? { ...state.health,
        runtime: state.health.runtime_public || state.health.runtime }
    : state.health;
  const payload = {
    at: new Date().toISOString(),
    route: window.location.hash,
    ready: state.ready,
    connection: state.connection,
    health,
    summary: state.summary,
    cameras: state.cameras,
  };
  try {
    await navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
    toast(t('advanced.copied'));
  } catch (error) {
    toast(t('error.unreadable'), { tone: 'warn' });
  }
}

/**
 * @param {{route: object, searchValue?: string, onSearch?: Function,
 *          pendingCount?: number}} options
 */
export function renderTopbar(node, options) {
  const opts = options || {};
  const route = opts.route || { name: 'home' };
  closePopovers();
  node.replaceChildren();

  if (route.name === 'advanced') {
    const crumb = h('div.crumb');
    const crumbButton = h('button', {
      type: 'button', 'data-testid': 'crumb-settings',
      onclick: () => navigate('#/settings/understanding'),
    }, t('advanced.crumb'));
    crumb.appendChild(crumbButton);
    crumb.appendChild(icon('chevron-right', 'sm'));
    node.appendChild(h('div.title-block', null, crumb,
      h('h1', { text: t('advanced.title') })));
  } else {
    const key = TITLES[route.name] || 'nav.home';
    node.appendChild(h('h1', { 'data-testid': 'page-title', text: t(key) }));
  }

  const placeholder = route.name === 'playback' ? t('search.placeholderPlayback')
    : route.name === 'settings' || route.name === 'advanced' ? t('search.placeholderSettings')
      : t('search.placeholder');
  node.appendChild(searchBox({ placeholder, value: opts.searchValue || '',
    onSubmit: opts.onSearch }));

  // 顶栏是三列 grid：左标题 / 中搜索 / 右操作区。右区整体靠右，
  // 搜索框的位置不随按钮多少左右漂移。
  const right = h('div.tb-right');
  if (route.name === 'advanced') {
    right.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'copy-diagnostics',
      onclick: () => copyDiagnostics(),
    }, icon('copy', 'sm'), t('advanced.copyDiagnostics')));
    right.appendChild(h('button.btn.sm', {
      type: 'button', 'data-testid': 'open-data-dir-top',
      onclick: () => openDataDir(),
    }, icon('folder-open', 'sm'), t('advanced.openDataDir')));
  }

  const pill = statusText();
  const pillNode = h('button.status-pill', {
    type: 'button',
    'data-popover-anchor': 'status',
    'data-testid': 'status-pill',
    'data-tone': pill.tone,
    'aria-label': pill.text,
    onclick: (event) => {
      event.stopPropagation();
      capsuleClick(event.currentTarget);
    },
  }, h('span.dot', { class: pill.tone === 'ok' ? null : pill.tone }),
  h('span', { text: pill.text }));
  right.appendChild(pillNode);

  const pending = Number(opts.pendingCount || 0);
  const bell = h('button.icon-btn', {
    type: 'button',
    'data-popover-anchor': 'bell',
    'aria-label': t('nav.events'),
    'data-testid': 'bell',
    onclick: (event) => {
      event.stopPropagation();
      bellClick(event.currentTarget);
    },
  }, icon('bell'));
  if (pending > 0) {
    bell.appendChild(h('span.badge-count', { text: String(Math.min(pending, 99)) }));
  }
  right.appendChild(bell);
  node.appendChild(right);
  return node;
}

export default { renderTopbar };
