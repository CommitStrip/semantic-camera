"""install.sh 无 sudo dry-run 合同：只渲染 unit，不安装（仅 Linux 运行）。

隔离方式：把 deploy/install.sh 复制进临时伪部署树、symlink scam 包，
`--dry-run` 在其中执行——仓库与本机 systemd 目录都不被触碰。sudo 与
systemctl 用哨兵 shim 替换：dry-run 若真调用了它们，哨兵会写入标记并以
非零退出（set -e 会让脚本失败），测试据此证明「只渲染，不安装」。

验收对照（zcode-task-install-dry-run.md）：
1. 存在 /etc/systemd/system 的系统上 dry-run 跑完退出 0，不调 sudo、
   不执行 systemctl（含 daemon-reload/enable/start），不写 unit 进
   /etc/systemd/system、/usr/lib/systemd、~/.config/systemd；
2. 写出的 unit 与 scam.linux_unit 渲染合同一致（单真值逐字节相等）；
   工作目录/用户来自参数/环境，绝对 POSIX 路径，无用户数据目录；
3. 非 dry-run 的既有合同仍在（不内嵌第二份 [Unit]，必须经渲染器）；
   只渲染——dry-run 不创建 .venv、不生成 cameras.json 模板。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux",
                                reason="install.sh dry-run 仅在 Linux 运行")

REPO = Path(__file__).resolve().parent.parent
FOREIGN_USER_DIR_MARKERS = ("~/.local", "/.local/share", "LOCALAPPDATA",
                     "AppData", "semantic-camera", "\\")
STORAGE_FILENAMES = ("events-v3.db", "scam.db", "environment-baseline.db")


def _make_sentinel_bins(tmp_path):
    """哨兵 sudo/systemctl：被调用即写标记并以 42 退出。"""
    bin_dir = tmp_path / "sentinel-bin"
    bin_dir.mkdir()
    marker = tmp_path / "sentinel-hit.txt"
    for name in ("sudo", "systemctl"):
        shim = bin_dir / name
        shim.write_text(
            "#!/bin/sh\n"
            f'echo \"$0 $*\" >> "{marker}"\n'
            "echo \"哨兵：dry-run 不得调用 $0\" >&2\n"
            "exit 42\n",
            encoding="utf-8")
        shim.chmod(0o755)
    return bin_dir, marker


def _make_deploy_tree(tmp_path):
    """伪部署树：<root>/deploy/install.sh + <root>/scam（symlink）。"""
    import stat
    root = tmp_path / "deploy-root"
    (root / "deploy").mkdir(parents=True)
    shutil.copy(REPO / "deploy" / "install.sh", root / "deploy" / "install.sh")
    os.symlink(REPO / "scam", root / "scam",
               target_is_directory=stat.S_ISDIR(os.stat(REPO / "scam").st_mode))
    return root


def _run_dry_run(tmp_path, *, user="nvr-test", out_name="scam-nvr.service",
                 extra_args=()):
    """在伪部署树里跑 --dry-run；返回 (proc, root, out, marker)。

    out_name=None 时不给输出参数（走文档化缺省路径 /tmp/scam-nvr.service），
    此时返回的 out 即该缺省路径。
    """
    root = _make_deploy_tree(tmp_path)
    bin_dir, marker = _make_sentinel_bins(tmp_path)
    argv = ["bash", str(root / "deploy" / "install.sh"), "--dry-run"]
    if out_name is None:
        out = Path("/tmp/scam-nvr.service")
    else:
        out = tmp_path / "unit" / out_name
        argv.append(str(out))
    env = {**os.environ,
           "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
           "SERVICE_USER": user,
           "PYTHONUNBUFFERED": "1"}
    proc = subprocess.run(
        [*argv, *extra_args],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
        timeout=120)
    return proc, root, out, marker


def _unit_contract_asserts(unit_text, *, user, workdir):
    """与 scam.linux_unit 渲染合同一致（zcode-task-systemd-unit.md 口径）。"""
    assert f"User={user}" in unit_text
    assert f"WorkingDirectory={workdir}" in unit_text
    assert os.path.isabs(workdir)
    execstart = [line for line in unit_text.splitlines()
                 if line.startswith("ExecStart=")]
    assert len(execstart) == 1
    assert execstart[0].endswith("-m scam.linux_nvr")
    assert "--legacy" not in unit_text
    assert "nvr.main" not in unit_text
    assert "KillSignal=SIGTERM" in unit_text
    assert unit_text.count("KillSignal=") == 1
    assert "Restart=always" in unit_text
    assert "Type=simple" in unit_text
    for marker in FOREIGN_USER_DIR_MARKERS:
        assert marker not in unit_text, marker
    for name in STORAGE_FILENAMES:
        assert name not in unit_text, name


def test_dry_run_renders_unit_and_never_installs(tmp_path):
    """核心合同：退出 0；单真值渲染；哨兵零命中；不建 venv/模板。"""
    import getpass

    proc, root, out, marker = _run_dry_run(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert marker.exists() is False, "dry-run 调用了 sudo/systemctl（哨兵命中）"
    assert out.is_file(), "dry-run 没有把渲染结果留在调用方指定路径"

    # 单真值：与渲染器同参数输出逐字节相等。
    expected = subprocess.run(
        ["python3", "-m", "scam.linux_unit", "render",
         "--user", "nvr-test", "--workdir", str(root)],
        cwd=str(root), capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": "/usr/local/bin:/usr/bin:/bin"})
    assert expected.returncode == 0, expected.stderr
    assert out.read_text(encoding="utf-8") == expected.stdout

    _unit_contract_asserts(
        out.read_text(encoding="utf-8"), user="nvr-test", workdir=str(root))

    # 只渲染：不建 venv、不生成 cameras.json 模板（未安装依赖）。
    assert not (root / ".venv").exists()
    assert not (root / "cameras.json").exists()


def test_dry_run_default_output_path_is_documented(tmp_path):
    """不给输出路径时写文档化缺省 /tmp/scam-nvr.service（只渲染，不安装）。"""
    proc, root, out, marker = _run_dry_run(tmp_path, out_name=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert marker.exists() is False
    assert out == Path("/tmp/scam-nvr.service")
    assert out.is_file(), "缺省输出路径与文档化约定不符"
    _unit_contract_asserts(out.read_text(encoding="utf-8"),
                           user="nvr-test", workdir=str(root))


def test_dry_run_output_dir_is_created(tmp_path):
    """调用方给嵌套输出路径时父目录自动创建（仍是只渲染）。"""
    proc, root, out, marker = _run_dry_run(tmp_path,
                                           out_name="deep/dir/scam-nvr.service")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert marker.exists() is False
    assert out.is_file()


def test_dry_run_does_not_touch_host_systemd_dirs(tmp_path):
    """本机 /etc/systemd/system 存在也不被写入（存在性与内容不变）。"""
    host_dir = Path("/etc/systemd/system")
    if not host_dir.is_dir():
        pytest.skip("本箱没有 /etc/systemd/system（合同仍由伪树测试覆盖）")
    target = host_dir / "scam-nvr.service"
    before = (target.exists(), target.stat().st_mtime_ns
              if target.exists() else None)
    proc, root, out, marker = _run_dry_run(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    after = (target.exists(), target.stat().st_mtime_ns
             if target.exists() else None)
    assert before == after, "dry-run 改动了本机 systemd 目录里的 unit"
    assert marker.exists() is False
    # 用户级 systemd 目录同样不得新建。
    user_dir = Path.home() / ".config" / "systemd" / "system"
    user_target = user_dir / "scam-nvr.service"
    assert not user_target.exists(), "dry-run 写入了用户 systemd 目录"


def test_non_dry_run_single_truth_contract_unchanged():
    """既有合同：不内嵌第二份 [Unit]，必须经 scam.linux_unit 渲染器。"""
    text = (REPO / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "[Unit]" not in text
    assert "scam.linux_unit render" in text
