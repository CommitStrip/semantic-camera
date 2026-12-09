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
      color: unavailable ? 'var(--danger)' : 'var(--muted)' },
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
    if (result && result.restart_required === true) {
      toast(t('settings.restartRequired'));
    } else {
      toast(t('settings.appliedLive'));
    }
    await loadRows();
    paint();
    return true;
  } catch (error) {
    toast(error && error.message ? error.message : t('devicesAdd.saveFail'),
      { tone: 'danger' });
    return false;
  }
}

const ZONE_FILLS = [
  'rgba(16,185,129,.34)',
  'rgba(245,158,11,.34)',
  'rgba(168,85,247,.34)',
  'rgba(6,182,212,.34)',
  'rgba(244,63,94,.34)',
];
const ZONE_DOTS = ['#10B981', '#F59E0B', '#A855F7', '#06B6D4', '#F43F5E'];

function zoneEditor(cameraId) {
  return async () => {
    let config = null;
    try { config = await api.zones(cameraId); } catch (error) { config = null; }
    if (!config) {
      toast(t('error.unreadable'), { tone: 'warn' });
      return;
    }
    const row = rows.find((item) => item.id === cameraId) || {};
    const grid = config.grid || { rows: 18, cols: 22 };
    const cols = Math.max(1, Number(grid.cols) || 22);
    const gridRows = Math.max(1, Number(grid.rows) || 18);
    const limit = Math.min(gridRows * cols, 24 * 40);
    const zones = Array.isArray(config.zones) ? config.zones.slice() : [];
    let selected = new Set();
    let mode = 'rect';
    let dragState = null;
    let suppressClick = false;
    let closed = false;

    const nameInput = h('input', {
      type: 'text', placeholder: t('devices.zoneNamePlaceholder'),
      'data-testid': 'zone-name',
      style: { width: '100%' },
    });

    const countLabel = h('span.faint', {
      'data-testid': 'zone-selected-count',
      style: { fontSize: '12px', marginLeft: 'auto' },
      text: t('devices.zoneSelectedCount', { n: 0 }),
    });

    const stage = h('div.zone-stage');
    const emptyMsg = h('div.zone-stage-empty', {
      text: t('devices.zoneNoFrame'),
    });
    const streamSrc = row.stream_url
      || `/api/stream/video/${encodeURIComponent(cameraId)}?w=960&fps=8`;
    const frameFallback = () => row.frame_url
      || `/api/frame/${encodeURIComponent(cameraId)}?w=960&t=${Date.now()}`;

    const stageImg = h('img.zone-stage-img', {
      alt: '',
      draggable: 'false',
      'data-testid': 'zone-stage-img',
    });
    let triedFallback = false;
    stageImg.onload = () => {
      if (closed) return;
      emptyMsg.hidden = true;
      if (stageImg.naturalWidth > 0 && stageImg.naturalHeight > 0) {
        stage.style.aspectRatio = `${stageImg.naturalWidth} / ${stageImg.naturalHeight}`;
      }
    };
    stageImg.onerror = () => {
      if (closed) return;
      if (!triedFallback) {
        triedFallback = true;
        stageImg.src = frameFallback();
        return;
      }
      stageImg.hidden = true;
      emptyMsg.hidden = false;
    };
    stageImg.src = streamSrc;

    const cellsHost = h('div.zone-grid', {
      'data-testid': 'zone-grid',
      style: {
        gridTemplateColumns: `repeat(${cols}, 1fr)`,
        gridTemplateRows: `repeat(${gridRows}, 1fr)`,
      },
    });

    const cellNodes = [];
    for (let index = 0; index < limit; index += 1) {
      const cell = h('button.zone-cell', {
        type: 'button',
        'aria-label': t('devices.zoneCell', { n: index }),
        onclick: () => {
          if (suppressClick) return;
          if (selected.has(index)) selected.delete(index);
          else selected.add(index);
          paintCells();
        },
      });
      cellNodes.push(cell);
      cellsHost.appendChild(cell);
    }

    const previewSet = () => {
      const set = new Set();
      if (!dragState || dragState.mode !== 'rect') return set;
      const r0 = Math.min(dragState.anchorR, dragState.curR);
      const r1 = Math.max(dragState.anchorR, dragState.curR);
      const c0 = Math.min(dragState.anchorC, dragState.curC);
      const c1 = Math.max(dragState.anchorC, dragState.curC);
      for (let r = r0; r <= r1; r += 1) {
        for (let c = c0; c <= c1; c += 1) {
          const idx = r * cols + c;
          if (idx >= 0 && idx < limit) set.add(idx);
        }
      }
      return set;
    };

    const paintCells = () => {
      const savedMap = new Map();
      zones.forEach((zone, zIdx) => {
        const fill = ZONE_FILLS[zIdx % ZONE_FILLS.length];
        for (const cIdx of (zone.cells || [])) savedMap.set(cIdx, fill);
      });
      const preview = previewSet();
      for (let index = 0; index < limit; index += 1) {
        const node = cellNodes[index];
        const isSel = selected.has(index);
        const isPrev = preview.has(index);
        node.classList.toggle('sel', isSel);
        node.classList.toggle('preview', !isSel && isPrev);
        if (isSel || isPrev) node.style.background = '';
        else node.style.background = savedMap.get(index) || '';
      }
      countLabel.textContent = t('devices.zoneSelectedCount', { n: selected.size });
    };

    const cellAtPointer = (event) => {
      const rect = cellsHost.getBoundingClientRect();
      if (!rect.width || !rect.height) return null;
      const rx = Math.max(0, Math.min(0.999999, (event.clientX - rect.left) / rect.width));
      const ry = Math.max(0, Math.min(0.999999, (event.clientY - rect.top) / rect.height));
      const c = Math.floor(rx * cols);
      const r = Math.floor(ry * gridRows);
      const idx = r * cols + c;
      return idx >= 0 && idx < limit ? { r, c, idx } : null;
    };

    const finishDrag = () => {
      if (!dragState) return;
      if (dragState.mode === 'rect') {
        const isSingle = !dragState.moved
          && dragState.anchorR === dragState.curR
          && dragState.anchorC === dragState.curC;
        if (isSingle) {
          const idx = dragState.anchorR * cols + dragState.anchorC;
          if (selected.has(idx)) selected.delete(idx);
          else selected.add(idx);
        } else {
          for (const idx of previewSet()) selected.add(idx);
        }
      }
      dragState = null;
      suppressClick = true;
      setTimeout(() => { suppressClick = false; }, 0);
      paintCells();
    };

    cellsHost.addEventListener('pointerdown', (event) => {
      if (event.button !== 0 && event.button !== undefined) return;
      const hit = cellAtPointer(event);
      if (!hit) return;
      event.preventDefault();
      if (cellsHost.setPointerCapture) {
        try { cellsHost.setPointerCapture(event.pointerId); } catch (e) { /* 忽略 */ }
      }
      if (mode === 'rect') {
        dragState = {
          mode: 'rect', anchorR: hit.r, anchorC: hit.c,
          curR: hit.r, curC: hit.c, moved: false,
        };
      } else {
        const fill = mode === 'erase' ? false : !selected.has(hit.idx);
        if (fill) selected.add(hit.idx);
        else selected.delete(hit.idx);
        dragState = {
          mode: fill ? 'add' : 'remove', lastIdx: hit.idx, moved: false,
        };
      }
      paintCells();
    });

    cellsHost.addEventListener('pointermove', (event) => {
      if (!dragState) return;
      const hit = cellAtPointer(event);
      if (!hit) return;
      if (dragState.mode === 'rect') {
        if (hit.r === dragState.curR && hit.c === dragState.curC) return;
        dragState.curR = hit.r;
        dragState.curC = hit.c;
        dragState.moved = true;
        paintCells();
        return;
      }
      if (hit.idx === dragState.lastIdx) return;
      dragState.lastIdx = hit.idx;
      dragState.moved = true;
      if (dragState.mode === 'add') selected.add(hit.idx);
      else selected.delete(hit.idx);
      paintCells();
    });

    cellsHost.addEventListener('pointerup', finishDrag);
    cellsHost.addEventListener('pointercancel', finishDrag);

    stage.appendChild(stageImg);
    stage.appendChild(emptyMsg);
    stage.appendChild(cellsHost);

    const modeChips = [];
    const toolbar = h('div.zone-toolbar');
    const paintToolbar = () => {
      modeChips.forEach(([m, btn]) => btn.classList.toggle('on', mode === m));
    };
    for (const [m, key] of [
      ['rect', 'zoneModeRect'],
      ['brush', 'zoneModeBrush'],
      ['erase', 'zoneModeErase'],
    ]) {
      const btn = h('button.chip', {
        type: 'button',
        class: mode === m ? 'on' : null,
        'data-testid': `zone-mode-${m}`,
        onclick: () => { mode = m; paintToolbar(); },
      }, t(`devices.${key}`));
      modeChips.push([m, btn]);
      toolbar.appendChild(btn);
    }
    toolbar.appendChild(h('button.btn.sm', {
      type: 'button',
      'data-testid': 'zone-clear',
      onclick: () => { selected = new Set(); paintCells(); },
    }, t('devices.zoneClear')));
    toolbar.appendChild(countLabel);

    const list = h('div.rules-list');
    const paintList = () => {
      list.replaceChildren();
      if (!zones.length) {
        list.appendChild(h('div.faint', { style: { fontSize: '12px' },
          text: t('devices.detailZonesHint') }));
      }
      zones.forEach((zone, index) => {
        list.appendChild(h('div.rule-row', null,
          h('span.zone-swatch', {
            style: { background: ZONE_DOTS[index % ZONE_DOTS.length] },
          }),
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
              paintCells();
            },
          }, icon('x', 'sm'))));
      });
    };

    paintCells();
    paintList();

    const commitCurrentSelection = ({ warnIfEmpty = false } = {}) => {
      if (!selected.size) {
        if (warnIfEmpty) toast(t('devices.zoneNeedSelection'), { tone: 'warn' });
        return false;
      }
      const name = nameInput.value.trim()
        || t('devices.zoneDefaultName', { n: zones.length + 1 });
      zones.push({
        id: `zone-${Date.now()}-${zones.length + 1}`,
        name,
        cells: Array.from(selected).sort((a, b) => a - b),
        rules: [],
      });
      selected = new Set();
      nameInput.value = '';
      paintCells();
      paintList();
      return true;
    };

    const dialog = openDialog({
      title: t('devices.detailZones'),
      onClose: () => {
        closed = true;
        stageImg.onload = null;
        stageImg.onerror = null;
        stageImg.removeAttribute('src');
      },
      body: h('div.zone-editor', null,
        h('div.hint', null, icon('info', 'sm'), h('span', {
          text: t('devices.zoneOverlayHint'),
        })),
        toolbar,
        stage,
        h('div', null,
          h('span.label', { text: t('devices.zoneNameLabel') }),
          h('div.row', null,
            h('div.input', { style: { flex: '1' } }, nameInput),
            h('button.btn.sm', {
              type: 'button', 'data-testid': 'zone-add',
              onclick: () => {
                if (!selected.size) {
                  toast(t('devices.zoneNeedSelection'), { tone: 'warn' });
                  return;
                }
                if (!nameInput.value.trim()) {
                  toast(t('devicesAdd.needName'), { tone: 'warn' });
                  return;
                }
                commitCurrentSelection();
              },
            }, t('devices.zoneAdd')))),
        list),
      footer: h('div.row', { style: { marginLeft: 'auto' } },
        h('button.btn', { type: 'button', onclick: () => dialog.close() },
          t('common.cancel')),
        h('button.btn.primary', {
          type: 'button', 'data-testid': 'zone-save',
          onclick: async () => {
            if (selected.size > 0) commitCurrentSelection();
            try {
              await api.saveZones({ camera: cameraId, zones });
              dialog.close();
              toast(t('devices.zoneSaved'));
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
  const initialDet = row.detector_enabled === true;
  const detectorSwitch = h('button.switch', {
    type: 'button',
    class: initialDet ? 'on' : null,
    role: 'switch',
    'aria-checked': initialDet ? 'true' : 'false',
    'aria-label': t('devices.detectorHybridLabel'),
    'data-testid': 'device-detector-toggle',
    onclick: () => {
      const next = !detectorSwitch.classList.contains('on');
      detectorSwitch.classList.toggle('on', next);
      detectorSwitch.setAttribute('aria-checked', next ? 'true' : 'false');
    },
  });
  body.appendChild(h('div', null,
    h('div.field-row', null,
      h('span.label', { text: t('devices.detectorHybridLabel') }), detectorSwitch),
    h('div.faint', { style: { fontSize: '12px', marginTop: '4px' },
      text: t('devices.detectorHybridHint') })));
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
          const patch = {
            id: cameraId,
            name: nameInput.value.trim() || cameraId,
            enabled: enabledSwitch.classList.contains('on'),
          };
          const detNext = detectorSwitch.classList.contains('on');
          if (detNext !== initialDet) patch.detector_enabled = detNext;
          const ok = await applyUpdate(patch);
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
