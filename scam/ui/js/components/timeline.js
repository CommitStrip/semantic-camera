// timeline.js —— 回放时间轴：刻度 + 事件轨道 + 录像轨道 + 播放头。
//
// 纪律：
// - 没有录像的区间画斜纹，悬停说明原因；绝不跳到相邻片段冒充。
// - 事件标记按当前缩放下最小宽度聚合为「N 个事件」。
// - 播放头圆点放在刻度下方，不压住刻度文字。
import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';
import { clock } from '../lib/format.js';

const MIN_MARK_PX = 4;

function pad2(n) { return String(n).padStart(2, '0'); }

/**
 * @param {{start: number, end: number, events: Array, segments: Array,
 *          position: number, selectedId?: string, onSeek?: Function,
 *          onSelectEvent?: Function, testid?: string}} options
 * start/end/position 均为 epoch 秒；segments 为 [{start, end, available}]
 */
export function timeline(options) {
  const opts = options || {};
  const start = Number(opts.start);
  const end = Number(opts.end);
  const span = Math.max(1, end - start);
  const root = h('div.tlw', { 'data-testid': opts.testid || 'timeline' });

  // 刻度：每格 30 分钟，首尾标签贴边。
  const step = span <= 3600 ? 300 : span <= 6 * 3600 ? 1800 : 7200;
  const ruler = h('div.ruler');
  for (let offset = 0; offset <= span; offset += step) {
    const ratio = (offset / span) * 100;
    ruler.appendChild(h('span', {
      style: { left: `${ratio.toFixed(3)}%` },
      text: clock(start + offset),
    }));
  }
  const last = start + span;
  if ((span % step) !== 0) {
    ruler.appendChild(h('span', {
      style: { left: '100%' }, text: clock(last),
    }));
  }
  root.appendChild(ruler);
  root.appendChild(h('div.grid10'));

  // 事件轨道
  const eventsTrack = h('div.trk.events');
  const marks = [];
  for (const event of opts.events || []) {
    const evStart = Number(event.t_start);
    const evEnd = Number(event.t_end || event.t_last || evStart);
    if (!Number.isFinite(evStart) || evStart > end || evEnd < start) continue;
    const left = Math.max(0, evStart - start);
    const width = Math.max(0, Math.min(span, evEnd - start) - left);
    marks.push({ event, left, width, evStart });
  }
  const pxPerSecond = (root.clientWidth || 800) / span;
  // 标记过密（间距 < 4px）时聚合
  const dense = marks.length > 1 && marks.every((mark, index) =>
    index === 0 || (mark.left - marks[index - 1].left) * pxPerSecond < MIN_MARK_PX);
  if (dense) {
    eventsTrack.appendChild(h('button.mk.agg', {
      type: 'button',
      style: { left: '0%', width: '100%' },
      text: t('playback.aggregated', { n: marks.length }),
      onclick: () => opts.onAggregate?.(),
    }));
  } else {
    for (const mark of marks) {
      const pending = mark.event.pending === true ||
        mark.event.status === 'pending';
      const active = opts.selectedId &&
        mark.event.event_id === opts.selectedId;
      const leftPct = (mark.left / span) * 100;
      const widthPct = Math.max((mark.width / span) * 100, 0.6);
      const mark_ = h('button.mk', {
        type: 'button',
        class: [pending ? 'w' : null, active ? 's' : null].filter(Boolean).join(' ') || null,
        style: { left: `${leftPct.toFixed(3)}%`, width: `${widthPct.toFixed(3)}%` },
        title: `${clock(mark.evStart)} · ${mark.event.text || ''}`,
        'aria-label': `${clock(mark.evStart)} ${mark.event.text || ''}`,
        'data-event-id': mark.event.event_id || '',
        onclick: () => opts.onSelectEvent?.(mark.event),
        onmouseenter: (event) => showTip(root, event, mark),
        onmouseleave: () => hideTip(root),
      });
      eventsTrack.appendChild(mark_);
    }
  }
  root.appendChild(eventsTrack);

  // 录像轨道
  const recTrack = h('div.trk');
  const segments = Array.isArray(opts.segments) ? opts.segments : [];
  if (segments.length) {
    for (const segment of segments) {
      const segStart = Math.max(start, Number(segment.start));
      const segEnd = Math.min(end, Number(segment.end));
      if (!Number.isFinite(segStart) || !Number.isFinite(segEnd) || segEnd <= segStart) {
        continue;
      }
      const leftPct = ((segStart - start) / span) * 100;
      const widthPct = ((segEnd - segStart) / span) * 100;
      const available = segment.available !== false;
      const node = h('span', {
        class: available ? 'rec' : 'gap',
        // 一个 5 秒的事件在 6 小时时间轴上只有 0.02%：不给最小宽度就
        // 完全看不见。最小 3px 只影响显示，不改变点击/播放的时间。
        style: { left: `${leftPct.toFixed(3)}%`, width: `${widthPct.toFixed(3)}%`,
          minWidth: '3px' },
      });
      if (!available) {
        node.addEventListener('mouseenter', (event) => {
          showGapTip(root, event, segStart, segEnd, segment.reason);
        });
        node.addEventListener('mouseleave', () => hideTip(root));
      }
      recTrack.appendChild(node);
    }
  } else {
    recTrack.appendChild(h('span.gap', {
      style: { left: '0%', width: '100%' },
    }));
  }
  const now = Number(opts.now || Date.now() / 1000);
  if (now > start && now < end) {
    recTrack.appendChild(h('span.future', {
      style: { left: `${(((now - start) / span) * 100).toFixed(3)}%` },
    }));
  }
  root.appendChild(recTrack);

  // 播放头
  if (Number.isFinite(Number(opts.position))) {
    const ratio = Math.max(0, Math.min(1, (Number(opts.position) - start) / span));
    root.appendChild(h('span.phd', {
      style: { left: `${(ratio * 100).toFixed(3)}%` },
      'data-testid': 'playhead',
    }));
  }
  if (typeof opts.onSeek === 'function') {
    root.addEventListener('click', (event) => {
      if (event.target.closest('.mk')) return;
      const rect = root.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      opts.onSeek(start + ratio * span);
    });
  }
  return root;
}

function showTip(root, event, mark) {
  hideTip(root);
  const rect = root.getBoundingClientRect();
  const tip = h('div.tip', {
    style: { left: `${Math.max(8, event.clientX - rect.left)}px` },
  }, h('div', { text: clock(mark.evStart) }),
  h('div', { text: mark.event.text || '' }));
  root.appendChild(tip);
}

function showGapTip(root, event, start, end, reason) {
  hideTip(root);
  const rect = root.getBoundingClientRect();
  const label = reason === 'camera_offline'
    ? t('playback.gapTip', { start: clock(start), end: clock(end) })
    : t('playback.gapTipUnknown', { start: clock(start), end: clock(end) });
  const tip = h('div.tip', {
    style: { left: `${Math.max(8, event.clientX - rect.left)}px` },
  }, h('div', { text: label }));
  root.appendChild(tip);
}

function hideTip(root) {
  const tip = root.querySelector('.tip');
  if (tip) tip.remove();
}

export default { timeline };
