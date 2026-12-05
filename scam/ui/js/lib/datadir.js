// datadir.js —— 「打开数据目录」的唯一实现（设置页与高级页共用）。
//
// 打不开文件管理器时不假装成功：把路径复制到剪贴板并说明，用户仍能自己
// 在资源管理器里打开。

import { api } from '../api.js';
import { t } from '../copy.js';
import { toast } from '../components/toast.js';

async function copyPath(path) {
  if (!path) return false;
  try {
    await navigator.clipboard.writeText(String(path));
    return true;
  } catch (error) {
    return false;
  }
}

export async function openDataDir() {
  let result = null;
  try {
    result = await api.openDataDir();
  } catch (error) {
    result = null;
  }
  if (result && result.ok) {
    toast(t('settings.openedDataDir'));
    return true;
  }
  const path = result && result.path;
  if (await copyPath(path)) {
    toast(t('settings.openDataDirFailed'), { tone: 'warn' });
  } else {
    toast(t('error.unreadable'), { tone: 'warn' });
  }
  return false;
}

export default { openDataDir };
