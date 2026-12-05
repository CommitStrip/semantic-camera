// lib/cloud.js —— 云端失败原因码 → 一句可行动的中文（唯一映射）。
//
// 后端只给固定原因码（cloud_auth_failed / cloud_quota_exhausted /
// cloud_rate_limited / cloud_timeout / cloud_offline / cloud_server_error），
// 界面绝不再解析 "cloud_http_error:401" 这类内部短码。

import { t } from '../copy.js';

const KEYS = {
  cloud_auth_failed: 'cloud.authFailed',
  cloud_quota_exhausted: 'cloud.quotaExhausted',
  cloud_rate_limited: 'cloud.rateLimited',
  cloud_timeout: 'cloud.timeout',
  cloud_offline: 'cloud.offline',
  cloud_server_error: 'cloud.serverError',
};

/** @returns {{text: string, action: boolean}} */
export function cloudErrorText(cloud) {
  if (!cloud) return { text: '', action: false };
  const code = cloud.code;
  const key = KEYS[code];
  const retry = Number(cloud.retry_after_s);
  if (key === 'cloud.rateLimited' && Number.isFinite(retry) && retry > 0) {
    return { text: t('cloud.rateLimitedRetry', { n: Math.round(retry) }),
      action: false };
  }
  // 只要能归到固定原因，就给一个「去设置」入口：密钥/额度要改配置，
  // 超时/断网也可能是因为换了网络或服务地址，让用户有地方可去。
  return {
    text: key ? t(key) : t('cloud.unknown'),
    action: Boolean(key),
  };
}

export default { cloudErrorText };
