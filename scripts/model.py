#!/usr/bin/env python3
"""模型管理：一条命令换模型。

用法：
  python scripts/model.py list
  python scripts/model.py pull internvl-1b
  python scripts/model.py use internvl-1b
  python scripts/model.py verify internvl-1b
  python scripts/model.py setup internvl-1b        # pull + use + verify
  python scripts/model.py doctor                   # 体检当前配置
  python scripts/model.py use-cloud --base-url https://api.example.com/v1 --model xxx

为什么要有它：换模型原本要手改五个字段、猜目录、跑起来才知道行不行。
现在一条 setup 就完成下载、写入配置、真跑一次验证。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scam import model_doctor, model_fetch, model_registry  # noqa: E402


def _config_path(explicit=None):
    if explicit:
        return explicit
    from scam.editions import WIN11_WORKSTATION

    return WIN11_WORKSTATION.default_config()


def _load_venue(path):
    if not os.path.isfile(str(path)):
        return None
    with open(path, encoding="utf-8-sig") as handle:
        return json.load(handle)


def cmd_list(_args):
    print("模型目录  %s" % (model_registry.models_root(),))
    print("")
    for name in sorted(model_registry.catalog()):
        item = model_registry.catalog()[name]
        print(model_registry.describe(name))
        note = item.get("note")
        if note:
            print("    %s" % (note,))
    return 0


def cmd_pull(args):
    try:
        result = model_fetch.pull(args.name, revision=args.revision,
                                  dry_run=args.dry_run)
    except model_fetch.FetchError as exc:
        print("下载失败：%s" % (exc,), file=sys.stderr)
        return 1
    except KeyError as exc:
        print("未知模型：%s" % (exc,), file=sys.stderr)
        return 2
    if result.get("dry_run"):
        print("将下载 %s（约 %s MB）到 %s"
              % (result["repo"], result.get("approx_size_mb"), result["path"]))
        return 0
    if result.get("skipped") == "already":
        print("已安装，跳过：%s（%.1f MB）" % (result["path"], result["size_mb"]))
        return 0
    if result.get("skipped") == "bundled":
        print("内置模型：%s（%.1f MB）" % (result["path"], result["size_mb"]))
        return 0
    print("已下载：%s（%.1f MB，%.1f 秒）"
          % (result["path"], result["size_mb"], result.get("seconds", 0)))
    return 0


def _write_l3(config_path, patch):
    """把 patch 合进配置并原子保存；返回 (ok, 消息)。"""
    from scam.win11_setup import (SetupRejected, apply_l3_update,
                                  write_config_atomic)

    if not os.path.isfile(str(config_path)):
        return False, "配置文件不存在：%s（先用首次向导生成，或用 --config 指定）" % (
            config_path,)
    try:
        venue = _load_venue(config_path)
        cameras = [c for c in (venue.get("cameras") or [])
                   if c.get("enabled", True)]
        camera_id = cameras[0].get("id") if cameras else None
        updated = apply_l3_update(venue, patch, camera_id=camera_id)
        write_config_atomic(config_path, updated, overwrite=True)
    except SetupRejected as exc:
        return False, "配置被拒绝：%s" % (exc,)
    except Exception as exc:  # noqa: BLE001
        return False, "保存失败：%s" % (str(exc)[:200],)
    return True, "已写入 %s（重启值守后生效）" % (config_path,)


def cmd_use(args):
    if not model_registry.is_installed(args.name):
        print("模型尚未安装：先执行 model pull %s" % (args.name,), file=sys.stderr)
        return 1
    path = model_registry.install_dir(args.name)
    ok, message = _write_l3(_config_path(args.config),
                            {"enabled": True, "provider": "local",
                             "model_path": str(path)})
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_use_cloud(args):
    patch = {"enabled": True, "provider": "cloud",
             "base_url": args.base_url, "model": args.model}
    if args.api_key:
        patch["api_key"] = args.api_key
    ok, message = _write_l3(_config_path(args.config), patch)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_verify(args):
    try:
        report = model_doctor.verify_registered(args.name)
    except model_doctor.DoctorError as exc:
        print("验证失败：%s" % (exc,), file=sys.stderr)
        return 1
    print("验证通过：首次调用（含加载）%.1f 秒，后续调用 %.1f 秒"
          % (report["first_call_seconds"], report["infer_seconds"]))
    print("模型回答：%s" % (report["reply"],))
    return 0


def cmd_doctor(args):
    path = _config_path(args.config)
    venue = _load_venue(path)
    if venue is None:
        print("找不到配置：%s" % (path,), file=sys.stderr)
        return 2
    l3 = venue.get("l3") or {}
    report, problems = model_doctor.diagnose(l3)
    print("配置文件   %s" % (path,))
    print("理解提供方 %s（启用=%s）" % (report.get("provider"),
                                     report.get("enabled")))
    if report.get("model_path"):
        print("模型目录   %s" % (report["model_path"],))
    if report.get("suggest_model_path"):
        print("建议目录   %s" % (report["suggest_model_path"],))
    if report.get("base_url"):
        print("云端点     %s" % (report["base_url"],))
        print("云模型     %s" % (report.get("model"),))
    if problems:
        print("")
        print("发现 %d 个问题：" % (len(problems),))
        for item in problems:
            print("  - %s" % (item,))
        return 1
    print("")
    print("配置检查通过。")
    if not args.no_infer:
        print("下面真跑一次推理（验证模型确实可用）…")
        try:
            if report.get("provider") == "cloud":
                summary = model_doctor.verify_cloud_endpoint(
                    report.get("base_url"), report.get("model"),
                    api_key_ref=l3.get("api_key_ref") or l3.get("key_env"))
                print("云端可用：%.1f 秒，回答 %s"
                      % (summary["seconds"], summary["reply"]))
            else:
                summary = model_doctor.verify_local_model(
                    report.get("model_path"))
                print("本地可用：首次调用 %.1f 秒，后续调用 %.1f 秒，回答 %s"
                      % (summary["first_call_seconds"],
                         summary["infer_seconds"], summary["reply"]))
        except model_doctor.DoctorError as exc:
            print("推理验证失败：%s" % (exc,), file=sys.stderr)
            return 1
    return 0


def cmd_setup(args):
    """一条命令完成：下载 → 写配置 → 真跑验证。"""
    for step in (cmd_pull, cmd_use, cmd_verify):
        code = step(args)
        if code != 0:
            return code
    print("")
    print("完成。重启值守后生效：python -m scam.win11 --config %s"
          % (_config_path(args.config),))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="语义摄像头 · 模型管理")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出可用与已装模型").set_defaults(
        func=cmd_list)

    pull = sub.add_parser("pull", help="下载模型")
    pull.add_argument("name")
    pull.add_argument("--revision", default=None)
    pull.add_argument("--dry-run", action="store_true")
    pull.set_defaults(func=cmd_pull)

    use = sub.add_parser("use", help="把模型写入配置（本地）")
    use.add_argument("name")
    use.add_argument("--config", default=None)
    use.set_defaults(func=cmd_use)

    cloud = sub.add_parser("use-cloud", help="把云端端点写入配置")
    cloud.add_argument("--base-url", required=True)
    cloud.add_argument("--model", required=True)
    cloud.add_argument("--api-key", default=None)
    cloud.add_argument("--config", default=None)
    cloud.set_defaults(func=cmd_use_cloud)

    verify = sub.add_parser("verify", help="真跑一次推理验证模型可用")
    verify.add_argument("name")
    verify.set_defaults(func=cmd_verify)

    doctor = sub.add_parser("doctor", help="体检当前配置")
    doctor.add_argument("--config", default=None)
    doctor.add_argument("--no-infer", action="store_true")
    doctor.set_defaults(func=cmd_doctor)

    setup = sub.add_parser("setup", help="下载+写配置+验证 一条命令")
    setup.add_argument("name")
    setup.add_argument("--config", default=None)
    setup.add_argument("--revision", default=None)
    setup.add_argument("--dry-run", action="store_true")
    setup.set_defaults(func=cmd_setup)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except model_registry.UnknownModel as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
