"""Win11 值守工作站版独立入口：python -m scam.win11。"""

import os
import sys

from .editions import WIN11_WORKSTATION, platform_error
from .nvr import main as legacy_runtime
from .win11_convergence import main as convergence_runtime
from .win11_launcher import (HostArgsNotAllowed, HostNotAllowed,
                             bundled_model_path, extract_host_args)
from .win11_setup import run_first_use_setup

#: 产品默认运行面 = 收敛主链。保留模块级别名，使旧入口契约（测试/桌面壳
#: 注入 run_runtime）继续有效；--legacy 显式走旧运行时。
run_runtime = convergence_runtime


def _has_config_arg(argv):
    return any(arg == "--config" or arg.startswith("--config=")
               for arg in argv)


def _wants_reconfigure(args):
    """命令行是否要求打开配置修改向导。"""
    return "--reconfigure" in (args or ())


def _config_arg_value(argv, default):
    # 第 47 轮：与实例锁、运行时共用同一份解析（instance_lock.single_path_arg）。
    # 重复且矛盾的 --config 会抛 DuplicatePathArg——否则向导可能改档案 A、
    # 运行时却按档案 B 值守。
    from .instance_lock import single_path_arg
    return single_path_arg(argv, "--config", default)


def _port_value(argv, default):
    """运行时实际使用的端口：与收敛入口的 --port 解析保持同一口径。"""
    value = default
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg.startswith("--port="):
            try:
                value = int(arg.split("=", 1)[1])
            except (TypeError, ValueError):
                pass
        elif arg == "--port" and index + 1 < len(argv):
            try:
                value = int(argv[index + 1])
            except (TypeError, ValueError):
                pass
            index += 1
        index += 1
    return value


def _setup_kwargs(callback, **kwargs):
    """只传回调真正支持的参数：测试/外壳注入的旧签名仍可调用。"""
    import inspect
    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return {}
    return {key: kwargs[key] for key in kwargs if key in parameters}


from .instance_lock import single_instance


def _workbench_port_for_handoff(args, state_cls=None):
    """探测本次工作台**将要**绑定的端口，供向导的跳转地址使用。

    为什么不能直接用 --port：默认 8600 被占用时 bind_workbench 会向后顺延
    （8600..8619），而向导在绑定之前就固定了跳转地址，于是它一直轮询 8600，
    可能等不到就绪、或打开占用 8600 的另一个实例。

    做法：用与 bind_workbench 相同的候选序列做一次"试探绑定"并立即释放，
    取第一个能绑的端口。真正绑定发生在向导之后，两者之间仍有极小的竞争窗口，
    但不会再把"端口被占、需要顺延"这个高频情形判错。
    """
    default_port = getattr(WIN11_WORKSTATION, "default_port", 8600)
    host = _arg_value(args, "--host") or "127.0.0.1"
    try:
        port = int(_arg_value(args, "--port") or default_port)
    except (TypeError, ValueError):
        port = default_port
    candidates = list(range(8600, 8620)) if port == 8600 else [port]
    import socket
    for candidate in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # SO_EXCLUSIVEADDRUSE 与工作台的真实绑定语义一致：
            # 只有真正空闲的端口才会被我们探到。
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((host, candidate))
        except OSError:
            continue
        finally:
            sock.close()
        return candidate
    return port          # 一个都绑不上：保持原值，让后续启动如实报错


def _arg_value(args, name):
    """从参数表里取形如 --port=8600 / --port 8600 的值；没有就返回 None。"""
    for index, item in enumerate(args or []):
        text = str(item)
        if text.startswith(name + "="):
            return text.split("=", 1)[1]
        if text == name and index + 1 < len(args):
            return args[index + 1]
    return None

def _accepts_edition(func):
    """运行函数是否接受 edition 关键字参数（调用前判定，不靠异常重试）。"""
    import inspect
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if "edition" in parameters:
        return True
    # 有 **kwargs 的运行面同样能接收 edition。
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in parameters.values())

def _run_runtime_once(run_runtime, args, *, edition):
    """调用运行面**恰好一次**；edition 支持与否在调用前判定。

    为什么不能靠捕获 TypeError 重试：那种异常可能来自运行途中（启动步骤
    已执行一半），重调会把它们重复执行一遍，并把真实故障误报成签名不兼容。
    这里只在调用前看签名，异常一律原样向上抛——保留原始故障信息。
    """
    if _accepts_edition(run_runtime):
        return run_runtime(args, edition=edition)
    return run_runtime(args)

@single_instance
def main(argv=None):
    error = platform_error(WIN11_WORKSTATION)
    if error:
        print(f"[Win11] {error}")
        return 2
    args = list(sys.argv[1:] if argv is None else argv)
    if "--help" in args or "-h" in args:
        return run_runtime(args, edition=WIN11_WORKSTATION.key)

    # C152：桌面壳模式——由外壳持有窗口；后端只讲 stdio 协议，不打开浏览器。
    if "--desktop" in args:
        from .win11_desktop import desktop_main
        return desktop_main([a for a in args if a != "--desktop"],
                            edition=WIN11_WORKSTATION.key)

    # 回环边界（本产品入口层，先于数据库/相机/工作台）：Win11 工作台只在本机
    # 回环上监听，任何其它 --host 取值一律拒绝——不依赖外部改造，也不引入
    # 鉴权系统。重复或混用写法同样拒绝：否则入口校验的值与运行时最终采用的
    # 最后一个值不一致，等于绕过校验。
    try:
        host, args = extract_host_args(args)
    except HostArgsNotAllowed:
        print("[Win11] 拒绝启动：--host 只能出现一次，且不能混用 --host X 与"
              " --host=X；请只保留一处或去掉该参数。")
        return 5
    except HostNotAllowed:
        print("[Win11] 拒绝启动：工作台只允许绑定 127.0.0.1；局域网 IP、"
              "0.0.0.0、主机名、IPv6（::1 暂不支持）等取值一律拒绝，"
              "也不会打开数据库或相机。")
        return 5

    default_config = WIN11_WORKSTATION.default_config()
    if not _has_config_arg(args):
        args = ["--config", default_config, *args]
    config_path = _config_arg_value(args, default_config)
    # 保存后同一个浏览器窗口要切到主界面：地址取运行时真正会监听的端口。
    # 第 36 轮：用探测到的实际可绑端口，而不是参数里的默认值——
    # 8600 被占用时工作台会顺延，向导必须跟着顺延后的端口走。
    handoff_port = _workbench_port_for_handoff(args)
    handoff_url = "http://127.0.0.1:%d/" % handoff_port
    # 第 37 轮：跳转地址以工作台绑定成功后发布的 runtime.json 为准；
    # 上面的探测值只是向导期的兜底提示。expected_pid 确保只认本次实例。
    from .instance_lock import entry_root as _entry_root
    handoff_root = _entry_root(args)
    handoff_pid = os.getpid()
    # 配置修改向导：显式要求时打开，预填当前配置并允许覆盖。
    # 与首次配置分开处理，首次路径的"绝不覆盖"语义保持不变。
    if _wants_reconfigure(args):
        existing = None
        if os.path.isfile(config_path):
            try:
                # 第 47 轮：与运行时同一读取口径（容忍 BOM）。此前这里用
                # utf-8，带 BOM 的合法档案会被当成不可读，编辑保存返回
                # E-W11-004。
                from .config import read_venue_json
                existing = read_venue_json(config_path)
            except (OSError, ValueError):
                existing = None
        try:
            ok = run_first_use_setup(
                config_path, **_setup_kwargs(
                    run_first_use_setup,
                    default_model_path=bundled_model_path(),
                    reconfigure=True, existing_venue=existing,
                    handoff_url=handoff_url,
                    runtime_root=handoff_root,
                    expected_pid=handoff_pid))
        except Exception:                      # noqa: BLE001
            from .win11_launcher import report_error
            report_error("E-W11-002")
            ok = False
        if not ok:
            print("[Win11] 未完成配置修改，值守未启动")
            return 1
    if not os.path.isfile(config_path):
        print("[Win11] 尚未配置摄像头，正在打开本机首次接入向导…")
        # 发行包随附模型时预填路径；用户仍可清空并显式选择"仅预览、不告警"。
        bundled = bundled_model_path()
        try:
            configured = run_first_use_setup(
                config_path, **_setup_kwargs(
                    run_first_use_setup,
                    default_model_path=bundled,
                    handoff_url=handoff_url,
                    runtime_root=handoff_root,
                    expected_pid=handoff_pid))
        except Exception:                          # noqa: BLE001
            # 向导异常原文可能夹带路径或凭据：只报固定错误码。
            from .win11_launcher import report_error
            report_error("E-W11-002")
            configured = False
        if not configured:
            # 用户取消或向导异常：保持既有退出码契约（1），异常只留固定错误码
            print("[Win11] 未完成摄像头配置，值守未启动")
            return 1
    # 默认产品入口 = 收敛主链（统一 Observation/Event + 新事件库）。
    # 旧运行时仅保留 --legacy 显式对照，不再是产品路径。
    if "--legacy" in args:
        return legacy_runtime(args, edition=WIN11_WORKSTATION.key)
    # 产品默认运行面为收敛链，但入口契约仍传 edition：桌面壳/测试注入的
    # 运行面需要它来断言产品身份。
    #
    # 第 36 轮：是否接受 edition 必须在**调用前**判断。
    # 旧写法捕获 TypeError 后重调一次——如果 TypeError 是运行时内部中途抛的，
    # 已经执行过的启动步骤会被重复执行一遍，且原始故障被误当成"签名不兼容"。
    return _run_runtime_once(run_runtime, args, edition=WIN11_WORKSTATION.key)


if __name__ == "__main__":
    sys.exit(main())
