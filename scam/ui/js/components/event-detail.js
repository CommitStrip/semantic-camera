// event-detail.js —— 事件详情：关键画面 + AI 描述 + 相关录像 + 你的判断。
//
// 同一组件渲染在事件页右栏或抽屉中（<1280 宽退化为抽屉）。
// 描述被跳过/失败时换成对应状态说明，不显示半成品；没有证据就不给图片地址。
import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';
import { stateTag } from './state-tag.js';
import {
  endReasonText, eventStatusOf, partialReasonOf,
} from '../lib/states.js';
import {
  clock, clockSeconds, duration as fmtDuration, rangeLabel,
} from '../lib/format.js';
import { cameraLabel } from '../lib/cameras.js';
import { emptyState } from './empty-state.js';
import { cloudErrorText } from '../lib/cloud.js';

function frameNode(detail) {
  const frame = h('div.frame', { 'data-testid': 'keyframe' });
  const frames = detail.keyframes || [];
  const first = frames[0];
  if (first && first.content_url && first.state !== 'missing') {
    frame.appendChild(h('img', {
      src: first.content_url, alt: '',
      onerror: (event) => {
        event.target.remove();
        frame.appendChild(placeholder(detail));
      },
    }));
  } else {
    frame.appendChild(placeholder(detail));
  }
  const top = h('div.ov.top');
  top.appendChild(h('span', {
    text: `${first && first.t_start ? clockSeconds(first.t_start)
      : clockSeconds(detail.t_start)} · ${t('events.keyframe', {
      i: 1, n: Math.max(1, frames.length),
    })}`,
  }));
  frame.appendChild(top);
  const bottom = h('div.ov.bot');
  bottom.appendChild(h('span.spacer'));
  if (first && first.content_url) {
    bottom.appendChild(h('a', {
      href: first.content_url, target: '_blank', rel: 'noopener',
      'aria-label': t('events.keyframe', { i: 1, n: frames.length }),
      style: { color: 'inherit' },
    }, icon('maximize-2', 'sm')));
  }
  frame.appendChild(bottom);
  return frame;
}

function placeholder(detail) {
  return h('div.placeholder', null, icon('video-off', 'lg'),
    h('span', { text: t('events.noEvidence') }),
    h('span', { text: t('events.noEvidenceHint') }));
}

function stripNode(detail) {
  const frames = (detail.keyframes || []).slice(0, 3);
  const strip = h('div.strip');
  if (!frames.length) return strip;
  frames.forEach((frame, index) => {
    const thumb = h('button.thumb', {
      type: 'button',
      class: index === 0 ? 'on' : null,
      'data-testid': 'keyframe-thumb',
      onclick: (event) => {
        const main = document.querySelector('[data-testid="keyframe"] img');
        if (main && frame.content_url) main.src = frame.content_url;
        for (const node of strip.querySelectorAll('.thumb')) {
          node.classList.remove('on');
        }
        event.currentTarget.classList.add('on');
      },
    });
    if (frame.content_url && frame.state !== 'missing') {
      thumb.appendChild(h('img', {
        src: frame.content_url, alt: '',
        style: { position: 'absolute', inset: '0', width: '100%',
          height: '100%', objectFit: 'cover' },
      }));
    } else {
      thumb.appendChild(h('div.scene'));
      thumb.appendChild(h('span.ph', null, icon('video-off', 'sm')));
    }
    strip.appendChild(thumb);
  });
  return strip;
}

function descriptionBlock(detail, handlers) {
  const analysis = detail.analysis || {};
  const block = h('div.blk', { 'data-testid': 'ai-description' });
  const heading = h('h3', null, t('events.description'),
    h('span.ai-mark', { text: 'AI' }));
  block.appendChild(heading);
  const cloud = analysis.cloud_error || (detail.understanding
    && detail.understanding.cloud_error);
  if (analysis.state === 'not_described' || analysis.state === 'not_requested') {
    const skip = analysis.skip ? t(analysis.skip) : null;
    const cloudText = cloudErrorText(cloud);
    const reason = skip || (cloudText.text
      ? cloudText.text
      : analysis.reason === 'failed'
        ? t('state.event.failed')
        : analysis.reason === 'throttled' || analysis.reason === 'dropped'
          ? t('state.event.retry')
          : t('events.descriptionSkipped'));
    block.appendChild(h('div.reason', {
      'data-testid': cloud ? 'cloud-error' : null,
      text: reason,
    }));
    if (cloudText.action) {
      block.appendChild(h('div.row', { style: { marginTop: '8px' } },
        h('button.btn.sm', {
          type: 'button', 'data-testid': 'cloud-go-settings',
          onclick: () => handlers?.onCloudSettings?.(),
        }, icon('settings', 'sm'), t('cloud.goSettings'))));
    }
    return block;
  }
  if (!analysis.text) {
    block.appendChild(h('div.reason', { text: t('events.descriptionPending') }));
    return block;
  }
  block.appendChild(h('div.desc', { text: analysis.text }));
  // 第 26 轮：门控状态必须对用户可见，不能只写在日志/库里。
  // 缺 gate 字段（旧记录）按已发布处理，不误标。
  const gate = analysis.gate;
  if (gate && gate.gated) {
    block.appendChild(h('div.gate-badge', {
      'data-testid': 'gate-not-published',
      'data-gate-state': 'gated',
      text: t('events.gateNotPublished'),
    }));
    block.appendChild(h('div.reason', {
      'data-testid': 'gate-not-published-note',
      text: t('events.gateNotPublishedNote'),
    }));
  }
  if (analysis.visible || analysis.inference) {
    const cols = h('div.cols');
    if (analysis.visible) {
      cols.appendChild(h('div.facts', null,
        h('div.k', null, icon('eye', 'sm'), t('events.visibleFacts')),
        h('div', { text: String(analysis.visible) })));
    }
    if (analysis.inference) {
      cols.appendChild(h('div.facts', null,
        h('div.k', null, icon('info', 'sm'), t('events.inferenceFacts')),
        h('div', { text: String(analysis.inference) })));
    }
    block.appendChild(cols);
  }
  const foot = h('div.foot', null, icon('circle-alert', 'sm'),
    h('span', { text: t('events.descriptionFootnote') }));
  const pending = (detail.notifications || []).find(
    (item) => item.kind === 'escalation' &&
      item.payload);
  if (pending) {
    const zone = zoneOf(pending);
    if (zone) {
      foot.appendChild(document.createTextNode(` · ${t('events.descriptionSource', { zone })}`));
    }
  }
  block.appendChild(foot);
  const skip = partialReasonOf({ payload: analysis });
  if (skip) block.appendChild(h('div.reason', { text: skip }));
  return block;
}

function zoneOf(notification) {
  try {
    const payload = typeof notification.payload === 'string'
      ? JSON.parse(notification.payload) : notification.payload;
    return (payload && (payload.zone_name || payload.zone || payload.zone_id))
      || null;
  } catch (error) {
    return null;
  }
}

function recordingBlock(detail) {
  const recordings = detail.recordings || [];
  const block = h('div.blk', { 'data-testid': 'recordings' });
  block.appendChild(h('h3', null, t('events.relatedRecording'),
    h('span.spacer'),
    recordings.length
      ? h('button.btn.ghost.sm', {
        type: 'button',
        onclick: () => {
          const first = recordings[0];
          if (first && first.url) window.open(first.url, '_blank', 'noopener');
        },
      }, icon('download', 'sm'), t('events.exportClip'))
      : null));
  if (!recordings.length) {
    block.appendChild(h('div.reason', { text: t('events.recordingNone') }));
    return block;
  }
  const start = Number(detail.t_start) - 120;
  const end = Number(detail.t_end || detail.t_last) + 120;
  const span = Math.max(1, end - start);
  const mini = h('div.mini');
  mini.appendChild(h('div.seg'));
  const rec = h('div.rec', {
    style: {
      left: `${Math.max(0, ((Number(recordings[0].t_start) - start) / span) * 100)}%`,
      right: `${Math.max(0, ((end - Number(recordings[recordings.length - 1].t_end || recordings[0].t_end)) / span) * 100)}%`,
    },
  });
  mini.appendChild(rec);
  mini.appendChild(h('div.ev', {
    style: {
      left: `${((Number(detail.t_start) - start) / span) * 100}%`,
      width: `${Math.max(2, ((Number(detail.t_end || detail.t_last) - Number(detail.t_start)) / span) * 100)}%`,
    },
  }));
  block.appendChild(mini);
  block.appendChild(h('div.ticks.num', null,
    h('span', { text: clock(start) }),
    h('span', { text: clock(start + span / 4) }),
    h('span', { text: clock(start + span / 2) }),
    h('span', { text: clock(start + (span * 3) / 4) }),
    h('span', { text: clock(end) })));
  const list = h('div', { style: { display: 'flex', gap: '8px', marginTop: '8px',
    flexWrap: 'wrap' } });
  for (const item of recordings) {
    list.appendChild(h('a.btn.sm', {
      href: item.url, target: '_blank', rel: 'noopener',
      'data-testid': 'recording-link',
    }, icon('play', 'sm'), `${clock(item.t_start)}–${clock(item.t_end)}`));
  }
  block.appendChild(list);
  return block;
}

/**
 * 渲染详情到容器。
 * @param {Node} host
 * @param {object} detail
 * @param {{onConfirm: Function, onMisreport: Function, onPlayback: Function,
 *          onRename: Function}} handlers
 */
export function renderEventDetail(host, detail, handlers) {
  const cb = handlers || {};
  host.replaceChildren();
  if (!detail) {
    host.appendChild(emptyState({
      icon: 'list-video',
      title: t('events.selectHint'),
      detail: t('events.selectHintDetail'),
      testid: 'detail-empty',
    }));
    return host;
  }
  const status = eventStatusOf(detail);
  const title = (detail.analysis && detail.analysis.text)
    ? String(detail.analysis.text).split(/(?<=[。！？!?])/)[0]
    : t('events.fallbackNoDuration', { time: clock(detail.t_start) });

  const head = h('div.dh');
  const titleRow = h('div.row', { style: { alignItems: 'flex-start' } });
  titleRow.appendChild(h('h2', { style: { flex: '1' }, text: title }));
  if (detail.analysis && detail.analysis.text) {
    titleRow.appendChild(h('span.ai-mark', { text: 'AI' }));
  }
  titleRow.appendChild(h('button.icon-btn.sm', {
    type: 'button', 'aria-label': t('events.debugInfo'), title: t('events.debugInfo'),
    onclick: () => cb.onDebug?.(detail),
  }, icon('ellipsis')));
  head.appendChild(titleRow);

  const meta = h('div.m');
  const tag = stateTag(status);
  if (tag) meta.appendChild(tag);
  meta.appendChild(h('span', { text: cameraLabel(detail) }));
  meta.appendChild(h('span.faint', { text: '·' }));
  meta.appendChild(h('span.num', {
    text: detail.t_end
      ? rangeLabel(detail.t_start, detail.t_end)
      : `${clockSeconds(detail.t_start)} – ${t('common.ongoing')}`,
  }));
  meta.appendChild(h('span.faint', { text: '·' }));
  meta.appendChild(h('span', {
    text: detail.t_end
      ? fmtDuration(Number(detail.t_end) - Number(detail.t_start))
      : fmtDuration(Date.now() / 1000 - Number(detail.t_start)),
  }));
  meta.appendChild(h('span.faint', { text: '·' }));
  const reason = detail.t_end ? endReasonText(detail.end_reason) : null;
  meta.appendChild(h('span', {
    text: detail.t_end ? t('common.ended') : t('common.ongoing'),
    title: reason || '',
  }));
  if (String(detail.time_kind || '').startsWith('media')) {
    // 文件分析：时间是录像内时间，不是墙钟——必须标出来，否则会被当成实时。
    meta.appendChild(h('span.tag.neutral', {
      'data-testid': 'media-time-note',
      text: t('playback.mediaTimeNote'),
    }));
  }
  const actions = h('div.actions');
  actions.appendChild(h('button.btn.ghost.sm', {
    type: 'button', 'data-testid': 'mark-misreport',
    onclick: () => cb.onMisreport?.(detail),
  }, t('events.markMisreport')));
  actions.appendChild(h('button.btn.sm', {
    type: 'button', 'data-testid': 'open-playback',
    onclick: () => cb.onPlayback?.(detail),
  }, icon('play', 'sm'), t('events.openInPlayback')));
  if (detail.pending) {
    actions.appendChild(h('button.btn.primary.sm', {
      type: 'button', 'data-testid': 'confirm-seen',
      onclick: () => cb.onConfirm?.(detail),
    }, icon('check-check', 'sm'), t('events.confirmSeen')));
  }
  meta.appendChild(actions);
  head.appendChild(meta);
  host.appendChild(head);

  const body = h('div.db');
  body.appendChild(h('div.media', null, frameNode(detail), stripNode(detail)));
  body.appendChild(descriptionBlock(detail, cb));
  body.appendChild(recordingBlock(detail));

  const judgement = h('div.blk', null,
    h('h3', { text: t('events.yourJudgement') }));
  const row = h('div.judgement');
  row.appendChild(h('button.btn.sm', {
    type: 'button', 'data-testid': 'misreport',
    onclick: () => cb.onMisreport?.(detail),
  }, t('events.markMisreport')));
  row.appendChild(h('button.btn.sm', {
    type: 'button', 'data-testid': 'rename',
    onclick: () => cb.onRename?.(detail),
  }, icon('copy', 'sm'), t('events.rename')));
  judgement.appendChild(row);
  const learning = detail.learning;
  judgement.appendChild(h('div.foot', null,
    h('span', { text: t('events.learningNote') }),
    learning && learning.label
      ? h('span', { text: ` · ${t('events.tagNamed', { name: learning.label })}` })
      : null));
  if (detail.delivered && !detail.confirmed) {
    judgement.appendChild(h('div.reason', { text: t('events.delivered') }));
  }
  body.appendChild(judgement);
  host.appendChild(body);
  return host;
}

export default { renderEventDetail };
