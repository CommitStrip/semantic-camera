// format.js —— 时间、时长、容量的显示口径（唯一来源）。
//
// 时间诚实：
// - 实时模式显示墙钟时间；文件分析模式显示媒体时间（录像内时间），
//   由后端给出 time_kind 与 media_offset_s，前端不自行换算。
// - 跨天一定带日期，避免"23:59 之后是 00:01"的误读。
// - 文案一律从 copy.js 取：这里只做数字与格式。

import { t } from '../copy.js';

const MINUTE = 60;
const HOUR = 3600;
const DAY = 86400;

function pad(value) {
  return String(value).padStart(2, '0');
}

/** epoch 秒 → Date；非有限值返回 null（界面显示「—」而不是 1970）。 */
export function toDate(value) {
  if (value === null || value === undefined || value === '') return null;
  const stamp = Number(value);
  if (!Number.isFinite(stamp) || stamp <= 0) return null;
  // 后端可能是秒或毫秒：大于 1e12 视为毫秒。
  const ms = stamp > 1e12 ? stamp : stamp * 1000;
  return new Date(ms);
}

export function clock(value) {
  const date = toDate(value);
  if (!date) return '—';
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function clockSeconds(value) {
  const date = toDate(value);
  if (!date) return '—';
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function dayKey(value) {
  const date = toDate(value);
  if (!date) return '';
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function todayKey() {
  return dayKey(Date.now() / 1000);
}

/** 'YYYY-MM-DD' → 本地当天 00:00 的 Date（不经过 UTC 解析）。
 *
 * ``new Date('2026-11-03')`` 按 UTC 解析，在东八区会显示成 11 月 3 日
 * 08:00；跨到 00:00 附近的事件就可能被标成前一天/后一天。这里显式按
 * 本地年月日构造，日期框、路由与画面水印用的是同一个日期。
 */
export function parseDay(text) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(text || '').trim());
  if (!match) return null;
  const date = new Date(Number(match[1]), Number(match[2]) - 1,
    Number(match[3]));
  if (Number.isNaN(date.getTime())) return null;
  return date;
}

/** 'YYYY-MM-DD' → 「2026年11月3日 周二」。非法日期返回「—」。 */
export function dayDateLabel(dayText, { year = true, weekday = false } = {}) {
  const date = parseDay(dayText);
  if (!date) return t('common.dash');
  const parts = [];
  if (year) parts.push(t('date.year', { year: date.getFullYear() }));
  parts.push(t('date.monthDay', {
    month: date.getMonth() + 1, day: date.getDate(),
  }));
  if (weekday) parts.push(t(`weekday.${date.getDay()}`));
  return parts.join(' ');
}

export function dateLabel(value, { year = false, weekday = false } = {}) {
  const text = String(value === null || value === undefined ? '' : value).trim();
  // 日期字符串（YYYY-MM-DD）按本地日解析；epoch 秒仍走 toDate。
  const date = /^\d{4}-\d{2}-\d{2}$/.test(text) ? parseDay(text) : toDate(value);
  if (!date) return t('common.dash');
  const parts = [];
  if (year) parts.push(t('date.year', { year: date.getFullYear() }));
  parts.push(t('date.monthDay', {
    month: date.getMonth() + 1, day: date.getDate(),
  }));
  if (weekday) parts.push(t(`weekday.${date.getDay()}`));
  return parts.join(' ');
}

/** 相对今天说「今天 / 昨天 / 11月14日 周六」。 */
export function dayLabel(value) {
  const date = toDate(value);
  if (!date) return t('common.dash');
  const today = new Date();
  const sameDay = (a, b) => a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
  if (sameDay(date, today)) return t('common.today');
  const yesterday = new Date(today.getTime() - DAY * 1000);
  if (sameDay(date, yesterday)) return t('common.yesterday');
  return dateLabel(value, { weekday: true });
}

/** 跨天时带日期的时间：今天只说时刻，其它带月日。 */
export function timeWithDay(value, nowValue) {
  const date = toDate(value);
  if (!date) return t('common.dash');
  const now = toDate(nowValue) || new Date();
  const sameDay = date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() && date.getDate() === now.getDate();
  return sameDay ? clockSeconds(value)
    : `${t('date.monthDay', {
      month: date.getMonth() + 1, day: date.getDate(),
    })} ${clockSeconds(value)}`;
}

/** 起止时间：同一天显示 "14:32–14:35"，跨天显示完整日期。 */
export function rangeLabel(startValue, endValue) {
  const start = toDate(startValue);
  const end = toDate(endValue);
  if (!start) return t('common.dash');
  if (!end) return clockSeconds(startValue);
  if (start.getFullYear() === end.getFullYear() &&
      start.getMonth() === end.getMonth() &&
      start.getDate() === end.getDate()) {
    return `${clock(startValue)}–${clock(endValue)}`;
  }
  return `${dateLabel(startValue, { weekday: false })} ${clock(startValue)}` +
    ` – ${dateLabel(endValue, { weekday: false })} ${clock(endValue)}`;
}

/** 秒数 → 「6 分 5 秒」「3 分 12 秒」「1 小时 4 分」「18 秒」。 */
export function duration(seconds) {
  const total = Number(seconds);
  if (!Number.isFinite(total) || total < 0) return t('common.dash');
  if (total < 1) return t('common.lessThanSecond');
  const whole = Math.round(total);
  if (whole < 60) return t('common.seconds', { n: whole });
  if (whole < HOUR) {
    const minutes = Math.floor(whole / 60);
    const rest = whole % 60;
    return rest
      ? t('common.durationMinutes', { m: minutes, s: rest })
      : t('common.minutes', { n: minutes });
  }
  const hours = Math.floor(whole / HOUR);
  const minutes = Math.round((whole % HOUR) / 60);
  return minutes
    ? t('common.durationHM', { h: hours, m: minutes })
    : t('common.hours', { n: hours });
}

/** 紧凑时长（缩略图角标）：3:12 / 1:04:00 */
export function durationShort(seconds) {
  const total = Number(seconds);
  if (!Number.isFinite(total) || total < 0) return t('common.dash');
  const whole = Math.round(total);
  const h = Math.floor(whole / HOUR);
  const m = Math.floor((whole % HOUR) / 60);
  const s = whole % 60;
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

/** 「34 分钟前有变化」「1 小时前有变化」「2 天前有变化」。 */
export function sinceText(secondsAgo) {
  const value = Number(secondsAgo);
  if (!Number.isFinite(value) || value < 0) return null;
  if (value < 60) return t('common.justNow');
  if (value < HOUR) return t('common.ago', { n: Math.floor(value / MINUTE) });
  if (value < DAY) return t('common.agoHours', { n: Math.floor(value / HOUR) });
  return t('common.agoDays', { n: Math.floor(value / DAY) });
}

/** 字节 → 人类可读容量。未知返回 null（界面显示「—」）。 */
export function bytes(value) {
  const total = Number(value);
  if (!Number.isFinite(total) || total < 0) return null;
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = total;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  const digits = size >= 100 || index === 0 ? 0 : 1;
  return `${size.toFixed(digits)} ${units[index]}`;
}

/** 毫秒 → 「0.3 秒」；无样本返回「未测」。 */
export function milliseconds(value) {
  const ms = Number(value);
  if (!Number.isFinite(ms) || ms < 0) return t('common.notMeasured');
  if (ms < 1000) return t('common.seconds', { n: ms.toFixed(1) });
  return t('common.seconds', { n: (ms / 1000).toFixed(1) });
}

/** 秒 → 「0.3 s」（高级页表格用）。 */
export function secondsUnit(value) {
  const s = Number(value);
  if (!Number.isFinite(s) || s < 0) return t('common.notMeasured');
  return `${s < 10 ? s.toFixed(1) : Math.round(s)} s`;
}

/** 计数：千分位；undefined/null 返回 null（界面显示「—」而不是 0）。 */
export function count(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return null;
  return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
}

/** 百分比条宽度：相对最大值。 */
export function ratio(value, max) {
  const v = Number(value);
  const m = Number(max);
  if (!Number.isFinite(v) || !Number.isFinite(m) || m <= 0) return 0;
  return Math.max(2, Math.min(100, (v / m) * 100));
}

export default {
  toDate, clock, clockSeconds, dayKey, todayKey, dateLabel, dayDateLabel,
  parseDay, dayLabel, timeWithDay, rangeLabel, duration, durationShort,
  sinceText, bytes, milliseconds, secondsUnit, count, ratio,
};
