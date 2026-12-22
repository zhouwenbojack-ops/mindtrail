# MindTrail (`mindtrail`) 设计文档

## 1. 背景与定位

在利用 AI Agent 进行长程代码研发与架构设计时，单次对话的线性 Plan 往往难以承载以下真实痛点：
- **探索路径发散与回溯**：一个复杂问题通常会衍生出多个假设和探索分支，部分方向会被证实为死胡同。
- **跨会话上下文割裂**：开发者经常在当前会话开启侧边分支，或新开会话继续攻关同一任务；新的 Agent 不了解历史会话做过什么、踩过什么坑，容易重复试错。
- **全局复盘成本高**：开发者需要从全局视角快速看清 AI 的思考路线、各阶段结论及关联产物（代码文件、Commit、压测日志、设计文档）。

`mindtrail` 是一个 **Agent-First 的 Python CLI 工具**，充当 **Agent 的外部结构化记忆图谱** 与 **开发者的全局探索驾驶舱**。

---

## 2. 核心设计决策

| 维度 | 最终选型 | 说明 |
| :--- | :--- | :--- |
| **数据存储** | 全局统一管理（默认 `~/.mindtrail/`），支持 `--data-dir` / `MINDTRAIL_DIR` 指定目录 | 方便跨仓库串联大任务，同时支持按需隔离到指定目录 |
| **底层引擎** | SQLite (WAL 模式) + 追加式 `events.jsonl` | 零外部依赖，安全支持多 Agent 会话并发写入，同时保留完整事件流供时间轴回放 |
| **Agent 接入** | Python CLI (`typer` + `rich` + `pydantic`) + `SKILL.md` 引导 | 低接入成本，支持 `--json` 输出和 `mindtrail context` 防踩坑简报 |
| **可视化方案** | 纯单文件 HTML（零构建/零 CDN 离线可用）+ 终端 Rich 树 + Mermaid 导出 | 支持 `mindtrail export --format html` 导出独立文件，也支持 `mindtrail ui` 本地实时刷新预览 |

---

## 3. 系统架构

```mermaid
flowchart TB
    subgraph Agents["AI Agents (多会话 / 多终端)"]
        A1["Session T01-s01 (主探索)"]
        A2["Session T01-s02 (侧边调研)"]
        A3["Session T01-s03 (新开会话接力)"]
    end

    subgraph Interface["交互层"]
        CLI["mindtrail CLI (Typer + Rich)"]
        Skill["SKILL.md 行为规范引导"]
        HTML["单文件 HTML 交互式 DAG\n(离线导出 / 本地 Server 实时刷新)"]
    end

    subgraph Core["核心引擎"]
        Store["SQLite (WAL) + events.jsonl"]
        Context["防踩坑上下文生成器 (mindtrail context)"]
        Exporter["Rich Tree / Mermaid / HTML 导出器"]
    end

    Skill -.->|指导调用时机| Agents
    A1 & A2 & A3 --> CLI
    CLI --> Store
    CLI --> Context
    CLI --> Exporter
    Exporter --> HTML
    Store --> Context
    Store --> Exporter
```

---

## 4. 核心数据模型

由 5 个实体构成有向无环图（DAG）：

1. **Task (`T-01`)**：顶层探索任务，记录 `title`、`goal`、`workspace`（关联项目路径）、`status`（`active` / `done` / `archived`）、`tags`。
2. **Node (`T01-n01`)**：思维阶段节点，构成主树干与分支：
   - `parent_id`：父节点 ID（形成树状分支结构）。
   - `type`：`goal` | `explore` | `hypothesis` | `decision` | `impl` | `pitfall` | `conclusion`。
   - `status`：`todo`（待探索）| `active`（探索中）| `done`（已完成）| `dead_end`（死胡同/已放弃）| `blocked`（阻塞）。
   - `title` & `summary`：简述与核心发现/决策理由/踩坑原因。
   - `session_id`：最后操作的会话 ID。
3. **Edge**：跨分支关联边（`depends_on` | `refutes` | `supersedes` | `relates_to`），用于在 DAG 中表达“分支 B 的实验结果推翻了分支 A 的假设”等非线性关系。
4. **Artifact (`T01-a01`)**：绑定到 Node 的阶段产物，支持 `file`（可带行号）、`commit`、`doc`、`url`、`snippet`（日志/benchmark 片段）。
5. **Session (`T01-s01`)**：会话追踪实体，记录 `task_id`、`focus_node_id`、`parent_session_id`、`agent_name`、`status`（`active` | `paused` | `closed`）、`handoff_note`（会话交接备忘）。

---

## 5. CLI 命令设计

所有命令均支持全局选项 `--data-dir`（或环境变量 `MINDTRAIL_DIR`）与 `--json` 结构化输出。

### 5.1 任务管理
- `mindtrail task create <title> [--goal ...] [--workspace ...] [--tags ...]`
- `mindtrail task list [--status active|done|archived]`
- `mindtrail task update <task_id> [--status ...] [--goal ...] [--title ...]`
- `mindtrail task delete <task_id> [--yes]` 按编号永久删除任务。数据库事务级联清除图、会话和产物引用，保留全局编号、外部文件和事件历史，追加 `task.deleted`。

### 5.2 会话管理与跨会话绑定
- `mindtrail session start <task_id> [--node T01-n01] [--agent ...] [--from-session T01-s01] [--note ...]`
- `mindtrail session list [--task T-01] [--status active]`
- `mindtrail session focus <session_id> <node_id>`
- `mindtrail session handoff <session_id> --summary "..." [--status paused|closed]`

### 5.3 思维节点与分支操作
- `mindtrail node add <task_id> <title> [--parent T01-n01] [--type ...] [--status ...] [--summary ...] [--session T01-s01]`
- `mindtrail node branch <parent_node_id> <title> [--type ...] [--summary ...] [--session T01-s01]`（从已有节点快速分叉）
- `mindtrail node update <node_id> [--status ...] [--type ...] [--title ...] [--summary ...] [--session T01-s01]`
- `mindtrail node link <from_node_id> <to_node_id> [--rel relates_to|depends_on|refutes|supersedes] [--note ...]`
- `mindtrail node list <task_id> [--status ...]`

### 5.4 产物绑定
- `mindtrail artifact add <node_id> --kind file|commit|doc|url|snippet --uri <value> [--desc ...] [--preview ...]`
- `mindtrail artifact list <node_id>`

### 5.5 防踩坑上下文简报（给 Agent 用）
- `mindtrail context <task_id> [--focus T01-n04] [--budget 4000]`
  - 输出紧凑的结构化简报：全局目标、图谱状态骨架、**所有 `dead_end` / `pitfall` 踩坑警示**、当前路径前置结论与产物、其他活跃/交接会话动态。

### 5.6 可视化与 Skill 引导
- `mindtrail show <task_id>`：终端彩色树状图。
- `mindtrail export <task_id> --format html|mermaid|json|md [-o output.html]`：导出单文件交互式 HTML 路线图或 Mermaid/Markdown。
- `mindtrail ui [--task T-01] [--port 8765] [--no-browser]`：启动本地零依赖 HTTP 服务，浏览器实时查看并自动轮询刷新任务 DAG。
- `mindtrail skill [--output SKILL.md]`：生成可直接安装给 AI Agent 的 `SKILL.md` 引导文件。

---

## 6. 单文件 HTML 交互式 DAG 设计

单文件 HTML 不依赖任何外部 CDN 或前端构建工具，内置纯 SVG + Vanilla JS 分层 DAG 布局引擎，具备以下功能：
- **画布交互**：鼠标拖拽平移、滚轮缩放、一键自适应居中（Fit View）、横向/纵向布局切换。
- **状态可视化**：绿色已完成（`done`）、蓝色进行中（`active`）、红色虚线死胡同（`dead_end`）、灰色待探索（`todo`）、橙色阻塞（`blocked`），跨分支关联边以虚线带标签箭头呈现。
- **筛选与聚焦**：按任务切换（在 `ui` 模式下支持所有任务切换）、隐藏/显示死胡同分支、按 Session 高亮对应节点。
- **节点详情抽屉**：点击任意节点弹出右侧详情面板，展示完整推理/踩坑摘要、所属会话、跨分支关联及绑定的全部产物（可展开查看 snippet 预览）。
- **时间轴回放**：基于事件流提供步骤回放控制，清晰复现 AI 探索的心路历程。
