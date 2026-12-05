// pages/playback.js —— 回放：播放器 + 6 小时时间轴 + 当天事件列表。
//
// 播放源只用后端给的录像地址（走 HTTP Range，可拖动）；没有录像的区间画
// 斜纹并说明原因，绝不跳到相邻片段冒充。文件分析模式显示媒体时间，
// 实时模式显示墙钟时间（由后端 time_kind 决定，这里只负责标注）。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { timeline as timelineWidget } from '../components/timeline.js';
import {
  emptyState, loadingState, errorState,
} from '../components/empty-state.js';
import { stateTag } from '../components/state-tag.js';
import { toast } from '../components/toast.js';
import {
  clock, clockSeconds, dayKey, dateLabel, dayDateLabel, parseDay,
} from '../lib/format.js';
import { cameraLabel } from '../lib/cameras.js';
import { state as appState } from '../store.js';

const SPEEDS = [0.5, 1, 2, 4];
const ZOOMS = [
  { key: '1h', seconds: 3600, label: 'zoom1h' },
  { key: '6h', seconds: 21600, label: 'zoom6h' },
  { key: '24h', seconds: 86400, label: 'zoom24h' },
];
const PLAYER_HINT = 'scam.ui.playback.camera';

let ctxRef = null;
let data = null;
let camera = '';
let day = '';
let position = 0;
let zoom = '6h';
let speed = 1;
let playing = false;
let video = null;
let tsNode = null;
let activeSpan = null;
let loadError = null;
let mountSeq = 0;

/** 录像区间在分段文件里的起点（秒）。
 *
 * 后端给出 ``offset_start_s``；旧的 timeline 只有 ``url#t=``，两种都要认。
 * 丢掉这个偏移会让画面从 0 秒开始播，和事件时间错位几十秒。
 */
function spanOffset(span) {
  if (!span) return 0;
  const direct = Number(span.offset_start_s);
  if (Number.isFinite(direct) && direct >= 0) return direct;
  const match = /#t=([\d.]+)/.exec(String(span.url || ''));
  return match ? Number(match[1]) || 0 : 0;
}

function positionInSegment(span, at) {
  return spanOffset(span) + Math.max(0, Number(at) - Number(span.start));
}

//: 供契约测试直接验证片段内时间换算（页面不依赖这些导出）。
export { spanOffset, positionInSegment };

function cameraOptions() {
  const rows = (appState.cameras || []).slice();
  if (camera && !rows.some((row) => row.id === camera)) {
    // 历史事件里的相机已经不在运行时列表里，但深链仍要能显示清楚。
    rows.unshift({ id: camera, name: t('playback.removedCamera'),
      camera_removed: true });
  }
  return rows;
}

function currentCameraLabel() {
  const row = cameraOptions().find((item) => item.id === camera);
  if (row) return cameraLabel(row);
  return cameraLabel({ camera, camera_removed: true });
}

function lastCamera() {
  try { return localStorage.getItem(PLAYER_HINT) || ''; } catch (error) { return ''; }
}

function rememberCamera(id) {
  try { localStorage.setItem(PLAYER_HINT, id); } catch (error) { /* 忽略 */ }
}

function window_bounds() {
  const span = (ZOOMS.find((item) => item.key === zoom) || ZOOMS[1]).seconds;
  const start = Number(data.start);
  const end = Number(data.end);
  const now = Date.now() / 1000;
  const anchor = position || Math.min(now, end);
  let from = Math.max(start, anchor - span / 2);
  let to = Math.min(end, from + span);
  from = Math.max(start, to - span);
  return { from, to };
}

function coverageAt(at) {
  const items = (data && data.coverage) || [];
  return items.find((item) => at >= Number(item.start) && at <= Number(item.end))
    || null;
}

function seekTo(at, { play = false } = {}) {
  position = Math.min(Math.max(Number(at), Number(data.start)), Number(data.end));
  const span = coverageAt(position);
  activeSpan = span;
  if (video) {
    if (span && span.available && span.url) {
      const url = span.url;
      const base = url.split('#')[0];
      const changed = !video.src.endsWith(base);
      if (changed) {
        video.src = base;
        video.load();
      }
      // 片段内时间 = 区间内起点偏移 + 距区间起点的秒数。
      const offset = positionInSegment(span, position);
      const apply = () => {
        try {
          if (Number.isFinite(video.duration) && video.duration > 0) {
            video.currentTime = Math.min(offset, Math.max(0, video.duration - 0.2));
          } else {
            video.currentTime = offset;
          }
        } catch (error) { /* 元数据未就绪时忽略 */ }
        if (play) video.play().catch(() => {});
      };
      if (!changed && video.readyState >= 1) apply();
      else video.addEventListener('loadedmetadata', apply, { once: true });
    } else {
      video.removeAttribute('src');
      video.load();
    }
  }
  updatePlayerTime();
  renderTimeline();
  renderEventList();
  // 第 30 轮：手动定位同样要刷新正文与徽标（不只是时间轴与左侧高亮）。
  renderControls();
  // 第 32 轮：播放器空态也要跟着播放头走，否则控件说"没有录像"、画面还在。
  syncPlayerEmpty();
}

function updatePlayerTime() {
  if (!tsNode) return;
  const at = position || Date.now() / 1000;
  tsNode.textContent = `${dateLabel(at, { year: true, weekday: true })} ${
    clockSeconds(at)}`;
}

//: 播放器"当前时刻没有录像"的空态节点（当天有录像时才存在）。
let playerEmptyNode = null;

/**
 * 第 32 轮：让播放器空态跟随播放头位置。
 *
 * 当天有录像、但播放头落在覆盖之外时，显示"当前时刻没有录像"；
 * 与控件提示（data-hint='no-recording-here'）保持同一口径。
 * 当天完全没有录像时由 renderPlayer 直接给完整空态，不走这里。
 */
function syncPlayerEmpty() {
  if (!playerEmptyNode) return;
  const span = coverageAt(position);
  const herePlayable = Boolean(span && span.available !== false && span.url);
  if (herePlayable) {
    playerEmptyNode.hidden = true;
    return;
  }
  playerEmptyNode.hidden = false;
  playerEmptyNode.dataset.emptyKind = 'gap';
  const label = playerEmptyNode.querySelector('span.t');
  if (label) label.textContent = t('playback.noRecordingHere');
}

function renderPlayer() {
  const host = document.getElementById('pb-player');
  if (!host) return;
  host.replaceChildren();
  const coverage = (data && data.coverage) || [];
  const playable = coverage.some((span) => span.available !== false && span.url);
  // 第 32 轮：播放头所在时刻是否有录像。当天有录像、但此刻落在覆盖之外时，
  // 播放器不能继续显示可播状态，否则控件说"没有录像"、画面却还挂着上一段。
  const hereSpan = coverageAt(position);
  const herePlayable = Boolean(hereSpan && hereSpan.available !== false
    && hereSpan.url);
  const frame = h('div.feed', { class: playable ? null : 'off' });
  frame.appendChild(h('div.scene'));
  video = h('video', {
    playsinline: true,
    preload: 'metadata',
    'data-testid': 'player-video',
    style: playable ? null : { display: 'none' },
    ontimeupdate: () => {
      if (!video || !video.duration) return;
      const span = activeSpan || coverageAt(position);
      if (!span) return;
      position = Math.min(Number(data.end), Math.max(Number(data.start),
        Number(span.start) + (video.currentTime - spanOffset(span))));
      updatePlayerTime();
      renderTimeline();
      // 第 30 轮：正文与候选徽标在 renderControls 里渲染。
      // 此前只更新了时间轴，播放头移动后页面仍显示旧事件的正文与徽标。
      renderControls();
      syncPlayerEmpty();
    },
    onerror: () => {
      const msg = frame.querySelector('.center-msg');
      if (msg) msg.hidden = false;
    },
  });
  frame.appendChild(video);
  const top = h('div.ov.top');
  top.appendChild(h('span.name', { text: currentCameraLabel() }));
  tsNode = h('span.ts', {
    // 日期与时间都按本地时区显示，和选择的日期一致。
    text: `${dateLabel(position || Date.now() / 1000, {
      year: true, weekday: true,
    })} ${clockSeconds(position || Date.now() / 1000)}`,
  });
  top.appendChild(tsNode);
  frame.appendChild(top);
  if (!playable) {
    // 当天没有任何录像：给完整空态（说明 + 去设置），而不是一整块纯黑。
    const msg = h('div.center-msg', { 'data-testid': 'player-empty' },
      icon('clapperboard', 'lg'),
      h('span.t', { text: t('playback.noRecording') }),
      h('span', { text: t('playback.noRecordingHint') }),
      h('button.btn.sm', {
        type: 'button',
        style: { marginTop: '6px' },
        'data-testid': 'player-empty-action',
        onclick: () => ctxRef.navigate('#/settings/storage'),
      }, t('playback.noRecordingAction')));
    frame.appendChild(msg);
    playerEmptyNode = null;
  } else {
    // 当天有录像：空态节点常驻，由 syncPlayerEmpty() 按播放头位置切换显示。
    // 第 32 轮：此前只在 mount 时判定一次，播放头移到覆盖之外后画面仍挂着
    // 上一段可播状态，与控件"没有录像"的说法矛盾。
    playerEmptyNode = h('div.center-msg', {
      'data-testid': 'player-empty',
      hidden: true,
    }, icon('video-off', 'lg'), h('span.t', { text: '' }));
    frame.appendChild(playerEmptyNode);
  }
  syncPlayerEmpty();
  host.appendChild(frame);
}

function renderControls() {
  const host = document.getElementById('pb-controls');
  if (!host) return;
  host.replaceChildren();
  host.appendChild(h('button.icon-btn', {
    type: 'button', 'aria-label': t('playback.prevEvent'),
    title: t('playback.prevEvent'),
    onclick: () => jumpEvent(-1),
  }, icon('skip-back')));
  const playButton = h('button.play', {
    type: 'button',
    'data-testid': 'play-toggle',
    'aria-label': playing ? t('playback.pause') : t('playback.play'),
    onclick: () => {
      playing = !playing;
      if (video) {
        if (playing) video.play().catch(() => {});
        else video.pause();
      }
      renderControls();
    },
  }, icon(playing ? 'pause' : 'play'));
  host.appendChild(playButton);
  host.appendChild(h('button.icon-btn', {
    type: 'button', 'aria-label': t('playback.nextEvent'),
    title: t('playback.nextEvent'),
    onclick: () => jumpEvent(1),
  }, icon('skip-forward')));
  // 第 31 轮：区分三种状态，不能把"有录像但此刻无事件"说成"这天没有录像"。
  //   ① 命中事件      -> 事件正文
  //   ② 无事件但有录像 -> "当前时刻无事件"（录像照常可播）
  //   ③ 全天没有录像   -> "这天没有录像"
  // 此前 currentEvent() 为空就一律落回 ③，播放头停在两事件之间的空档时
  // 视频明明在播，控件却报"这天没有录像"。
  // 第 32 轮：第四态。此前只有"此刻有录像/没录像"两分支，播放头落在
  // 当天录像覆盖之外（例：录像 0–220 秒，停在 260 秒）时会报"这天没有录像"，
  // 但当天其实有录像，只是这一刻没有。两者必须分开说。
  const curEvent = currentEvent();
  const hereSpan = coverageAt(position);
  const hasFootageHere = Boolean(hereSpan && hereSpan.available !== false
    && hereSpan.url);
  const hasFootageToday = ((data && data.coverage) || []).some(
    (span) => span.available !== false && span.url);
  const hintState = curEvent ? 'event'
    : (hasFootageHere ? 'no-event'
      : (hasFootageToday ? 'no-recording-here' : 'no-recording'));
  let hintText;
  if (curEvent) {
    hintText = t('playback.nowPlaying', {
      text: curEvent.text || t('events.fallbackNoDuration', {
        time: clock(curEvent.t_start),
      }),
    });
  } else if (hasFootageHere) {
    hintText = t('playback.noEventHere');
  } else if (hasFootageToday) {
    hintText = t('playback.noRecordingHere');
  } else {
    hintText = t('playback.noRecording');
  }
  host.appendChild(h('span.tm.num', {
    text: clockSeconds(position || Date.now() / 1000),
    'data-testid': 'playback-hint-state',
    'data-hint': hintState,
  }, h('small', { text: hintText })));
  // 第 27 轮：回放正在播放的事件若被门控，明确标出，不当作正式结论。
  {
    const cur = currentEvent();
    if (cur && cur.gate && cur.gate.gated === true) {
      host.appendChild(h('span.gate-badge', {
        'data-testid': 'playback-gate',
        'data-gate-state': 'gated',
        text: t('events.gateNotPublished'),
      }));
    }
  }
  host.appendChild(h('span.spacer'));
  const segSpeed = h('div.seg', { role: 'group', 'aria-label': t('playback.speed') });
  for (const value of SPEEDS) {
    segSpeed.appendChild(h('button', {
      type: 'button', class: value === speed ? 'on' : null,
      text: `${value}×`,
      onclick: () => {
        speed = value;
        if (video) video.playbackRate = value;
        renderControls();
      },
    }));
  }
  host.appendChild(segSpeed);
  const segZoom = h('div.seg', { style: { marginLeft: '6px' },
    role: 'group', 'aria-label': t('playback.zoom') });
  for (const item of ZOOMS) {
    segZoom.appendChild(h('button', {
      type: 'button', class: item.key === zoom ? 'on' : null,
      text: t(`playback.${item.label}`),
      onclick: () => { zoom = item.key; renderTimeline(); },
    }));
  }
  host.appendChild(segZoom);
  host.appendChild(h('button.icon-btn', {
    type: 'button', 'aria-label': t('playback.volume'),
    onclick: () => {
      if (!video) return;
      video.muted = !video.muted;
      toast(video.muted ? t('playback.volume') : t('playback.volume'));
    },
  }, icon('volume-2')));
  host.appendChild(h('button.icon-btn', {
    type: 'button', 'aria-label': t('playback.fullscreen'),
    onclick: () => {
      if (!video) return;
      if (video.requestFullscreen) video.requestFullscreen().catch(() => {});
    },
  }, icon('maximize-2')));
}

function currentEvent() {
  // 第 29 轮：必须同时检查开始与结束。
  // 只看 t_start 会在两个事件之间的空档里继续挂着上一个事件，
  // 把它的正文与候选徽标错误地显示在空档位置。
  const events = (data && data.events) || [];
  for (const event of events) {
    const start = Number(event.t_start);
    const rawEnd = event.t_end !== undefined && event.t_end !== null
      ? Number(event.t_end) : NaN;
    const end = Number.isFinite(rawEnd) ? rawEnd : start;
    if (start <= position && position <= end) return event;
  }
  return null;
}

function jumpEvent(direction) {
  const events = (data && data.events) || [];
  if (!events.length) return;
  if (direction > 0) {
    const next = events.find((event) => Number(event.t_start) > position + 1);
    if (next) seekTo(Number(next.t_start), { play: playing });
  } else {
    const previous = events.slice().reverse()
      .find((event) => Number(event.t_start) < position - 1);
    if (previous) seekTo(Number(previous.t_start), { play: playing });
  }
}

function renderTimeline() {
  const host = document.getElementById('pb-timeline');
  if (!host) return;
  const { from, to } = window_bounds();
  const events = (data && data.events) || [];
  const coverage = (data && data.coverage) || [];
  const segments = [];
  let cursor = from;
  for (const span of coverage) {
    const lo = Math.max(from, Number(span.start));
    const hi = Math.min(to, Number(span.end));
    if (hi <= lo) continue;
    if (lo > cursor) {
      segments.push({ start: cursor, end: lo, available: false });
    }
    segments.push({ start: lo, end: hi, available: span.available !== false });
    cursor = Math.max(cursor, hi);
  }
  if (cursor < to) segments.push({ start: cursor, end: to, available: false });
  host.replaceChildren(timelineWidget({
    start: from,
    end: to,
    events: events.map((event) => ({ ...event, pending: event.pending })),
    segments,
    position,
    selectedId: currentEvent() ? currentEvent().event_id : null,
    now: Date.now() / 1000,
    onSeek: (at) => seekTo(at, { play: playing }),
    onSelectEvent: (event) => seekTo(Number(event.t_start), { play: true }),
    onAggregate: () => {
      zoom = '24h';
      renderTimeline();
    },
    testid: 'playback-timeline',
  }));
  const legend = h('div.legend', null,
    h('span', null, h('i', { style: { background: 'var(--warn)' } }),
      t('playback.legendPending')),
    h('span', null, h('i', { style: { background: 'var(--neutral)' } }),
      t('playback.legendEvent')),
    h('span', null, h('i', { style: { background: 'rgba(61,186,111,.4)' } }),
      t('playback.legendRecorded')),
    h('span', null, h('i', {
      style: { background: 'repeating-linear-gradient(135deg,rgba(255,255,255,.25) 0 2px,transparent 2px 4px)' },
    }), t('playback.legendGap')),
    h('span.spacer'),
    h('span', { text: t('playback.hint') }));
  host.appendChild(legend);
}

function renderEventList() {
  const host = document.getElementById('pb-events');
  if (!host) return;
  host.replaceChildren();
  if (!(data && data.available) && !loadError) {
    // HTTP 200 但后端说读不到（例如事件库没打开）同样是读取失败，
    // 不能显示成"这天没有事件"。
    loadError = { unavailable: data && data.reason };
  }
  if (loadError) {
    // 时间线读不到时不能显示成"这天没有事件"。
    host.appendChild(errorState({
      testid: 'playback-events-error',
      onRetry: () => load({ keepPosition: true }),
    }));
    setReady(host, 'error');
    return;
  }
  const events = (data && data.events) || [];
  const head = h('div.hd', null,
    h('h2', { text: t('playback.eventListTitle') }),
    h('span.faint', { style: { fontSize: '12px' },
      text: t('playback.eventListMeta', {
        camera: currentCameraLabel(), n: events.length,
      }) }),
    h('span.spacer'));
  host.appendChild(head);
  if (!events.length) {
    host.appendChild(emptyState({
      icon: 'clapperboard',
      title: t('playback.eventListEmpty'),
      detail: t('playback.noRecordingHint'),
      testid: 'playback-empty',
    }));
    setReady(host, 'ready');
    return;
  }
  const list = h('div.list');
  for (const event of events) {
    const active = currentEvent() && currentEvent().event_id === event.event_id;
    list.appendChild(h('button.pe', {
      type: 'button', class: active ? 'on' : null,
      'data-event-id': event.event_id || '',
      onclick: () => seekTo(Number(event.t_start), { play: true }),
    }, h('span.tt.num', { text: clock(event.t_start) }),
    h('div.thumb', { style: { width: '96px', height: '54px' } },
      event.thumb_url
        ? h('img', {
          src: event.thumb_url, alt: '', loading: 'lazy',
          style: { position: 'absolute', inset: '0', width: '100%',
            height: '100%', objectFit: 'cover' },
        })
        : h('div.scene'),
      event.thumb_url ? null : h('span.ph', null, icon('video-off', 'sm'))),
    h('div', { style: { minWidth: '0' } },
      h('div.x', {
        text: event.text || t('events.fallbackNoDuration', {
          time: clock(event.t_start),
        }),
      }),
      h('div.y', null,
        stateTag(event.pending ? 'pending' : 'described', { withIcon: false })
        || h('span.faint', { text: t('common.ended') }),
        event.pending ? null : h('span.faint', { text: `${clock(event.t_start)}–${clock(event.t_end)}` })))));
  }
  host.appendChild(list);
  setReady(host, 'ready');
}

async function load({ keepPosition = false, startAt = null } = {}) {
  const seq = mountSeq;
  let payload = null;
  let failure = null;
  try {
    payload = await api.timeline({ camera, day });
  } catch (error) {
    failure = error;
  }
  // 页面已经换了一次挂载：这次响应属于旧路由/旧日期，丢弃，别覆盖新数据。
  if (seq !== mountSeq) return;
  data = payload;
  loadError = failure;
  if (failure) toast(t('error.unreadable'), { tone: 'danger' });
  if (!data) {
    data = { events: [], coverage: [], start: Date.now() / 1000 - 3600,
      end: Date.now() / 1000, available: false, camera };
  }
  const requested = Number(startAt);
  if (Number.isFinite(requested) && requested > 0) {
    // 路由带 t（从事件详情进来）时必须停在这个事件，不能被"当天第一个
    // 事件"覆盖；位置在 seekTo 里按当天边界夹取。
    position = requested;
  } else if (!keepPosition) {
    const events = data.events || [];
    const coverage = (data.coverage || []).filter((span) => span.available);
    if (events.length) {
      // 过去某天默认定位到当天第一个事件，而不是当天最后 6 小时。
      position = Number(events[0].t_start);
    } else if (coverage.length) {
      position = Number(coverage[0].start);
    } else if (day === dayKey(Date.now() / 1000)) {
      position = Math.min(Number(data.end), Date.now() / 1000);
    } else {
      position = Number(data.start);
    }
  }
  renderPlayer();
  renderControls();
  renderTimeline();
  renderEventList();
  seekTo(position);
  // 播放器与时间轴也显式标记：验收脚本等这两块，同样不靠固定延时。
  setReady(document.getElementById('pb-player'), 'ready');
  setReady(document.getElementById('pb-timeline'), loadError ? 'error' : 'ready');
}

function navigate(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      search.set(key, String(value));
    }
  }
  ctxRef.navigate(`#/playback${search.toString() ? `?${search}` : ''}`);
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  mountSeq += 1;
  const params = ctx.route.params || {};
  camera = params.camera || lastCamera()
    || ((appState.cameras && appState.cameras[0]
      && appState.cameras[0].id) || '');
  day = params.day || dayKey(Date.now() / 1000);
  if (camera) rememberCamera(camera);

  view.classList.add('grid2');
  const wrap = h('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '12px',
      height: '100%', minHeight: '0' },
  });

  const toolbar = h('div.tb');
  const cameraSel = h('select', {
    'data-testid': 'playback-camera',
    style: { background: 'none', border: '0', color: 'inherit',
      fontSize: '13px', outline: 'none', fontWeight: '600' },
    onchange: (event) => { camera = event.target.value; rememberCamera(camera);
      navigate({ camera, day }); },
  }, ...cameraOptions().map((row) => h('option', {
    value: row.id, text: cameraLabel(row),
  })));
  cameraSel.value = camera;
  toolbar.appendChild(h('span.chip', null, icon('cctv', 'sm'), cameraSel));

  const dateInput = h('input.date-native', {
    type: 'date', value: day,
    'data-testid': 'playback-day',
    'aria-label': t('playback.pickDate'),
    onchange: (event) => {
      if (!event.target.value) return;
      day = event.target.value;
      navigate({ camera, day });
    },
  });
  const dayButton = h('button.d', {
    type: 'button',
    'data-testid': 'playback-day-label',
    'aria-label': t('playback.pickDate'),
    title: t('playback.pickDate'),
    text: dayDateLabel(day, { weekday: true }),
    onclick: () => {
      // 原生日期控件只作为选择器，界面上显示统一格式的「2026年11月3日 周二」。
      if (typeof dateInput.showPicker === 'function') {
        try { dateInput.showPicker(); return; } catch (error) { /* 回退到 focus */ }
      }
      dateInput.focus();
    },
  });
  toolbar.appendChild(h('span.datenav', null,
    h('button.ib', {
      type: 'button', 'aria-label': t('playback.prevDay'),
      onclick: () => {
        const date = parseDay(day) || new Date();
        date.setDate(date.getDate() - 1);
        day = dayKey(date.getTime() / 1000);
        navigate({ camera, day });
      },
    }, icon('chevron-left', 'sm')),
    dayButton,
    dateInput,
    h('button.ib', {
      type: 'button', 'aria-label': t('playback.nextDay'),
      disabled: day >= dayKey(Date.now() / 1000),
      onclick: () => {
        const date = parseDay(day) || new Date();
        date.setDate(date.getDate() + 1);
        day = dayKey(date.getTime() / 1000);
        navigate({ camera, day });
      },
    }, icon('chevron-right', 'sm'))));
  toolbar.appendChild(h('button.btn.ghost.sm', {
    type: 'button',
    onclick: () => { day = dayKey(Date.now() / 1000); navigate({ camera, day }); },
  }, t('playback.today')));
  toolbar.appendChild(h('span.spacer'));
  toolbar.appendChild(h('button.btn.sm', {
    type: 'button', onclick: () => toast(t('playback.selectRange')),
  }, icon('scissors', 'sm'), t('playback.selectRange')));
  toolbar.appendChild(h('button.btn.sm', {
    type: 'button',
    onclick: () => {
      const span = coverageAt(position);
      if (!span || !span.url) { toast(t('playback.noRecording'), { tone: 'warn' }); return; }
      window.open(span.url, '_blank', 'noopener');
    },
  }, icon('download', 'sm'), t('playback.export')));
  wrap.appendChild(toolbar);

  const body = h('div.pb');
  const playerCol = h('div.player');
  const playerHost = h('div', { id: 'pb-player', 'data-ready': 'loading' });
  playerHost.appendChild(loadingState({ testid: 'playback-player-loading' }));
  playerCol.appendChild(playerHost);
  const card = h('div.card.tlcard');
  card.appendChild(h('div.ctl', { id: 'pb-controls' }));
  const timelineHost = h('div', { id: 'pb-timeline', 'data-ready': 'loading' });
  card.appendChild(timelineHost);
  playerCol.appendChild(card);
  body.appendChild(playerCol);
  const side = h('aside.card.side', {
    id: 'pb-events', 'data-ready': 'loading',
  });
  side.appendChild(loadingState({ testid: 'playback-events-loading' }));
  body.appendChild(side);
  wrap.appendChild(body);
  view.replaceChildren(wrap);

  await load({ startAt: params.t });
  const onResize = () => renderTimeline();
  window.addEventListener('resize', onResize);
  return () => window.removeEventListener('resize', onResize);
}

/** 推送恢复后重新拉当天时间线，保留当前播放位置。 */
export function onStream() {
  if (ctxRef && data) load({ keepPosition: true });
}

export default { mount, onStream };
