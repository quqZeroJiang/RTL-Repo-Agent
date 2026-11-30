# 模块级 RTL 实验接入调研

实现状态：RealBench 模块任务已接入；当前可执行命令与配置以 [README](../README.md#realbench-模块级实验) 和 [run_command.md](../run_command.md#realbench-模块级实验) 为准。下文保留接入前调研及候选接口，ChipVerilog 尚未接入。

调研日期：2026-11-18。范围是本机现有 checkout；本次未调用模型、未启动生成实验、未修改实验运行代码或两个源数据集。

结论：继续使用 `scripts/run_rtl_experiments.py` 作为批量实验入口，保留现有 Agent adapter、独立进程、attempt、监控和汇总机制；新增模块任务描述、两类数据集 loader 和统一验证后端。RealBench 的原模块任务较适合先接入；ChipVerilog 的全量任务不能直接假设都有可用仿真与波形。

## 论文评测口径补充

已核对 [论文第 3.4、4.1 节及 Table 3](https://arxiv.org/html/2607.13079)：论文规定 5 个系统目标（`or1200_top`、`mips_16_core_top`、`i2c_master_top`、`fpu_double`、`cordic`）使用仿真，其余 59 个目标使用 Yosys 等价检查。跨模块目标只替换待生成模块，其余子模块保留参考实现。因此，没有独立模块 TB 仍然可以评测 functional correctness。

Table 3 的 `Syn.` 是 5 个独立候选中成功编译的数量；`Func.` 表示至少一个候选通过功能验证。它不是每个模块的仿真正确率，也不是迭代修复结果。

本机脚本和缓存的具体验证路径比论文这条分类更混合，例如 `Result/codex/mips_alu` 中通过样本记录为 `simulation_tb`，而论文将该目标归入等价检查。上文/下文“16 项 TB、12 项自检”统计的是本机资源和脚本识别结果，不是论文宣称的仿真任务数。正式实验应分别声明复现论文的协议还是复现本机脚本的协议。

**接入修复不要求先补齐 64 项仿真 TB**：可以沿用编译、等价检查和原有仿真的反馈驱动 Agent 修复；需要形式反例轨迹时再适配反例导出。只有额外要求所有任务都使用 TB 仿真和 VCD 时，才必须补齐对应环境。缓存中的 `bounded_seq` 结果还应单独标注检查深度和初始化条件，不能等同于无界等价证明。

## 1. 数据位置与任务清点

| 数据集 | 根目录 | 模块任务来源 | 数量 |
| --- | --- | --- | ---: |
| RealBench | `/home/mokita/RealBench` | `benchmark_info.py::benchmark_info` | 60 |
| ChipVerilog（用户提到的 VerilogChip） | `/home/mokita/ChipVerilog` | `Src/**/des/**/description.txt` | 64 |

RealBench 分布：SDC 14、AES 6、E203 40。这里包括 `aes_cipher_top`、`e203_cpu_top` 等层级顶层，但在 **module 模式**下仍然只是替换指定目标模块，其依赖使用验证环境提供的实现。它与当前要求全部 DUT 子模块从零生成的系统级任务不同。

ChipVerilog 分布及本机验证器的静态识别结果：

| 源设计族 | 任务 | 找到 TB | TB 被识别为可自检 | TB 含 `$dumpvars` |
| --- | ---: | ---: | ---: | ---: |
| `double_fpu` | 9 | 3 | 3 | 0 |
| `i2c` | 3 | 1 | 1 | 1 |
| `mips_16` | 11 | 10 | 7 | 0 |
| `or1200_hp` | 38 | 1 | 0 | 0 |
| `verilog_cordic_core` | 3 | 1 | 1 | 0 |
| 合计 | 64 | 16 | 12 | 1 |

“可自检”是 `tools/formal_equivalence.py::tb_is_self_checking()` 按字符串识别的结果，不代表已经逐项运行通过或证明覆盖完整。未找到 TB 的 48 项，以及 4 项仅输出轨迹的 TB，原入口主要使用等价检查；有自检 TB 的任务也可能因 TB 编译失败转入等价检查。

逐任务的 spec、实际 HDL 顶层、TB、默认验证路径见 module-benchmark-inventory.csv（本地生成：`module-benchmark-inventory.csv`）。清单中的 `unresolved_before_preprocessing` 来自原验证器的正则依赖解析：17 个 OR1200 任务有未解析名称，其中可能包含被宏关闭的分支，不能直接当成 17 个实际编译缺依赖任务。

本次源仓库 HEAD：RealBench `d47f017e73838517bcc43e2b02ee6a81e202cbf5`；ChipVerilog `b76b967c3c6a0ce783dc6fa24929aea187afa35f`。本机存在工作区改动及额外文件，因此后续实验应保存实际输入/验证资源的内容指纹，不能只记录 commit。

## 2. RealBench 原模块任务如何执行

主要入口：

- `generate_problem.py --task_level module`：遍历 `benchmark_info`，读取 `<family>/<module>/<module>.md`，生成带 `task`、`problem` 的 JSONL。SDC 还拼入 `sd_defines.md`；E203 拼入 `e203_defines.md` 和 `config.md`。
- `samples/<solution>/<family>.jsonl`：保存 `{"task": "模块名", "code": "RTL文本"}`。原项目约定提交代码文本，未提供与当前批量实验相同的 Agent 生成调度器。
- `run_verify.py::testbench_verification()`：复制该模块的 `verification/` 平铺文件到临时目录，替换 `<module>_top.sv` 为提交文本，然后执行 `make all`。
- `Makefile`：用 Verilator 编译 `*v`，指定 TB 顶层 `tb`，启用 timing、assert、trace、coverage；运行后将 `wave.vcd`、`coverage.dat` 放到 `logs/`。
- TB 同时实例化候选 DUT、`ref_*` 参考模块及 stimulus generator；打印 mismatch 数量、首次失败时间和采样总数。
- `--formal` 是后续可选 JasperGold 流程，不是运行仿真所必需；`run_verify.py` 还负责原始 syntax/function/formal 指标与 pass@k 汇总。

60 项的 Markdown、Makefile、TB、ref、top 文件均存在，所有 TB 都包含波形导出与 mismatch 汇总。但有的 `$dumpvars` 只导出选定端口，不能保证有 DUT 全部内部信号。Markdown 中还有相对路径图片，生成输入快照时要保留引用图片；不同 Agent 是否实际使用图像也应记录。

依赖处理示例：生成 `aes_key_expand_128` 时只提交它本身，验证环境中的 `aes_sbox`、`aes_rcon` 等仍提供给构建。后续任务描述需要把“目标实现”和“固定依赖”明确区分，并给 Agent 足够的依赖接口说明。

原脚本有以下接入障碍：

1. 用相对路径定位模板，且临时目录固定在 `/run/user/<uid>`；不适合直接嵌入目前每个 attempt 独立的工作目录。
2. `TemporaryDirectory` 退出会清除构建日志和波形，不支持持续 debug 证据留存。
3. 只要 stderr 非空就判 syntax/function 失败，没有可靠区分 warning、编译错误与工具错误。
4. 功能判分只收集含 `Hint: Output` 的 mismatch 行。`aes_key_expand_128_testbench.sv` 的失败行实际是 `total has ... mismatches`、`wo_0 has ... mismatches`，可能被漏判为通过。本次用相同解析逻辑复现了该问题。
5. Python 层没有严格要求完整采样/正常终止证据，也没有把 return code 纳入完整判定。原内部并发固定 40，Makefile 又使用 `-j 4`，不能直接叠加到新实验并发上。

建议复用原 TB、stimulus、ref 和编译配置，在新模块验证适配层中保留原始输出，同时增加可靠的结构化判定。记录判定适配版本；如需比较历史分数，可额外导出原解析结果，避免悄悄改变历史口径。

## 3. ChipVerilog 原模块任务如何执行

生成入口 `run_codex_batch_txt.sh`：

1. 遍历 `Src` 下位于 `des` 路径内的 `description.txt`。
2. 为每个任务独立请求模型，默认 5 个样本，保存 `Result/codex/<task>/<task>_tN.v`。
3. 本机该脚本直接调用 Chat Completions API；`codex` 是结果目录标签，**没有调用 Codex CLI Agent**，也没有仿真反馈、工具交互或迭代修复。

任务 ID、目录名和 HDL 顶层并不总相同。例如：

| 任务 ID | HDL 顶层 |
| --- | --- |
| `mips_alu` | `alu` |
| `mips_mips_16_core_top` | `mips_16_core_top` |
| `fpu_addsub_pipeline` | `fpu_addsub` |
| `fpu_mul_pipeline` | `fpu_mul` |

`fpu_double` 描述目录还会映射为任务 `fpu`。新 loader 必须分别保存 `task_id`、`top_module`、`source_spec`、`reference_file`，不能照目录名要求 Agent 声明模块。

验证入口 `tools/formal_equivalence.py`：

1. 将任务映射到 `Des/<family>/<module>`，识别参考顶层、TB、宏头文件和同目录辅助模型。
2. 分别解析候选与参考的依赖，使用 `Des` 内其他模块作为 support；未解析依赖还可能自动生成 RAM/FIFO/零输出等 stub。
3. 使用 Icarus 做候选编译门控。有 TB 则尝试仿真；部分旧 RTL 需要从 `-g2012` 回退到普通 Verilog 模式。
4. 可自检 TB 可给出功能结果；无 TB、仅打印轨迹或 TB 编译失败时进入 Yosys 等价检查。
5. 时序设计先尝试归纳证明，必要时使用有限周期、零初始化的检查；默认 depth 为 16。结果里区分证明类型。
6. 结束时删除 `work/` 与自动生成的 support，现有流程不保证留存 VCD，也未配置 SAT 反例 VCD 导出。

`tools/simulate.py` 是另一个更严格的纯仿真入口：明确传入全部源文件、include、宏和 assets；不自动补 DUT、参考依赖或 stub；需要显式成功匹配规则及检查数，否则返回 inconclusive。它能复用编译运行逻辑，但无法单靠 `--task` 给全部 64 项补齐模块仿真环境。

接入时建议明确两种协议，分别汇总：

- **native 协议**：复现本机原入口选择 TB/等价检查的规则，保留 proof type、depth、stub 列表与全部错误分类；适合与已有本机结果对照。
- **simulation-debug 协议**：使用原有模块 TB；对于没有有效检查的任务，新增固定的模块验证环境。可以使用目标模块原实现作为受信任差分 oracle，但须明确复位、合法输入约束、延迟和参数配置，并通过正常基线与错误注入校准。新增测试不能宣称是原基准已有覆盖。

为了满足“全部模块能仿真 debug 和波形反馈”，最终需要补齐 simulation-debug 协议，不能把等价检查返回 pass 当成已经完成波形仿真。形式反例轨迹也应标明来源，不能混同测试台仿真波形。

## 4. 现有实验框架能复用什么

`scripts/run_rtl_experiments.py` 只是入口；实际实现在 `zerorepo/experiments/`。

| 当前位置 | 可复用部分 | 模块模式需要调整 |
| --- | --- | --- |
| `config.py::discover_tasks` | 任务选择和预检结构 | 当前只识别“一份 md + verify_test/*verify.py”；增加两个原数据集 loader |
| `runner.py` | 批次、独立工作目录、worker、日志、attempt、监控 | 输入与 oracle 分开快照；记录 benchmark、粒度和验证协议；增加全局并发上限 |
| `verification.py` | 独立子进程、verify launcher、验证历史、指纹 | 当前要求 `verify_system(dir)`；增加模块后端与结构化结果，再提供兼容 launcher |
| `adapters.py` | ZeroRepo、Codex、Claude Code、自定义 Agent 的进程启动和模型参数映射 | prompt 目前硬编码系统级多模块生成；改为读取模块边界、固定接口和允许的依赖 |
| `resuming.py` / `cli.py` | retry、监控及 ZeroRepo 续跑机制 | 将模块边界、验证协议和 oracle 指纹加入兼容性校验 |

当前 `--concurrency-per-task` 只是每个 task 的限制，不是全批次限制。60 项乘以 5 就可能有 300 个运行同时启动，叠加每次仿真构建会很重。需要再加 `--max-active-runs` 或同类全局限制，以及构建 worker 配额。

你的 Agent 还有两个相关组件：

- `debug_agent/debug_runner.py::ModuleDebugRunner.run_module()` 已能定位 RealBench 的 `<family>/<module>/verification`，准备模块仿真并进行修复。
- `repo_react/tools.py` 与 `debug_agent/trace_report.py` 已提供 `list_vcd_signals`、`probe_vcd`、`first_divergence` 等基础能力。

但当前 `PlannerRunner` 在 Stage6 后调用的是 `run_module_syntax_gate()`，随后使用 `SystemDebugRunner.run_system()`；没有自动进入上述模块功能仿真。现有 `ModuleDebugRunner` 还会把 ref/support 拼入工作区，因此也不宜直接未经整理就作为三类 Agent 的统一实验边界。

建议继续保留你的规划、片段生成与合并方法，为其增加 **module 任务上下文**：固定目标顶层与端口，明确哪些模块属于外部固定依赖；Stage2—Stage6 不重新生成这些依赖。语法/展开门控也要接入同一份依赖清单，否则现有孤立文件 lint 会误报缺模块。功能 debug 统一调用同一个模块验证后端，三类 Agent 获得一致的外部反馈。

## 5. 建议的接入接口与执行过程

模块任务描述至少包含：

```yaml
benchmark: realbench
task_level: module
task_id: realbench__aes__aes_key_expand_128
family: aes
top_module: aes_key_expand_128
public_inputs:
  spec: spec.md
  headers: []
  dependency_interfaces: dependencies.json
  figures: []
generation_scope:
  target_modules: [aes_key_expand_128]
  external_modules: [aes_sbox, aes_rcon]
verification:
  backend: realbench_module
  protocol: simulation-debug-v1
  # 受信任描述符另存 oracle 文件、宏、assets、采样/完成规则及资源指纹
```

每次实验：

```text
loader -> 任务与验证资源预检/校准 -> 冻结输入和验证协议
       -> Agent 从模块 spec 生成目标 RTL
       -> verify.py 调用模块验证后端
       -> 编译日志 / mismatch / 首次失败时间 / 波形查询反馈
       -> Agent 修改自己的 RTL，继续验证，最多规定轮数
       -> 框架对最终 RTL 独立复验 -> evaluation.json / summary
```

Agent 公开区保存原始 spec、必要宏/依赖接口、图片和固定测试反馈。目标参考实现、固定依赖实现及构建生成的 C++ 等放在验证侧；后端只发布允许查看的日志与波形。不能把整个原任务目录照搬给 Agent，因为其中同时含待生成模块答案。文件权限/执行边界应与启动方式配合；仅在 prompt 里禁止读取不是实际隔离。

参考输出轨迹是允许的测试反馈；参考内部实现及其内部信号不应因全量 dump 自动暴露。可保留 DUT 内部波形与 oracle 外部端口，明确 `dut_scope`、`reference_outputs` 和信号映射。

建议模块验证入口仍接受 RTL 目录；兼容旧入口需要单文件时，在验证侧确定顺序并组装目标及其私有 helper 文件，不包含固定依赖的替代实现。严格检查编译清单，防止目标被 reference 或同名文件替换。

各轮产物建议统一为：

```text
verification/history/check-*/
  result.json             # pass / fail / tool_error / inconclusive
  compile.log
  sim.log
  source_manifest.json    # 目标来源、固定依赖、宏、seed、指纹与命令
  trace_report.json       # mismatch、首次失败、expected/actual、单位及采样事件
  wave.vcd                # 可用时生成；缺失必须明确标记
```

结果应另存 `failure_kind`（compile/function/reference/tool/timeout 等）、实际验证 flow、formal proof type/depth、检查数、协议版本。必须要求明确完成证据与有效检查；进程退出 0、没有错误字符串或 VCD 存在都不单独代表功能通过。RealBench 某些 TB 的仿真结束保护本身打印 `TIMEOUT`，不能对所有任务简单按这个词判失败，要使用该任务的完成与采样规则。

Codex/Claude Code 当前作为外部 CLI 进程运行，不会自动拥有 ZeroRepo 的 Python 波形工具。建议将底层 VCD 查询封装成公共只读 CLI（例如 `wave.py list/probe/first-divergence`）；你的 Agent 继续使用原工具接口，CLI Agent 通过 Bash 调用同一底层实现。时间单位以 VCD timescale 和 TB 采样事件为准，不能统一假定 `$time` 就是周期数或 ps。

## 6. 命令与统计设计

以下是建议新增的参数，**当前尚未实现，不能直接运行**：

```bash
# 保留原系统任务的默认行为；显式选择模块级原数据集。
python scripts/run_rtl_experiments.py list \
  --benchmark realbench --task-level module --dataset-root ../RealBench

python scripts/run_rtl_experiments.py run \
  --benchmark realbench --task-level module --dataset-root ../RealBench \
  --tasks aes_sbox sd_crc_7 --agents zerorepo codex claude_code \
  --repeats 5 --concurrency-per-task 2 --max-active-runs 6 \
  --verification-protocol simulation-debug-v1 --max-repair-rounds 30 \
  --config configs/zerorepo_config.yaml --dry-run

python scripts/run_rtl_experiments.py run \
  --benchmark chipverilog --task-level module --dataset-root ../ChipVerilog \
  --tasks all --agents zerorepo codex claude_code \
  --repeats 5 --concurrency-per-task 2 --max-active-runs 6 \
  --verification-protocol native --config configs/zerorepo_config.yaml
```

建议输出增加 benchmark/粒度命名空间，旧系统批次路径保持兼容；例如模块结果放 `rtl_module_experiments/<benchmark>/<model>/<agent>/<batch>/<task>/run_N/attempt_N/`。同名的 `i2c_master_top` 等不会与系统任务或另一数据集混合。

统一保留模型和预算，但允许各 Agent 现有方法内部步骤不同；记录不被 CLI 支持的模型参数。CC 的 Anthropic 兼容 endpoint 仍需满足当前 adapter 约束，不能假定任意 OpenAI endpoint 都能直接供 CC 使用。

每个独立 repeat 分别记录：首次提交的 syntax/function 结果、修复后最终结果、验证次数、真实修复轮数、token/时间/工具消耗，以及最终独立复验。首次生成检查应在开始修复前固定存档；验证次数不等于修复轮数，当前提示约束也不能替代后端预算强制执行。

原始一次生成的 pass@k 与最多 30 轮修复后的 agent 成功率属于不同实验协议。可以同时统计首次生成 pass@k、修复后成功率和同预算 pass@k，但必须分别命名，不能将修复后的结果当成原论文的一次生成指标。retry 的 attempt 也不是新的独立 sample。

## 7. 本次实际验证及实施顺序

本次只做了正常实现/错误注入的验证环境抽样，没有调用任何 LLM。结果见 module-benchmark-audit.json（本地生成：`module-benchmark-audit.json`），详细临时工件路径在该 JSON 的 `artifact_root`。

| 检查 | 观察 |
| --- | --- |
| RealBench `sd_crc_7` 原 top | `make all` 退出 0；539 次采样，0 mismatch，VCD 存在 |
| RealBench CRC7 注入反馈位错误 | 同样退出 0；539 次采样，401 mismatch，VCD 存在；证明不能只看退出码 |
| ChipVerilog `mips_alu` 原实现 | 原验证器仿真通过，需要普通 Verilog 编译回退 |
| MIPS ALU 将加法改为减法 | `function_fail`，输出具体 expected/actual |
| ChipVerilog `or1200_wbmux` 原实现 | 原验证器等价检查通过，归纳深度 16 |
| ChipVerilog `signed_shifter` 原实现 | `reference_fail`：Yosys 不接受动态 for-loop 上界 |
| `signed_shifter` 错误顶层名 | `compile_fail`，目标顶层不存在 |
| ChipVerilog `or1200_cfgr` 原实现及常量错误候选 | 均为 `equivalence_error`，SAT 无法导入 `$mem_v2`；不是可据此比较的功能结果 |
| RealBench 原 Hint-only 解析复现 | 有明确 mismatch 但缺 `Hint: Output` 前缀时，原逻辑误报 function=1 |

工具位置已确认：Verilator 在 `~/miniconda3/envs/realbench/bin`；Icarus/vvp 和另一套 Yosys 在 `~/miniconda3/envs/chipverilog-ae/bin`。后者不在当前 PATH，现有只检测 Verilator 的预检不足以覆盖 ChipVerilog。应分别配置编译器可执行路径并记录版本。

建议按以下顺序实施：

1. 建立任务 loader、固定生成边界和受信任验证资源描述；对全部目标任务做正常基线校准，保存有效/工具受限状态。自动 stub、预处理依赖与顶层别名要逐项核实。
2. 先打通 RealBench 小任务及一个带依赖任务，统一三类 Agent 的验证与波形入口，再扩展到 60 项；保留你的 Stage1—Stage6 方法并加入模块上下文。
3. 接入 ChipVerilog native 协议以复现现有评测；单独报告 formal 工具限制、bounded 结果和使用 stub 的任务。
4. 逐项补齐 ChipVerilog simulation-debug 协议，先接已有 TB，再处理 print-only 与无 TB 任务。每项做正常实现、明确错误实现和波形反馈校准。
5. 加全局并发、验证轮数预算和首次/最终结果统计，完成小规模三 Agent smoke 后启动全量多 repeat 实验。

全部 124 项、3 个 Agent、各 5 次独立运行，共 1860 次生成实验；这还不包含内部 debug 仿真与最终独立复验。全量运行前应以校准后清单和全局资源上限决定可执行范围，而不是直接 `--tasks all` 沿用现有每任务并发。
