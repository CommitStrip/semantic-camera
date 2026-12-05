// cameras.js —— 摄像头名字的统一展示口径。
//
// 纪律：
// - 配置里写了名字就用名字；
// - 没写名字时不要把裸 id 直接摊在界面上，先转成可读写法（front-door →
//   Front Door），设备页会另外提示"起个名字"；
// - 历史事件里的相机已经不在当前配置中（cam、cam1），显示「已移除的摄像头」，
//   而不是一个内部 id。

import { t } from '../copy.js';
import { state } from '../store.js';

/** front-door → Front Door；含中文的 id 原样返回。 */
export function friendlyCameraName(id) {
  const text = String(id || '').trim();
  if (!text) return t('common.dash');
  if (/[\u4e00-\u9fff]/.test(text)) return text;
  const parts = text.split(/[-_.\s]+/).filter(Boolean);
  if (!parts.length) return text;
  return parts.map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

function knownCamera(id) {
  return (state.cameras || []).find((row) => row && row.id === id) || null;
}

/**
 * 事件行 / 详情 / 摘要里的摄像头名字。
 * @param {object|string} input 事件行（带 camera_name/camera）或相机 id
 */
export function cameraLabel(input) {
  const row = input && typeof input === 'object' ? input : null;
  const id = row
    ? String(row.camera || row.camera_id || row.id || '')
    : String(input || '');
  if (!id) return t('common.dash');
  if (row) {
    if (row.camera_removed === true) return t('camera.removed');
    const name = row.camera_name || row.name || row.display_name;
    if (name && name !== id) return name;
  }
  const known = knownCamera(id);
  if (known) {
    const name = known.name || known.display_name;
    if (name && name !== id) return name;
    return friendlyCameraName(id);
  }
  // 没有配置、也没有历史标记的 id：如果看起来像人起的名字就原样用，
  // 否则按"不在当前配置中"处理（事件卡一般会带 camera_removed）。
  return row ? friendlyCameraName(id) : t('camera.removed');
}

/** 设备页：这台相机是否还没起名。 */
export function isUnnamedCamera(row) {
  if (!row) return false;
  if (row.named === true) return false;
  if (row.named === false) return true;
  const id = String(row.id || row.camera || '');
  const name = row.name || row.display_name;
  return !name || name === id;
}

export default { cameraLabel, friendlyCameraName, isUnnamedCamera };
