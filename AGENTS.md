# Repository working agreement

This repository contains two separately developed product editions with a shared
domain core. Select the context notebook from the task's product scope; do not merge
their delivery status or treat evidence from one edition as evidence for the other.

All context notebooks, decision logs, work logs, this agreement, and their contract
tests are local-only assistant state. Keep them ignored by Git, never stage or publish
them, and never add public documentation links that depend on them.

There is one shared ZCode helper session serving both product owners. Before assigning
ZCode work or editing files listed as shared hot paths, read `ZCODE-COORDINATION.md`.
That file is the neutral routing and write-lock authority; product goals and evidence
remain in their product-specific notebooks.

## Linux NVR product work

Before changing the Linux NVR product, read `LINUX-CONTEXT.md`,
`docs/context/DECISIONS.md`, and the latest entries in `docs/context/WORKLOG.md`.
Maintain those Linux-specific records according to their own append-only rules.

Linux collaboration details use `ZCODE-LINUX-CONTEXT.md`; shared ZCode scheduling and
file locks use `ZCODE-COORDINATION.md`. The generic `ZCODE-CONTEXT.md` is historical
and is not an authority for product scope, assignments, completion, or evidence.

## Shared-core work

State which product requires the shared change. Validate the automated contracts,
but record native-host and end-to-end evidence in the requesting product's
notebook only.

## 提交信息卫生（硬规则，2026-09-24 起）

对外提交（commit message、PR 描述、发布说明）**只写产品面事实**，不得出现：

1. 内部文档的存在与清单——不得写"撤出/移除内部文档"，也不得列举被移除文档
   的标题或题材（这等于公开我们的内部资料目录）；
2. 仓库卫生机制——不得写忽略规则的文件名模式、私有目录名、记录本命名规律；
3. 内部流程代号——批次号、缺陷编号（F8/F9 之类）、队列名、验收角色名；
4. "内部/私有/本地保留"这类过程叙述；改了什么就是改了什么，不解释动机来源。

正确写法示例：

- ✅ `docs: 收敛公开文档集，README 链接同步调整`
- ✅ `fix: 文件源片尾回绕与故障提示修复`
- ❌ `docs: 内部开发规划文档撤出公开树`（宣告内部资料存在）
- ❌ `fix: 崩溃重启宽限窗内的遗留记录延迟收口（Win11 实测 F8）`（带内部缺陷编号）

自查：提交前问一句"这条正文告诉读者我们内部有什么、怎么管理自己？"——是就别写。
