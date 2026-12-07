# PhySim-MCP 部署与使用指南（中文）

> 本指南面向第一次在**新机器**上部署 PhySim-MCP 的工程/科研用户，覆盖三件事：
>
> 1. 从零把仓库跑起来（Windows 11 + WSL 3.0 / Ubuntu 22.04+）；
> 2. 在 **DeepSeek Harness (DSH)**、**Claude Code**、**Cursor** 中注册 `physim-mcp`
>    Server 并加载 `skills/physim-modeling/SKILL.md`；
> 3. 用「对话式」方式走完 9 阶段仿真全流程（两次人工确认门禁 Gate A / Gate B），
>    以及网页交互查看器、离线 HTML 报告、参数扫描与 Pareto 前沿。
>
> 文末是常见问题与排障（环境变量、端口、后台任务跨会话恢复等）。

目录

- [1. 新机器从零部署](#1-新机器从零部署)
- [2. 在 Agent 宿主中注册 MCP Server 与 Skill](#2-在-agent-宿主中注册-mcp-server-与-skill)
- [3. 九阶段对话式仿真全流程](#3-九阶段对话式仿真全流程)
- [4. 网页交互查看器与离线 HTML 导出](#4-网页交互查看器与离线-html-导出)
- [5. 常见问题与排障](#5-常见问题与排障)
- [6. 附录：工具清单、目录结构、演示工程](#6-附录工具清单目录结构演示工程)

---

## 1. 新机器从零部署

### 1.1 前置条件

| 项目 | 要求 | 说明 |
| --- | --- | --- |
| 操作系统 | Windows 11 + **WSL 3.0**（或 WSL 2）里的 Ubuntu 22.04+；也可直接用 Ubuntu 22.04+ | 必须是 **x86_64**（DOLFINx/PETSc 的 conda 包只有 linux-64） |
| 磁盘 | ≥ 12 GB 可用 | `.toolchain/`（micromamba + conda 环境 + solidcraft-cli）约 8–10 GB，另加 `node_modules` |
| 内存 | ≥ 8 GB（建议 16 GB） | 2 阶 3D 网格 + MPI 求解比较吃内存 |
| 网络 | 首次部署需要 | 下载 micromamba、conda-forge 包、solidcraft-cli 发布包 |
| 宿主命令 | `git`、`curl`、`tar`、`bzip2`、`sha256sum` | 启动脚本会检查，缺一个就直接报错退出 |

**只跑服务**不需要 Node.js：编译好的查看器前端（`src/physim_mcp/viz/static/`，
含 Three.js / KaTeX / Plotly.js）已经提交在仓库里。只有在**修改前端**时，才需要
Node.js ≥ 20 + pnpm。

### 1.2 Windows 11 + WSL 3.0 的一次性准备

在 **Windows PowerShell（管理员）** 中：

```powershell
wsl --install -d Ubuntu-22.04     # 或 wsl --install --distribution Ubuntu-22.04
wsl --update                      # 把 WSL 升到最新（3.x）
wsl --set-default-version 2
```

进入 Ubuntu 后安装最小组件：

```bash
sudo apt update
sudo apt install -y git curl tar bzip2 coreutils build-essential \
                    libosmesa6 libgl1 libglu1-mesa
```

> `libosmesa6` 是 PyVista/VTK **软件渲染**的后备依赖：WSL 没有 GPU 直通时，
> 截图（`bc_preview.png`、`snapshot_*.png`）仍能正常生成。
>
> **强烈建议把仓库放在 Linux 文件系统**（`~/physim-mcp`、`/opt/...`），
> 不要放在 `/mnt/c/...`：9p 文件系统会让 conda 环境安装和 `pytest` 慢一个数量级。
> 需要和 Windows 交换的只有 `.sc` / `.step` 设计文件和导出的 HTML 报告。

### 1.3 克隆仓库

```bash
git clone <your-git-remote>/physim-mcp.git ~/physim-mcp
cd ~/physim-mcp
```

以下所有命令都默认 `cd ~/physim-mcp`（本机示例路径为
`/home/eli/chat/physim-mcp`，文中涉及绝对路径时请替换成你自己的仓库路径）。

### 1.4 一键部署工具链

```bash
bash scripts/bootstrap_toolchain.sh
```

脚本是**幂等**的（重复执行只会补齐缺失项），它依次完成：

1. 安装 `micromamba` 到 `.toolchain/bin/`；
2. 创建 conda-forge 环境 `.toolchain/envs/physim`（python 3.12、`fenics-dolfinx>=0.10`、
   mpich/mpi4py/petsc4py、`gmsh`/`python-gmsh`、`sympy`、`pint`、`scipy`、`numpy`、
   `meshio`、`pyvista`、`matplotlib`、`fastapi`、`uvicorn`、`fastmcp`、`pytest`）、
3. 安装 `solidcraft-cli 0.55.0`（GitHub Release，校验 `sha256`）到 `.toolchain/bin/`；
4. 写入**无显示器渲染**激活脚本（`PYVISTA_OFF_SCREEN`、`VTK_DEFAULT_RENDER_WINDOW_OFFSCREEN`、
   `MPLBACKEND=Agg`），WSL 下无需 X server；
5. 构建可选的 **POSIX shm 兼容 shim**（当 `/dev/shm` 不可写时，DOLFINx/MPI 才不会
   `Bus error`）；
6. 把本仓库以 editable 方式装进该环境，生成 `physim-mcp` 启动脚本；
7. 自检：`dolfinx 0.10`、PyVista 离屏渲染、`solidcraft --version` 全部通过才输出
   `toolchain OK`。

所有产物都在 `.toolchain/`（已加入 `.gitignore`），不会污染系统环境。

### 1.5 验证

```bash
# 3 行冒烟测试
.toolchain/envs/physim/bin/python -c "import dolfinx, gmsh, pyvista; print('dolfinx', dolfinx.__version__)"
.toolchain/bin/solidcraft-cli --version
.toolchain/envs/physim/bin/physim-mcp --help 2>/dev/null || true   # 存在即 OK（stdio 服务，无 --help 输出也正常）

# 完整测试套件（首次约 3 分钟；要求零 warning）
.toolchain/envs/physim/bin/pytest tests/ -q -W error
```

期望结尾形如：

```text
306 passed in 180.00s
```

> 测试里包含 `tests/e2e/` 的端到端基准：会真的启动 MCP Server、分离式子进程、
> 查看器守护进程，并做一次 SolidCraft `.sc → .step` 往返。**不要让测试并行跑**
> （`-n auto`），MPI 和固定端口会互相干扰。

### 1.6 可选：重建查看器前端（只在改前端时）

```bash
cd src/physim_mcp/viz/frontend
pnpm install --store-dir ~/physim-mcp/.toolchain/pnpm-store
pnpm run build        # tsc --noEmit + vite build + 拷贝 plotly.min.js
cd -
```

`pnpm run build` 会：

- 通过 `scripts/copy-plotly.mjs` 把 `node_modules/plotly.js-dist-min/plotly.min.js`
  复制成 `public/assets/plotly.min.js`，再由 Vite 落到
  `src/physim_mcp/viz/static/assets/plotly.min.js`；
- 产出**单个**自包含 ES module chunk（离线 HTML 只能执行一个 blob module）；
- `src/physim_mcp/viz/static/index.html` 里因此有 **两个** `<script>`：
  第一个是 SPA chunk（`type="module"`，延迟执行），第二个是
  `<script src="/assets/plotly.min.js"></script>`（经典脚本，解析阶段立即执行，
  所以模块渲染图表时 `window.Plotly` 一定已经就绪）。

---

## 2. 在 Agent 宿主中注册 MCP Server 与 Skill

`physim-mcp` 是标准的 **stdio MCP Server**，工具名形如 `mcp__physim__spec_update`。
启动命令永远使用**绝对路径**（宿主不会继承 conda 激活状态）：

```text
<REPO>/.toolchain/envs/physim/bin/physim-mcp
```

三个必须知道的环境变量：

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `PHYSIM_WORKSPACE_ROOT` | `~/physim_projects` | 项目工作区（`project.json`、`runs/`、`viz/`、`.runtime/`） |
| `PHYSIM_VIEWER_PORT` | `18420` | 查看器守护进程首选端口（占用时自动退到临时端口） |
| `PHYSIM_PYTHON` | `.toolchain/envs/physim/bin/python` | 分离式 worker / 查看器使用的解释器 |

> **建议**：让每个宿主显式设置 `PHYSIM_WORKSPACE_ROOT`，例如把演示工程指向
> `<REPO>/demo_workspace`，日常建模指向 `~/physim_projects`。工作区必须可写，
> 且**不要**放在 `/mnt/c` 上。

### 2.1 DeepSeek Harness (DSH)

DSH 的 MCP 连接由 `@deepseek-ai/dsh-mcp-client` 插件管理，配置写在当前
profile 的 `cordis.patch.yml`（用户级：`~/.dsh/profiles/<profile>/cordis.patch.yml`；
也可以放在项目级配置里，取决于你的 profile 组成）。追加一个 `insert` 条目：

```yaml
- insert:
    - id: mcp-physim
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: physim                 # 工具前缀 -> mcp__physim__*
        transport: stdio
        command: /home/eli/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
        args: []
        env:
          PHYSIM_WORKSPACE_ROOT: /home/eli/physim_projects
          PHYSIM_VIEWER_PORT: "18420"
        # 几何构建/符号分析是同步长调用（SolidCraft 冷启动可达 20–60 s），
        # sim_run / sim_sweep 只是"提交分离式任务"后立即返回，所以 120 s 足够。
        toolCallTimeoutMs: 120000
        # 首次连接失败不要把整个宿主打断：默认 false，服务器工具缺失而已。
        failOnStartupError: false
```

保存后 DSH 会热重载该条目（`patchReload: live`）。验证方式：让 Agent 调一次
`mcp__physim__project_list`；或在 Web GUI 的工具列表里搜索 `mcp__physim__`。

> 老版本 DSH 使用 `dsh-mcp-manager` 的 `servers:` 映射写法（等价配置，二选一）：
>
> ```yaml
> - id: mcp
>   name: '@deepseek-ai/dsh-mcp-manager'
>   config:
>     servers:
>       physim:
>         transport: stdio
>         command: /home/eli/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
>         args: []
>         env:
>           PHYSIM_WORKSPACE_ROOT: /home/eli/physim_projects
> ```

**加载 Skill。** DSH 的文件系统 skill provider 只扫描以下根目录：

| 优先级 | 来源 | 路径 |
| --- | --- | --- |
| 100 | 项目 | `<repo>/.dsh/skills/<name>/SKILL.md` |
| 200 | 项目（agents 约定） | `<repo>/.agents/skills/<name>/SKILL.md` |
| 300 | 自定义 | 配置项 `customSkillDirs` |
| 400 | 用户 | `~/.dsh/skills/<name>/SKILL.md` |

仓库自带的是 `skills/physim-modeling/`，**不在**上述扫描根里，所以做一次软链接即可：

```bash
mkdir -p .dsh/skills
ln -sfn ../../skills/physim-modeling .dsh/skills/physim-modeling
# 校验：SKILL.md 的 YAML frontmatter 需要有 name / description
head -3 .dsh/skills/physim-modeling/SKILL.md
```

DSH 会监听目录，保存后**无需重启**，下次会话的技能目录里就会出现
`physim-modeling`，加载后 Agent 会按「五条行为准则 + 九阶段」执行。

### 2.2 Claude Code

仓库根目录放项目级 `.mcp.json`（可提交到版本库）：

```json
{
  "mcpServers": {
    "physim": {
      "type": "stdio",
      "command": "/home/eli/physim-mcp/.toolchain/envs/physim/bin/physim-mcp",
      "args": [],
      "env": {
        "PHYSIM_WORKSPACE_ROOT": "/home/eli/physim_projects",
        "PHYSIM_VIEWER_PORT": "18420"
      }
    }
  }
}
```

或者用 CLI 注册（写进用户级配置）：

```bash
claude mcp add --transport stdio physim \
  --env PHYSIM_WORKSPACE_ROOT=/home/eli/physim_projects \
  -- /home/eli/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
```

验证：在 Claude Code 里输入 `/mcp`，`physim` 应显示 **20 tools**（
`project_create` … `viz_export_html`）。

**加载 Skill。** Claude Code 的 skill 根目录是 `.claude/skills/<name>/SKILL.md`
（项目级）或 `~/.claude/skills/<name>/SKILL.md`（用户级）：

```bash
mkdir -p .claude/skills
ln -sfn ../../skills/physim-modeling .claude/skills/physim-modeling
```

如果你们的 Claude Code 版本还不支持 Skills，退化成 `CLAUDE.md` 指引即可：

```markdown
<!-- CLAUDE.md -->
## PhySim 建模
使用 `physim` MCP Server 时，先完整阅读 `skills/physim-modeling/SKILL.md`，
并严格遵循其中的五条行为准则与九阶段流程（Gate A / Gate B 必须由用户明确确认）。
```

### 2.3 Cursor

项目级 `.cursor/mcp.json`：

```json
{
  "mcpServers": {
    "physim": {
      "command": "/home/eli/physim-mcp/.toolchain/envs/physim/bin/physim-mcp",
      "args": [],
      "env": {
        "PHYSIM_WORKSPACE_ROOT": "/home/eli/physim_projects",
        "PHYSIM_VIEWER_PORT": "18420"
      }
    }
  }
}
```

在 **Settings → MCP** 里确认 `physim` 为绿色（20 个工具）。Cursor 的 MCP 配置
也支持用户级 `~/.cursor/mcp.json`，字段相同。

**加载 Skill。** Cursor 走 Rules 体系，用一个 `.mdc` 规则把技能"挂"进去：

```bash
mkdir -p .cursor/rules
cat > .cursor/rules/physim-modeling.mdc <<'MDC'
---
description: PhySim-MCP 多物理场建模仿真（九阶段 + Gate A/B）
globs: ["**/*.py", "**/*.json", "**/*.md"]
alwaysApply: true
---
使用 `physim` MCP Server 做任何传感器/多物理场建模时：

1. 先读取并遵循 `skills/physim-modeling/SKILL.md`（五条行为准则 + 九阶段）；
2. 需要领域公式/无量纲数/优化杠杆时读取
   `skills/physim-modeling/references/sensor-reaction-diffusion.md`；
3. 每一轮只问 1–3 个问题；所有文献缺省值必须显式标注为「假设，待确认」；
4. `symbolic_confirm`（Gate A）与 `geometry_confirm`（Gate B）**必须**先得到用户明确同意；
5. 汇报结果前先报收敛性、守恒误差、边界越界与网格敏感性，再解释 KPI。
MDC
```

### 2.4 任何其它 stdio 客户端

不依赖宿主，直接用 JSON-RPC 探测（调试利器）：

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | /home/eli/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
```

应该看到 `"name":"project_create"` 等 20 个工具。

---

## 3. 九阶段对话式仿真全流程

```
[1 DRAFT] ─spec_validate─▶ [2 SPEC_READY] ─symbolic_analyze─▶ [3 EQUATION_REVIEW]
                                                                    │ (可选 weak_form_override)
                                        Gate A: symbolic_confirm ◀──┘
                                                                    ▼
                                                          [4 EQUATION_CONFIRMED]
                                                                    │ geometry_build / geometry_import
                                                                    ▼
                                                           [5 GEOMETRY_READY]
                                                                    │ mesh_generate
                                                                    ▼
                                                          [6 MESH_BC_REVIEW]
                                                                    │ Gate B: geometry_confirm
                                                                    ▼
                                                           [7 READY_TO_SOLVE]
                                                                    │ sim_run / sim_sweep
                                                                    ▼
                                                               [8 SOLVED]
                                                                    │ viz_publish
                                                                    ▼
                                                          [9 VISUALIZED]
```

**为什么有"门禁"**：Gate A 锁定 `(spec_hash, weak_form_hash)`，Gate B 锁定
`(geometry_hash, mesh_hash)`。任何上游改动（改规格、装自定义 UFL、重建几何、重划网格）
都会自动清空下游批准，因此"用户批准过的模型"和"真正在算的模型"永远一致。
Agent 必须把每次确认的 `note` 写成"用户到底批准了什么"。

### 阶段 1 — DRAFT：访谈建模目标

只用 `project_create(name, domain="sensor_rd", dimension, coordinate_system)` 建项目，
**不要**急着建几何。每轮问 **1–3 个**问题，逐步拿到：

- 传感器类型与读数（电流 / 电阻变化 / ΔT / 平均覆盖度 θ̄）；
- 几何：敏感膜厚度、电极面积/半径、衬底、加热器；
- 材料与工况：温度、目标气体浓度、流量；
- 动力学：吸附/脱附（Langmuir）、Butler–Volmer、Michaelis–Menten、Arrhenius；
- 边界/初始条件，以及要优化的目标（灵敏度 / 响应时间 / 温度均匀性）；
- `characteristic_scales`（如膜厚 L、面积 A、时间上限）——**必须在 CAD 之前**给，
  否则无量纲化没有特征尺度。

> 任何"文献缺省值"都要写成
> `假设（文献缺省，待你确认）：D_A = 1e-9 m²/s`，绝不静默内置。

推荐的自然降维：1D 层叠 / 2D 平面 / **2D 轴对称** / 3D CAD。轴对称（r–z）是
微热板式 MOX 气体传感器最常用的降维方式。

### 阶段 2 — SPEC_READY：结构化规格 + 量纲校验

```text
spec_update(project_id, patch)      # 深合并：parameters / subdomains / boundaries /
                                    # interfaces / bulk_fields / thermal /
                                    # surface_fields / rate_laws / bcs / observables /
                                    # t_end / dt（或 is_steady）
spec_validate(project_id)           # Pint 量纲平衡 + 结构完整性
```

`spec_validate` 返回 `valid`、`issues[]`（`error` 必须修，`warning` 是建议）和
`si_parameters`。常见 `error`：单位不闭合（`mol/(m^2*s)` 写成 `mol/m^2`）、
`exp()` 里出现摄氏度、coverage 与 concentration 混用。

### 阶段 3 — EQUATION_REVIEW：符号分析 + Gate A

```text
symbolic_analyze(project_id)
```

返回 `symbolic.equations`（SymPy 化简后的 PDE）、`dimensionless_numbers`
（$Da$、$Da_{surf}$、$Pe$、$Fo$、$Bi_T$、$Bi_m$、Thiele 数 $\phi$）、`timescales`、
`physics_reductions`（可接受的物理简化）与 `suggested_spec_patch`（降维建议）。

Agent 应把**无量纲数与建议的降维**讲清楚，例如：

- $Bi_T = hL/k \ll 1$ → 温度可视为均匀 → 可接受 `isothermal`；
- $\phi = L\sqrt{k/D} \ll 1$ → 反应受限，薄膜内浓度近似线性；
- 3D → 2D 轴对称：`suggested_spec_patch` 会给出 `coordinate_system="axisymmetric"`
  与 `2πr` 积分权重，Agent 先用 `spec_update` 应用补丁，再重跑 `symbolic_analyze`
  （< 1 s），确认无误后才进入 Gate A。

**Gate A（人工确认）**：

```text
symbolic_confirm(project_id, note="用户批准 2D 轴对称 + 等温简化 …",
                 accepted_reductions=["isothermal"])     # 物理开关走这里
```

- `accepted_reductions` 只接受物理开关（`isothermal`、`steady_state`）；
- 降维（3D→2D、3D→1D）必须通过 `spec_update` 改规格，再由 `symbolic_confirm` 锁定；
- **用户没有明确说"批准"之前，Agent 不得调用 `symbolic_confirm`**；
- 如果用户要求 `weak_form_override`（自定义 UFL），安装后 Gate A 会被重置，
  必须重新展示并**再次**确认。

### 阶段 4 — EQUATION_CONFIRMED：锁定方程

此阶段项目处于 `EQUATION_CONFIRMED`，没有任何可改动的入口（除了重新走 Gate A）。

### 阶段 5 — GEOMETRY_READY：几何（原生 / SolidCraft / 桌面 CAD 回流）

三条路径，按需选择：

**A. 原生降维几何（最快，推荐用于 1D/2D/轴对称）**

```text
geometry_build(project_id, mode="gmsh_native", payload={
  "dimension": 2, "coordinate_system": "axisymmetric",
  "dimensions": {"r_heater": 2e-4, "r_max": 1e-3, "z_sub": 2e-4,
                 "t_film": 1e-4, "z_top": "z_sub + t_film"},
  "regions": [
    {"name": "Heater",      "x0": 0.0, "x1": "r_heater", "y0": 0.0, "y1": "z_sub"},
    {"name": "Substrate",   "x0": "r_heater", "x1": "r_max", "y0": 0.0, "y1": "z_sub"},
    {"name": "SensingFilm", "x0": 0.0, "x1": "r_max", "y0": "z_sub", "y1": "z_top"}
  ]})
```

`dimensions` 里可以写算术表达式（`"z_sub + t_film"`），因此**几何参数扫描**
（例如扫膜厚 `t_film`）只要改一个维度即可重建设计；`sweep_eligibility`
会返回 `geometry_parametric: true` 和可扫描参数列表。

**B. 参数化 CAD（SolidCraft 命令流）**

```text
geometry_build(project_id, mode="solidcraft_commands", payload={
  "parameters": {"width": "10 mm", "sub_h": "2 mm", "film_h": "1 mm"},
  "commands": [
    {"command": "solid.box", "params": {"body_name": "Substrate",
      "corner": [0,0,0], "length": "width", "width": "width", "height": "sub_h"}},
    {"command": "solid.box", "params": {"body_name": "SensingFilm",
      "corner": [0,0,"sub_h"], "length": "width", "width": "width", "height": "film_h"}}
  ]})
```

headless 生成 `geometry/model.sc`（**保留参数化时间线**）、`model.step`（冻结 B-rep）
和多视角 PNG 预览。`.sc` 的设计可以在 SolidCraft 桌面端继续编辑。

**C. 桌面 CAD 双向回流（SolidCraft / MitCad）**

```text
geometry_import(project_id, source_path="/mnt/c/Users/you/Desktop/sensor.sc")
geometry_inspect(project_id)      # 体积、包围盒、参数列表、与 characteristic_scales 的比例告警
```

- WSL 路径（`/mnt/c/...`）和 Windows 路径都可以；
- **`.sc`**：保留 SolidCraft 参数化时间线 → 材料/工况扫描 **以及** 几何参数扫描都可用，
  在桌面端改完保存后重新 `geometry_import` 即可；
- **`.step`**：冻结 B-rep → 单次求解与材料/工况扫描可用，**几何参数扫描会被拒绝**
  （`geometry_sweep_ineligible`），此时要么重新导入可编辑的 `.sc`，要么回到
  `gmsh_native`；
- 设计从 PhySim 回到桌面：`geometry_build` 产出的 `model.step` / `model.sc` 就在
  `<project>/geometry/` 下，可直接用 SolidCraft / MitCad 打开继续编辑（双向回流）。

### 阶段 6 — MESH_BC_REVIEW：网格 + 边界/界面绑定

```text
mesh_generate(project_id, mesh_size=4e-5,
              local_refinements=[{"region": "CatalyticInterface", "size": 1.5e-5}])
```

- 按 `predicate` 把 `Substrate / SensingFilm / Heater`、外边界
  （`plane axis=y position=min` …）、内部界面
  （`{"type": "interface", "between": ["SensingFilm", "Substrate"]}`）绑定到网格 tag；
- **强制校验**：每个声明区域必须匹配到实体；不同区域不得重叠；界面必须恰好被
  `plus_domain`/`minus_domain` 共享；所有外表面必须被某个边界覆盖（否则
  `default_zero_flux=true` 要显式声明）；
- 产出 `mesh/bc_preview.png`（彩色子域 + 边界 + 界面）和
  `mesh/interface_callout.png`（表面物种所在界面的放大图）。

Agent 必须**把这两张图贴出来**并解释颜色含义（哪个颜色 = 哪个 tag = 哪条 BC），
然后才能请求 Gate B。

**Gate B（人工确认）**：

```text
geometry_confirm(project_id, note="用户批准 r-z 截面、4e-5 m 网格、Bottom=环境、Top=分析物",
                 sweep_envelope={...})            # 可选：同时批准扫描包络
```

`sweep_envelope` 是扫描的"安全边界"（参数网格、`bounds`、`max_points`、`kpis`、
`pareto_objectives`、是否允许几何扫描），提前批准可以防止 Agent 跑飞。

### 阶段 7 — READY_TO_SOLVE

两个哈希（`geometry_hash`、`mesh_hash`）已锁定。任何人再改几何/网格都会让 Gate B 失效。

### 阶段 8 — SOLVED：单次求解与参数扫描

**单次求解（瞬态或稳态）**

```text
sim_run(project_id, solver_options={"refinement_check": true,
                                    "snes_rtol": 1e-10, "snes_atol": 1e-12})
```

立即返回 `job_id`（分离式 worker，`setsid` 启动，MCP 会话重启也不影响）。轮询：

```text
sim_status(job_id)      # RUNNING / COMPLETED / FAILED / PARTIAL / CANCELLED
sim_results(project_id) # kpis / diagnostics / conservation_errors / bounds_violations
```

**参数扫描**

```text
sim_sweep(project_id, sweep_envelope={
  "mode": "grid_2d",                       # grid_1d | grid_2d | cartesian | lhs
  "parameters": {"D_A": [5e-10, 1e-9, 2e-9],
                 "T_amb": [295, 305, 315, 325]},
  "max_points": 12,
  "kpis": ["theta_bar_theta", "t_90", "S_inf", "peak_delta_T_max"],
  "pareto_objectives": ["max:theta_bar_theta", "min:t_90"]
})

# 几何扫描（要求 geometry_parametric=true，且参数在 geometry.parameters 里）
sim_sweep(project_id, sweep_envelope={
  "mode": "grid_1d", "parameters": {"t_film": [8e-5, 1e-4, 1.25e-4]},
  "geometry_parametric": true, "max_points": 8,
  "kpis": ["theta_bar_theta", "t_90"]})
```

扫描结果自动包含：

- `sweep_table`：每个点的 `values`（参数）+ `kpis` + `status`；
- `sensitivities` / `sensitivity_ranking`：$\partial KPI/\partial p$ 的回归灵敏度与排序
  （二维网格用有限差分，LHS 用最小二乘回归）；
- `pareto_frontier`：`max:...` / `min:...` 目标下的非支配点集合。

> **汇报纪律**：先报 `converged`、残差/迭代、守恒误差（含 `total_inventory_balance`）、
> `bounds_violations`（负浓度、$\theta>1$、非有限值）、`refinement_check`
> （网格敏感性），再解释 $S_\infty$、$t_{90}$、$\bar\theta$、$\Delta T_{\max}$。
> `PARTIAL` 的扫描必须列出失败点及原因，不能把部分结果当完整结果。

### 阶段 9 — VISUALIZED：交互查看器 + 离线报告

```text
viz_publish(project_id, port=18420)          # 生成 bundle + PNG，并拉起常驻守护进程
viz_export_html(project_id, max_size_mb=20)  # 单文件、离线、无外链的 report.html
```

细节见下一章。

---

## 4. 网页交互查看器与离线 HTML 导出

### 4.1 实时查看器（Three.js + Plotly.js + KaTeX）

`viz_publish` 返回的 URL（默认 `http://127.0.0.1:18420`）由**分离式守护进程**提供，
它只监听 `127.0.0.1`，MCP 会话结束、宿主重启都不影响它。页面能力：

| 区域 | 功能 |
| --- | --- |
| 左侧 3D/2D 场景 | 多网格图层（`whole_domain` / `submesh_<Region>` / `surface_<Interface>`）、曲面叠加、线框、bc 标签叠加、裁剪平面（X/Y/Z）、颜色映射（viridis/plasma/inferno/…）、点击探针读数 |
| 时间轴 | 播放/暂停（空格）、速度 0.5×/1×/2×、循环；瞬态解逐帧动画 |
| 右栏 · Diagnostics | 收敛状态、KPI chips、守恒误差、警告折叠 |
| 右栏 · Observables | **双引擎**：内置交互式 SVG 折线（滚轮缩放/拖拽平移/双击复位/点击钉住检查卡）+ 有 Plotly 时的完整 Plotly 折线 |
| 右栏 · Sweep | 二维热图（两个扫描参数）或一维散点 + 悬停提示 + 点击钉住 + 缩放平移 |
| 右栏 · Pareto | 设计点（灰）+ 前沿（粉）+ 虚线连接，点击任意点看参数/KPI 明细 |
| 右栏 · Equations | KaTeX 渲染的符号方程 |
| 右栏 · Dimensionless | $Da$、$Pe$、$Fo$、$Bi_T$、Thiele 等无量纲数与特征时间 |
| 右栏 · Snapshots | `snapshot_field.png`、`snapshot_curves.png` 等静态图 |
| 右栏 · Downloads | `.sc` / `.step` / `sweep_table.csv` / `observables.csv` 下载 |
| 顶栏 | 项目/运行切换下拉框（跨会话的所有 run 都在这里）、**Export HTML** 按钮 |

**两个图表引擎，为什么都要保留：**

- Plotly.js（`plotly.min.js`，约 4.8 MB / gzip 后约 1.4 MB）提供完整的 modebar：
  框选缩放（box zoom）、平移（pan）、缩放进/出、自动缩放、**复位（reset）**、
  **PNG 下载**（`toImage`），以及 hover 十字准星（spike lines）。
  点击任意点/热图单元格会触发 `plotly_click` → 与 SVG 完全相同的"钉住检查卡"，
  并同步高亮 SVG 图层里的对应标记。
- 内置 SVG 引擎（零依赖、几十 KB）保证**任何**情况下都有可交互图表：
  在线程未加载 Plotly、或离线报告为了控制体积剥掉 Plotly 时自动接管。

查看器的 HTML 里通过 `<script src="/assets/plotly.min.js"></script>` 加载 Plotly；
若该文件缺失，`window.Plotly` 为 `undefined`，图表自动回退到 SVG，不会报错。

### 4.2 离线单文件 HTML 报告

`viz_export_html` 把 SPA、bundle 元数据、所有二进制缓冲区（base64）、
以及可选的 Plotly 引擎全部内联到一个 `viz/report.html`：**没有网络请求、没有外链、
没有 `src="/assets"`**，双击即可在任意现代浏览器打开（`file://` 亦可）。

**体积预算阶梯**（`max_size_mb` 严格约束最终文件大小，从最丰富往下试，命中即止）：

1. 保留 **Plotly.js** 引擎（`<script id="physim-plotly-payload"
   type="application/x-physim-gzip-base64">`，gzip+base64 内联，启动脚本先解码并执行它，
   然后才执行主应用）；KaTeX 字体：全部 → 仅 woff2 → 完全丢弃；
2. 剥掉 Plotly 引擎（回退到 SVG 图表）；
3. 瞬态关键帧逐次减半（始终保留第 0 帧与最后一帧，最少 2 帧）；
4. Float32 场数据量化为 Uint16（每场记录 `value_range`）；
5. 裁剪冗余缓冲区：先去 cell tags，再去掉场数据（只剩几何）。

典型结果：

| `max_size_mb` | 实测大小 | 内容 |
| --- | --- | --- |
| `20.0`（默认） | 3.58 MiB（演示工程 3.6 MB / 全部 17 帧） | 全帧全精度、全部 KaTeX 字体、**内嵌 Plotly.js**、扫描表 + Pareto |
| `2.0` | 1.69 MiB | 丢弃 Plotly（gzip 后约 1.4 MB，是最大的可选负载），其余保持全精度/全字体/全帧 |
| `0.5`（压力测试） | 约 336 KB（0.33 MB） | 无 Plotly、无 `@font-face`、必要时抽帧/量化，仍是完整可交互的 SVG 报告 |

预算实在压不下来时（例如 `0.1 MB`），会抛 `ExportBudgetExceeded` 并报出"最小可达大小"，
**不会**写一个超预算却声称成功的文件。

导出的 HTML 里，`window.PHYSIM_EMBEDDED_BUNDLE` 被启动脚本解压后注入，
前端据 `window.PHYSIM_EMBEDDED_HTML === true` 走纯离线资源加载路径
（`loader.embeddedResources`），不会再发任何 HTTP 请求。

### 4.3 演示工程（可直接打开）

仓库根目录有两份真实运行的 20 MB 档导出报告：

* `demo_cgm_sensor_report.html`（**主演示**）：2D 平面「wired-enzyme」CGM
  传感器 —— 碳电极 + GOx/Os 氧化还原聚合物水凝胶 + P4VP 限扩散膜。`c_G`/`c_O2`
  跨 `EnzymeOsLayer + P4VPMembrane`（扩散系数在 P4VP 相界处下降），还原态介体
  `c_Os_red` 严格限制在 `EnzymeOsLayer` 的 codim-0 子网格，电极覆盖度
  `theta_Os` 位于 codim-1 的 `EnzymeElectrodeInterface`（含表面反应与表面扩散）。
  +40 mV 下只有 Os 通路可被氧化，$\text{O}_2\to\text{H}_2\text{O}_2$ 支路电子
  永久损失。17 帧瞬态（$t_{90}\approx 100$ s）+ 3×4 `D_G_p4vp × c_G_isf` 扫描 +
  3 点 `l_p4vp` 几何扫描。
* `demo_gas_sensor_report.html`：2D 轴对称三区域 MOX 气体传感器
  （Heater + Substrate + SensingFilm），17 帧瞬态 + 3 点膜厚几何扫描 +
  3×4 = 12 点 `D_A × T_amb` 二维扫描 + Pareto 前沿。

静态预览图（CGM 主演示）在 `docs/demo_assets/`：

![BC/子域彩色预览](demo_assets/bc_preview.png)

![瞬态场快照](demo_assets/snapshot_field.png)

![曲线 / KPI / 扫描 / Pareto](demo_assets/snapshot_curves.png)

重新生成（约 2–3 分钟，会清空并重建 `demo_workspace/`，并在 18420 拉起查看器）：

```bash
.toolchain/envs/physim/bin/python scripts/generate_demo.py
# 然后浏览器打开
#   http://127.0.0.1:18420                     实时查看器（demo_workspace）
#   ./demo_cgm_sensor_report.html             离线单文件报告（CGM 主演示）
#   ./demo_gas_sensor_report.html             离线单文件报告（MOX 气体传感器）
```

查看器默认打开 **CGM 的 17 帧瞬态 run**（时间轴可直接播放）；顶栏 `Run`
下拉框可切到 12 点二维扫描与 3 点 P4VP 膜厚几何扫描。

---

## 5. 常见问题与排障

### 5.1 环境变量

| 变量 | 默认 | 说明 / 典型问题 |
| --- | --- | --- |
| `PHYSIM_WORKSPACE_ROOT` | `~/physim_projects` | 工作区根目录。**每个宿主进程的环境都要设**；Agent 侧设了、worker 侧没设会导致"项目找不到"。目录必须存在且可写（服务器会自动 `mkdir -p`，但父目录权限不足会报 `WorkspaceStoreError`）。 |
| `PHYSIM_VIEWER_PORT` | `18420` | 只是"首选端口"。被占用时 `viz_publish` 会退到临时端口并在 `viewer.port` 里返回真实端口，**不要硬编码 URL 的端口**，用返回值。 |
| `PHYSIM_PYTHON` | `.toolchain/envs/physim/bin/python` | 分离式 worker / 查看器守护进程用的解释器。自定义 Python 环境时务必与 MCP Server 用同一个环境，否则 DOLFINx 版本不一致会 `ImportError`。 |
| `PHYSIM_SOLIDCRAFT_CLI` | `.toolchain/bin/solidcraft-cli` | 只影响 `solidcraft_commands` / `.sc` 路径；纯 `gmsh_native` 不依赖它。 |

### 5.2 端口与查看器

```bash
# 谁占着 18420？
ss -ltnp | grep 18420 || lsof -i :18420

# 查看守护进程记录（PID、端口、token、revision）
cat "$PHYSIM_WORKSPACE_ROOT/.runtime/viewer.json"

# 优雅停止（也会被下一次 viz_publish 覆盖）
python - <<'PY'
from pathlib import Path
from physim_mcp.viz.daemon import stop_viewer_daemon
print(stop_viewer_daemon(Path.home() / "physim_projects"))
PY
```

- 页面打不开但 `viz_publish` 成功 → 用返回的 `project_url`（带 `?project=...&run=...`）；
- 页面 "No PhySim projects were found" → `viz_publish` 用的工作区与浏览器守护进程的工作区不一致，
  检查 `viewer.json.workspace_root`；
- 端口被别的程序占了也**不会**失败：守护进程换端口，返回值里是新端口。

### 5.3 后台任务跨会话恢复

`sim_run` / `sim_sweep` 是"提交即返回"，真正的求解在分离式子进程中：

```
<workspace>/.runtime/jobs/<job_id>.json      # PID + 进程启动时间 + 进度 + 日志尾部
<workspace>/<project>/runs/<run_id>/         # plan.json / fields/ / metrics.json / manifest.json
```

- **换一个 MCP 会话、甚至重启宿主**：`sim_status(job_id)` 仍然能读到状态（靠 PID +
  进程启动时间判断存活，防 PID 复用误判）；
- `project_list` / `project_get` 直接读磁盘状态，所以能"接着上次继续"；
- 卡住或跑飞：`sim_cancel(job_id)` 按**进程组**杀掉（含 MPI 子进程）；
- `run_in_progress` 错误码表示当前项目已有未完成的 run，先 `sim_status` 再决定，不要重复提交；
- 想让任务真正长跑（小时级）：确认宿主不会杀掉子进程（DSH/Claude Code/Cursor 都不会，
  因为 worker 用 `setsid` 脱离了会话）。

### 5.4 门禁相关错误码

| `code` | 含义 | 处理 |
| --- | --- | --- |
| `spec_invalid` | 规格结构/量纲有问题 | 看 `issues[]`，`spec_update` 修完再 `spec_validate` |
| `gate_a_required` | 规格或 weak_form 变了 | 重跑 `symbolic_analyze` 并向用户重新申请 Gate A |
| `gate_b_required` | 几何/网格变了或文件摘要缺失 | 重跑 `mesh_generate`、重贴 `bc_preview.png`、重新 Gate B |
| `geometry_sweep_ineligible` | 几何是冻结 `.step` 或没有参数 | 改扫材料/工况，或重新导入 `.sc` / 用 `gmsh_native` |
| `invalid_sweep_envelope` | 网格/边界/采样数不合法或超 `max_points` | 收窄网格或提高 `max_points`（不会启动任何进程） |
| `run_in_progress` | 同一项目已有运行中的任务 | 先 `sim_status` |
| `run_cancelled` / `run_failed` | 任务被取消/失败 | 读 manifest 的 `error` 与 `log.txt`，修模型后重跑 |
| `viewer_unavailable` | 守护进程起不来 | bundle 和 PNG 仍然有效；重试 `viz_publish` 或用 `viz_export_html` |
| `export_budget_exceeded` | 预算太小 | 提高 `max_size_mb`，或先 `viz_export_html(max_size_mb=2)` |
| `project_not_found` | 工作区不一致 | 检查 `PHYSIM_WORKSPACE_ROOT` 与 `project_list` |

### 5.5 部署 / 运行时问题

**（1）`bootstrap_toolchain.sh` 失败**

- `required host command 'bzip2' not found` → `sudo apt install bzip2`；
- 下载超时 → 重跑脚本（幂等）；企业代理请先 `export https_proxy=...`；
- `DOLFINx check failed ... shared-memory error` → `/dev/shm` 太小或不可写。
  WSL 默认 `/dev/shm` 为内存的一半，通常够用；容器里需要
  `--shm-size=1g`，或让 bootstrap 的 shm shim 生效
  （`.toolchain/envs/physim/lib/libphysim_shm.so`）。

**（2）PyVista 截图报错 / 全黑**

- `bootstrap` 最后一步会做离屏渲染自检；失败时先
  `sudo apt install libosmesa6`，再重跑 bootstrap；
- 仍失败可显式指定软件渲染：
  `export VTK_DEFAULT_OPENGL_WINDOW=vtkOSOpenGLRenderWindow`；
- 纯 CPU 环境下 3D 截图会慢（每张 1–3 s），属正常。

**（3）测试有 warning**

CI/本仓库要求 `pytest tests/ -q -W error`（warning 视为失败）。常见来源：
第三方库的 `DeprecationWarning`（用 `filterwarnings` 在 `pyproject.toml` 里精确放行，
不要全局忽略）；自己代码里不要留 `numpy` 标量转 float 的隐式弃用。

**（4）路径与中文**

- 工作区路径**不要**包含空格/中文（WSL 下 Gmsh/PETSc 的路径处理更保守）；
- `.sc` / `.step` 放在 `/mnt/c/...` 没问题（只读一次），但**工作区**放 Linux 侧；
- 从 Windows 粘贴路径时用 `wslpath 'C:\Users\you\sensor.sc'` 转换。

**（5）前端修改后页面没变**

- 只改 `src/physim_mcp/viz/frontend/src/**` → 必须 `pnpm run build`（产物在
  `viz/static/`，浏览器强刷 `Ctrl+Shift+R`）；
- 改的是 `static/` 里的旧哈希文件不会有任何效果（`index.html` 只引用新哈希）；
- 离线报告必须重新 `viz_export_html` 才会带上新前端。

**（6）MCP Server 在宿主里"没有工具"**

- 宿主不会继承 shell 的 conda 环境 → 用绝对路径命令；
- 绝对路径写错时报 `ENOENT`；先手动执行一次该路径确认能启动；
- DSH 里保持 `failOnStartupError: false`，这样服务器挂了只缺工具、不会打断宿主启动；
  排查时看宿主日志里的 MCP 连接错误。

**（7）求解很慢**

- 先用 2D 轴对称/1D 层叠验证物理，再上 3D；
- `mesh_generate` 的 `mesh_size` 增大 2 倍 → 单元数约降 4 倍；
- 瞬态先 `dt = t_end/10` 看趋势，确认后再加密；
- 扫描点数受 `max_points` 限制，优先 `grid_1d` 扫最敏感的那个参数（看
  `sensitivity_ranking`）。

---

## 6. 附录：工具清单、目录结构、演示工程

### 6.1 20 个 MCP 工具

| 阶段 | 工具 |
| --- | --- |
| 项目与规格 | `project_create`、`project_get`、`project_list`、`spec_update`、`spec_validate` |
| 符号与 UFL | `symbolic_analyze`、`weak_form_override`、`symbolic_confirm`（Gate A） |
| CAD 与几何 | `geometry_build`、`geometry_import`、`geometry_inspect` |
| 网格与边界 | `mesh_generate`、`geometry_confirm`（Gate B） |
| 求解 | `sim_run`、`sim_sweep`、`sim_status`、`sim_cancel`、`sim_results` |
| 可视化 | `viz_publish`、`viz_export_html` |

所有工具返回统一信封：`ok`、`project_id`、`revision`、`stage`/`stage_label`、
`hashes{spec_hash, weak_form_hash, geometry_hash, mesh_hash}`、
`gates{a,b}`，失败时附 `code` + `error`（+ 字段级 `issues`）。
**先读 `code` 再决定重试方式**。

### 6.2 工作区目录结构

```text
<PHYSIM_WORKSPACE_ROOT>/
├── .runtime/
│   ├── viewer.json                 # 查看器守护进程 PID / 端口 / token / revision
│   └── jobs/<job_id>.json          # 分离式任务：PID、进度、日志尾部、结果摘要
└── <project_id>/
    ├── project.json                # 规格、阶段、哈希、Gate 批准记录、runs
    ├── symbolic/                   # equations.json, weak_form.py, report.md
    ├── geometry/                   # model.sc, model.step, native_spec.json, PNG
    ├── mesh/                       # domain.msh, submeshes.json, bc_preview.png,
    │                               # interface_callout.png
    ├── runs/<run_id>/              # plan.json, fields/, metrics.json, manifest.json
    └── viz/                        # viz_bundle.json, *.bin, snapshot_*.png, report.html
```

### 6.3 演示工程脚本做了什么

`scripts/generate_demo.py` 是一个**标准 MCP 客户端**，用
`create_mcp_server(workspace_root="<REPO>/demo_workspace")` 驱动完整九阶段，
依次构建 **CGM 主演示** 与 **MOX 气体传感器** 两个工程：

**CGM 主演示（`cgm_p4vp_os_sensor`）**

1. `project_create`（`dimension=2`、`cartesian`）→ `spec_update`（25 个参数、
   3 个子域、4 条外边界、2 个内部界面、2 个 bulk 物种 + 1 个介体 + 1 个表面覆盖度、
   Os/O₂ 竞争动力学 + +40 mV 电子转移）→ `spec_validate` → `symbolic_analyze`
   （`Da=0.96`、`Thiele=0.98`；手工设计数 `Bi_m=1.2e-2`、`γ_O2=2e-3`）→ **Gate A**；
2. `geometry_build`（原生平面：CarbonElectrode 5 µm / EnzymeOsLayer 15 µm /
   P4VPMembrane 25 µm，宽 100 µm）→ `geometry_inspect` → `mesh_generate`
   （1.5 µm，约 5 千单元）→ **Gate B**；
3. 3×4 二维扫描 `D_G_p4vp ∈ {5, 10, 20}×10⁻¹² m²/s` × `c_G_isf ∈ {5, 10, 15, 30} mM`
   （12 点，灵敏度排序 + Pareto `max:I_electrode_40mV` / `min:t_90`）；
4. 3 点几何扫描 `l_p4vp ∈ {15, 25, 35} µm`；
5. **最后**跑 17 帧瞬态（`refinement_check`）：$I=4.5$ nA（100×100 µm 电极）、
   $t_{90}\approx 102$ s、$c_{G,\text{enz}}\approx 1.5$ mM、$c_{G,\text{p4vp}}\approx 4.6$ mM；
6. `stop_viewer_daemon` → `viz_publish(port=18420)` → `viz_export_html(max_size_mb=20.0)`；
7. 复制报告为 `demo_cgm_sensor_report.html`，四张预览图复制到 `docs/demo_assets/`。

**MOX 气体传感器（`mox_gas_sensor_demo`）**

1. `project_create`（`dimension=2`、`axisymmetric`）→ `spec_update`（15 个参数、
   3 个子域、4 条外边界、1 个内部催化界面、Arrhenius Langmuir + 催化消耗、
   4 个观测量）→ `spec_validate` → `symbolic_analyze`（7 个无量纲数）→ **Gate A**；
2. `geometry_build`（原生 r–z：Heater 底圆盘 / Substrate 环 / SensingFilm 顶膜，
   膜厚 `t_film` 为可扫描维度）→ `geometry_inspect` → `mesh_generate` → **Gate B**；
3. 瞬态单次求解（17 帧，开启 `refinement_check`）：$\bar\theta \to 0.48$、
   $t_{90}\approx 2.4$ ms、$\Delta T_{\max}\approx 5.9$ K、守恒误差 ~1e-7；
4. 几何扫描：`t_film ∈ {80, 100, 125} µm`；
5. 二维扫描：`D_A ∈ {0.5, 1, 2}×10⁻⁹ m²/s` × `T_amb ∈ {295, 305, 315, 325} K`，
   12 点，输出灵敏度排序与 Pareto 前沿（`max θ̄` vs `min t_90`）；
6. `viz_export_html(max_size_mb=20.0)` → 复制为仓库根目录
   `demo_gas_sensor_report.html`（查看器仍停留在 CGM 主演示上）。

`demo_workspace/` 已在 `.gitignore` 中忽略（可随时删除重建），
脚本与文档、预览图会提交。

---

_最后更新：随仓库提交一同维护；如发现文档与代码不一致，以
`skills/physim-modeling/SKILL.md` 与 `src/physim_mcp/server/app.py` 为准。_
