"""server_routes.py —— 工作台 HTTP GET / POST 路由分发与处理器。"""

import json
import os
import sqlite3
import time
from urllib.parse import parse_qs, unquote

from .server_state import CAMERA_ID_RE, WorkbenchDbUnavailable


def _query(handler):
    return parse_qs(handler.path.split("?", 1)[1]) if "?" in handler.path else {}


def _q1(query, key, default=None):
    return (query.get(key) or [default])[0]


def _int_param(query, key, default, *, lo=None, hi=None):
    val = int(_q1(query, key, str(default)))
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val


# ---- GET 处理函数 ----------------------------------------------------------

def _get_ready(h):
    from . import ui_api
    from .instance_lock import _active, entry_root
    from .startup_checks import startup_checks
    payload = ui_api.ready_payload(h.server.state)
    payload["checks"] = startup_checks(
        _active.get() or entry_root(None),
        config_path=getattr(h.server.state, "config_path", None))
    h._json(payload)


def _get_ui_events(h):
    from . import ui_api
    query = _query(h)
    try:
        limit = int(_q1(query, "limit", "30"))
    except ValueError:
        h._json({"error": "invalid limit"}, 400)
        return
    payload = ui_api.event_page(
        h.server.state,
        camera=_q1(query, "camera"),
        day=_q1(query, "day"),
        status=_q1(query, "status"),
        category=_q1(query, "category"),
        q=_q1(query, "q"),
        cursor=_q1(query, "cursor"),
        limit=limit,
        order=_q1(query, "order", "newest"))
    if payload.get("reason") == "invalid_cursor":
        h._json({"error": "invalid cursor"}, 400)
        return
    h._json(payload)


def _get_ui_cameras(h):
    from . import ui_api
    try:
        rows = ui_api.camera_rows(h.server.state, day=_q1(_query(h), "day"))
    except Exception as exc:  # noqa: BLE001
        h._json({"ok": False, "error": "cameras_unavailable",
                 "detail": type(exc).__name__, "cameras": []}, 503)
        return
    if isinstance(rows, dict) and rows.get("ok") is False:
        h._json({**rows, "cameras": []}, 503)
        return
    if isinstance(rows, dict) and "cameras" in rows:
        rows = rows["cameras"]
    h._json({"cameras": rows})


def _get_health(h):
    state = h.server.state
    cams = [{"id": cid, "ratio": round(m.gate.last_ratio, 4)}
            for cid, m in state.monitors.items()]
    runtime = getattr(state, "runtime", None)
    if not cams and callable(getattr(runtime, "snapshot", None)):
        try:
            snap = runtime.snapshot() or {}
        except Exception:  # noqa: BLE001
            snap = {}
        cams = [{"id": r["camera"], "online": True, "ratio": None}
                for r in snap.get("cameras", [])
                if isinstance(r, dict) and r.get("camera") and r.get("online") is True]
    recording = state.recorders.status() if state.recorders is not None else []
    payload = {"cameras": cams, "count": len(cams), "recording": recording}

    if runtime is not None:
        try:
            raw_rt = runtime.snapshot()
            payload["runtime"] = raw_rt
            from .public_diagnostics import redact_payload
            payload["runtime_public"] = redact_payload(raw_rt)
        except Exception as exc:
            payload["runtime"] = {"state": "unavailable", "error": type(exc).__name__}
        health_fn = getattr(runtime, "health_snapshot", None)
        if callable(health_fn):
            try:
                full = health_fn() or {}
            except Exception as exc:  # noqa: BLE001
                full = {"state": "unavailable", "error": type(exc).__name__}
            if isinstance(full, dict):
                if isinstance(full.get("detection_queue_depth"), dict):
                    payload["detection_queue_depth"] = full["detection_queue_depth"]
                if isinstance(full.get("maintenance"), dict):
                    entry = dict(full["maintenance"])
                    if "total_events" not in entry:
                        try:
                            conn = getattr(getattr(runtime, "store", None), "conn", None)
                            if conn is not None:
                                entry["total_events"] = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
                        except Exception:  # noqa: BLE001
                            entry["total_events"] = None
                    payload["maintenance"] = entry
                if isinstance(full.get("storage_usage"), dict):
                    payload["storage_usage"] = full["storage_usage"]
                if isinstance(full.get("retention_days"), dict):
                    payload["retention_days"] = full["retention_days"]
        try:
            from .cloud_errors import classify as _classify_cloud
            und = (payload.get("runtime") or {}).get("understanding") or {}
            last_err = und.get("last_error") if isinstance(und, dict) else None
            cloud_error = _classify_cloud(last_err) if last_err else None
        except Exception:  # noqa: BLE001
            cloud_error = None
        payload["cloud_error"] = cloud_error
        payload["cloud_error_code"] = (cloud_error or {}).get("code")
        inst_id = getattr(state, "runtime_instance_id", None)
        started_at = getattr(state, "started_at", None)
        if isinstance(inst_id, str) and inst_id and isinstance(started_at, str) and started_at:
            payload["runtime_instance"] = {"runtime_instance_id": inst_id, "started_at": started_at}

    l1_groups = getattr(state, "l1", None)
    if l1_groups:
        try:
            groups = []
            for g in l1_groups:
                snap = dict(g["pipeline"].snapshot())
                per_camera = snap.pop("cameras", {})
                snap["cameras"] = list(g["cameras"])
                snap["per_camera"] = per_camera
                groups.append(snap)
            payload["l1"] = groups
        except Exception:  # noqa: BLE001
            payload["l1"] = [{"error": "snapshot_unavailable"}]

    materials_store = getattr(state, "materials", None)
    if materials_store:
        try:
            payload["materials"] = materials_store.snapshot()
        except Exception:  # noqa: BLE001
            payload["materials"] = {"error": "materials_unavailable"}

    l2_runtime = getattr(state, "l2", None)
    if l2_runtime is not None:
        try:
            payload["l2"] = l2_runtime.snapshot()
        except Exception:  # noqa: BLE001
            payload["l2"] = {"error": "l2_unavailable"}

    configured = getattr(state, "understanding_enabled", None)
    if type(configured) is bool:
        payload["understanding_capability"] = {"configured": configured}

    notify_hub = getattr(state, "notify_hub", None)
    if notify_hub is not None:
        try:
            payload["notify"] = notify_hub.snapshot()
        except Exception as exc:
            payload["notify"] = {"state": "unavailable", "error": type(exc).__name__}

    backfill = getattr(state, "backfill", None)
    if backfill is not None:
        try:
            payload["backfill"] = dict(backfill)
        except Exception as exc:
            payload["backfill"] = {"state": "unavailable", "error": type(exc).__name__}
    h._json(payload)


def _get_capabilities(h):
    from .capabilities import probe
    venue = {}
    if getattr(h.server.state, "config_path", None):
        try:
            from .config import load_venue
            venue = load_venue(h.server.state.config_path)
        except Exception:  # noqa: BLE001
            venue = {}
    h._json(probe(getattr(h.server.state, "convergence_db", None),
                  venue, getattr(h.server.state, "access", None)))


def _get_access(h):
    from .access import ROLE_CAPABILITIES, render_text
    session = h._session()
    h._json({
        "session": session,
        "capabilities": sorted(ROLE_CAPABILITIES.get(session.get("role"), [])),
        "summary": render_text(session),
    })


def _get_audit(h, path):
    _s, ok = h._authorize("config", "read_audit", path)
    if not ok:
        return
    from .audit import history
    try:
        limit = _int_param(_query(h), "limit", 100, lo=1, hi=500)
    except ValueError:
        h._json({"error": "invalid limit"}, 400)
        return
    db = getattr(h.server.state, "convergence_db", None)
    h._json({"entries": history(db, limit=limit), "limit": limit})


def _get_cameras(h):
    from . import ui_api
    try:
        rows = ui_api.camera_rows(h.server.state)
    except Exception:  # noqa: BLE001
        rows = []
    if not rows:
        rows = h.server.state.cameras()
    h._json({"cameras": rows})


def _get_snapshots(h):
    from . import ui_api
    query = _query(h)
    raw_ids = _q1(query, "ids", "")
    ids = [item for item in raw_ids.split(",") if item.strip()]
    try:
        width = _int_param(query, "w", 640, lo=160, hi=1920)
    except ValueError:
        width = 640
    h._json(ui_api.snapshots(h.server.state, ids=ids, width=width))


def _get_frame(h, path):
    camera_id = unquote(path[len("/api/frame/"):])
    try:
        width = _int_param(_query(h), "w", 1280, lo=160, hi=1920)
    except ValueError:
        width = 1280
    st, content = h.server.state.read_frame(camera_id, max_width=width)
    if st == "unknown":
        h._json({"error": "camera not found", "state": st}, 404)
    elif st in ("offline", "empty"):
        h._json({"error": "frame unavailable", "state": st}, 503)
    elif st == "encode_failed":
        h._json({"error": "frame encode failed", "state": st}, 500)
    else:
        h._jpeg(content)


def _get_video_stream(h, path):
    camera_id = unquote(path[len("/api/stream/video/"):])
    query = _query(h)
    try:
        width = _int_param(query, "w", 640, lo=160, hi=1920)
    except ValueError:
        width = 640
    # 预览帧率跟随视频源：源多少帧就推多少帧。此前默认 10、上限 15，
    # 30fps 的摄像头只能看到 10fps——肉眼直接看出卡。上限放到 120 覆盖
    # 高帧率监控流；真正的节流在源侧（_pace 按摄像头协商帧率走）。
    # 不设上限：预览帧率由视频源决定（源 30 就 30，源 120 就 120）。
    try:
        fps = _int_param(query, "fps", 30, lo=1, hi=1000)
    except ValueError:
        fps = 30
    try:
        limit = _int_param(query, "max_frames", 0, lo=0, hi=10000)
    except ValueError:
        limit = 0
    h._serve_video_stream(
        camera_id, width=width, fps=fps,
        max_frames=(limit if limit > 0 else None),
        framed=_q1(query, "format") == "framed")


def _get_environment(h, path):
    state = h.server.state
    if "/baselines/" in path and path.endswith("/frame"):
        rest = path[len("/api/environment/"):]
        camera_id, tail = rest.split("/baselines/", 1)
        baseline_id = unquote(tail[:-len("/frame")])
        if not camera_id or "/" in camera_id or not baseline_id or "/" in baseline_id or "\\" in baseline_id:
            h._json({"error": "baseline not found"}, 404)
            return
        st, content = state.read_baseline_frame(camera_id, baseline_id=baseline_id)
        if st != "available":
            h._json({"error": "baseline frame unavailable", "state": st}, 404)
            return
        h._jpeg(content)
        return
    if path.endswith("/baseline/frame"):
        camera_id = unquote(path[len("/api/environment/"):-len("/baseline/frame")])
        if not camera_id or "/" in camera_id:
            h._json({"error": "camera not found"}, 404)
            return
        st, content = state.read_baseline_frame(camera_id)
        if st != "available":
            h._json({"error": "baseline frame unavailable", "state": st}, 404)
            return
        h._jpeg(content)
        return
    if path.endswith("/baselines"):
        camera_id = unquote(path[len("/api/environment/"):-len("/baselines")])
        if not camera_id or "/" in camera_id:
            h._json({"error": "camera not found"}, 404)
            return
        history = state.environment_baseline_history_v2(camera_id)
        if history is None:
            h._json({"error": "camera not found"}, 404)
            return
        h._json({"camera": camera_id, "baselines": history})
        return
    camera_id = unquote(path[len("/api/environment/"):])
    status = state.environment_status(camera_id)
    if status is None:
        h._json({"error": "camera not found"}, 404)
        return
    status["baseline"] = state.environment_baseline(camera_id)
    h._json(status)


def _get_convergence_search(h, path):
    _s, ok = h._authorize("events", "search_events", path)
    if not ok:
        return
    query = _query(h)
    try:
        limit = _int_param(query, "limit", 50, lo=1, hi=200)
    except ValueError:
        h._json({"error": "invalid limit"}, 400)
        return
    since = until = people_min = None
    try:
        if query.get("since"):
            since = float(query["since"][0])
        if query.get("until"):
            until = float(query["until"][0])
    except ValueError:
        h._json({"error": "invalid time range"}, 400)
        return
    try:
        if query.get("people_min"):
            people_min = int(query["people_min"][0])
    except ValueError:
        h._json({"error": "invalid people_min"}, 400)
        return
    try:
        payload = h.server.state.search_convergence_events(
            _q1(query, "q", ""), camera=_q1(query, "camera"),
            limit=limit, since=since, until=until,
            posture=_q1(query, "posture"), people_min=people_min)
        h._json(payload)
    except Exception:
        h._json({"error": "search unavailable"}, 503)


def _get_convergence_events(h, path):
    _s, ok = h._authorize("events", "list_events", path)
    if not ok:
        return
    query = _query(h)
    try:
        limit = int(_q1(query, "limit", "50"))
    except ValueError:
        h._json({"error": "invalid limit"}, 400)
        return
    try:
        h._json(h.server.state.convergence_events(
            camera=_q1(query, "camera"), state=_q1(query, "state"), limit=limit))
    except Exception:
        h._json({"error": "convergence unavailable"}, 503)


def _get_convergence_evidence(h, path):
    _s, ok = h._authorize("evidence", "read_evidence", path)
    if not ok:
        return
    eid = unquote(path[len("/api/convergence/evidence/"):])
    if not eid or "/" in eid:
        h._json({"error": "evidence not found"}, 404)
        return
    try:
        st, content = h.server.state.read_convergence_evidence(eid)
    except Exception:
        h._json({"error": "evidence unavailable"}, 503)
        return
    if content is None:
        h._json({"error": "evidence unavailable", "state": st}, 404)
        return
    if content[:4] == b"\x00\x00\x00" or content[4:8] == b"ftyp":
        h._video(content)
    else:
        h._jpeg(content)


def _get_convergence_recording(h, path):
    _s, ok = h._authorize("evidence", "read_recording", path)
    if not ok:
        return
    ref_id = unquote(path[len("/api/convergence/recording/"):])
    if not ref_id or "/" in ref_id:
        h._json({"error": "recording not found"}, 404)
        return
    try:
        full, reason = h.server.state.convergence_recording_file(ref_id)
    except Exception:
        h._json({"error": "recording unavailable"}, 503)
        return
    if full is None:
        h._json({"error": "recording unavailable", "state": reason}, 404)
        return
    h._video_file(full)


def _get_convergence_event_detail(h, path):
    _s, ok = h._authorize("events", "event_detail", path)
    if not ok:
        return
    event_id = unquote(path[len("/api/convergence/events/"):])
    if not event_id or "/" in event_id:
        h._json({"error": "event not found"}, 404)
        return
    try:
        detail = h.server.state.convergence_event_detail(event_id)
    except Exception:
        h._json({"error": "convergence unavailable"}, 503)
        return
    if detail is None:
        h._json({"error": "event not found"}, 404)
        return
    h._json(detail)


def _get_notifications(h):
    query = _query(h)
    try:
        limit = int(_q1(query, "limit", "20"))
    except ValueError:
        limit = 20
    kind = _q1(query, "kind", "initial_fact")
    if kind not in ("initial_fact", "semantic_update"):
        h._json({"error": "invalid kind"}, 400)
        return
    try:
        h._json(h.server.state.list_initial_notifications_v2(
            limit=limit, cursor=_q1(query, "cursor"), kind=kind))
    except ValueError:
        h._json({"error": "invalid cursor"}, 400)
    except Exception:
        h._json({"error": "notifications unavailable"}, 503)


def _get_models(h, path):
    _s, ok = h._authorize("config", "read_models", path)
    if not ok:
        return
    from .model_panel import catalog_view
    try:
        h._json(catalog_view(h._venue_for_models()))
    except Exception:  # noqa: BLE001
        h._json({"schema": "scam.models/v1", "models": [], "error": "models_unavailable"}, 503)


def _get_models_job(h, path):
    _s, ok = h._authorize("config", "read_model_job", path)
    if not ok:
        return
    from .model_panel import job_status
    job_id = _q1(_query(h), "id")
    if not job_id:
        h._json({"error": "id required"}, 400)
        return
    job = job_status(job_id)
    if job is None:
        h._json({"error": "job not found"}, 404)
        return
    h._json({"job": job})


def _get_baseline(h):
    from .attention_baseline import deviation, profile
    query = _query(h)
    try:
        window_min = float(_q1(query, "window_min", "60"))
    except ValueError:
        h._json({"error": "invalid window_min"}, 400)
        return
    db = getattr(h.server.state, "convergence_db", None)
    cam = _q1(query, "camera")
    try:
        learned = profile(db, camera=cam)
        h._json({"profile": learned, "deviation": deviation(db, camera=cam, window_min=window_min, learned=learned)})
    except Exception:
        h._json({"available": False, "reason": "baseline_unavailable"}, 503)


def _get_reports_daily(h):
    from .daily_report import build
    query = _query(h)
    try:
        hours = float(_q1(query, "hours", "24"))
    except ValueError:
        h._json({"error": "invalid hours"}, 400)
        return
    until = time.time()
    since = until - max(0.1, hours) * 3600.0
    try:
        h._json(build(getattr(h.server.state, "convergence_db", None),
                      since=since, until=until, camera=_q1(query, "camera")))
    except Exception:
        h._json({"available": False, "problems": ["report_unavailable"]}, 503)


def _get_legacy_events(h):
    conn = h.server.state._conn()
    try:
        rows = conn.execute(
            "SELECT semantic_event_id AS event_id,camera,review_id,object_id,"
            " t_start,t_last,t_end,end_reason,state,cls,conf,zone_id,template,"
            " short_name,detail,rationale,evidence_state,"
            " (SELECT asset_id FROM evidence_assets WHERE owner_type='semantic_event'"
            "  AND owner_id=semantic_events.semantic_event_id AND kind='clean_best_frame' LIMIT 1) AS best_frame_asset_id"
            " FROM semantic_events ORDER BY t_start DESC LIMIT 100"
        ).fetchall()
    except sqlite3.Error:
        conn.close()
        h._json({"events": [], "legacy_unavailable": True})
        return
    conn.close()
    h._json({"events": [dict(r) for r in rows]})


def _get_review(h):
    conn = h.server.state._conn()
    try:
        rows = conn.execute(
            "SELECT review_id,camera,t_start,t_last,t_end,end_reason,"
            " severity,reviewed,object_ids,semantic_event_ids,payload"
            " FROM review_segments ORDER BY t_start DESC LIMIT 100"
        ).fetchall()
    finally:
        conn.close()
    segments = []
    for row in rows:
        item = dict(row)
        for field, fb in (("object_ids", []), ("semantic_event_ids", []), ("payload", {})):
            try:
                item[field] = json.loads(item[field] or "null")
            except (TypeError, ValueError):
                item[field] = fb
            if item[field] is None:
                item[field] = fb
        segments.append(item)
    h._json({"segments": segments})


def handle_get(h):
    path = h.path.split("?", 1)[0]
    if path in ("/", "/index.html"):
        return h._serve_index()
    if path.startswith("/assets/") or path.startswith("/js/"):
        return h._serve_static(path.lstrip("/"))
    if path == "/ui" or path.startswith("/ui/"):
        return h._serve_ui_static_or_index(path)
    if path in ("/icons.svg", "/favicon.svg"):
        return h._serve_static("assets" + path)

    from . import ui_api
    if path == "/api/ready":
        return _get_ready(h)
    if path == "/api/summary/today":
        return h._json(ui_api.today_summary(h.server.state, day=_q1(_query(h), "day")))
    if path == "/api/playback/timeline":
        q = _query(h)
        return h._json(ui_api.playback_day(h.server.state, camera=_q1(q, "camera"), day=_q1(q, "day")))
    if path == "/api/ui/settings":
        return h._json(ui_api.settings_view(h.server.state))
    if path == "/api/ui/rules":
        return h._json(ui_api.rules_view(h.server.state))
    if path == "/api/storage/usage":
        return h._json(ui_api.storage_usage(h.server.state))
    if path == "/api/stats/contribution":
        try:
            from .layer_contribution import collect
            return h._json(collect(getattr(h.server.state, "convergence_db", None)))
        except Exception:  # noqa: BLE001
            return h._json({"available": False, "reason": "contribution_unavailable"}, 503)
    if path == "/api/ui/events":
        return _get_ui_events(h)
    if path.startswith("/api/ui/events/"):
        eid = unquote(path[len("/api/ui/events/"):])
        if not eid or "/" in eid:
            return h._json({"error": "event not found"}, 404)
        detail = ui_api.event_detail(h.server.state, eid)
        return h._json(detail) if detail is not None else h._json({"error": "event not found"}, 404)
    if path == "/api/ui/attention":
        try:
            limit = _int_param(_query(h), "limit", 3, lo=1, hi=20)
        except ValueError:
            limit = 3
        return h._json({"events": ui_api.attention_events(h.server.state, limit=limit)})
    if path == "/api/ui/cameras":
        return _get_ui_cameras(h)
    if path == "/api/stream":
        return h._serve_stream()
    if path.startswith("/api/stream/video/"):
        return _get_video_stream(h, path)
    if path == "/api/capabilities":
        return _get_capabilities(h)
    if path == "/api/local-engines":
        from .local_engine_probe import probe_local_engines
        return h._json(probe_local_engines())
    if path == "/api/access":
        return _get_access(h)
    if path == "/api/audit":
        return _get_audit(h, path)
    if path == "/api/config":
        _s, ok = h._authorize("config", "read_config", path)
        return h._json(h._config_view()) if ok else None
    if path == "/api/cameras":
        return _get_cameras(h)
    if path.startswith("/api/environment/"):
        return _get_environment(h, path)
    if path.startswith("/api/zones/"):
        cfg = h.server.state.zone_config(unquote(path[len("/api/zones/"):]))
        return h._json(cfg) if cfg is not None else h._json({"error": "camera not found"}, 404)
    if path == "/api/snapshots":
        return _get_snapshots(h)
    if path.startswith("/api/frame/"):
        return _get_frame(h, path)
    if path == "/api/health":
        return _get_health(h)
    if path == "/api/stats":
        cams = [m.stats() for m in h.server.state.monitors.values()]
        return h._json({"cameras": cams, "count": len(cams)})
    if path == "/api/review":
        return _get_review(h)
    if path == "/api/event-facts":
        q = _query(h)
        try:
            limit = int(_q1(q, "limit", "50"))
        except ValueError:
            limit = 50
        try:
            return h._json(h.server.state.list_event_facts_v2(
                camera=_q1(q, "camera"), state=_q1(q, "state"), limit=limit))
        except Exception:
            return h._json({"error": "events unavailable"}, 503)
    if path.startswith("/api/event-facts/"):
        eid = unquote(path[len("/api/event-facts/"):])
        if not eid or "/" in eid:
            return h._json({"error": "event not found"}, 404)
        try:
            detail = h.server.state.event_fact_detail(eid)
        except Exception:
            return h._json({"error": "events unavailable"}, 503)
        return h._json(detail) if detail is not None else h._json({"error": "event not found"}, 404)
    if path == "/api/notifications":
        return _get_notifications(h)
    if path == "/api/experience":
        _s, ok = h._authorize("events", "read_experience", path)
        if not ok:
            return
        from .event_store import EventStore
        cam = _q1(_query(h), "camera")
        db = getattr(h.server.state, "convergence_db", None)
        entries = []
        if db and os.path.isfile(str(db)):
            store = EventStore(str(db))
            try:
                entries = store.list_patterns(camera_id=cam)
            except Exception:
                entries = []
            finally:
                store.close()
        return h._json({"entries": entries, "camera": cam, "count": len(entries)})
    if path == "/api/venue/facts":
        from .venue_facts import list_facts
        _s, ok = h._authorize("events", "read_facts", path)
        if not ok:
            return
        cam = _q1(_query(h), "camera")
        try:
            return h._json({"facts": list_facts(getattr(h.server.state, "convergence_db", None), camera_id=cam), "camera": cam})
        except Exception:
            return h._json({"facts": [], "error": "facts_unavailable"}, 503)
    if path == "/api/models":
        return _get_models(h, path)
    if path == "/api/models/job":
        return _get_models_job(h, path)
    if path == "/api/baseline":
        return _get_baseline(h)
    if path == "/api/reports/daily":
        return _get_reports_daily(h)
    if path == "/api/stats/layers":
        try:
            from .layer_metrics import collect
            return h._json(collect(getattr(h.server.state, "convergence_db", None)))
        except Exception:
            return h._json({"available": False, "problems": ["metrics_unavailable"]}, 503)
    if path == "/api/convergence/search":
        return _get_convergence_search(h, path)
    if path == "/api/convergence/events":
        return _get_convergence_events(h, path)
    if path.startswith("/api/convergence/evidence/"):
        return _get_convergence_evidence(h, path)
    if path.startswith("/api/convergence/recording/"):
        return _get_convergence_recording(h, path)
    if path.startswith("/api/convergence/events/"):
        return _get_convergence_event_detail(h, path)
    if path == "/api/events":
        return _get_legacy_events(h)
    if path.startswith("/api/events/"):
        eid = unquote(path[len("/api/events/"):])
        if not eid or "/" in eid:
            return h._json({"error": "event not found"}, 404)
        detail = h.server.state.event_detail(eid)
        return h._json(detail) if detail is not None else h._json({"error": "event not found"}, 404)
    if path.startswith("/api/evidence/"):
        aid = unquote(path[len("/api/evidence/"):])
        if not aid or "/" in aid:
            return h._json({"error": "evidence not found"}, 404)
        st, content = h.server.state.read_evidence(aid)
        if st in ("unknown", "missing", "unsupported"):
            return h._json({"error": "evidence not found", "state": st}, 404)
        if st == "corrupt":
            return h._json({"error": "evidence corrupt", "state": st}, 422)
        return h._jpeg(content)
    if path.startswith("/api/recordings/"):
        _s, ok = h._authorize("evidence", "read_recording", path)
        if not ok:
            return
        aid = unquote(path[len("/api/recordings/"):])
        if not aid or "/" in aid:
            return h._json({"error": "recording not found"}, 404)
        st, content = h.server.state.read_recording(aid)
        if st in ("unknown", "missing", "unsupported"):
            return h._json({"error": "recording not found", "state": st}, 404)
        if st == "corrupt":
            return h._json({"error": "recording corrupt", "state": st}, 422)
        return h._video(content)
    if path == "/api/patterns":
        conn = h.server.state._conn()
        try:
            rows = conn.execute(
                "SELECT pattern_id, name, detail, state, count, version FROM patterns ORDER BY count DESC"
            ).fetchall()
            return h._json({"patterns": [dict(r) for r in rows]})
        finally:
            conn.close()
    h.send_error(404)


# ---- POST 处理函数 ---------------------------------------------------------

def _post_model_job(h, path, body, action_fn, capability):
    _s, ok = h._authorize("config", capability, path)
    if not ok:
        return
    if not isinstance(body, dict):
        return h._json({"ok": False, "reason": "请求必须是对象"}, 400)
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        return h._json({"ok": False, "reason": "缺少模型名"}, 400)
    from . import model_jobs
    try:
        kwargs = {"revision": body.get("revision")} if capability == "pull_model" else {}
        job = action_fn(name.strip(), **kwargs)
    except model_jobs.JobBusy as exc:
        return h._json({"ok": False, "reason": str(exc)}, 409)
    except (KeyError, ValueError) as exc:
        return h._json({"ok": False, "reason": str(exc)}, 400)
    h._json({"ok": True, "job": job})


def _post_user_confirm_notification(h, body):
    nid = body.get("notification_id", "")
    if not isinstance(nid, str) or not nid or "/" in nid:
        return h._json({"error": "notification_id required"}, 400)
    from .event_store import EventStore
    db = getattr(h.server.state, "convergence_db", None)
    result = None
    store = None
    if db and os.path.isfile(str(db)):
        try:
            store = EventStore(str(db))
        except Exception:  # noqa: BLE001
            store = None
    if store is not None:
        try:
            store.conn.execute("BEGIN IMMEDIATE")
            row = store.conn.execute(
                "SELECT user_confirmed_at FROM notifications WHERE notification_id=?", (nid,)
            ).fetchone()
            if row is None:
                store.conn.rollback()
            else:
                first = row["user_confirmed_at"] is None
                written = store.confirm_notification(nid, now=time.time())
                result = bool(written) and first
        except Exception:  # noqa: BLE001
            if store.conn.in_transaction:
                store.conn.rollback()
            return h._json({"error": "notifications unavailable"}, 503)
        finally:
            store.close()
    if result is None:
        from .db import confirm_notification_by_user
        conn = h.server.state._conn()
        try:
            result = confirm_notification_by_user(conn, nid, at=time.time())
        except sqlite3.Error:
            result = None
        finally:
            conn.close()
    if result is None:
        return h._json({"error": "notification not found"}, 404)
    h._json({"ok": True, "first_user_confirmation": result})


def _post_zones_save(h, body):
    if not isinstance(body, dict):
        return h._json({"error": "invalid_body"}, 400)
    cid = body.get("camera")
    if not isinstance(cid, str) or not CAMERA_ID_RE.match(cid):
        return h._json({"error": "invalid_camera"}, 400)
    if "zones" not in body:
        return h._json({"error": "missing_zones"}, 400)
    incoming = body.get("zones")
    if not isinstance(incoming, list):
        return h._json({"error": "invalid_zones"}, 400)
    try:
        res = h.server.state.save_zones(cid, incoming)
    except ValueError as exc:
        return h._json({"error": str(exc)}, 400)
    except WorkbenchDbUnavailable:
        return h._json({"error": "db_unavailable"}, 503)
    h._json({"ok": True, **res})


def _post_baseline(h, body):
    cam = body.get("camera", "")
    mode = body.get("mode", "first-use")
    confirmed = body.get("cloud_confirmed", False)
    if not isinstance(confirmed, bool):
        return h._json({"error": "cloud_confirmed must be boolean"}, 400)
    if mode not in ("first-use", "review"):
        return h._json({"error": "mode must be first-use or review"}, 400)
    st, payload = h.server.state.establish_environment_baseline(
        cam, mode=mode, cloud_confirmed=confirmed)
    err_map = {
        "unknown": ({"error": "camera not found", "state": st}, 404),
        "busy": ({"error": "baseline building in progress", "state": st}, 409),
        "conflict": ({"error": "baseline pointer changed concurrently", "state": st}, 409),
        "confirmation_required": ({"error": "cloud confirmation required", "state": st}, 428),
        "frame_unavailable": ({"error": "camera frame unavailable", "state": st}, 503),
    }
    if st in err_map:
        return h._json(*err_map[st])
    if st != "ok":
        return h._json({"error": "baseline establishment failed", "state": st}, 503)
    h._json({"ok": True, "state": st, "baseline": payload})


def _post_environment_analyze(h, body):
    cam = body.get("camera", "")
    confirmed = body.get("cloud_confirmed", False)
    if not isinstance(confirmed, bool):
        return h._json({"error": "cloud_confirmed must be boolean"}, 400)
    st, profile = h.server.state.analyze_environment(cam, cloud_confirmed=confirmed)
    if st == "unknown":
        return h._json({"error": "camera not found", "state": st}, 404)
    if st == "confirmation_required":
        return h._json({"error": "cloud confirmation required", "state": st}, 428)
    if st == "invalid":
        return h._json({"error": "model returned invalid profile", "state": st}, 422)
    if st != "ok":
        return h._json({"error": "environment analysis unavailable", "state": st}, 503)
    h._json({"ok": True, "state": st, "profile": profile})


def handle_post(h):
    path = h.path.split("?", 1)[0]
    try:
        length = int(h.headers.get("Content-Length", 0))
        body = json.loads(h.rfile.read(length)) if length else {}
    except Exception:
        return h._json({"error": "invalid json"}, 400)

    from . import ui_api
    ui_post_routes = {
        "/api/ui/cameras/create": ui_api.create_camera,
        "/api/ui/cameras/update": ui_api.update_camera,
        "/api/ui/cameras/delete": ui_api.delete_camera,
        "/api/ui/settings": ui_api.save_settings,
        "/api/ui/storage/cleanup": ui_api.cleanup_storage,
        "/api/ui/storage/cleanup/confirm": ui_api.confirm_cleanup,
    }
    if path in ui_post_routes:
        payload, status = ui_post_routes[path](h.server.state, body)
        return h._json(payload, status)
    if path == "/api/ui/cameras/test":
        source_kind = str((body or {}).get("source_kind") or "rtsp")
        source = str((body or {}).get("source") or "")
        if source_kind not in ui_api.SOURCE_KINDS:
            return h._json({"ok": False, "reasons": ["unsupported"]}, 400)
        try:
            probe_fn = getattr(h.server.state, "probe_camera", None)
            if callable(probe_fn):
                res = probe_fn(source_kind, source)
            else:
                from .camera_probe import probe_camera
                res = probe_camera(source_kind, source)
        except Exception:  # noqa: BLE001
            res = {"ok": False, "reasons": ["unreachable"]}
        return h._json(res)
    if path == "/api/ui/open-data-dir":
        return h._json(ui_api.open_data_dir(h.server.state))
    if path == "/api/ui/notify/test":
        payload, status = ui_api.send_test_notification(h.server.state)
        return h._json(payload, status)
    if path == "/api/ui/restart":
        payload, status = ui_api.restart_service(h.server.state)
        return h._json(payload, status)
    if path == "/api/ui/rules":
        fn = ui_api.delete_rule if (body or {}).get("action") == "delete" else ui_api.save_rule
        payload, status = fn(h.server.state, body)
        return h._json(payload, status)

    if path == "/api/experience":
        _s, ok = h._authorize("config", "delete_experience", path)
        if not ok:
            return
        if not isinstance(body, dict):
            return h._json({"error": "invalid_request"}, 400)
        pkey = body.get("pattern_key")
        if not isinstance(pkey, str) or not pkey:
            return h._json({"error": "pattern_key required"}, 400)
        from .event_store import EventStore
        db = getattr(h.server.state, "convergence_db", None)
        removed = False
        if db and os.path.isfile(str(db)):
            store = EventStore(str(db))
            try:
                removed = store.delete_pattern(pkey)
            except Exception:
                removed = False
            finally:
                store.close()
        h._audit(h._session(), "delete_experience", pkey, "ok" if removed else "missing")
        return h._json({"ok": bool(removed), "removed": bool(removed)})

    if path == "/api/venue/facts":
        _s, ok = h._authorize("config", "write_facts", path)
        if not ok:
            return
        if not isinstance(body, dict):
            return h._json({"error": "invalid_request"}, 400)
        from .venue_facts import add, delete
        db = getattr(h.server.state, "convergence_db", None)
        try:
            if (body.get("action") or "add") == "delete":
                removed = delete(db, body.get("fact_id"))
                return h._json({"ok": bool(removed), "removed": bool(removed)})
            fid = add(db, key=body.get("key"), value=body.get("value"),
                      camera_id=body.get("camera_id"),
                      source=body.get("source") or "owner",
                      ttl_days=body.get("ttl_days"))
            return h._json({"ok": True, "fact_id": fid})
        except ValueError as exc:
            return h._json({"ok": False, "reason": str(exc)}, 400)
        except Exception:
            return h._json({"ok": False, "reason": "facts_unavailable"}, 503)

    if path == "/api/config":
        _s, ok = h._authorize("config", "write_config", path)
        return h._save_config(body) if ok else None

    if path == "/api/models/pull":
        from .model_panel import pull
        return _post_model_job(h, path, body, pull, "pull_model")
    if path == "/api/models/verify":
        from .model_panel import verify
        return _post_model_job(h, path, body, verify, "verify_model")
    if path in ("/api/models/local/adopt", "/api/models/local/drop"):
        _s, ok = h._authorize("config", "select_model", path)
        if not ok:
            return
        if not isinstance(body, dict):
            return h._json({"ok": False, "reason": "请求必须是对象"}, 400)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return h._json({"ok": False, "reason": "缺少模型名"}, 400)
        from .model_panel import adopt_local, drop_local
        try:
            if path.endswith("/adopt"):
                return h._json({"ok": True, "model": adopt_local(name.strip(), body.get("path"), note=body.get("note"))})
            removed = drop_local(name.strip())
            return h._json({"ok": removed is not None, "removed": removed})
        except ValueError as exc:
            return h._json({"ok": False, "reason": str(exc)}, 400)

    if path == "/api/models/select":
        _s, ok = h._authorize("config", "select_model", path)
        if not ok:
            return
        if not isinstance(body, dict):
            return h._json({"ok": False, "reason": "请求必须是对象"}, 400)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return h._json({"ok": False, "reason": "缺少模型名"}, 400)
        from .model_registry import UnknownModel, entry, install_dir, is_installed
        try:
            item = entry(name.strip())
            if item.get("kind") != "vlm":
                return h._json({"ok": False, "reason": f"只有理解模型可以选为理解后端；该模型类型是 {item.get('kind')}"}, 400)
            if not is_installed(name.strip()):
                return h._json({"ok": False, "reason": "模型尚未安装：先下载再选用"}, 400)
            target = str(install_dir(name.strip()))
        except UnknownModel as exc:
            return h._json({"ok": False, "reason": str(exc)}, 400)
        return h._save_config({"l3": {"enabled": True, "provider": "local", "model_path": target}})

    if path == "/api/convergence/descriptions/confirm":
        if not isinstance(body, dict):
            return h._json({"error": "invalid_request"}, 400)
        eid, did = body.get("event_id"), body.get("description_id")
        if not isinstance(eid, str) or not eid:
            return h._json({"error": "invalid_event"}, 400)
        if not isinstance(did, str) or not did:
            return h._json({"error": "invalid_description"}, 400)
        try:
            res = h.server.state.convergence_confirm_description(
                eid, did, cache=getattr(h.server, "habituation", None))
        except Exception:
            return h._json({"error": "confirm unavailable"}, 503)
        if res.get("ok"):
            return h._json({"ok": True, "key": res.get("key")})
        return h._json({"ok": False, "reason": res.get("reason")}, 409)

    if path == "/api/convergence/notifications/action":
        if not isinstance(body, dict):
            return h._json({"error": "invalid_request"}, 400)
        nid, act = body.get("notification_id"), body.get("action")
        if not isinstance(nid, str) or not nid:
            return h._json({"error": "invalid_notification"}, 400)
        if act not in ("ack", "confirm"):
            return h._json({"error": "invalid_action"}, 400)
        try:
            res = h.server.state.convergence_notification_action(nid, act)
        except Exception:
            return h._json({"error": "notification unavailable"}, 503)
        if res == "ok":
            return h._json({"ok": True, "action": act})
        if res == "unavailable":
            return h._json({"error": "convergence unavailable"}, 503)
        return h._json({"error": "notification not found"}, 404)

    if path in ("/api/semantic-events/feedback", "/api/event-facts/feedback"):
        if not isinstance(body, dict):
            return h._json({"error": "invalid_feedback"}, 400)
        res = None
        if path == "/api/event-facts/feedback" and isinstance(body.get("event_id"), str):
            try:
                res = h.server.state.convergence_record_feedback(
                    body.get("event_id"), display_name=body.get("display_name"),
                    misreport=body.get("misreport"), request_id=body.get("request_id"))
            except Exception:  # noqa: BLE001
                res = None
        if res is None:
            res = h.server.state.record_user_feedback(
                body.get("event_id"), display_name=body.get("display_name"),
                misreport=body.get("misreport"), request_id=body.get("request_id"),
                owner_kind="fact" if path == "/api/event-facts/feedback" else "semantic")
        st = res.get("status")
        if st in ("recorded", "idempotent"):
            return h._json({"ok": True, **res})
        code = (404 if st == "event_not_found" else
                409 if st == "request_id_conflict" else
                400 if st in ("invalid_event_id", "invalid_feedback", "invalid_request_id") else 503)
        return h._json({"error": st if code != 503 else "feedback_unavailable"}, code)

    if path == "/api/zones/save":
        return _post_zones_save(h, body)
    if path == "/api/environment/baseline":
        return _post_baseline(h, body)
    if path == "/api/environment/analyze":
        return _post_environment_analyze(h, body)
    if path == "/api/notifications/user-confirm":
        return _post_user_confirm_notification(h, body)
    if path == "/api/notifications/ack":
        nid = body.get("notification_id", "")
        if not isinstance(nid, str) or not nid or "/" in nid:
            return h._json({"error": "notification_id required"}, 400)
        try:
            res = h.server.state.acknowledge_notification(nid)
        except Exception:
            return h._json({"error": "notifications unavailable"}, 503)
        if res is None:
            return h._json({"error": "notification not found"}, 404)
        return h._json({"ok": True, "first_acknowledgement": res})

    if path == "/api/events/feedback":
        eid = body.get("event_id", "")
        fb = body.get("feedback", "")
        conn = h.server.state._conn()
        row = conn.execute("SELECT payload FROM events WHERE event_id = ?", (eid,)).fetchone()
        if row is None:
            conn.close()
            return h._json({"error": "event not found"}, 404)
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {"original": payload}
        payload["feedback"] = fb
        conn.execute("UPDATE events SET payload = ? WHERE event_id = ?",
                     (json.dumps(payload, ensure_ascii=False), eid))
        conn.commit()
        conn.close()
        return h._json({"ok": True})

    if path == "/api/review/reviewed":
        from .db import set_reviewed
        review_id = body.get("review_id") or body.get("seg_id", "")
        conn = h.server.state._conn()
        changed = set_reviewed(conn, review_id)
        conn.close()
        if not changed:
            return h._json({"error": "review segment not found"}, 404)
        return h._json({"ok": True})

    h.send_error(404)
