// nav-rail.js —— 左侧 72px 导航栏：5 项，选中态 = surface-2 + 左侧指示条。
import { h, icon } from '../lib/dom.js';
import { t } from '../copy.js';
import { navigate, currentRoute } from '../router.js';

//: 顺序固定；「设置」贴底。高级页不在导航里（入口在设置与状态胶囊）。
const ITEMS = [
  { key: 'home', icon: 'house', path: '#/home' },
  { key: 'events', icon: 'list-video', path: '#/events' },
  { key: 'playback', icon: 'clapperboard', path: '#/playback' },
  { key: 'devices', icon: 'cctv', path: '#/devices' },
];
const BOTTOM = { key: 'settings', icon: 'settings', path: '#/settings' };

function link(item, active) {
  return h('a', {
    href: item.path,
    class: active ? 'on' : null,
    'aria-current': active ? 'page' : null,
    'data-testid': `nav-${item.key}`,
    onclick: (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      navigate(item.path);
    },
  }, icon(item.icon), h('span', { text: t(`nav.${item.key}`) }));
}

export function renderNavRail(node) {
  const route = currentRoute() || { name: 'home' };
  const active = route.name;
  node.replaceChildren();
  for (const item of ITEMS) {
    node.appendChild(link(item, active === item.key));
  }
  const bottom = h('div.bottom');
  // 高级页也高亮「设置」，顶栏面包屑说明当前位置。
  const settingsActive = active === 'settings' || active === 'advanced';
  bottom.appendChild(link(BOTTOM, settingsActive));
  node.appendChild(bottom);
  return node;
}

export default { renderNavRail };
