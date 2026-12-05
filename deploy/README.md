# 部署指南 · Windows 11 值守工作站

本仓库只发行 Windows 11 值守工作站版本。安装、启动与 R3 两阶段原生重启验收都在
这里；桌面安装包见 [packaging/windows/README.md](../packaging/windows/README.md)。

## 前置条件

- Windows 11
- Python 3.10+（仅**源码**部署路径需要；桌面安装包自带解释器）
- 至少一路 RTSP 摄像头（或本机摄像头 / 视频文件）

## 源码部署

```powershell
# 安装：创建 .venv、安装依赖、生成 start-nvr.bat
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\install-win11.ps1

# 启动值守（首次启动会打开本机摄像头接入向导，摄像头地址等由向导写入用户目录）
start-nvr.bat
```

数据落在 `%LOCALAPPDATA%\semantic-camera`：配置 `cameras.json`、数据库
`storage\scam.db`、证据目录与日志都在这里，安装目录只读也能正常运行。

工作台只在 `http://127.0.0.1:8600` 监听，不对局域网开放；需要远程查看时走 SSH 隧道。

## R3 两阶段原生重启验收

`deploy/run-win11-r3-acceptance.ps1` 只包装既有验收驱动
`python -m scam.win11_r3_acceptance` 的 before / after 两个阶段，兼容 Windows
PowerShell 5.1 与 PowerShell 7。它只以只读回环方式访问工作台：不启动/停止/重启/探测
任何进程，不访问摄像头凭据，不修改配置与区域。

```powershell
# 1) 重启前：采集事实并独占写状态文件（默认 http://127.0.0.1:8600）
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\run-win11-r3-acceptance.ps1 -Phase Before

# 2) 人工重启 Win11 值守应用，等运行日志提示工作台恢复在线

# 3) 重启后：复核事实是否仍成立并原子发布报告
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\run-win11-r3-acceptance.ps1 -Phase After
```

默认产物（可用 `-EvidenceRoot` / `-StateFile` / `-ReportFile` 改到别处；已存在的产物一律
拒绝覆盖，驱动自身的 no-clobber 仍是最终边界）：

| 产物 | 默认路径 |
|---|---|
| 状态文件 | `%LOCALAPPDATA%\semantic-camera\acceptance\win11-r3-state.json` |
| 报告文件 | `%LOCALAPPDATA%\semantic-camera\acceptance\win11-r3-report.json` |

退出码：`0` 通过 / `1` 门禁未过 / `2` 前置条件失败（以上三个都是 Python 驱动原样透传）；
`3` 表示脚本在调用 Python 之前就拒绝了（阶段非法、地址非法、缺 LOCALAPPDATA、产物已存在、
解释器不可用）。`3` 与驱动的 `0/1/2` 互不重叠，因此"退出码是 `0/1/2`"可直接判定驱动确实跑过。

其他参数：

- `-BaseUrl http://127.0.0.1:8600`：只接受 http + 回环主机（`127.0.0.1` / `localhost` / `::1`）
  + 显式端口，且不得携带用户信息、路径、查询或片段；仅 Before 使用。
- `-PythonCommand <解释器路径>`：默认优先 `<仓库>\.venv\Scripts\python.exe`，否则用 PATH 上的 `python`。

维护提示：该 `.ps1` 的源码保持纯 ASCII、不加 BOM，因为 Windows PowerShell 5.1 会用本机
ANSI 代码页解析无 BOM 脚本；如确要加入中文文本，请在同一次改动里补回 UTF-8 BOM。

边界：该脚本只产生 R3 原生重启**候选**证据；真实 RTSP、真实模型质量、告警延迟、干净安装
与长稳仍需在目标机上实测，脚本与驱动都不扩大任何结论。
