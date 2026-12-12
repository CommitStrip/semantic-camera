// pages/devices.js —— 设备：4 列卡片 + 详情（改名、关注区域、停用、删除）。
//
// 摄像头增删改与连接测试都走 /api/ui/cameras/*；写入场所档案后提示
// 「重启分析服务后生效」，不假装已经生效。

import { h, icon, setReady } from '../lib/dom.js';
import { t } from '../copy.js';
import { api } from '../api.js';
import { cameraStatusOf, cameraTag } from '../lib/states.js';
import {
  emptyState, loadingState, errorState,
} from '../components/empty-state.js';
import { openDialog } from '../components/dialog.js';
import { toast } from '../components/toast.js';
import { sinceText } from '../lib/format.js';
import { cameraLabel, isUnnamedCamera } from '../lib/cameras.js';

let ctxRef = null;
let rows = [];
let hostRef = null;
let loadError = null;
let mountSeq = 0;

function metaText(row) {
  const status = cameraStatusOf(row);
  if (status === 'disabled') return t('devices.cardMetaDisabled');
  if (status === 'offline') return t('devices.cardMetaOffline');
  if (status === 'stalled') {
    return t('devices.cardMetaStalled', { n: Math.round(row.stalled_seconds || 0) });
  }
  const events = row.today_events === null || row.today_events === undefined
    ? t('common.dash') : row.today_events;
  return row.recording
    ? t('devices.cardMetaOnline', { n: events })
    : t('devices.cardMetaOnlineNoRec', { n: events });
}

function detectorNote(row) {
  const unavailable = row && row.detector_unavailable === true;
  const monitorOnly = row && row.monitor_only === true;
  if (!unavailable && !monitorOnly) return null;
  // 只有相机本身在线时才谈检测；断线时先说断线，避免两条故障
  // 提示互相干扰（断线时检测状态没有意义）。
  if (row.online !== true) return null;
  const detail = String(row.detector_detail || '').trim();
  return h('div.dnote', {
    'data-testid': 'device-detector-note',
    'data-detector-issue': row.detector_issue || '',
    style: { marginTop: '4px', fontSize: '12px', lineHeight: '1.45',
      color: 'var(--danger)' },
  }, [
    h('span', { style: { fontWeight: '600' },
      text: unavailable ? t('state.camera.detectorUnavailable')
        : t('state.camera.detectorMonitorOnly') }),
    h('span', { text: '：' }),
    h('span', { text: unavailable
      ? (detail || t('state.camera.detectorUnavailableHint'))
      : t('state.camera.detectorMonitorOnlyHint') }),
  ]);
}


function card(row) {
  const status = cameraStatusOf(row);
  const feed = h('div.feed', { class: status === 'online' || status === 'stalled'
    ? null : 'off' });
  // 空白底色，不放任何示例画面；有真实帧才覆盖上去。
  feed.appendChild(h('div.scene'));
  const hasFrame = Boolean(row.frame_url) &&
    status !== 'offline' && status !== 'disabled';
  if (hasFrame) {
    const img = h('img', {
      src: row.frame_url, alt: '', loading: 'lazy',
      style: { position: 'absolute', inset: '0', width: '100%',
        height: '100%', objectFit: 'cover' },
    });
    feed.appendChild(img);
  } else {
    const msg = h('div.center-msg');
    const readFailed = status === 'online' || status === 'stalled';
    msg.appendChild(icon(readFailed ? 'video-off'
      : status === 'disabled' ? 'video-off' : 'wifi-off'));
    msg.appendChild(h('span.t', {
      text: readFailed ? t('devices.readFailed')
        : t(`state.camera.${status === 'disabled' ? 'disabled' : 'offline'}`),
    }));
    feed.appendChild(msg);
  }
  const nameNode = h('div.n', null,
    h('span.dot', { class: cameraTag(status).tone === 'ok' ? null
      : cameraTag(status).tone }),
    h('span.nm', { text: cameraLabel(row) }),
    isUnnamedCamera(row)
      ? h('span.tag.neutral.unnamed', {
        text: t('devices.unnamed'), title: t('devices.unnamedHint'),
      })
      : null);
  const body = h('div.b', null,
    nameNode,
    h('div.s', { text: metaText(row) }),
    // 第 48 轮：画面在线但检测不可用时，卡片必须说出原因——
    // 否则用户看到"在线"却永远等不到告警，且会误以为是相机坏了。
    detectorNote(row));
  return h('button.dcard', {
    type: 'button',
    'data-testid': 'device-card',
    'data-camera': row.id,
    'data-state': status,
    onclick: () => ctxRef.navigate(`#/devices/${encodeURIComponent(row.id)}`),
  }, feed, body);
}

function countsLine() {
  const total = rows.length;
  // 第 48 轮：检测不可用的相机虽然画面在线，但不能算进"在线"总数——
  // 否则顶部写"3 台在线"、下面两张卡写"检测不可用"，自相矛盾。
  const online = rows.filter(
    (row) => cameraStatusOf(row) === 'online').length;
  const offline = rows.filter((row) => cameraStatusOf(row) === 'offline').length;
  const disabled = rows.filter((row) => cameraStatusOf(row) === 'disabled').length;
  const detectorDown = rows.filter(
    (row) => cameraStatusOf(row) === 'detector_unavailable').length;
  const parts = [t('devices.countOnline', { n: online })];
  if (detectorDown) {
    parts.push(t('devices.countDetectorUnavailable', { n: detectorDown }));
  }
  if (offline) parts.push(t('devices.countOffline', { n: offline }));
  if (disabled) parts.push(t('devices.countDisabled', { n: disabled }));
  return { total, text: parts.join(' · ') };
}

function paint() {
  const host = hostRef;
  if (!host || !host.isConnected) return;
  if (loadError) {
    // 摄像头列表读不到 ≠ 没有摄像头：不能画成"还没有添加摄像头"。
    host.replaceChildren(errorState({
      testid: 'devices-error',
      onRetry: () => reloadRows(),
    }));
    setReady(host, 'error');
    return;
  }
  const line = countsLine();
  const head = h('div.row', null,
    h('span', { style: { fontSize: '14px', fontWeight: '600' },
      text: t('devices.countLine', { total: line.total }) }),
    h('span.faint', { style: { fontSize: '13px' }, text: line.text }),
    h('span.spacer'),
    h('button.btn.primary', {
      type: 'button',
      'data-testid': 'add-camera',
      onclick: () => ctxRef.navigate('#/devices/add'),
    }, icon('plus', 'sm'), t('devices.add')));
  host.replaceChildren(head);
  if (!rows.length) {
    host.appendChild(emptyState({
      icon: 'cctv',
      title: t('devices.empty'),
      detail: t('devices.emptyHint'),
      action: { label: t('devices.add'), onClick: () => ctxRef.navigate('#/devices/add') },
      testid: 'devices-empty',
    }));
    setReady(host, 'ready');
    return;
  }
  const grid = h('div.dgrid');
  for (const row of rows) grid.appendChild(card(row));
  host.appendChild(grid);
  setReady(host, 'ready');
}

async function loadRows() {
  try {
    const payload = await api.uiCameras();
    rows = (payload && payload.cameras) || [];
    loadError = null;
  } catch (error) {
    rows = [];
    loadError = error;
  }
  return rows;
}

async function reloadRows() {
  const seq = mountSeq;
  await loadRows();
  if (seq !== mountSeq) return;
  paint();
}

async function applyUpdate(body) {
  try {
    const result = await api.postJson('/api/ui/cameras/update', body);
    toast(result && result.restart_required
      ? t('settings.restartRequired') : t('devices.detailSaved'));
    await loadRows();
    paint();
    return true;
  } catch (error) {
    toast(error && error.message ? error.message : t('devicesAdd.saveFail'),
      { tone: 'danger' });
    return false;
  }
}

function zoneEditor(cameraId) {
  return async () => {
    let config = null;
    try { config = await api.zones(cameraId); } catch (error) { config = null; }
    if (!config) {
      toast(t('error.unreadable'), { tone: 'warn' });
      return;
    }
    const grid = config.grid || { rows: 18, cols: 22 };
    const zones = Array.isArray(config.zones) ? config.zones.slice() : [];
    let selected = new Set();
    const nameInput = h('input', {
      type: 'text', placeholder: t('settings.factTextPlaceholder'),
      'data-testid': 'zone-name',
      style: { width: '100%' },
    });
    const cellsHost = h('div', {
      'data-testid': 'zone-grid',
      style: { display: 'grid',
        gridTemplateColumns: `repeat(${grid.cols}, 1fr)`,
        gap: '2px', marginTop: '10px' },
    });
    const paintCells = () => {
      cellsHost.replaceChildren();
      const limit = Math.min(grid.rows * grid.cols, 24 * 40);
      for (let index = 0; index < limit; index += 1) {
        const cell = h('button', {
          type: 'button',
          'aria-label': t('devices.zoneCell', { n: index }),
          style: { aspectRatio: '1', borderRadius: '2px',
            background: selected.has(index)
              ? 'var(--accent)' : 'var(--surface-3)',
            border: '0', padding: '0', minWidth: '10px' },
          onclick: () => {
            if (selected.has(index)) selected.delete(index);
            else selected.add(index);
            paintCells();
          },
        });
        cellsHost.appendChild(cell);
      }
    };
    paintCells();
    const list = h('div.rules-list');
    const paintList = () => {
      list.replaceChildren();
      if (!zones.length) {
        list.appendChild(h('div.faint', { style: { fontSize: '12px' },
          text: t('devices.detailZonesHint') }));
      }
      zones.forEach((zone, index) => {
        list.appendChild(h('div.rule-row', null,
          h('div.txt', null,
            h('div.t', { text: zone.name || zone.id || '—' }),
            h('div.m', { text: t('devices.zoneCells', {
              n: (zone.cells || []).length,
            }) })),
          h('button.btn.sm', {
            type: 'button', 'data-testid': 'zone-delete',
            onclick: () => {
              zones.splice(index, 1);
              paintList();
            },
          }, icon('x', 'sm'))));
      });
    };
    paintList();
    const dialog = openDialog({
      title: t('devices.detailZones'),
      body: h('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '10px' },
      },
      h('div.hint', null, icon('info', 'sm'), h('span', {
        text: t('devices.detailZonesHint'),
      })),
      list,
      h('span.label', { text: t('settings.rulesTitle') }),
      h('div.row', null, nameInput,
        h('button.btn.sm', {
          type: 'button', 'data-testid': 'zone-add',
          onclick: () => {
            const name = nameInput.value.trim();
            if (!name || !selected.size) {
              toast(t('devicesAdd.needName'), { tone: 'warn' });
              return;
            }
            zones.push({ id: `zone-${Date.now()}`, name,
              cells: Array.from(selected).sort((a, b) => a - b),
              rules: [] });
            selected = new Set();
            nameInput.value = '';
            paintCells();
            paintList();
          },
        }, t('settings.ruleAdd'))),
      cellsHost),
      footer: h('div.row', { style: { marginLeft: 'auto' } },
        h('button.btn', { type: 'button', onclick: () => dialog.close() },
          t('common.cancel')),
        h('button.btn.primary', {
          type: 'button', 'data-testid': 'zone-save',
          onclick: async () => {
            try {
              await api.saveZones({ camera: cameraId, zones });
              dialog.close();
              toast(t('settings.restartRequired'));
            } catch (error) {
              toast(t('devicesAdd.saveFail'), { tone: 'danger' });
            }
          },
        }, t('common.save'))),
    });
  };
}

function deviceDetail(cameraId) {
  const row = rows.find((item) => item.id === cameraId);
  if (!row) return;
  const status = cameraStatusOf(row);
  const nameInput = h('input', {
    type: 'text', value: row.name || row.id,
    'data-testid': 'device-name', style: { width: '100%' },
  });
  const body = h('div', { style: { display: 'flex', flexDirection: 'column',
    gap: '14px' } });
  body.appendChild(h('div', null, h('span.label', { text: t('devices.detailName') }),
    h('div.input', null, nameInput),
    isUnnamedCamera(row)
      ? h('div.hint', { style: { marginTop: '6px' } },
        h('span', { text: t('devices.unnamedHint') }))
      : null));
  const sourceRow = h('div', null,
    h('span.label', { text: t('devices.detailSource') }),
    h('div.input', null, h('span.mono', {
      text: row.source_kind === 'file' ? (row.file_mode || 'file') : '••••••',
    }), h('span.spacer'), h('span.tag.neutral', { text: t('devices.sourceHidden') })));
  body.appendChild(sourceRow);
  const enabledSwitch = h('button.switch', {
    type: 'button',
    class: status === 'disabled' ? null : 'on',
    role: 'switch',
    'aria-checked': status === 'disabled' ? 'false' : 'true',
    'aria-label': t('devices.detailEnable'),
    'data-testid': 'device-enabled',
    onclick: () => {
      const next = !enabledSwitch.classList.contains('on');
      enabledSwitch.classList.toggle('on', next);
      enabledSwitch.setAttribute('aria-checked', next ? 'true' : 'false');
    },
  });
  body.appendChild(h('div.field-row', null,
    h('span.label', { text: t('devices.detailEnable') }), enabledSwitch));
  body.appendChild(h('button.btn.sm', {
    type: 'button', 'data-testid': 'device-zones',
    onclick: zoneEditor(cameraId),
  }, icon('scan-eye', 'sm'), t('devices.detailZones')));
  body.appendChild(h('button.btn.sm.danger', {
    type: 'button', 'data-testid': 'device-delete',
    onclick: async () => {
      if (!window.confirm(t('devices.detailDeleteConfirm'))) return;
      try {
        await api.postJson('/api/ui/cameras/delete', { id: cameraId });
        dialog.close();
        toast(t('settings.restartRequired'));
        await loadRows();
        paint();
        ctxRef.navigate('#/devices');
      } catch (error) {
        toast(error && error.message ? error.message : t('devicesAdd.saveFail'),
          { tone: 'danger' });
      }
    },
  }, icon('x', 'sm'), t('devices.detailDelete')));

  const dialog = openDialog({
    title: t('devices.detailTitle'),
    narrow: true,
    body,
    footer: h('div.row', { style: { marginLeft: 'auto' } },
      h('button.btn', { type: 'button', onclick: () => dialog.close() },
        t('common.cancel')),
      h('button.btn.primary', {
        type: 'button', 'data-testid': 'device-save',
        onclick: async () => {
          const ok = await applyUpdate({
            id: cameraId,
            name: nameInput.value.trim() || cameraId,
            enabled: enabledSwitch.classList.contains('on'),
          });
          if (ok) dialog.close();
        },
      }, t('common.save'))),
    onClose: () => ctxRef.navigate('#/devices'),
  });
}

export async function mount(view, ctx) {
  ctxRef = ctx;
  mountSeq += 1;
  const seq = mountSeq;
  view.classList.remove('flush');
  hostRef = h('div', { id: 'devices-body', 'data-ready': 'loading' });
  hostRef.appendChild(loadingState({ testid: 'devices-loading' }));
  view.replaceChildren(hostRef);
  await loadRows();
  if (seq !== mountSeq) return null;
  paint();
  if (ctx.route.id && ctx.route.id !== 'add') deviceDetail(ctx.route.id);
  return null;
}

export default { mount };
