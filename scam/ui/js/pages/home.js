// pages/home.js —— 首页：实时画面 + 需要关注 + 今天摘要。
//
// 快照统一 2 秒轮询（页面隐藏时暂停；连续 5 次失败降为 10 秒），优先用
// 合并接口 /api/snapshots 一次拿到所有格的状态与画面地址——画面地址由后端
// 给出，前端不拼路径。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { cameraStatusOf } from '../lib/states.js';
import { cameraTile } from '../components/camera-tile.js';
import { stateTag } from '../components/state-tag.js';
import {
  emptyState, loadingState, errorState,
} from '../components/empty-state.js';
import { clock, dateLabel, duration as fmtDuration, timeWithDay }
  from '../lib/format.js';
import { cameraLabel } from '../lib/cameras.js';
import { currentRoute } from '../router.js';

const LAYOUT_ORDER = ['single', '2x2', '1p5', '3x3'];
const LAYOUT_ICON = { single: 'square', '2x2': 'grid-2x2', '3x3': 'grid-3x3' };
const LAYOUT_LABEL = {
  single: 'layoutSingle', '2x2': 'layout2x2', '1p5': 'layout1p5',
  '3x3': 'layout3x3',
};
const LAYOUT_KEY = 'scam.ui.home.layout';

let pollTimer = null;
let summaryTimer = null;
let pollDelay = 2000;
let failures = 0;
let snapshots = [];
let cameras = [];
let summary = null;
let focusId = null;
let ctxRef = null;
let camerasError = null;
let summaryError = null;
let mountSeq = 0;

function defaultLayout(total) {
  if (total <= 1) return 'single';
  if (total <= 4) return '2x2';
  if (total <= 6) return '1p5';
  return '3x3';
}

function readLayout() {
  try {
    const stored = localStorage.getItem(LAYOUT_KEY);
    if (LAYOUT_ORDER.includes(stored)) return stored;
  } catch (error) { /* 存储不可用时按默认 */ }
  return null;
}

function writeLayout(layout) {
  try { localStorage.setItem(LAYOUT_KEY, layout); } catch (error) { /* 忽略 */ }
}

function activeLayout() {
  return readLayout() || defaultLayout((cameras || []).length);
}

function gridClass(layoutKey) {
  if (layoutKey === 'single') return 'grid-single';
  if (layoutKey === '2x2') return 'grid-2x2';
  if (layoutKey === '3x3') return 'grid-3x3';
  return 'grid-1p5';
}

function snapshotFor(id) {
  return (snapshots || []).find((row) => row.camera === id) || null;
}

function orderFor(list, layoutKey) {
  const rows = list.slice();
  if (layoutKey === '1p5') {
    rows.sort((a, b) => Number(b.today_events || 0) - Number(a.today_events || 0));
  }
  return rows;
}

function renderTile(camera, layoutKey, index) {
  const shot = snapshotFor(camera.id);
  const merged = { ...camera, ...(shot || {}) };
  const status = cameraStatusOf(merged);
  const since = merged.last_change_s;
  // 第 49 轮：detector_unavailable 的画面是真实的，必须继续显示。
  // 此前 hasFrame 只认 online，检测装不上时画面被当成"无帧"藏掉。
  const hasPreview = shot ? Boolean(shot.url)
    : Boolean(camera.frame_url);
  const liveStates = ['online', 'stalled', 'detector_unavailable'];
  return cameraTile({
    camera: merged,
    hasFrame: liveStates.includes(status) && hasPreview,
    frameUrl: shot ? shot.url : camera.frame_url,
    lastChangeS: since === null || since === undefined ? null : Number(since),
    selected: focusId === camera.id,
    big: layoutKey === '1p5' && index === 0,
    onClick: (id) => ctxRef.navigate(`#/home?focus=${encodeURIComponent(id)}`),
    onFullscreen: (id) => ctxRef.navigate(`#/home?focus=${encodeURIComponent(id)}`),
    onRetry: () => refreshSnapshots(),
  });
}

function paintGrid() {
  const host = document.getElementById('home-grid');
  if (!host) return;
  if (camerasError && !(cameras || []).length) {
    // 读取失败不能画成"还没有添加摄像头"——那会让用户以为摄像头丢了。
    host.replaceChildren(errorState({
      testid: 'home-grid-error',
      onRetry: () => refreshHome(),
    }));
    setReady(host, 'error');
    return;
  }
  const layoutKey = focusId ? 'single' : activeLayout();
  const rows = orderFor(cameras || [], layoutKey);
  let visible = rows;
  let more = 0;
  if (focusId) {
    visible = rows.filter((row) => row.id === focusId);
  } else if (rows.length > 9) {
    visible = rows.slice(0, 9);
    more = rows.length - 9;
  }
  const grid = h('div', { class: gridClass(layoutKey), 'data-layout': layoutKey });
  visible.forEach((camera, index) => {
    grid.appendChild(renderTile(camera, layoutKey, index));
  });
  if (!visible.length) {
    grid.appendChild(emptyState({
      icon: 'cctv',
      title: t('home.empty'),
      detail: t('home.emptyHint'),
      action: { label: t('home.emptyAction'), onClick: () => ctxRef.navigate('#/devices/add') },
      testid: 'home-empty',
    }));
  }
  host.replaceChildren(grid);
  if (more > 0) {
    host.appendChild(h('div', {
      'data-testid': 'home-more',
      style: { fontSize: '12px', color: 'var(--text-3)', marginTop: '8px' },
      text: t('home.more', { n: more }),
    }));
  }
  const meta = document.getElementById('home-cameras-meta');
  if (meta) meta.textContent = t('common.camerasCount', { n: rows.length });
  const seg = document.getElementById('home-layout');
  if (seg) {
    for (const button of seg.querySelectorAll('button')) {
      button.classList.toggle('on', button.dataset.layout === layoutKey);
    }
  }
  const focusBar = document.getElementById('home-focus-bar');
  if (focusBar) focusBar.hidden = !focusId;
  setReady(host, 'ready');
}

function renderAttention() {
  const host = document.getElementById('home-attention');
  if (!host) return;
  if (summaryError) {
    host.replaceChildren(errorState({
      testid: 'home-attention-error',
      onRetry: () => refreshSummary(),
    }));
    setReady(host, 'error');
    return;
  }
  const attention = (summary && summary.attention) || [];
  const wrap = h('div');
  wrap.appendChild(h('div.sec-h', {
    style: { marginTop: 'auto', paddingTop: '20px' },
  }, h('h2', { text: t('home.attention') }),
  h('span.meta', { text: t('home.attentionMeta', { n: 3 }) }),
  h('span.spacer'),
  h('button.link', {
    type: 'button',
    onclick: () => ctxRef.navigate('#/events?status=attention'),
  }, t('home.attentionMore'), icon('chevron-right', 'sm'))));
  if (!attention.length) {
    wrap.appendChild(h('div', {
      style: { fontSize: '13px', color: 'var(--text-3)', padding: '12px 2px' },
      text: t('home.attentionNone'),
      'data-testid': 'attention-none',
    }));
  } else {
    const grid = h('div.attn');
    for (const item of attention.slice(0, 3)) {
      const card = h('button.acard', {
        type: 'button',
        'data-testid': 'attention-card',
        'data-event-id': item.event_id || '',
        onclick: () => ctxRef.navigate(`#/events/${encodeURIComponent(item.event_id)}`),
      });
      const thumb = h('div.thumb', { style: { width: '120px', height: '68px' } });
      if (item.thumb_url) {
        thumb.appendChild(h('img', {
          src: item.thumb_url, alt: '', loading: 'lazy',
          style: { position: 'absolute', inset: '0', width: '100%',
            height: '100%', objectFit: 'cover' },
        }));
      } else {
        thumb.appendChild(h('div.scene'));
      }
      card.appendChild(thumb);
      // 第 27 轮：关注卡片同样标门控。
      if (item.gate && item.gate.gated === true) {
        card.setAttribute('data-gate-state', 'gated');
        card.appendChild(h('span.gate-badge', {
          'data-testid': 'attention-gate',
          text: t('events.gateNotPublished'),
        }));
      }
      const body = h('div', { style: { minWidth: '0' } });
      body.appendChild(h('div.t', {
        text: item.text || t('events.fallbackNoDuration', {
          time: clock(item.t_start),
        }),
      }));
      const meta = h('div.m');
      meta.appendChild(stateTag(item.reason === 'pending' ? 'pending' : 'failed',
        { withIcon: false }));
      meta.appendChild(h('span.truncate', {
        // 跨天的旧事件必须带日期，否则「01:40」会被读成今天凌晨。
        text: `${cameraLabel(item)} · ${timeWithDay(item.t_start, Date.now() / 1000)}`,
      }));
      body.appendChild(meta);
      card.appendChild(body);
      grid.appendChild(card);
    }
    wrap.appendChild(grid);
  }
  host.replaceChildren(wrap);
  setReady(host, 'ready');
}

function statCell(value, suffix, label, warn) {
  const valueNode = h('div.v.num', { class: warn ? 'warn' : null });
  if (value === null || value === undefined) {
    valueNode.textContent = t('common.dash');
    valueNode.title = t('home.statUnavailable');
  } else {
    valueNode.textContent = String(value);
    if (suffix !== null && suffix !== undefined) {
      valueNode.appendChild(h('small', { text: `/${suffix}` }));
    }
  }
  return h('div.stat', null, valueNode, h('div.k', { text: label }));
}

function renderPanel() {
  const host = document.getElementById('home-panel');
  if (!host) return;
  const data = summary || { available: false };
  const panel = h('aside.card.panel', { 'data-testid': 'today-panel' });
  const header = h('div');
  header.appendChild(h('div.sec-h', { style: { marginBottom: '12px' } },
    h('h2', { text: t('home.today') }),
    h('span.meta', { text: t('home.todaySince', {
      date: dateLabel(data.start || Date.now() / 1000),
    }) })));
  const stats = h('div.stats');
  stats.appendChild(statCell(data.total, null, t('home.statEvents'), false));
  stats.appendChild(statCell(data.pending, null, t('home.statPending'), true));
  stats.appendChild(statCell(data.online,
    data.camera_total, t('home.statOnline'), false));
  header.appendChild(stats);
  const compare = data.compare;
  if (compare && compare.level !== 'unknown') {
    const key = compare.level === 'more' ? 'compareMore'
      : compare.level === 'less' ? 'compareLess' : 'compareNormal';
    header.appendChild(h('div.cmp', null, icon('activity', 'sm'),
      h('span.truncate', { text: t(`home.${key}`, { n: compare.median }) })));
  } else {
    header.appendChild(h('div.cmp', null, icon('activity', 'sm'),
      h('span.truncate', { text: t('home.compareUnknown') })));
  }
  panel.appendChild(header);

  // 候选提示独立于正式事件时间线；这里不提供告警确认或推送操作。
  const hints = Array.isArray(data.candidate_hints) ? data.candidate_hints : [];
  if (hints.length) {
    const section = h('section', { 'data-testid': 'candidate-hints',
      style: { margin: '12px 0' } },
    h('div.sec-h', null, h('h2', { style: { fontSize: '13px' },
      text: t('home.candidateTitle') })));
    const statusText = {
      active: t('home.candidateActive'),
      retracted: t('home.candidateRetracted'),
      confirmed_followup: t('home.candidateFollowup'),
    };
    for (const item of hints) {
      section.appendChild(h('div.it', {
        'data-testid': 'candidate-hint',
        'data-hint-id': item.hint_id,
        'data-status': item.status,
      }, h('span.time.num', { text: clock(item.hinted_at) }),
      h('div', { style: { minWidth: '0' } },
        h('div.tx', { text: t('home.candidateRow', {
          cls: item.cls, status: statusText[item.status] || item.status,
        }) }),
        h('div.cm', { text: t('home.candidateMeta', {
          camera: item.camera_id, zone: item.zone_id,
          first: timeWithDay(item.first_detected_at),
          threshold: item.threshold_s,
        }) }))));
    }
    panel.appendChild(section);
  }

  const hourBlock = h('div');
  hourBlock.appendChild(h('div.sec-h', { style: { marginBottom: '8px' } },
    h('h2', { style: { fontSize: '13px' }, text: t('home.byHour') })));
  const hours = h('div.hours', { 'data-testid': 'by-hour' });
  const values = Array.isArray(data.by_hour) ? data.by_hour : null;
  const nowHour = new Date().getHours();
  const maxValue = values ? Math.max(1, ...values) : 1;
  for (let hour = 0; hour < 24; hour += 1) {
    const value = values ? values[hour] : 0;
    const future = hour > nowHour;
    hours.appendChild(h('i', {
      class: future ? 'f' : null,
      style: { height: `${future ? 2 : Math.max(2, (value / maxValue) * 100)}%` },
      title: t('home.hourTitle', { n: hour,
        value: values ? value : t('common.dash') }),
    }));
  }
  hourBlock.appendChild(hours);
  hourBlock.appendChild(h('div.hl', null,
    h('span', { text: t('home.hourMark', { n: 0 }) }),
    h('span', { text: '6' }),
    h('span', { text: '12' }), h('span', { text: '18' }),
    h('span', { text: '24' })));
  panel.appendChild(hourBlock);

  const catBlock = h('div');
  catBlock.appendChild(h('div.sec-h', { style: { marginBottom: '10px' } },
    h('h2', { style: { fontSize: '13px' }, text: t('home.byCategory') }),
    h('span.spacer'),
    h('span.meta', { text: t('home.byCategoryNote') })));
  const keys = ['object', 'vehicle', 'animal', 'person', 'scene'];
  const byCategory = data.by_category || null;
  const pairs = byCategory
    ? keys.map((key) => [key, Number(byCategory[key] || 0)])
      .filter(([, value]) => value > 0)
      .sort((a, b) => b[1] - a[1]) : [];
  const categoryTotal = pairs.reduce((sum, item) => sum + item[1], 0);
  if (!data.available) {
    catBlock.appendChild(h('div.faint', { style: { fontSize: '12px' },
      text: t('home.statUnavailable') }));
  } else if (categoryTotal < 3) {
    catBlock.appendChild(h('div.faint', { style: { fontSize: '12px' },
      text: t('home.byCategoryTooFew') }));
  } else {
    const cats = h('div.cats');
    const maxCat = Math.max(1, ...pairs.map((item) => item[1]));
    for (const [key, value] of pairs.slice(0, 5)) {
      cats.appendChild(h('div.cat', null,
        h('span', { text: t(`cat.${key}`) }),
        h('span.bar', null, h('i', {
          style: { width: `${Math.max(4, (value / maxCat) * 100)}%` },
        })),
        h('span.c.num', { text: String(value) })));
    }
    catBlock.appendChild(cats);
  }
  panel.appendChild(catBlock);

  const timelineBlock = h('div', { style: { flex: '1', minHeight: '0' } });
  timelineBlock.appendChild(h('div.sec-h', { style: { marginBottom: '4px' } },
    h('h2', { style: { fontSize: '13px' }, text: t('home.timeline') })));
  const tl = h('div.tl');
  const recent = Array.isArray(data.events) ? data.events : [];
  if (!recent.length) {
    tl.appendChild(h('div.faint', { style: { fontSize: '12px' },
      text: t('home.noEventsToday') }));
  }
  for (const item of recent) {
    tl.appendChild(h('button.it', {
      type: 'button',
      'data-event-id': item.event_id || '',
      onclick: () => ctxRef.navigate(`#/events/${encodeURIComponent(item.event_id)}`),
    }, h('span.time.num', { text: clock(item.t_start) }),
    h('span.rail2', null, h('b', { class: item.pending ? 'w' : null })),
    h('div', { style: { minWidth: '0' } },
      h('div.tx', {
        text: item.text || t('events.fallbackCame', { time: clock(item.t_start) }),
      }),
      h('div.cm', {
        text: `${cameraLabel(item)} · ${
          item.t_end
            ? fmtDuration(Number(item.t_end) - Number(item.t_start))
            : t('common.ongoing')}`,
      }))));
  }
  timelineBlock.appendChild(tl);
  panel.appendChild(timelineBlock);
  // 今天 0 个事件时不写「查看今天全部 0 个事件」（假动作），改为不显示或
  // 给一个中性的「查看全部事件」。
  const total = Number(data.total);
  const hasTotal = Number.isFinite(total);
  if (!hasTotal || total > 0) {
    panel.appendChild(h('button.link', {
      type: 'button',
      style: { justifyContent: 'center' },
      'data-testid': 'today-view-all',
      onclick: () => ctxRef.navigate('#/events'),
    }, hasTotal
      ? t('home.viewAll', { n: total })
      : t('home.viewAllAny'), icon('arrow-right', 'sm')));
  }
  host.replaceChildren(panel);
  setReady(host, summaryError ? 'error' : 'ready');
}

function schedule() {
  if (pollTimer) clearTimeout(pollTimer);
  if (document.visibilityState !== 'visible') return;
  pollTimer = setTimeout(() => refreshSnapshots(), pollDelay);
}

async function refreshSnapshots() {
  const seq = mountSeq;
  const ids = (cameras || []).map((row) => row.id);
  try {
    const payload = await api.snapshots({
      ids: ids.join(','), w: 640,
    });
    snapshots = payload && payload.snapshots ? payload.snapshots : [];
    failures = 0;
    pollDelay = 2000;
  } catch (error) {
    failures += 1;
    if (failures >= 5) pollDelay = 10000;
  }
  if (seq !== mountSeq) return;
  paintGrid();
  schedule();
}

async function refreshSummary() {
  const seq = mountSeq;
  try {
    summary = await api.summary({});
    // 后端明确说"读不到"（available=false）也是失败，不是"今天没有事"。
    summaryError = summary && summary.available === false
      ? { unavailable: summary.reason || 'summary_unavailable' } : null;
  } catch (error) {
    summary = null;
    summaryError = error;
  }
  if (seq !== mountSeq) return;
  renderPanel();
  renderAttention();
}

/** 重新拉首页三块数据（用户点「重试」或首次进入时用）。 */
async function refreshHome() {
  const seq = mountSeq;
  try {
    const payload = await api.uiCameras();
    cameras = (payload && payload.cameras) || [];
    camerasError = null;
  } catch (error) {
    cameras = [];
    camerasError = error;
  }
  if (seq !== mountSeq) return;
  await refreshSummary();
  if (seq !== mountSeq) return;
  paintGrid();
  await refreshSnapshots();
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  mountSeq += 1;
  focusId = ctx.route.params.focus || null;
  view.classList.add('flush');
  const wrap = h('div.home');
  const left = h('div.left');
  const header = h('div.home-head');
  const head = h('div.sec-h', null,
    h('h2', { text: t('home.liveTitle') }),
    h('span.meta', { id: 'home-cameras-meta' }),
    h('span.spacer'));
  const seg = h('div.seg', {
    id: 'home-layout', role: 'group', 'aria-label': t('home.layout'),
  });
  for (const key of LAYOUT_ORDER) {
    const label = t(`home.${LAYOUT_LABEL[key]}`);
    if (key === '1p5') {
      seg.appendChild(h('button', {
        type: 'button', dataset: { layout: key }, text: label, title: label,
        onclick: () => { writeLayout(key); paintGrid(); },
      }));
    } else {
      seg.appendChild(h('button', {
        type: 'button', dataset: { layout: key }, title: label,
        'aria-label': label,
        onclick: () => { writeLayout(key); paintGrid(); },
      }, icon(LAYOUT_ICON[key], 'sm')));
    }
  }
  head.appendChild(seg);
  head.appendChild(h('button.btn.ghost.sm', {
    type: 'button',
    onclick: () => ctx.navigate('#/devices'),
  }, t('home.allCameras'), icon('chevron-down', 'sm')));
  header.appendChild(head);
  header.appendChild(h('div#home-focus-bar', { hidden: true,
    style: { marginBottom: '8px' } },
  h('button.btn.ghost.sm', {
    type: 'button',
    onclick: () => ctx.navigate('#/home'),
  }, icon('chevron-left', 'sm'), t('home.focusBack'))));
  left.appendChild(header);
  const gridHost = h('div#home-grid', { 'data-ready': 'loading' });
  gridHost.appendChild(loadingState({ testid: 'home-grid-loading' }));
  const attentionHost = h('div#home-attention', { 'data-ready': 'loading' });
  attentionHost.appendChild(loadingState({ testid: 'home-attention-loading' }));
  left.appendChild(gridHost);
  left.appendChild(attentionHost);
  const panelHost = h('div#home-panel', { 'data-ready': 'loading' });
  panelHost.appendChild(loadingState({ testid: 'home-panel-loading' }));
  wrap.appendChild(left);
  wrap.appendChild(panelHost);
  view.replaceChildren(wrap);

  await refreshHome();
  summaryTimer = setInterval(() => {
    if (document.visibilityState === 'visible') refreshSummary();
  }, 30000);
  const onKey = (event) => {
    if (event.key === 'Escape' && currentRoute().params.focus) ctx.navigate('#/home');
  };
  document.addEventListener('keydown', onKey);
  return () => {
    if (pollTimer) clearTimeout(pollTimer);
    if (summaryTimer) clearInterval(summaryTimer);
    document.removeEventListener('keydown', onKey);
  };
}

export function onStream() {
  if (ctxRef) refreshSnapshots();
}

/** 恢复可见：重新开始快照轮询（隐藏时轮询会停，不能等下一次路由切换）。 */
export function onVisible() {
  if (!ctxRef) return;
  refreshSummary();
  refreshSnapshots();
}

export default { mount, onStream };
