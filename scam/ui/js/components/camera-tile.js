// camera-tile.js —— 16:9 实时画面格：状态点 + 名称 / 画面时间 / 最后变化 / 全屏。
//
// 画面地址**只来自后端**（/api/snapshots 或 /api/ui/cameras 返回的 url），
// 组件自己不拼任何图片路径；离线/停用格用斜纹底 + 居中原因 + 一个动作，
// 保留名称（不显示黑框）。
import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';
import { cameraStatusOf } from '../lib/states.js';
import { clock } from '../lib/format.js';
import { cameraLabel } from '../lib/cameras.js';
import { startMjpeg } from '../lib/mjpeg.js';

/**
 * @param {{camera: object, frameUrl?: string, hasFrame?: boolean,
 *          lastChangeS?: number, liveEvent?: object, selected?: boolean,
 *          onClick?: Function, onFullscreen?: Function,
 *          onRetry?: Function, onEnable?: Function, testid?: string,
 *          big?: boolean}} options
 */
export function cameraTile(options) {
  const opts = options || {};
  const camera = opts.camera || {};
  const id = camera.id || camera.camera || '';
  const name = cameraLabel(camera) || id;
  const status = cameraStatusOf(camera);
  // 第 49 轮：detector_unavailable 的画面是**真的在线**，只是检测装不上。
  // 若不算 online，hasFrame 为假 -> 落入"未连接"，把画面也藏掉了。
  const detectorDown = status === 'detector_unavailable';
  const online = status === 'online' || status === 'stalled'
    || detectorDown;
  const selected = opts.selected === true;
  const frameUrl = opts.frameUrl || camera.frame_url || null;
  const streamUrl = opts.streamUrl || camera.stream_url || null;
  const initialSrc = streamUrl || frameUrl;

  const message = h('div.center-msg');
  const overlayTop = h('div.ov.top');
  const overlayBot = h('div.ov.bot');
  const feed = h('div.feed', {
    class: [selected ? 'sel' : null, online ? null : 'off',
      status === 'stalled' ? 'dimming' : null].filter(Boolean).join(' ') || null,
    dataset: { camera: id, state: status },
  });
  // 只画一层空底色：离线格由 .feed.off 的斜纹表现。绝不套 sc1–sc6
  // 示例画面——那会让"未连接"看起来像有一张画面。
  feed.appendChild(h('div.scene'));

  const hasFrame = online && opts.hasFrame !== false && Boolean(initialSrc);
  if (hasFrame) {
    const usingStream = Boolean(streamUrl);
    const managedStream = usingStream && opts.managedStream;
    const img = h('img', {
      src: managedStream ? null : initialSrc,
      alt: '',
      loading: 'lazy',
      decoding: 'async',
      dataset: {
        stream: usingStream ? 'mjpeg' : 'snapshot',
        ...(frameUrl ? { fallbackUrl: frameUrl } : {}),
        ...(streamUrl ? { streamUrl } : {}),
        ...(managedStream ? { managedStream: 'true' } : {}),
      },
      style: { position: 'absolute', inset: '0', width: '100%',
        height: '100%', objectFit: 'cover' },
    });
    let fellBack = false;
    img.addEventListener('error', () => {
      if (img.dataset.stream === 'closed') return;
      if (!fellBack && img.dataset.stream === 'mjpeg' && frameUrl) {
        fellBack = true;
        img.dataset.stream = 'snapshot';
        img.src = frameUrl;
        return;
      }
      img.remove();
      if (!message.childNodes.length) {
        message.appendChild(icon('video-off'));
        message.appendChild(h('span', { text: t('common.unavailable') }));
      }
      message.hidden = false;
    });
    feed.appendChild(img);
    if (managedStream) startMjpeg(img);
    if (camera.stalled || status === 'stalled') {
      message.appendChild(h('span.tag.warn', {
        style: { background: 'rgba(20,20,20,.7)' },
      }, icon('circle-pause', 'sm'), t('state.camera.stalled', {
        n: camera.stalled_seconds || 0,
      })));
      feed.appendChild(message);
    }
    // 第 49 轮：画面照常显示，另叠一条检测不可用提示与原因。
    if (detectorDown) {
      const detail = String(camera.detector_detail || '').trim();
      feed.appendChild(h('div.dnote', {
        'data-testid': 'tile-detector-note',
        'data-detector-issue': camera.detector_issue || '',
        style: { position: 'absolute', left: '8px', right: '8px',
          bottom: '8px', padding: '6px 8px', borderRadius: '6px',
          background: 'rgba(20,20,20,.78)', color: '#fff',
          fontSize: '12px', lineHeight: '1.45', zIndex: '3' },
      }, [
        h('div', { style: { fontWeight: '600' },
          text: t('state.camera.detectorUnavailable') }),
        h('div', { style: { opacity: '.9' },
          text: detail || t('state.camera.detectorUnavailableHint') }),
      ]));
    }
  } else if (status === 'disabled') {
    message.appendChild(icon('video-off'));
    message.appendChild(h('span.t', { text: t('state.camera.disabled') }));
    const enable = h('button.btn.sm', {
      type: 'button', 'data-testid': 'tile-enable',
      onclick: (event) => { event.stopPropagation(); opts.onEnable?.(); },
    }, t('state.camera.enable'));
    message.appendChild(enable);
    feed.appendChild(message);
  } else if (status === 'online' || status === 'stalled') {
    // 在线但暂时没有画面：如实说读不到，不拿示例画面顶上。
    message.appendChild(icon('video-off'));
    message.appendChild(h('span.t', { text: t('common.unavailable') }));
    message.appendChild(h('span', { text: t('state.camera.online') }));
    const retry = h('button.btn.sm', {
      type: 'button', style: { marginTop: '4px' }, 'data-testid': 'tile-retry',
      onclick: (event) => { event.stopPropagation(); opts.onRetry?.(id); },
    }, t('common.retry'));
    message.appendChild(retry);
    feed.appendChild(message);
  } else {
    message.appendChild(icon('wifi-off'));
    message.appendChild(h('span.t', { text: t('state.camera.offline') }));
    message.appendChild(h('span', { text: t('state.camera.offlineHint') }));
    const retry = h('button.btn.sm', {
      type: 'button', style: { marginTop: '4px' }, 'data-testid': 'tile-retry',
      onclick: (event) => { event.stopPropagation(); opts.onRetry?.(id); },
    }, t('common.retry'));
    message.appendChild(retry);
    feed.appendChild(message);
  }

  // 检测不可用是"画面在、检测不在"，用 warn（橙）而不是 danger（红，
  // 红留给真正的断线），避免把两类故障混为一谈。
  overlayTop.appendChild(h('span.dot', { class: status === 'online' ? null
    : status === 'stalled' ? 'warn'
    : status === 'detector_unavailable' ? 'warn'
    : status === 'disabled' ? 'neutral' : 'danger' }));
  overlayTop.appendChild(h('span.name', { text: name }));
  if (online) {
    overlayTop.appendChild(h('span.ts', {
      text: clock(camera.frame_at || camera.updated_at || Date.now() / 1000),
    }));
  }

  const liveEvent = opts.liveEvent;
  if (liveEvent) {
    const elapsed = Number(liveEvent.elapsed_s || 0);
    overlayBot.appendChild(h('span.live', null, h('i'), t('home.eventOngoing')));
    if (elapsed >= 60) {
      overlayBot.appendChild(h('span.chg', {
        text: t('home.eventOngoingFor', { n: Math.floor(elapsed / 60) }),
      }));
    }
    overlayBot.appendChild(h('span.spacer'));
    overlayBot.appendChild(icon('maximize-2', 'sm'));
  } else if (online) {
    const since = Number(opts.lastChangeS);
    if (Number.isFinite(since) && since >= 0) {
      overlayBot.appendChild(h('span.chg', { text: sinceText(since) }));
    } else {
      overlayBot.appendChild(h('span.chg', { text: t('common.noChangeYet') }));
    }
  }
  feed.appendChild(overlayTop);
  feed.appendChild(overlayBot);

  const tile = h('div.tile', {
    'data-testid': opts.testid || 'camera-tile',
    'data-camera': id,
    'data-state': status,
    tabindex: '0',
    role: 'button',
    'aria-label': `${name} · ${t(`state.camera.${status === 'stalled'
      ? 'offline' : status}`) || name}`,
    onclick: () => opts.onClick?.(id),
    ondblclick: (event) => {
      event.preventDefault();
      opts.onFullscreen?.(id);
    },
    onkeydown: (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        opts.onClick?.(id);
      }
    },
  }, feed);
  if (opts.big) tile.classList.add('big');
  return tile;
}

function sinceText(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return t('common.noChangeYet');
  if (value < 60) return t('common.justNow');
  if (value < 3600) return t('common.ago', { n: Math.floor(value / 60) });
  if (value < 86400) return t('common.agoHours', { n: Math.floor(value / 3600) });
  return t('common.agoDays', { n: Math.floor(value / 86400) });
}

export default { cameraTile };
