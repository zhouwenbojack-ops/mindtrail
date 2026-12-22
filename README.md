# MindTrail (`mindtrail`)

面向 AI Agent 与开发者的**思维路线图（Exploration DAG）与跨会话任务追踪 CLI**。

- **全局统一管理 + 自定义目录**：默认存储于 `~/.mindtrail/`（SQLite WAL 模式，支持多会话并发），可通过 `--data-dir` 或 `MINDTRAIL_DIR` 指定任意目录。
- **思维导图 & 产物绑定**：支持节点分叉（`branch`）、状态追踪（`todo` / `active` / `done` / `dead_end` / `blocked`）、跨分支关联（`link`）以及绑定代码文件、Commit、设计文档、压测片段等产物（`artifact`）。
- **跨会话协作 & 防踩坑简报**：多会话绑定同一任务与节点；新会话通过 `mindtrail context <TASK_ID>` 一键获取全局骨架与历史 `dead_end` / `pitfall` 警示，避免重复踩坑。
- **纯单文件离线 HTML 交互式 DAG**：支持缩放/拖拽、布局切换、按会话筛选、隐藏死胡同、点击查看节点详情与产物、时间轴回放；同时支持终端 Rich 树与 Mermaid 导出。
- **Agent `SKILL.md` 引导**：内置 `mindtrail skill` 命令，一键生成可安装的 Agent 技能规范。

详细架构请见 [docs/design.md](docs/design.md)。

## 快速安装

```bash
# Python 3.10+，在仓库根目录执行。也可使用独立虚拟环境。
python3 -m pip install .
```

## DSH 对话工作流

安装 dsh-plugins 中的 MindTrail 0.3 插件后，可以直接在 DSH 对话里说以下任意一句。

- 「用 MindTrail 创建任务‘优化索引’，绑定当前会话。目标是让检索测试通过。」
- 「把这个会话绑定到 MindTrail 任务 T-01，先读交接，再继续验证。」
- 「把 T01-n02 的结论改成已验证的结果，补上相关测试文件。」
- 「回顾当前会话，把遗漏的里程碑和产物补到任务中，避免重复。」

侧栏使用与 `mindtrail ui -t T-01` 相同的实时 Web 视图。任务切换仅改变查看内容。实际绑定由对话中的 Agent 工具完成。已有对话不会自动扫描或改写历史。

## 快速上手

以下示例使用全新数据目录的编号。已有任务时，请使用命令实际返回的 ID。

```bash
# 1. 创建任务
mindtrail task create "优化推理引擎 KV Cache 显存" --goal "显存降低 30% 且精度损失 < 0.5%"

# 2. 启动会话并登记探索节点
mindtrail session start T-01 --agent demo --conv-id demo:example-01
mindtrail node add T-01 "显存占用 Profiling" --type explore --status done \
  --summary "长上下文下 KV Cache 占 68% 显存" --session T01-s01
mindtrail node branch T01-n01 "尝试 FP8 量化" --type hypothesis --status dead_end \
  --summary "GSM8K 精度下降 4.2%，不满足验收标准，放弃" --session T01-s01
mindtrail artifact add T01-n02 --kind file --uri "src/kv_cache.py:45-120" --desc "FP8 原型" --session T01-s01
mindtrail node branch T01-n01 "调研 PagedAttention block_size" --type explore --status todo --session T01-s01

# 3. 另一会话接力：先拉取防踩坑上下文简报
mindtrail context T-01

# 4. 可视化查看
mindtrail show T-01
mindtrail export T-01 --format html -o roadmap.html
mindtrail ui --task T-01

# 5. 生成 AI Agent 引导 Skill
mindtrail skill -o ~/.agents/skills/mindtrail/SKILL.md
```

## 删除任务

运行 `mindtrail task list` 核对编号，再运行 `mindtrail task delete T-01`。确认提示默认选否。脚本模式需显式传入 `--yes`，例如 `mindtrail task delete T-01 --yes --json`。

在本机 `mindtrail ui` 或 DSH 的 MindTrail 面板中，先选中任务，点击「删除任务」并核对编号和标题。DSH 需要 MindTrail 0.4 和插件 0.3 或更新版本。离线 HTML 和监听非回环地址的网页不提供删除按钮。

删除不可撤销。它会清除该任务的节点、连线、所有 MindTrail 会话及绑定、产物引用。任务编号不再复用。原对话、实际文件、导出副本和 `events.jsonl` 历史仍保留。只想停止跟踪时，可用 `mindtrail task update T-01 --status archived`。

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 在多个 Agent 间交接

所有客户端应使用同一台机器上的同一数据目录。一个任务可关联多个会话，一个外部会话只关联一个任务。使用带客户端前缀的稳定会话标识。重复登记同一标识将返回原会话。没有可靠标识时可省略该参数，并在当前对话中记下返回的会话 ID。并行会话务必显式传入 `--session`，避免依赖同一目录里的标记文件。

```bash
mindtrail task list --json
mindtrail context T-01
mindtrail session start T-01 --agent reviewer --conv-id reviewer:example-02 --from-session T01-s01
mindtrail session handoff T01-s02 --summary "已验证方案，下一步补回归用例"
```

使用 DeepSeek Harness 时，可安装 dsh-plugins 中的 `plugins/mindtrail`。插件通过本机 `mindtrail-bridge` 的标准输入输出交换单次 JSON 请求。默认位置为 `~/.local/bin/mindtrail-bridge`。通过宿主进程的 `MINDTRAIL_BRIDGE` 可指定其他绝对路径。图形应用可能无法继承终端变量。只在可信的本机配置中使用。

任务库、事件日志、会话标记、导出文件和产物预览可能包含私密信息。请将它们保留在仓库外。DSH 关联的活跃任务会将简报提交给所选模型。自动过滤只能覆盖常见格式，登记前仍需人工确认内容适合共享。归档任务或解除关联只会停止后续注入，已有记录和已发送的上下文仍保留。
