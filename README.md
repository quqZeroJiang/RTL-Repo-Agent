# RPG-ZeroRepo

RPG-ZeroRepo 是一个从规格文档生成代码、并结合工具检查和修复结果的 Agent 项目。当前主要使用 **RTL Spec-to-RTL** 流程：读取 Markdown 硬件规格，规划模块结构和局部任务，生成 Verilog/SystemVerilog，再进行语法检查、系统验证和调试。

仓库也保留了基于 Repository Planning Graph（RPG）的通用软件仓库生成代码。下面的环境和运行说明以当前 `rtl_planner` 主线为主。

网页 demo 和交互工作台已拆分到独立的 RTL-Studio 仓库。本仓库负责 Agent 核心、CLI 和规格数据，运行工件保存在本地；Studio 通过 Python 包依赖调用这里的 Agent。详见 [迁移说明](docs/rtl-studio-migration.md)。

## 项目功能

| 环节 | 主要工作 |
| --- | --- |
| 规格解析 | 从 Markdown 提取设计事实、来源依据和顶层接口 |
| 架构规划 | 建立责任清单，提出并选择模块划分，记录层次和模块间约束 |
| 模块与任务分解 | 检索模块相关规格，生成内部骨架、代码块和局部实现任务 |
| RTL 生成与合并 | 逐块生成代码片段，按共享声明和依赖拼装完整模块 |
| 检查与调试 | 调用语法检查器和配套验证脚本，结合日志、波形、KG 进行定位和修复 |
| 恢复与记录 | 保存阶段工件、输入指纹、候选修改和检查结果，支持经核验的断点恢复 |

```mermaid
flowchart LR
    A[Markdown 规格] --> B[事实与接口]
    B --> C[模块架构]
    C --> D[内部骨架与局部任务]
    D --> E[片段生成与语义合并]
    E --> F[语法与系统验证]
    F --> G[调试与候选验证]
    G --> F
    F --> H[RTL 与运行工件]
```

规划主线包含 Stage1—Stage6。Stage1—Stage4 准备事实、架构、骨架和任务；随后按模块执行 Stage5 片段生成和 Stage6 合并。源码中的阶段完成状态、语法通过状态和功能验证结果需要分别查看。

当前统一规划版本是 **`planning_compact_v1`**。仓库模式保留三候选架构、双轮排名和必要仲裁；模块模式只划分模块内部职责。Stage3 使用固定接口、共享声明及最小 `reads/writes` 功能块，Stage4 在两种模式下都只做程序排序、不调用模型。Stage5 只生成代码片段，Stage6 先确定性拼装，结构集成失败最多请求一次合并，再交给统一验证和 YAML debug 后端。

原始规格和图片各冻结一份；需求使用短来源 ID。模型上下文只包含当前块、相关原文、接口、共享声明和直接依赖，其他内容通过工具读取。已移除逐条行为义务、状态角色覆盖、合同副本、证据逐字绑定及长篇自评。KG、AST、仿真、波形、阶段/片段检查点与修复预算继续保留。

新版必须新建批次。旧检查点不转换、不重新生成；历史批次通过修改前冻结的运行时续跑。字段审计、离线成本口径、恢复命令及验证记录见 [精简规划说明](docs/compact-planning.md)。离线结构缩减不能当成已测得的账单降幅。

## 在云服务器上运行

仓库包含 Agent 源码、`rtl_dataset/`、`rtl_dataset_module/` 和 `RealBench/` 输入资源。
Python 环境、凭据、数据库状态和实验结果不随仓库上传。

```bash
git clone https://github.com/Zpressen/RTL-Repo-Agent.git
cd RTL-Repo-Agent
python3.12 -m venv .venv-rtl
source .venv-rtl/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-rtl.txt
python -m pip install --no-deps -e .
python -m pip check
```

系统需要 C/C++ 编译器、`make`、Verilator 和 Icarus Verilog / `vvp`。
Ubuntu 可用 `sudo apt-get install build-essential python3.12-venv verilator iverilog`，
也可单独安装 HDL 工具链后加入 `PATH`；具体 Python 包名取决于系统版本。
无需复制本机 Conda 或虚拟环境。`requirements-rtl.txt` 记录本机已检查的直接依赖，
传递依赖未完全锁定，本次没有在空环境重新联网安装。

配置模型服务和 Neo4j 密码后启动数据库（使用已有 Neo4j 时跳过启动命令）：

```bash
export DEEPSEEK_API_KEY='填写模型服务密钥'
export NEO4J_PASSWORD='设置自己的数据库密码'
docker compose -f zerorepo/rtl_impl/rtl_kg/docker-compose.dev.yml up -d neo4j
```

密码必须与数据库实际密码一致；已初始化的 Neo4j 数据卷不会因修改环境变量自动重置密码。
主配置继续启用 KG 和 Codex 调试。选择 Codex 或 Claude Code 时，须另外配置相应 CLI；
也可将 `rtl_debug.backend` 设为 `repo_react` 使用 Python 调试后端。

先检查本次安装和输入资源，再启动实验：

```bash
verilator --version
iverilog -V
python scripts/run_rtl_experiments.py list --benchmark realbench
python scripts/check_module_flow_resources.py
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks module:sd_crc_7 --agents zerorepo --rtl-flow module \
  --config configs/zerorepo_config.yaml --dry-run

# dry-run 通过后去掉 --dry-run 即启动实验并调用模型。
# 系统级实验使用现有 rtl_dataset 任务：
python scripts/run_rtl_experiments.py run --tasks aes_cipher_top \
  --agents zerorepo --config configs/zerorepo_config.yaml --dry-run
```

结果默认写入被 Git 忽略的 `rtl_experiments/`，主流水线结果写入 `rtl_outputs/`。
不要提交本机密钥；需要本地 YAML 时使用被忽略的 `configs/*.local.yaml`，通过 `--config` 指定。
更多参数见 [run_command.md](run_command.md)。

## 新建 Python 环境

### 系统工具

以下命令按 Linux / Bash 编写。

| 工具 | 用途 |
| --- | --- |
| Python | 包元数据要求 Python ≥ 3.11；下方环境步骤使用与本机一致的 3.12 系列 |
| `uv` | 创建虚拟环境、安装和检查 Python 依赖 |
| C/C++ 编译工具、`make` | 编译 tree-sitter 语法库，以及构建 HDL 仿真程序 |
| Verilator | RTL 语法检查和部分系统仿真 |
| Icarus Verilog / `vvp` | 按具体测试脚本需要安装 |
| Neo4j | 启用 RTL KG 时使用；仓库提供 Docker Compose 配置 |
| 外部调试 CLI | 选择 `codex` 调试后端时需要；`repo_react` 使用 Python 侧模型工具循环 |

普通 Agent CLI 不需要 Node.js 或网页的 Python 环境。系统验证还依赖对应任务的测试脚本、TB 和参考资源，详见后文。

### 创建环境并安装 RTL 依赖

在仓库根目录创建独立环境，保留已有 `.zerorepo/`：

```bash
uv venv --python 3.12 .venv-rtl

uv pip install --python .venv-rtl/bin/python \
  "openai==2.24.0" "pydantic==2.12.5" "PyYAML==6.0.3" \
  "agentscope==1.0.7" "mcp==1.27.0" \
  "tree-sitter==0.25.2" "tree-sitter-verilog==1.0.3" \
  "neo4j==6.1.0" "vcdvcd==1.0.6" \
  "httpx==0.28.1" "tiktoken==0.12.0" "json-repair==0.59.5" \
  "networkx==3.6.1" "numpy==2.4.2" \
  "sqlalchemy[asyncio]==2.0.48" "python-dotenv==1.2.2" \
  "pytest==9.0.2"

uv pip install --python .venv-rtl/bin/python --no-deps -e .
uv pip check --python .venv-rtl/bin/python
source .venv-rtl/bin/activate
```

上述直接依赖版本取自当前兼容的 Agent 环境，面向 OpenAI 兼容接口的 RTL 主线；传递依赖未全部锁定，这组命令本次未在空环境中重装验证。选择其他模型 provider 时，还需要相应 SDK；运行通用软件生成、向量检索或评测代码时，需要按其模块补充依赖。

`pyproject.toml` 提供 `zerorepo-agent` 的包注册，目前没有声明完整运行依赖，因此仅执行 `pip install -e .` 不会自动配齐环境。

仓库现有依赖文件的范围如下：

| 文件 | 当前用途与注意事项 |
| --- | --- |
| `requirements-rtl.txt` | 当前 RTL CLI 的直接依赖版本，与本机兼容环境一致 |
| `requirements.txt` | 历史完整依赖集合，包含 ML、评测和旧版 LlamaIndex 等依赖 |
| `requirements_fixed.txt` | 另一组历史通用依赖，仍保留部分旧版本约束 |
| `zerorepo/rtl_impl/rtl_kg/requirements.txt` | KG 子项目的历史依赖说明，tree-sitter 约束与当前环境不同 |

这些文件不构成当前 RTL 环境的统一锁文件。不要将它们与上面的版本集合混合安装到已有环境中。

## 模型与运行配置

主配置为 [configs/zerorepo_config.yaml](configs/zerorepo_config.yaml)，密钥和数据库密码分别读取 `DEEPSEEK_API_KEY`、`NEO4J_PASSWORD`，主要字段如下：

| 配置项 | 作用 |
| --- | --- |
| `llm` | 模型 provider、名称、凭据、服务地址和生成参数 |
| `rtl_module_planner.retrieval_limits` | 原文分块大小及按需读取数量限制 |
| `rtl_module_planner.request_policy` | 按检索、生成及具体阶段控制模型请求等待与重试策略 |
| `rtl_kg` | 是否启用 KG、失败策略和 Neo4j 连接 |
| `rtl_debug` | 是否启用调试、调试后端、验证资源根目录和尝试预算 |
| `prop_level` / `impl_level` / `code_generation` | 通用软件生成及旧流程相关配置 |

### 最小配置示例

可以把下面内容保存为 `/tmp/zerorepo-rtl-basic.yaml`，并替换模型名称和服务地址。此配置用于先运行规划、生成与模块语法检查，关闭 KG 和系统级调试。

```yaml
llm:
  provider: openai
  model: "<your-model>"
  base_url: "<your-openai-compatible-base-url>"
  api_key: "${ZEROREPO_API_KEY}"
  max_tokens: 16384
  temperature: 0.6
  stream: true
  stream_include_usage: true

rtl_kg:
  enabled: false

rtl_debug:
  enabled: false
  backend: repo_react
```

```bash
export ZEROREPO_API_KEY="<your-api-key>"
```

`llm` 的字符串字段支持 `${环境变量名}` 展开。模型、服务地址及参数应与实际提供方支持的配置匹配；`--llm-config` 也可以覆盖模型配置，格式由 `LLMConfig.from_source()` 处理。

CLI 不会自动加载 `.env` 文件，环境变量需要在启动进程前导出。现有主配置按文件中的值读取；设置环境变量只会影响引用该变量的配置或相应 provider 的环境变量回退。README 不包含本机真实凭据。

### 配置 RTL KG

使用仓库提供的开发 Compose 配置启动 Neo4j：

```bash
docker compose -f zerorepo/rtl_impl/rtl_kg/docker-compose.dev.yml up -d neo4j
```

然后在实际使用的 YAML 配置中设置：

```yaml
rtl_kg:
  enabled: true
  mode: required
  neo4j:
    uri: "bolt://127.0.0.1:7687"
    user: "neo4j"
    password: "<与 Neo4j 服务一致的密码>"
```

`mode: required` 会在 KG 初始化失败时停止流程；不需要 KG 的任务可显式配置 `enabled: false`。RTL CLI 会在内存中展开 YAML 的 `${环境变量名}`，Neo4j 密码也支持这种写法；批量实验的数据库凭据通过子进程环境注入，保存到磁盘的配置只包含占位符。

规划图谱按阶段批量同步：Stage3、Stage4 的逐模块进度先原子保存到本地，阶段结束后向 Neo4j 提交一次完整投影。同一次运行中，已成功同步且内容未变的投影不再重复提交；同步失败不会标记为成功，后续可以重试。每次启动或恢复运行至少重新同步一次，避免数据库重建后遗漏数据。日志中的节点、边数量表示本次提交规模，不表示新增数量。

RTL 解析器使用 `zerorepo/rtl_impl/rtl_kg/third_party/tree-sitter-verilog/` 中的语法源码。首次调用 `VerilogTreeSitter.get_parser()` 时，如果共享库不存在，会尝试编译到 `zerorepo/rtl_impl/rtl_kg/build/rtl_langs.so`，需要可用的 C 编译器。

| 环境变量 | 用途 |
| --- | --- |
| `RTL_TS_GRAMMAR_DIR` | 指定 tree-sitter Verilog 语法源码目录 |
| `RTL_TS_LANG_SO` | 指定已经编译的语法共享库 |
| `RTL_TS_CACHE_DIR` | 调整语法库构建和缓存目录 |

可单独检查解析器：

```bash
python - <<'PY'
from zerorepo.rtl_impl.rtl_kg.rtl_file_graph_builder import VerilogTreeSitter
tree = VerilogTreeSitter.get_parser().parse(b"module smoke; endmodule")
assert not tree.root_node.has_error
print("Verilog parser OK")
PY
```

更多 KG 操作见 [Neo4j 入库说明](zerorepo/rtl_impl/rtl_kg/README_neo4j_ingest.md)。

### 配置系统验证与调试

完整的系统验证需要匹配当前设计的验证脚本、TB、激励和参考资源。本仓库已包含 `RealBench/`，默认使用仓库内数据；若不存在，则兼容同级目录及 `~/RealBench`。可用 `ZEROREPO_REALBENCH_ROOT` 指定另一数据根目录；显式 `--dataset` 和参考目录配置优先。来源、原始文件校验值和路径适配见 [数据说明](RealBench/VENDORED.md)。

```yaml
rtl_debug:
  enabled: true
  backend: repo_react
  oracle_root: "/path/to/RealBench"
  toolchain_bin: "/path/to/verilator/bin"
  max_trials: 30
  diagnosis_policy: kg_guided
  allow_failure: false
```

系统验证器会结合规格路径中的项目名和顶层模块名查找 `system_task/<项目或顶层>/verify_test/` 下的配套资源。自定义规格要接入相应验证资源，不能仅靠修改 `oracle_root` 就获得功能验证。

可选调试后端为 `repo_react` 和 `codex`。后者需要可用的外部 CLI、所选 profile 和认证配置；其 Agent 侧接入说明见 [Codex RTL Debug MCP](docs/codex_debug_mcp.md)。普通 CLI 不需要安装 RTL Studio。

主配置启用 `rtl_debug.diagnosis_policy: kg_guided`：失败后自动建立可继续的跨模块调查，在状态与验证反馈中提供实例路径和 frontier。Agent 可记录故障假设并关联波形观测；波形默认显示最多 12 行摘要，`detail="full"` 可查询完整结果。重复观测只触发提醒，不限制调用或补丁接受。省略该配置仍为 `free`；离线轨迹回放及两种模式的独立对照入口见上述文档。

Codex 系统 debug 的 `max_trials` 是同一 run 的累计候选预算，上限 30；续跑和进程重启不追加次数。未变化的当前候选重复 evaluate 会复用结果。Codex 自主决定接受或回退，accept 仅表示保留工作版本，允许语法或功能失败的中间候选；没有可靠仿真结果时 mismatch 显示为空。最终通过仍由 verifier 判定。计划、骨架和契约通过工具按需读取，不批量复制给 Codex。旧 RepoReAct 和 custom HDL 工作台规则不受此调整影响。

常用调试环境变量覆盖项：

| 环境变量 | 作用 |
| --- | --- |
| `ZEROREPO_RTL_DEBUG` | 开关调试，例如 `false` |
| `ZEROREPO_RTL_DEBUG_BACKEND` | `repo_react` 或 `codex` |
| `ZEROREPO_RTL_DEBUG_ORACLE_ROOT` | 覆盖验证资源根目录 |
| `ZEROREPO_RTL_DEBUG_TOOLCHAIN_BIN` | 覆盖调试使用的工具链目录 |
| `ZEROREPO_RTL_DEBUG_MAX_TRIALS` | 覆盖调试尝试预算 |
| `ZEROREPO_DIAGNOSIS_POLICY` | `free` 或 `kg_guided`，覆盖调查策略 |

语法门控失败时的模块修复仍可能使用 RepoReAct；系统调试后端的选择不表示所有模型调用都切换为该后端。

## 运行方式

### 多 Agent 批量实验

在 Agent Python 环境中使用新入口，可以按任务、Agent、次数运行完整的 Spec-to-RTL 实验：

```bash
source .zerorepo/bin/activate
python scripts/run_rtl_experiments.py list

# 先检查目录、CLI 和验证依赖；不调用模型，也不创建实验目录。
python scripts/run_rtl_experiments.py run \
  --tasks fpu --agents zerorepo \
  --repeats 5 --concurrency-per-task 5 --dry-run

# 同一个 Agent 对同一个 fpu 任务独立运行 5 次，5 次同时运行。
python scripts/run_rtl_experiments.py run \
  --tasks fpu --agents zerorepo \
  --repeats 5 --concurrency-per-task 5 \
  --config configs/zerorepo_config.yaml --output-root ./rtl_experiments
```

上例仅使用 ZeroRepo，创建独立的 `run_001` 至 `run_005`，分别从同一份规格开始生成和验证，使用各自的进程、工作目录和运行状态。测试其他 Agent 时，将 `--agents zerorepo` 替换为 `--agents codex` 或 `--agents claude_code` 即可。

`--tasks` 使用 `rtl_dataset` 中的目录名，`all` 选择全部任务。`--repeats` 为任意正整数；`--concurrency-per-task` 限制为 1–5，额度由该任务下的所有 Agent 和重复实验共享。默认均为 1。可通过 `--max-active-runs` 设置全批次上限；原系统任务默认不限，RealBench 模块任务默认 5。

#### RealBench 模块级实验

ZeroRepo 可加 `--rtl-flow module`，在原 `PlannerRunner` 中运行模块流程：保留 Stage1 规格与图片理解、Stage2 模块内职责划分、Stage3 内部骨架、Stage4 分块计划以及 Stage5/6 生成与拼装，删除仓库架构搜索及跨模块规划。知识图谱继续按 YAML 写入和查询模块证据、职责、信号、代码与验证结果；固定依赖只提供接口，不生成其实现。默认 `--rtl-flow repo` 使用同一精简结构进行仓库架构规划，Codex/CC adapter 不受此参数影响。

```bash
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_inv_cipher_top --agents zerorepo --rtl-flow module --repeats 5 \
  --concurrency-per-task 5 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml --dry-run
```

去掉 `--dry-run` 才启动实验。流程及版本写入批次、汇总与检查点，`resume/retry` 自动继承；旧批次不能原地切换流程。模块流程使用冻结的接口，支持旧式端口声明、宏配置和组合 ROM；统一模块验证及 YAML debug 后端负责编译与功能修复，不再额外启动一套语法修复循环。首次完整候选结果和最多 15 轮修订后的独立复验分开记录；环境错误保留候选和预算，标为可恢复中断，不驱动模型盲改代码。

模块编译跨进程限制为 1，锁等待不计入编译时限；队列等待时间与实际编译耗时分别保存在编译结果中。全部 60 项的资源与接口检查可运行 `python scripts/check_module_flow_resources.py`，报告在本地保存为 `docs/module-flow-resource-audit.json`（不提交）。完整命令见 [run_command.md](run_command.md#zerorepo-模块规划流程)。

模块接口提取保留条件编译分支。ZeroRepo 在首次模型请求前编译检查冻结接口与固定依赖接口；原始固定资源损坏会保存现场并中断。宏头文件直接复制原文件，作为只读输入提供给 Stage3，必要 include 统一放在模块声明之前。模型生成的内部声明在 Stage3 保存前编译检查，出错只修正 `declarations`，沿用原请求预算；Stage5 不再重复单独检查共享骨架并将此类模型错误标为工具中断。Codex debug 仅容许 `.git`、`.codex`、`.agents` 三个空运行目录，目录内容、符号链接和规格改动仍会阻止交付；交付错误报告为工具中断，不以旧 RTL 的复验失败代替。此修正不改变模型配置、阶段或修复预算，新代码使用新批次运行，历史结果保持原样。

运行结果按机器和工具链而异，生成的本地验证报告不纳入版本控制。可用 `python scripts/validate_module_flow_backend.py` 重跑这三项本地验证；该命令会编译仿真，不调用模型、不修改数据集或历史实验。

加 `--benchmark realbench` 使用原 RealBench 的 60 个模块任务（SDC 14、AES 6、E203 40）。默认读取本仓库内的 `RealBench/`，也可通过 `--dataset /path/to/RealBench` 指定。仅生成指定目标及必要的私有 helper；原验证环境提供固定依赖，不能重新生成这些依赖。ZeroRepo 保留现有 Stage1—Stage6、YAML 模型和 debug 后端，并把模块边界加入规划与续跑指纹。Codex、Claude Code 和自定义 Agent 使用同一个模块验证入口。

```bash
python scripts/run_rtl_experiments.py list --benchmark realbench

# 检查单模块或多模块组合；不编译、不调用模型、不创建实验目录。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_sbox sd_crc_7 aes_key_expand_128 \
  --agents zerorepo codex claude_code --repeats 5 \
  --concurrency-per-task 2 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml --dry-run

# 正式运行一个模块。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks sd_crc_7 --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# 顺序运行 SDC 的全部 14 个模块；同一模块的 5 次运行仍可并发。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks sdc_controller_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# AES/E203 同样支持顶层名，展开为顶层及其依赖的模块任务。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_cipher_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# 全部 60 项，三种 Agent，各重复 5 次；全批次同时运行最多 5 次。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks all --agents zerorepo codex claude_code --repeats 5 \
  --concurrency-per-task 2 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml

# 单独校准全部原版实现；不需要模型配置，也不调用 API。
python scripts/calibrate_realbench_modules.py --workers 3
```

实际批次启动前会先校准所选任务的原版实现；成功记录按原验证资源和工具链指纹复用，失败只阻塞对应任务。校准记录在 `rtl_experiments/_calibrations/realbench/`，独立全量审计在其中的 `audits/<timestamp>/summary.json`。保持原 TB、stimulus、参考实现和 Makefile 编译配置，构建线程数改为 1；若新工具仅因 warning 退出，保留 `compile_native.log` 后用 `-Wno-fatal` 重试，真实编译错误不作此处理。区分编译、功能、超时、工具错误及缺少完整检查证据；采样数须与原版校准一致。校准失败不自动改写原 TB。

校准报告保存在本地输出目录，不纳入版本控制。原 TB 汇总与逐信号统计不一致时，任一明确的 mismatch 均会判失败；结果保留原始统计供审计。

可用顶层任务组如下，均按 `benchmark_info.py` 的传递依赖展开；固定外部依赖不作为生成任务。

| `--tasks` | 模块数 |
| --- | ---: |
| `sdc_controller_top` / `sdc_controller` | 14 |
| `aes_cipher_top` | 4 |
| `aes_inv_cipher_top` | 5 |
| `e203_cpu_top` | 40 |
| `e203_ifu` | 6 |
| `e203_exu_alu` | 8 |

这些顶层名现在表示整组；仅测试自身用 `module:<模块名>`，例如 `module:aes_cipher_top`。设计族入口 `sdc`（14 项）、`aes`（6 项）、`e203_hbirdv2`（40 项）继续可用。任务组遵循原模块定义顺序；当前模块的所有 Agent、重复实验及最终复验结束后再开始下一个，失败或阻塞后继续下一模块。`--dry-run` 显示展开顺序，`retry/resume` 继承顺序。组间共享模块按首次出现去重；其他单模块名和 `all` 的原有并行调度保持不变。E203 CPU 展开包含原 `system_info` 漏列的 `e203_cpu`。

公开输入包括原规格、现存引用图片、宏头文件及依赖接口声明，不包含目标或依赖实现。原验证资源单独快照并校验指纹。每轮 `verification/history/check-*` 保留 `compile.log`、`sim.log`、`result.json`、`trace_report.json`、`source_manifest.json` 和可用的 `wave.vcd`；最终结果来自框架对最终 RTL 快照的独立复验。`initial_evaluation_status` 记录第一次验证结果，`evaluation_status` 为最终复验结果；验证调用数、Agent 自报修复轮数分开记录，不能将修复后的成功率视为一次生成 pass@k。

模块实验由框架强制执行 15 次修订上限：首次提交不计修复，因此最多接收 16 个 RTL 版本。按冻结源码指纹识别提交，未修改的重复验证复用结果；回退至以前版本也消耗一次修订。验证服务在编译前锁定预算，并冻结获准源码；达到上限后 Worker 停止 Agent 及子进程，最后对获准版本独立复验，不接收超额修改。最后版本通过仍记为 `completed / pass`；失败则记执行状态 `repair_budget_exhausted`，功能评测结果独立记录。

账本及候选源码保存在批次的 `repair_budgets/<run_id>/attempt_*/`。Agent 通过本 attempt 内的文件队列请求验证，受信 Worker 维护账本，避免沙箱写权限问题。监控显示 `repairs=已用/上限`，JSON/CSV 记录 `repair_rounds_used`、`candidate_submissions`、`max_repair_rounds`、`repair_budget_exhausted`、`stop_reason`。`resume` 保留原 attempt 和已用预算，不重跑已结束项；`retry` 是显式创建新独立 attempt，重新计数。旧 attempt 有验证历史但无强制预算账本时，恢复会报错，不会重置次数。系统级预算不变，当前已经运行的 Worker 不热更新，代码不会自动重启现有实验。

查询本轮波形的只读入口（`--check-dir` 使用验证打印的工件目录）：

```bash
python scripts/run_rtl_experiments.py wave --check-dir <check_dir> --mode signals
python scripts/run_rtl_experiments.py wave --check-dir <check_dir> \
  --mode probe --signals tb.CRC_dut tb.CRC_ref --time-range 0 100
python scripts/run_rtl_experiments.py wave --check-dir <check_dir> --mode first-divergence
```

查询时间为 VCD ticks，输出附带 timescale；TB 日志中的 `$time` 保留原单位。未导出的内部信号或缺失波形会明确返回诊断，不会推断为通过。`status/watch/retry/resume` 与系统实验使用相同命令，不需要再次指定 benchmark；retry/resume 继承全局并发，校验输入与 oracle 指纹。resume 继续原 attempt，retry 保留旧 attempt 后显式创建新 attempt。输出层级仍为模型 / Agent / 批次 / 任务 / 次数 / attempt，汇总另带 benchmark、任务粒度和设计族。

#### 批次目录与通用配置

工作目录和产物默认存放到新的目录，层级为 **模型 / Agent / 批次 / 任务 / 实验次数 / 尝试次数**：

```text
rtl_experiments/
├── deepseek-flash/
│   ├── zerorepo/<batch_id>/fpu/run_001/attempt_001/
│   ├── codex/<batch_id>/fpu/run_001/attempt_001/
│   └── claude_code/<batch_id>/fpu/run_001/attempt_001/
└── _batches/<batch_id>/
    ├── manifest.json
    ├── events.jsonl
    ├── summary.json
    └── summary.csv
```

每个 attempt 包含 `input/` 输入快照、`workspace/` 工作目录、`logs/` 日志、`verification/` 验证记录、`runtime/` CLI 配置，以及 `prompt.txt`、`process.md`、`experiment.json`。最终 RTL 统一位于 `workspace/rtl/`；ZeroRepo 原有工件仍在 workspace 内的 `plan/`、`generate/`、`debug/` 下，运行结束后从 `generate/rtl/` 发布最终 RTL。每次实验拥有独立 CLI 状态和 KG 分区。

三个 Agent 均读取指定 YAML 的 `llm`。切换模型时更换 YAML 或修改其中的 `llm.model`，再启动新批次，会自动归入对应模型目录。Codex 要求 Responses 兼容接口；Claude Code 要求 Anthropic 兼容接口。DeepSeek 地址会自动适配；其他双协议服务可通过 `experiments.agents.claude_code.base_url` 指定 Anthropic 地址，但不会更改共享模型。无法映射的生成参数记录在 `experiment.json`，不会宣称不同 CLI 的全部采样参数相同。凭据经环境变量传递，持久化配置与日志脱敏，不修改全局 CLI 配置。

启动前会检查所选 CLI、Verilator 和验证参考资源；ZeroRepo 启用 KG 时，还会只读检查 Neo4j 连通性与认证。探针查询限时 30 秒，以容纳数据库冷启动；事务超时会单独提示数据库就绪或资源负载问题。必需依赖不可用的组合标为 `blocked`，其他组合继续运行，不会自动关闭 KG。选用 Claude Code 时需确保服务器的 PATH 中存在 `claude`。旧脚本的参考路径失效时，会尝试在 `experiments.reference_root`、`rtl_debug.oracle_root` 或默认的仓库内 `RealBench/`（兼容外部目录）下按相同布局重定位；仅在全部必需文件齐备时采用。也可按任务指定参考目录。在原 YAML 中增加：

```yaml
experiments:
  # python: /absolute/path/to/python
  # toolchain_bin: /path/to/verilator/bin  # 默认从 PATH 查找
  agents:
    claude_code:
      binary: /absolute/path/to/claude
      # base_url: https://your-gateway.example/anthropic
  tasks:
    e203_ifu:
      reference_dir: /absolute/path/to/e203_ifu/verification
```

按任务需要配置 `reference_dir`；脚本不会复制 Golden RTL 到 Agent 输入。Codex / Claude Code 使用统一任务提示词，要求纯 Verilog、模块化实现、系统级最多 30 轮 / 模块级最多 15 轮修复及 `process.md` 过程记录。系统级修复轮数仍为提示词约束；模块级由框架强制限制。验证调用次数、框架修订计数与 Agent 自报轮数分别记录。目录读取范围通过独立工作目录和提示词约束，不提供操作系统级读取隔离。

在另一个终端监控，`<batch_id>` 替换成启动时打印的 ID；使用自定义输出根目录时，相应命令加同一个 `--output-root`，也可以直接传 `_batches` 下的批次目录：

```bash
python scripts/run_rtl_experiments.py watch --batch <batch_id>
python scripts/run_rtl_experiments.py status --batch <batch_id> --json

# 新建 attempt，保留旧目录；默认重试所有失败、中断、取消或阻塞的实验。
python scripts/run_rtl_experiments.py retry --batch <batch_id>
python scripts/run_rtl_experiments.py retry --batch <batch_id> --run-ids fpu--codex--003

# 按顺序继续原批次；成功、失败和环境错误等已结束结果均保留，不重新抽样。
python scripts/run_rtl_experiments.py resume --batch <batch_id>
python scripts/run_rtl_experiments.py resume --batch <batch_id> --dry-run

# 旧 ZeroRepo 检查点复制模式，仅在明确需要新 attempt 时使用。
python scripts/run_rtl_experiments.py resume --checkpoint --batch <batch_id>
```

每 5 秒检查状态，中断或异常退出时显示模型、Agent、任务、次数和日志位置，并写入 `events.jsonl`。默认 30 分钟无日志、事件或 RTL 更新时仅提示疑似停滞。可设置 `--stall-seconds`；整次实验默认没有硬时限，可通过 `--timeout-seconds` 显式设置。Agent 内部的请求、工具和调试预算仍按各自配置执行。Ctrl+C 停止调度并清理子进程，不自动重试。若调度器被强制杀死，已启动的独立 worker 可继续运行，`watch` 会报告调度器失联并刷新汇总。

执行状态和评测状态分别保存；CLI 退出码 0 不表示 RTL 正确，最终依据原始验证资源的独立复验。启动失败且未产生 RTL 时标为 `evaluation_status: not_run`，不会计为功能验证失败；终端和汇总会包含日志中的具体错误原因。`retry` 使用本批次输入快照并重新读取原 YAML，允许更换密钥；模型或其他配置变化须新建批次。正在运行的批次不能同时重试。

`resume` 默认是批次继续：只重新调度中断或未开始的任务，保持原模块顺序、attempt、工作目录、修复预算和累计执行耗时；已结束的成功、失败、环境错误、超时、预算耗尽和阻塞项均保留原结果。Codex 使用原 `CODEX_HOME` 中的明确 session ID，通过 `codex exec resume <SESSION_ID>` 继续原上下文；缺少会话时直接报错，不退回从零生成。ZeroRepo 在原目录使用 `--resume` 检查点；Claude Code 使用原 session；自定义 Agent 已开始的任务需要显式 `resume_command`。若中断发生在最终复验阶段，只补完复验。日志追加保存，token 用量以会话累计值记录，修复次数不重置，暂停时间不消耗硬时限。模型与实验配置必须不变，仅允许更新凭据。`--dry-run` 显示未完成项，不调用模型。

若 Codex 仅启动了进程就被中断，尚无会话、日志输出、工作文件、候选提交或 token 用量，且本地状态库（含 WAL）中没有任何 thread，恢复会在原 attempt 中完成首次启动。这属于尚未开始生成的任务；已有生成或会话证据却丢失会话时仍拒绝从头生成。该判定只读取原记录，数据库检查在临时副本上执行。

`resume --checkpoint` 保留旧 ZeroRepo 检查点复制模式：复制 workspace 到新 attempt，保留原 attempt，继承模块修复账本，允许调整请求等待策略和凭据，累计预算继续保留。模型参数、规格与规划设置改变须新建批次。该显式模式与常规批次继续分开统计。`retry` 则从头重做被选中的未通过实验，创建新 attempt 并重新计算修复预算。

添加其他 Agent 可在 YAML 注册参数数组形式的命令，无需 shell 拼接：

```yaml
experiments:
  agents:
    another_agent:
      command: ["/path/to/cli", "--model", "{model}", "--directory", "{workspace}"]
      env:
        MODEL_API_KEY: "{api_key}"
      prompt_stdin: true
      version_args: ["--version"]
```

命令占位符包括 `{python}`、`{model}`、`{base_url}`、`{workspace}`、`{rtl_dir}`、`{input_dir}`、`{spec}`、`{prompt_file}`、`{process_file}`、`{verify_script}`；字面花括号写成 `{{` / `}}`。`{api_key}` 只能用于环境变量。所有自定义 Agent 也会收到 `RTL_EXPERIMENT_MODEL`、`RTL_EXPERIMENT_BASE_URL`、`RTL_EXPERIMENT_API_KEY`，应将最终 RTL 写入 `{rtl_dir}`。内置 CLI 路径使用 `binary` 配置。

### 使用现有启动脚本

在仓库根目录、已激活的 Python 环境中执行：

```bash
# 单个规格文件
bash scripts/run_main.sh rtl_dataset/aes_cipher_hard/aes_cipher_system_hard.md

# 将一个目录中的规格作为一个规划任务输入
bash scripts/run_main.sh rtl_dataset/sdc

# 不传参数，按文件名排序处理 rtl_dataset 顶层的 .md 文件
bash scripts/run_main.sh
```

脚本默认选择 `RTL_PIPELINE_MODE=planner`，并附带 `--resume`。不传参数时不会递归枚举所有子目录中的案例；如果要运行某个子目录，请显式传入目录或文件路径。

### 按阶段停止与继续

`--plan`、`--generate` 表示累计执行到指定边界；前置阶段仍按现有规则校验和复用。两者互斥，仅适用于 `rtl_planner`，可放在规格参数之前或之后。

```bash
# Stage1—Stage4：规划门控通过后停止，不生成代码
bash scripts/run_main.sh rtl_dataset/sdc --plan

# 继续逐模块生成、合并、语法检查与有限次数修复，系统 debug 前停止
bash scripts/run_main.sh rtl_dataset/sdc --generate

# 继续统一验证及功能 debug
bash scripts/run_main.sh rtl_dataset/sdc

# 批量案例同样支持断点
bash scripts/run_main.sh --plan
```

分块生成与拼装完成不等于仿真通过。`--generate` 在统一验证/debug 前停止；完整流程中的编译错误和功能 mismatch 由配置的 debug 后端处理。功能结果查看 `generate/metadata/stage6_merge.json` 的 `system_debug` 和实验框架的最终独立复验结果。

后续运行原命令会重新检查模块，给未通过模块新一轮现有修复预算，然后进入系统 debug。来源及内容指纹完全匹配的已有模块可以直接进入修复，无需重新合并；修改规格、规划、合同或代码仍会触发现有缓存失效规则。`--generate` 不启动系统 debug，也不会将历史系统 debug 结果显示为本次结果。

脚本固定使用 `configs/zerorepo_config.yaml`。使用其他配置或进一步控制参数时，直接运行 `main.py`。

### 直接调用 CLI

使用上文的最小配置：

```bash
python main.py \
  --config /tmp/zerorepo-rtl-basic.yaml \
  --checkpoint rtl_outputs/aes_cipher_system_hard/plan/state/kg \
  --repo rtl_outputs/aes_cipher_system_hard \
  --phase rtl_planner \
  --rtl-spec rtl_dataset/aes_cipher_hard/aes_cipher_system_hard.md \
  --resume
```

本命令会进行真实模型调用。查看参数帮助使用 `python main.py --help`。

当前 RTL 分支实际将各案例工件写入**当前工作目录**下的 `rtl_outputs/<规格名或目录名>/`，因此建议始终从仓库根目录启动。`--repo` 和 `--checkpoint` 是 CLI 必填参数，但不能据此假定它们会覆盖 RTL 分支内部的案例输出目录。

`--resume` 会核验已有输入和工件后复用阶段结果，不表示已有文件一律跳过。需要重新构建时可使用 `--force-rebuild`，并事先保留需要的运行工件。

直接调用 CLI 时，在上面的 `--phase rtl_planner` 命令末尾添加 `--plan` 或 `--generate` 即可选择停止位置；分阶段续跑时仍需带上 `--resume`。不加断点参数执行完整流程，`--force-rebuild` 优先于 `--resume`。

**当前 `--dry-run` 的提前返回位于通用软件生成分支；RTL 分支会先执行，因此不能将 `--phase rtl_planner --dry-run` 当作不调用模型的预检命令。**

### 其他保留入口

`main.py` 还提供 `all`、`design`、`implementation`、`rtl`、`rtl_phase1`、`rtl_phase2` 等阶段入口。它们对应通用软件生成或旧 RTL 流程，依赖范围和行为与 `rtl_planner` 不同；上面的轻量 RTL 环境说明不构成这些路径的完整运行保证。

## 输出与恢复

当前版本的主要文件：

```text
<case>/
├── plan/sources/                    # 原文、图片与唯一定位索引
├── plan/stage1/requirements.json
├── plan/stage2/architecture.json
├── plan/stage3/modules/<module>/    # skeleton.json、signal_index.json
├── plan/stage4/modules/<module>/tasks.json  # 只有块引用和顺序
├── plan/state/execution/            # 请求、候选与累计预算
├── plan/state/planning_version.json
├── plan/state/request_usage.jsonl   # 实际 API usage
├── plan/payload_usage.jsonl         # 初始/纠错输入输出字符计数
├── plan/metrics.json
├── generate/fragments/<module>/     # 分块代码与恢复状态
├── generate/rtl/                    # 当前 RTL，包含接受的修复
├── generate/metadata/static/        # 实际 AST
├── generate/metadata/stage6_merge.json
├── generate/state/assembled/        # 已转交验证/debug 的标记
└── debug/                          # 统一验证、波形与 debug 会话
```

`PlannerRunner.run(task, end_stage="stage4")` 停在规划之后；`end_stage="stage6", run_system_debug=False` 生成完整 RTL 后停止。继续使用 `resume=True`；恢复不会把修复后的 RTL 覆盖成旧片段。模型、原始输入、流程或规划实现指纹不兼容时拒绝复用，不清空已耗预算。超时、编译环境或必需 KG 故障与功能失败分别记录。

新版实验仍使用 `resume --batch ...` 和 `watch --batch ...`，汇总包含 `planning_version`。历史 ZeroRepo 批次须使用冻结入口：

```bash
.legacy_runtimes/pre_compact_20261121T114921Z/resume.sh \
  --batch rtl_experiments/_batches/<旧批次ID> --dry-run
```

检查续跑列表后，去掉 `--dry-run` 才恢复。入口使用旧批次的原配置与旧代码；凭据从当前配置读取，不存入快照。详细规则见 [恢复说明](docs/compact-planning.md#历史批次续跑)。

## 代码目录

| 路径 | 内容 |
| --- | --- |
| `main.py`、`scripts/run_main.sh` | CLI 和常用启动脚本 |
| `configs/` | 模型、规划、KG、调试和通用流程配置 |
| `rtl_dataset/` | Markdown 规格及部分配套测试 |
| `rtl_outputs/` | 各案例的原始运行输出 |
| `zerorepo/rtl_impl/module_planner/` | Stage1—Stage6 编排、精简 agents/schemas、工具与检查点 |
| `zerorepo/rtl_impl/retrieval_agent/` | 模块、代码块和合并阶段的规格检索 |
| `zerorepo/rtl_impl/kg_agent/`、`rtl_kg/` | 规划语义图、RTL 结构解析和 Neo4j 集成 |
| `zerorepo/rtl_impl/debug_agent/`、`repo_react/`、`codex_debug/` | 检查、仿真适配和调试后端 |
| `zerorepo/rtl_impl/rtl_memory/` | 调试经验、版本和使用记录 |
| `zerorepo/rpg_gen/`、`rpg_encoder/`、`code_gen/` | 通用 RPG 与代码生成组件 |
| `tests/` | Agent 单元和回归测试；网页测试已迁至 Studio |
| `docs/` | 系统说明、设计报告和迁移记录 |
| `langfuse_local/` | 单独的本地观测示例，说明见其 README |

## 开发检查

已激活 Agent 环境后，可先检查导入和 CLI：

```bash
python main.py --help
python -c 'from zerorepo.rtl_impl.module_planner import PlannerRunner; print("Planner import OK")'
uv pip check --python "$(command -v python)"
```

一组无需提交真实模型任务的回归测试：

```bash
python -m pytest \
  tests/test_runtime_integration.py \
  tests/test_planner_json_escapes.py \
  tests/test_llm_streaming.py \
  tests/test_codex_debug_resume.py \
  tests/test_codex_debug_mcp.py \
  tests/test_codex_memory_adapter.py -q
```

这组测试使用受控输入或模型替身，不代替真实模型、Neo4j 和 HDL 系统验证。精简流程测试位于 `tests/test_compact_planning.py`；旧协议测试存于 `tests/legacy_planning/`，仅配合冻结旧版运行。

## 常见问题

| 现象 | 检查方向 |
| --- | --- |
| 缺少 `agentscope`、`neo4j` 等模块 | 确认激活的解释器，以及是否只注册了 editable 包而没有安装运行依赖 |
| tree-sitter API 或语言库加载错误 | 核对实际版本、语法源码和共享库；不要混装历史 requirements 中的 tree-sitter 约束 |
| KG 初始化即退出 | 当前是否为 `mode: required`；核对 Neo4j 服务、地址、密码和解析器 |
| 找不到 Verilator | 核对 `PATH`；模块语法检查也需要工具可被直接找到 |
| 找不到系统验证器或参考资源 | 核对 RealBench 路径、规格所属项目和顶层模块对应的验证目录 |
| 模型认证或参数错误 | 核对实际生效的 `llm` 配置、环境变量引用和提供方参数要求 |
| 没有处理期望的案例 | 无参数运行只遍历 `rtl_dataset` 顶层 Markdown；显式指定目标文件或目录 |
| 找不到 `zerorepo.rtl_web` | 网页模块已迁至 RTL Studio；本仓库普通 Agent CLI 不依赖网页模块 |

## 相关文档

- [常用命令](run_command.md)
- [RTL Agent 系统说明](docs/rtl_agent_system_description.md)
- [Planner 局部修复](docs/planner_local_repair.md)
- [RepoReAct 设计说明](docs/reporeact-design-report.md)
- [Codex 调试集成](docs/codex_debug_mcp.md)
- [RTL Studio 迁移说明](docs/rtl-studio-migration.md)
- [MIT License](LICENSE)
