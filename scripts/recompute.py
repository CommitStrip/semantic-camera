#!/usr/bin/env python3
"""历史证据重算：用当前模型对旧证据重新理解，结果作为新版本追加。

默认只列候选，不调用模型。要真正执行需 --apply（并建议给 --limit 上限）。

用法：
  python scripts/recompute.py --db <事件库> --venue <场所配置>
  python scripts/recompute.py --db <事件库> --venue <场所配置> --apply --limit 3
  python scripts/recompute.py --db <事件库> --venue <场所配置> --since 1793000000 --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam.recompute import apply, plan, render_text  # noqa: E402


def _build_provider(venue_path):
    """复用生产同一条理解通道，不另造模型装配。"""
    from scam.config import load_venue
    from scam.win11_convergence import _build_local_backend

    venue = load_venue(venue_path)
    l3_cfg = (venue or {}).get("l3") or {}
    provider = l3_cfg.get("provider", "local")
    if provider == "cloud":
        from scam.cloud_l3 import build_cloud_backend
        backend, reason = build_cloud_backend(l3_cfg)
        if backend is None:
            raise SystemExit("云端理解不可用：%s" % (reason,))
        return backend, (backend.model_ref or "cloud")
    backend = _build_local_backend(l3_cfg)
    if backend is None:
        raise SystemExit("本地理解不可用")
    return backend, l3_cfg.get("model_path", "local")


def main(argv=None):
    parser = argparse.ArgumentParser(description="历史证据重算（默认只列候选）")
    parser.add_argument("--db", required=True, help="事件库路径")
    parser.add_argument("--venue", required=True, help="场所配置（用于构建理解通道）")
    parser.add_argument("--since", type=float, default=None)
    parser.add_argument("--until", type=float, default=None)
    parser.add_argument("--camera", default=None)
    parser.add_argument("--limit", type=int, default=20,
                        help="候选上限（apply 时也作为单次调用上限）")
    parser.add_argument("--apply", action="store_true", help="真正调用模型")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    planned = plan(args.db, since=args.since, until=args.until,
                   camera=args.camera, limit=args.limit)
    outcome = None
    if args.apply and planned.get("available"):
        provider, model_ref = _build_provider(args.venue)
        outcome = apply(planned, provider, model_ref=model_ref,
                        limit=args.limit)
    payload = {"plan": planned, "result": outcome}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(planned, outcome))
    if not planned.get("available"):
        return 1
    if outcome and outcome.get("failures"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
