// state-tag.js —— 状态标签（颜色与文案只来自 states.js）。
import { h, icon } from '../lib/dom.js';
import { eventTag, cameraTag } from '../lib/states.js';

const TONE_ICON = {
  info: 'loader-circle',
  warn: 'circle-alert',
  danger: 'circle-x',
  ok: 'check',
  neutral: 'info',
};

/** 事件状态标签；无标签（已生成描述）时返回 null。 */
export function stateTag(statusKey, { withIcon = true, testid } = {}) {
  const tag = eventTag(statusKey);
  if (!tag.label) return null;
  const iconName = withIcon ? (TONE_ICON[tag.tone] || null) : null;
  return h('span.tag', {
    class: tag.tone || null,
    'data-testid': testid || 'state-tag',
    'data-state': tag.key,
  }, iconName ? icon(iconName, tag.spin ? 'sm spin' : 'sm') : null, tag.label);
}

/** 摄像头状态点 + 文案。 */
export function cameraTagNode(statusKey, vars, { testid } = {}) {
  const tag = cameraTag(statusKey, vars);
  return h('span.tag', { class: tag.tone, 'data-testid': testid || 'camera-tag' },
    tag.label);
}

/** 任意语气的一句话标签。 */
export function toneTag(label, tone, { testid } = {}) {
  return h('span.tag', { class: tone || null, 'data-testid': testid || 'tone-tag' },
    label);
}

export default { stateTag, cameraTagNode, toneTag };
