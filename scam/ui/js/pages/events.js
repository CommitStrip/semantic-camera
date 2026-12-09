// pages/events.js —— 事件页：筛选 + 常驻双栏（列表 + 详情）。
//
// 宽度 < 1280 时右栏收起，点行打开 480 抽屉（关闭后保留筛选与滚动位置）。
// 列表使用游标分页（每批 30 条），滚动到底自动加载下一批。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { eventRow } from '../components/event-row.js';
import { renderEventDetail } from '../components/event-detail.js';
import {
  emptyState, loadingState, errorState,
} from '../components/empty-state.js';
import { openDrawer } from '../components/drawer.js';
import { openDialog } from '../components/dialog.js';
import { toast } from '../components/toast.js';
import { setHashSilently, currentRoute } from '../router.js';
import { dayKey, dayLabel, dateLabel } from '../lib/format.js';
import { cameraLabel } from '../lib/cameras.js';

const PAGE = 30;
const FILTER_KEY = 'scam.ui.events.filters';

let ctxRef = null;
let list = [];
let counts = {};
let nextCursor = null;
let selectedId = null;
let detail = null;
//: 进行中的列表请求。同一时刻只发一条，避免并发覆盖 list 与游标。
let loadingPromise = null;
//: 请求进行中到达的刷新：合并成"这一轮结束后再拉一次"，绝不静默丢弃。
//: 丢弃的后果很具体：后端换了进程（boot_id 变了）时的全量重拉，如果正好撞上
//: 一条进行中的请求，就会被跳过；而那次推送只有一次，列表就永远停在旧数据上
//: （浏览器验收 test_backend_restart_does_not_swallow_new_events 即此）。
let pendingLoad = null;
let term = null;
let scrollTop = 0;
let matchedTotal = null;
let loadError = null;
let mountSeq = 0;
let foldConsecutive = true;
const expandedClusters = new Set();

function eventSpan(row) {
  const s = Number(row && row.t_start);
  const e = Number(row && (row.t_end || row.t_last || row.t_start));
  const start = Number.isFinite(s) ? s : 0;
  const end = Number.isFinite(e) ? Math.max(start, e) : start;
  return [start, end];
}

function isLinkedPair(newer, older) {
  const ep = newer && newer.episode;
  return Boolean(ep && ep.same_as_prev === true && older && ep.prev_id === older.event_id);
}

function clusterByEpisode(rows) {
  const clusters = [];
  let cur = null;
  let prevRow = null;
  for (const row of rows) {
    const [start, end] = eventSpan(row);
    const sameCamera = cur && cur.cameraId === row.camera_id;
    let linkReason = null;
    if (sameCamera && prevRow) {
      if (isLinkedPair(prevRow, row)) {
        linkReason = (prevRow.episode && prevRow.episode.reason) || '';
      } else if (isLinkedPair(row, prevRow)) {
        linkReason = (row.episode && row.episode.reason) || '';
      }
    }
    if (sameCamera && linkReason !== null) {
      cur.items.push(row);
      cur.minStart = Math.min(cur.minStart, start);
      cur.maxEnd = Math.max(cur.maxEnd, end);
      if (!cur.reason && linkReason) cur.reason = linkReason;
      prevRow = row;
      continue;
    }
    cur = { cameraId: row.camera_id, minStart: start, maxEnd: end,
      items: [row], reason: '' };
    clusters.push(cur);
    prevRow = row;
  }
  return clusters;
}

function readFilters() {
  try {
    const raw = localStorage.getItem(FILTER_KEY);
    if (raw) return JSON.parse(raw);
  } catch (error) { /* 忽略 */ }
  return {};
}

function writeFilters(params) {
  try {
    localStorage.setItem(FILTER_KEY, JSON.stringify({
      camera: params.camera || '',
      category: params.category || '',
      status: params.status || 'all',
    }));
  } catch (error) { /* 忽略 */ }
}

function filtersFromRoute(route) {
  const saved = readFilters();
  const params = route.params || {};
  return {
    day: params.day || '',
    camera: params.camera || saved.camera || '',
    category: params.category || saved.category || '',
    status: params.status || saved.status || 'all',
    order: params.order || 'newest',
    q: params.q || '',
  };
}

function queryFor(filters, cursor) {
  const query = {
    camera: filters.camera || undefined,
    category: filters.category || undefined,
    status: filters.status && filters.status !== 'all' ? filters.status : undefined,
    q: filters.q || undefined,
    cursor: cursor || undefined,
    limit: PAGE,
  };
  // 第 29 轮：排序必须传给后端，否则它一律按最新在前返回。
  if (filters.order === 'oldest') query.order = 'oldest';
  if (filters.day) query.day = filters.day;
  return query;
}

function groupByDay(rows) {
  const groups = [];
  let current = null;
  for (const row of rows) {
    const key = dayKey(row.t_start);
    if (!current || current.key !== key) {
      current = { key, rows: [] };
      groups.push(current);
    }
    current.rows.push(row);
  }
  return groups;
}

function filtersBar(filters) {
  const wrap = h('div.filters');
  const selectStyle = { background: 'none', border: '0', color: 'inherit',
    fontSize: '13px', outline: 'none', fontWeight: '600',
    maxWidth: '180px' };

  const today = dayKey(Date.now() / 1000);
  const yesterday = dayKey(Date.now() / 1000 - 86400);
  const dateOptions = [h('option', { value: '', text: t('events.filterDateAll') })];
  const seenDays = new Set(['']);
  for (const [value, label] of [[today, t('common.today')],
    [yesterday, t('common.yesterday')]]) {
    dateOptions.push(h('option', { value, text: label }));
    seenDays.add(value);
  }
  if (filters.day && !seenDays.has(filters.day)) {
    dateOptions.push(h('option', {
      value: filters.day, text: dateLabel(filters.day, { weekday: true }),
    }));
  }
  const daySel = h('select', {
    'data-testid': 'filter-day',
    'aria-label': t('events.filterDate'),
    style: selectStyle,
    onchange: (event) => updateFilters(filters, { day: event.target.value }),
  }, ...dateOptions);
  daySel.value = filters.day || '';
  wrap.appendChild(h('span.chip', null, icon('calendar', 'sm'), daySel));

  const cameraSel = h('select', {
    'data-testid': 'filter-camera',
    'aria-label': t('events.filterCamera'),
    style: selectStyle,
    onchange: (event) => updateFilters(filters, { camera: event.target.value }),
  }, h('option', { value: '', text: t('events.filterCameraAll') }));
  const cameras = (window.__ui && window.__ui.state.cameras) || [];
  for (const row of cameras) {
    cameraSel.appendChild(h('option', {
      value: row.id, text: cameraLabel(row),
    }));
  }
  if (filters.camera && !cameras.some((row) => row.id === filters.camera)) {
    cameraSel.appendChild(h('option', {
      value: filters.camera, text: t('camera.removed'),
    }));
  }
  cameraSel.value = filters.camera || '';
  wrap.appendChild(h('span.chip', null, icon('cctv', 'sm'), cameraSel));

  const categorySel = h('select', {
    'data-testid': 'filter-category',
    'aria-label': t('events.filterCategory'),
    style: selectStyle,
    onchange: (event) => updateFilters(filters, { category: event.target.value }),
  }, h('option', { value: '', text: t('events.filterCategoryAll') }),
  ...['object', 'vehicle', 'animal', 'person', 'scene'].map((key) =>
    h('option', { value: key, text: t(`cat.${key}`) })));
  categorySel.value = filters.category || '';
  wrap.appendChild(h('span.chip', null,
    h('span', { text: t('events.filterCategory') }), categorySel));

  wrap.appendChild(h('span.gap'));

  const statuses = [
    ['all', 'filterStatusAll', counts.all],
    ['pending', 'filterStatusPending', counts.pending],
    ['confirmed', 'filterStatusConfirmed', counts.confirmed],
    ['unfinished', 'filterStatusUnfinished', counts.unfinished],
  ];
  for (const [key, labelKey, value] of statuses) {
    wrap.appendChild(h('button.chip', {
      type: 'button',
      class: filters.status === key ? 'on' : null,
      'data-testid': `filter-status-${key}`,
      onclick: () => updateFilters(filters, { status: key }),
    }, h('b', { text: t(`events.${labelKey}`) }),
    value === null || value === undefined ? null
      : h('span.n', { text: String(value) })));
  }
  wrap.appendChild(h('button.chip', {
    type: 'button',
    class: foldConsecutive ? 'on' : null,
    'data-testid': 'events-fold-toggle',
    onclick: () => {
      foldConsecutive = !foldConsecutive;
      const fh = document.getElementById('events-filters');
      if (fh) fh.replaceChildren(filtersBar(filters));
      repaintList(filters);
    },
  }, h('b', { text: t('events.foldToggle') })));
  wrap.appendChild(h('span.spacer'));
  wrap.appendChild(h('button.btn.ghost.sm', {
    type: 'button',
    onclick: () => updateFilters(filters, {
      order: filters.order === 'newest' ? 'oldest' : 'newest',
    }),
  }, t(filters.order === 'oldest' ? 'events.sortOldest' : 'events.sortNewest'),
  icon('chevron-down', 'sm')));
  return wrap;
}

function filterParams(filters) {
  const params = {};
  if (filters.camera) params.camera = filters.camera;
  if (filters.category) params.category = filters.category;
  if (filters.status && filters.status !== 'all') params.status = filters.status;
  if (filters.day) params.day = filters.day;
  if (filters.order && filters.order !== 'newest') params.order = filters.order;
  if (filters.q) params.q = filters.q;
  return params;
}

function detailHash(eventId, filters) {
  // 选中事件时保留筛选与搜索条件：刷新/分享后仍是同一个视图。
  const search = new URLSearchParams(filterParams(filters)).toString();
  return `#/events/${encodeURIComponent(eventId)}${search ? `?${search}` : ''}`;
}

function updateFilters(filters, patch) {
  const next = { ...filters, ...patch };
  // 第 29 轮：改排序或改筛选都换了一套结果集，旧游标必须清空，
  // 否则会从"新排序下的旧位置"接着取，出现重复或漏项。
  nextCursor = null;
  writeFilters(next);
  const search = new URLSearchParams(filterParams(next)).toString();
  ctxRef.navigate(`#/events${search ? `?${search}` : ''}`);
}

function searchStrip(filters) {
  if (!filters.q) return null;
  // 命中数必须是这次搜索的命中数，不是全库事件数。
  const hit = matchedTotal;
  return h('div.searchbar', { 'data-testid': 'search-strip' },
    icon('search', 'sm'),
    h('span', {
      text: hit === null || hit === undefined
        ? t('events.searchHitNote', { q: filters.q })
        : t('search.hit', { q: filters.q, n: hit }),
    }),
    h('span.spacer'),
    h('button.link', {
      type: 'button',
      onclick: () => updateFilters(filters, { q: '' }),
    }, t('search.clear')));
}

function paintListInto(host, filters) {
  if (!host) return;
  const scroll = host.scrollTop;
  host.replaceChildren();
  if (loadError) {
    // 读取失败就是读取失败，不能显示成"还没有任何事件"。
    host.appendChild(errorState({
      testid: 'events-error',
      onRetry: () => refreshCurrent(filters),
    }));
    setReady(host, 'error');
    return;
  }
  if (!list.length) {
    const title = filters.q ? t('events.noResult')
      : (filters.camera || (filters.status && filters.status !== 'all'))
        ? t('events.noResult') : t('events.emptyAll');
    host.appendChild(emptyState({
      icon: filters.q ? 'search' : 'list-video',
      title,
      detail: filters.q ? t('search.noResultHint') : t('events.emptyAllHint'),
      testid: 'events-empty',
    }));
    setReady(host, 'ready');
    return;
  }
  for (const group of groupByDay(list)) {
    const first = group.rows[0].t_start;
    const relative = dayLabel(first);
    const absolute = dateLabel(first, { weekday: true });
    const left = relative === t('common.today') ||
      relative === t('common.yesterday')
      ? `${relative} · ${absolute}` : absolute;
    host.appendChild(h('div.grp', null,
      h('span', { text: left }),
      h('span.spacer'),
      h('span.n', { text: t('events.groupCount', { n: group.rows.length }) })));
    const clusters = foldConsecutive
      ? clusterByEpisode(group.rows)
      : group.rows.map((row) => {
        const [minStart, maxEnd] = eventSpan(row);
        return { cameraId: row.camera_id, minStart, maxEnd, items: [row], reason: '' };
      });
    for (const cluster of clusters) {
      if (cluster.items.length === 1) {
        const row = cluster.items[0];
        host.appendChild(eventRow({
          event: row,
          selected: row.event_id === selectedId,
          term: filters.q || null,
          onClick: (picked) => selectEvent(picked.event_id, filters),
        }));
        continue;
      }
      const lead = cluster.items[0];
      const clusterKey = lead.event_id;
      const isExpanded = expandedClusters.has(clusterKey);
      const anySelected = cluster.items.some((item) => item.event_id === selectedId);
      const combined = {
        ...lead,
        t_start: cluster.minStart,
        t_end: cluster.maxEnd,
        t_last: cluster.maxEnd,
      };
      const box = h('div.ev-cluster', { 'data-testid': 'event-cluster' });
      box.appendChild(eventRow({
        event: combined,
        selected: isExpanded ? lead.event_id === selectedId : anySelected,
        term: filters.q || null,
        onClick: (picked) => selectEvent(picked.event_id, filters),
      }));
      box.appendChild(h('div.ev-cluster-bar', null,
        h('span', { text: cluster.reason
          ? t('events.foldedBadgeWithReason', {
            n: cluster.items.length, reason: cluster.reason,
          })
          : t('events.foldedBadge', { n: cluster.items.length }) }),
        h('button.link', {
          type: 'button',
          'data-testid': 'cluster-toggle',
          onclick: () => {
            if (isExpanded) expandedClusters.delete(clusterKey);
            else expandedClusters.add(clusterKey);
            paintListInto(host, filters);
          },
        }, isExpanded
          ? t('events.foldedCollapse')
          : t('events.foldedExpand', { n: cluster.items.length }))));
      if (isExpanded) {
        const children = h('div.ev-cluster-children');
        for (const item of cluster.items.slice(1)) {
          children.appendChild(eventRow({
            event: item,
            selected: item.event_id === selectedId,
            term: filters.q || null,
            onClick: (picked) => selectEvent(picked.event_id, filters),
          }));
        }
        box.appendChild(children);
      }
      host.appendChild(box);
    }
  }
  if (nextCursor) {
    host.appendChild(h('div', {
      style: { padding: '12px', textAlign: 'center' },
    }, h('button.btn.sm', {
      type: 'button', 'data-testid': 'load-more',
      onclick: async () => {
        await loadPage(filters, nextCursor, true);
        paintListInto(host, filters);
      },
    }, t('events.loadMore'))));
  }
  host.scrollTop = Math.max(scroll, scrollTop);
  setReady(host, 'ready');
}

/**
 * 拉一页事件；返回的 Promise 覆盖"这一轮 + 期间排进来的下一轮"。
 *
 * 同一时刻只发一条请求（否则并发结果会互相覆盖 list 与游标）；期间到来的
 * 整表刷新不丢弃，合并成"这一轮结束后再拉一次"。调用方都等 Promise 结束后
 * 再重画，所以合并进来的那次不会被跳过。
 *
 * 以前是 ``if (loading) return;``：后端换进程（boot_id 变了）后的全量重拉
 * 如果正好撞上一条进行中的请求就会被跳过，而那次推送只有一次，列表于是
 * 永远停在旧数据上（浏览器验收 test_backend_restart_does_not_swallow_new_events）。
 */
async function loadPage(filters, cursor, append) {
  if (loadingPromise) {
    // 分页加载不排队（滚动到底重复触发没有意义）；整表刷新合并成一次。
    if (!append) pendingLoad = { filters, cursor: null, append: false };
    return loadingPromise;
  }
  let settle = null;
  loadingPromise = new Promise((resolve) => { settle = resolve; });
  try {
    let job = { filters, cursor, append };
    while (job) {
      ({ filters, cursor, append } = job);
      pendingLoad = null;
      try {
        const payload = await api.uiEvents(queryFor(filters, cursor));
        // 第 29 轮：后端明确说"事件库暂不可用"时，走故障态而不是空态。
        // 以前直接当空列表处理，用户看到"还没有任何事件"，误以为数据丢了。
        if (payload && payload.available === false) {
          const err = new Error(t('events.unavailable'));
          err.reason = payload.reason || 'convergence_unavailable';
          throw err;
        }
        const rows = payload && payload.events ? payload.events : [];
        if (append) list = list.concat(rows);
        else list = rows;
        counts = (payload && payload.counts) || {};
        nextCursor = payload ? payload.next_cursor : null;
        matchedTotal = payload && payload.matched !== undefined
          ? payload.matched : null;
        term = filters.q || null;
        loadError = null;
      } catch (error) {
        counts = {};
        nextCursor = null;
        matchedTotal = null;
        loadError = error;
        if (!append) list = [];
        toast(error && error.message ? error.message : t('error.unreadable'),
          { tone: 'danger' });
      }
      job = pendingLoad;
    }
  } finally {
    // 先放掉"进行中"标记，再唤醒等同一轮的调用方：它们醒来后可以立刻发起
    // 新的一轮，而不会撞上刚结束的旧 Promise。
    const done = settle;
    loadingPromise = null;
    if (done) done();
  }
}

async function selectEvent(eventId, filters) {
  selectedId = eventId;
  // 只改地址栏，不重建整页：列表滚动位置与筛选保持不变。
  setHashSilently(detailHash(eventId, filters));
  try {
    detail = await api.uiEventDetail(eventId);
  } catch (error) {
    detail = null;
  }
  if (isNarrow()) {
    openDrawerFor(filters);
  } else {
    renderDetailPane(filters);
  }
  repaintList(filters);
}

function renderDetailPane(filters) {
  const host = document.getElementById('events-detail');
  if (!host) return;
  renderEventDetail(host, detail, handlers(filters));
  const back = host.querySelector('.dh');
  if (back) host.classList.add('detail');
  setReady(host, detail ? 'ready' : 'empty');
}

function handlers(filters) {
  return {
    onConfirm: async (row) => {
      const pending = (row.notifications || []).find(
        (item) => item.kind === 'escalation' && !item.user_confirmed_at);
      if (!pending) {
        toast(t('events.confirmSeenDone'));
        return;
      }
      try {
        await api.confirmNotification(pending.notification_id);
        toast(t('events.confirmSeenDone'));
        await refreshCurrent(filters);
      } catch (error) {
        toast(t('events.submitPending'), { tone: 'warn' });
      }
    },
    onMisreport: async (row) => {
      try {
        await api.feedback({
          event_id: row.event_id,
          misreport: true,
          request_id: `ui-${row.event_id}-${Date.now()}`,
        });
        toast(t('events.markMisreportDone'));
        await refreshCurrent(filters);
      } catch (error) {
        toast(t('events.submitPending'), { tone: 'warn' });
      }
    },
    onRename: (row) => openRename(row, filters),
    onPlayback: (row) => {
      const params = new URLSearchParams({
        camera: row.camera || '',
        day: dayKey(row.t_start),
        t: String(Math.floor(Number(row.t_start))),
      });
      ctxRef.navigate(`#/playback?${params.toString()}`);
    },
    onDebug: (row) => {
      ctxRef.navigate(`#/advanced/debug?event=${encodeURIComponent(row.event_id)}`);
    },
    onCloudSettings: () => ctxRef.navigate('#/settings/understanding'),
  };
}

function openRename(row, filters) {
  const input = h('input', {
    type: 'text',
    placeholder: t('settings.factTextPlaceholder'),
    'data-testid': 'rename-input',
    style: { width: '100%' },
  });
  const dialog = openDialog({
    title: t('events.rename'),
    narrow: true,
    body: h('div.input', null, input),
    footer: h('div.row', { style: { marginLeft: 'auto' } },
      h('button.btn', { type: 'button', onclick: () => dialog.close() },
        t('common.cancel')),
      h('button.btn.primary', {
        type: 'button', 'data-testid': 'rename-save',
        onclick: async () => {
          const name = input.value.trim();
          if (!name) return;
          try {
            await api.feedback({
              event_id: row.event_id,
              display_name: name,
              request_id: `ui-name-${row.event_id}-${Date.now()}`,
            });
            dialog.close();
            toast(t('common.save'));
            await refreshCurrent(filters);
          } catch (error) {
            toast(t('events.submitPending'), { tone: 'warn' });
          }
        },
      }, t('common.save'))),
  });
}

async function refreshCurrent(filters) {
  await loadPage(filters, null, false);
  if (selectedId) {
    try {
      detail = await api.uiEventDetail(selectedId);
    } catch (error) {
      detail = null;
    }
  }
  renderDetailPane(filters);
  repaintList(filters);
}

function repaintList(filters) {
  paintListInto(document.getElementById('events-list'), filters);
}

function openDrawerFor(filters) {
  const drawer = openDrawer({
    title: t('events.drawerTitle'),
    testid: 'event-drawer',
    render: (body) => {
      renderEventDetail(body, detail, handlers(filters));
    },
    onClose: () => {
      selectedId = null;
      repaintList(filters);
    },
  });
  return drawer;
}

function isNarrow() {
  return window.innerWidth < 1280;
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  mountSeq += 1;
  const seq = mountSeq;
  view.classList.add('grid2');
  const filters = filtersFromRoute(ctx.route);
  selectedId = ctx.route.id || null;
  detail = null;
  loadError = null;

  const wrap = h('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '14px',
      height: '100%', minHeight: '0' },
  });
  const filtersHost = h('div', { id: 'events-filters' });
  filtersHost.appendChild(filtersBar(filters));
  wrap.appendChild(filtersHost);
  const strip = searchStrip(filters);
  if (strip) wrap.appendChild(strip);
  const split = h('div.split.events', {
    style: { flex: '1', minHeight: '0' },
  });
  const listPane = h('div.list', {
    id: 'events-list', 'data-testid': 'event-list',
    'data-ready': 'loading',
    onscroll: (event) => { scrollTop = event.target.scrollTop; },
  });
  listPane.appendChild(loadingState({ testid: 'events-loading' }));
  const detailPane = h('section.card.detail', {
    id: 'events-detail', 'data-ready': 'loading',
  });
  detailPane.appendChild(loadingState({ testid: 'events-detail-loading' }));
  split.appendChild(listPane);
  split.appendChild(detailPane);
  wrap.appendChild(split);
  view.replaceChildren(wrap);

  await loadPage(filters, null, false);
  if (seq !== mountSeq) return null;
  // 计数要在数据到达后重画一次筛选行，否则芯片上的数字永远是空的。
  filtersHost.replaceChildren(filtersBar(filters));
  if (strip) {
    const nextStrip = searchStrip(filters);
    if (nextStrip) strip.replaceWith(nextStrip);
    else strip.remove();
  }
  // 直达/搜索时默认选中第一条，右侧直接给出详情（效果图的行为）。
  if (!selectedId && list.length && !isNarrow()) {
    selectedId = list[0].event_id;
    setHashSilently(detailHash(selectedId, filters));
  }
  paintListInto(listPane, filters);
  if (selectedId) {
    try {
      detail = await api.uiEventDetail(selectedId);
    } catch (error) {
      detail = null;
    }
  }
  renderDetailPane(filters);
  if (isNarrow() && selectedId) openDrawerFor(filters);
  const onResize = () => {
    if (!isNarrow()) {
      const drawer = document.querySelector('[data-testid="event-drawer"]');
      if (drawer) drawer.remove();
      renderDetailPane(filters);
    }
  };
  window.addEventListener('resize', onResize);
  return () => window.removeEventListener('resize', onResize);
}

export function onStream(payload) {
  if (!ctxRef) return;
  const seq = mountSeq;
  const filters = filtersFromRoute(ctxRef.route);
  //: 这条推送指向的事件。main.js 只转事件类推送（建/关/推进/更新），
  //: 每种都带 event_id；不带 event_id 的（如 reopen 的整页刷新）只刷列表。
  const touched = payload && payload.event_id;
  loadPage(filters, null, false).then(async () => {
    if (seq !== mountSeq) return;
    repaintList(filters);
    // 推送的正是当前打开的那条事件：列表重拉之后详情也要重拉，否则右侧
    // 面板停在旧状态——推进与闭合在详情里根本看不见。别的 id 只刷列表，
    // 不打断用户正在看的那条。
    if (!touched || !selectedId || touched !== selectedId) return;
    try {
      detail = await api.uiEventDetail(selectedId);
    } catch (error) {
      detail = null;
    }
    // 等详情期间可能已经换了选中项或换了页：按最新状态再判一次。
    if (seq !== mountSeq || touched !== selectedId) return;
    renderDetailPane(filters);
    // 窄屏下用户看到的是抽屉，右栏虽在 DOM 里但已收起，要一并重画。
    const drawerBody = document.querySelector(
      '[data-testid="event-drawer"] .db');
    if (drawerBody) renderEventDetail(drawerBody, detail, handlers(filters));
  });
}

export default { mount, onStream };
