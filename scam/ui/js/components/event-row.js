// event-row.js —— 事件列表行：缩略图 128×72（右下角时长）+ 两行标题 +
// 摄像头·时间 + 状态标签 + 录像标记。
//
// 缩略图地址只用后端给的（evidence/首帧），拿不到时显示占位，不拼路径。
import { h, icon, highlight } from '../lib/dom.js';
import { t } from '../copy.js';
import { stateTag } from './state-tag.js';
import { eventStatusOf } from '../lib/states.js';
import { clock, duration as fmtDuration, durationShort, rangeLabel }
  from '../lib/format.js';
import { cameraLabel } from '../lib/cameras.js';

/** 事件一句话：有描述用首句（≤40 字），否则用事实句。 */
export function eventSentence(event) {
  const row = event || {};
  // 注意：卡片上的 ai_text 是布尔标记（"这段文字是 AI 写的"），不是文本。
  // 先取 text/description，否则会把 true 当文本、静默退回兜底句。
  const raw = row.text || row.description ||
    (typeof row.ai_text === 'string' ? row.ai_text : '') ||
    row.initial_text || row.initial_notification || '';
  if (typeof raw === 'string' && raw.trim()) {
    return { text: firstSentence(raw), ai: row.ai_text === true ||
      Boolean(row.text || row.description), fact: false };
  }
  const start = clock(row.t_start);
  const span = duration(row);
  const hasSpan = span && span !== t('common.dash');
  let text = t('events.fallbackNoDuration', { time: start });
  if (hasSpan && span === t('common.lessThanSecond')) {
    text = t('events.fallbackShort', { time: start });
  } else if (hasSpan) {
    text = t('events.fallback', { time: start, duration: span });
  }
  return {
    text,
    ai: false,
    fact: true,
  };
}

function firstSentence(text) {
  const clean = String(text).replace(/\s+/g, ' ').trim();
  const cut = clean.split(/(?<=[。！？!?])/)[0] || clean;
  return cut.length > 40 ? `${cut.slice(0, 40)}…` : cut;
}

export function duration(event) {
  const row = event || {};
  const start = Number(row.t_start);
  const end = Number(row.t_end || row.t_last);
  if (Number.isFinite(start) && Number.isFinite(end) && end >= start) {
    return fmtDuration(end - start);
  }
  return t('common.dash');
}

function thumbFor(event) {
  const url = event.thumb_url || (event.best_frame && event.best_frame.content_url) ||
    null;
  const node = h('div.thumb', { style: { width: '128px', height: '72px' } });
  if (url) {
    const img = h('img', {
      src: url, alt: '', loading: 'lazy',
      style: { position: 'absolute', inset: '0', width: '100%',
        height: '100%', objectFit: 'cover' },
    });
    node.appendChild(img);
  } else {
    // 没有关键画面就显示中性占位，不套效果图里的示例画面冒充画面。
    node.appendChild(h('div.scene'));
    node.appendChild(h('span.ph', null, icon('video-off', 'sm')));
  }
  const hasRecording = (event.recordings || []).length > 0 ||
    Boolean(event.recording_ref_id) || event.has_recording === true;
  if (hasRecording) {
    const span = Number(event.t_end || event.t_last) - Number(event.t_start);
    node.appendChild(h('span.dur', { text: durationShort(Math.max(0, span)) }));
  }
  return node;
}

/**
 * @param {{event: object, selected?: boolean, term?: string,
 *          onClick?: Function, testid?: string}} options
 */
export function eventRow(options) {
  const opts = options || {};
  const event = opts.event || {};
  const sentence = eventSentence(event);
  const status = eventStatusOf(event);
  const camera = cameraLabel(event);
  const range = event.t_end || event.t_last
    ? rangeLabel(event.t_start, event.t_end || event.t_last)
    : clock(event.t_start);
  const hasRecording = (event.recordings || []).length > 0 ||
    Boolean(event.recording_ref_id) || event.has_recording === true;

  const titleNode = h('div.t');
  if (opts.term) titleNode.appendChild(highlight(sentence.text, opts.term));
  else titleNode.textContent = sentence.text;
  if (sentence.ai) {
    titleNode.appendChild(document.createTextNode(' '));
    titleNode.appendChild(h('span.ai-mark', { text: 'AI' }));
  }

  const tags = h('div.tags');
  const tag = stateTag(status);
  if (tag) tags.appendChild(tag);
  // 第 27 轮：列表行也标门控，避免受限内容看起来像已发布的正式结论。
  if (event.gate && event.gate.gated === true) {
    tags.appendChild(h('span.gate-badge', {
      'data-testid': 'event-row-gate',
      'data-gate-state': 'gated',
      text: t('events.gateNotPublished'),
    }));
  }
  if (hasRecording) {
    tags.appendChild(h('span.rec', null, icon('film', 'sm'), t('events.recordings')));
  } else {
    tags.appendChild(h('span.faint', { style: { fontSize: '12px' },
      text: t('events.noRecording') }));
  }
  // 结束原因移到详情（悬停可见），列表行只保留状态与录像标记，减少噪音。

  return h('button.ev', {
    type: 'button',
    class: opts.selected ? 'sel' : null,
    'data-testid': opts.testid || 'event-row',
    'data-event-id': event.event_id || '',
    'aria-current': opts.selected ? 'true' : null,
    onclick: () => opts.onClick?.(event),
  }, thumbFor(event),
  h('div.body', null, titleNode,
    h('div.m', { text: `${camera} · ${range}` }),
    tags));
}

export default { eventRow, eventSentence, duration };
