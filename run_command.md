# 云服务器准备

克隆与安装步骤见 [README](README.md#在云服务器上运行)。激活自己创建的环境，
配置 `DEEPSEEK_API_KEY` 和 `NEO4J_PASSWORD`，按配置启动 Neo4j 并准备调试 CLI。
RealBench 默认使用仓库内 `RealBench/`，可通过 `--dataset` 指定其他数据目录。
先运行以下检查；生成的报告和实验输出不提交到 Git：

```bash
python scripts/run_rtl_experiments.py list --benchmark realbench
python scripts/check_module_flow_resources.py
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks module:sd_crc_7 --agents zerorepo --rtl-flow module \
  --config configs/zerorepo_config.yaml --dry-run
```

项目介绍、环境配置和完整运行说明见 [README.md](README.md)。

网页 demo 与交互工作台已迁移至独立的 RTL-Studio 仓库。

Studio 的启动方式见其独立仓库文档。
迁移说明见 [docs/rtl-studio-migration.md](docs/rtl-studio-migration.md)。

## 仓库级 RTL 多 Agent 批量实验

```bash
source .zerorepo/bin/activate

aes_cipher_top	AES 加密
aes_inv_cipher_top	AES 解密
cordic	CORDIC 运算
e203_exu_alu	E203 算术逻辑单元
e203_ifu	E203 取指单元
fpu	浮点运算单元
i2c_master_top	I²C 主控制器
mips_16_core_top	MIPS16 处理器核
sdc_controller	SDRAM 控制器
# 列出 rtl_dataset 任务；检查本次组合，不调用模型。
python scripts/run_rtl_experiments.py list
python scripts/run_rtl_experiments.py run \
  --tasks fpu --agents zerorepo \
  --repeats 5 --concurrency-per-task 5 --dry-run

# 正式运行：同一个 Agent 对 fpu 从零独立运行 5 次，5 次同时运行。
python scripts/run_rtl_experiments.py run \
  --tasks fpu --agents zerorepo \
  --repeats 5 --concurrency-per-task 5 \
  --config configs/zerorepo_config.yaml --output-root ./rtl_experiments

# 在另一终端查看；将 <batch_id> 替换成启动时打印的批次 ID。
python scripts/run_rtl_experiments.py watch --batch <batch_id>
python scripts/run_rtl_experiments.py status --batch <batch_id> --json

# 手动重试失败或中断实验，生成 attempt_002，保留旧 attempt。
python scripts/run_rtl_experiments.py retry --batch <batch_id>
python scripts/run_rtl_experiments.py retry --batch <batch_id> --run-ids fpu--zerorepo--003

# 批次断点续跑：保留已结束结果，在原 attempt 中继续未完成项。
python scripts/run_rtl_experiments.py resume --batch <batch_id>
python scripts/run_rtl_experiments.py resume --batch <batch_id> --dry-run
```

`--agents zerorepo` 只选择一个 Agent；需要测试 Codex 或 Claude Code 时，将其替换为 `codex` 或 `claude_code`。`--repeats 5` 创建 5 次独立实验，`--concurrency-per-task 5` 允许这 5 次同时运行。每次使用独立进程、工作目录和运行状态，不共享生成结果。

模型统一读取 YAML 的 `llm`；更换模型配置后运行新批次即可。输出层级为：

```text
rtl_experiments/<model>/<agent>/<batch_id>/<task>/run_001/attempt_001/
```

上面的命令会创建 `fpu/run_001/` 到 `fpu/run_005/` 五个实验目录，每个目录下首次运行均为 `attempt_001/`。

最终 RTL 位于其中的 `workspace/rtl/`，日志位于 `logs/`，独立验证位于 `verification/`。批次汇总位于 `rtl_experiments/_batches/<batch_id>/summary.csv` 和 `summary.json`。

并发数支持 1–5，重复次数为任意正整数。默认仅监测和提示，不自动超时或重试；需要硬时限时加 `--timeout-seconds 10800`。自定义输出根目录后，监控和重试也需传相同的 `--output-root`，或直接传批次目录。CLI 缺失和外部验证参考资源缺失会显示为启动阻塞。详细的工具路径、参考路径及其他 Agent 配置见 [README 的批量实验说明](README.md#多-agent-批量实验)。

`resume` 按原模块顺序继续中断或尚未开始的实验；成功、失败、环境错误等已结束项保持原结果，不创建新 attempt。Codex 续接本 attempt 的原会话，ZeroRepo 在原目录使用检查点；RTL、日志、修复预算与已用执行时间保留。缺少必要会话或检查点时报告阻塞，不悄悄从头生成。模型与实验配置必须保持一致，允许更新凭据。`--dry-run` 只展示续跑计划，不调用模型。旧 ZeroRepo 复制检查点到新 attempt 的模式改为显式 `resume --checkpoint`；该模式显式创建新 attempt，沿用本批次规划版本；不能用它转换旧 Schema。`retry` 则明确从头重做并新建 attempt，默认包含此前失败项。

ZeroRepo 启用 KG 时，启动前会只读检查 Neo4j 连接和认证；临时连接或会话失效最多尝试 3 次，认证和查询错误直接报告。`mode: required` 检查失败会显示启动阻塞，不会自动关闭 KG。数据库密码支持 YAML 中的 `${环境变量名}`，运行时在内存中展开。预检阻塞（`blocked / not_run`）且未启动 Agent 的任务，服务恢复后可用 `resume --batch <批次目录>` 在原 attempt 中启动，保留原顺序、并发和预算；已结束的失败实验仍需显式 `retry`，不会被普通续跑自动重做。

## RealBench 模块级实验

### ZeroRepo 模块规划流程

新批次会在首次模型调用前检查冻结接口与依赖接口。宏头文件直接使用原文件，不由模型生成或修改；内部声明在 Stage3 保存前编译检查，漏写宏反引号等错误仅局部修正 `declarations`，不再到 Stage5 才作为环境问题中断。接口保留条件编译，必要宏头文件放在模块声明之前。原始固定资源错误和 debug 交付错误仍会保留现场并报告工具中断。运行命令、模型强度和预算不变；本次修正应新建批次运行，旧检查点不原地转换。

增加 `--rtl-flow module` 后，仍使用现有 Stage1—Stage6：规格理解、模块内部职责、内部骨架、分块计划、生成和修复；不做仓库划分或多候选架构搜索。Neo4j 写入、检索与 debug 后端继续遵循 YAML。默认 `--rtl-flow repo` 使用同一精简 Schema 进行仓库架构规划；混合运行时该参数只改变 ZeroRepo。

```bash
# 单个模块；先预检，不编译、不调用模型。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_sbox --agents zerorepo --rtl-flow module --repeats 5 \
  --concurrency-per-task 5 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml --dry-run

# AES 逆向任务组，依次执行 5 个模块，各重复 5 次。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_inv_cipher_top --agents zerorepo --rtl-flow module --repeats 5 \
  --concurrency-per-task 5 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml

# 全量三 Agent 预检；去掉 --dry-run 才执行实验。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks all --agents zerorepo codex claude_code --rtl-flow module \
  --repeats 5 --concurrency-per-task 2 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml --dry-run

python scripts/run_rtl_experiments.py watch --batch rtl_experiments/_batches/<batch_id>
python scripts/run_rtl_experiments.py resume --batch rtl_experiments/_batches/<batch_id> --dry-run
python scripts/run_rtl_experiments.py resume --batch rtl_experiments/_batches/<batch_id>

# 只检查全部 60 项资源和接口，不编译、不调用模型。
python scripts/check_module_flow_resources.py

# 实际编译仿真：叶模块、带依赖模块、E203 宏任务及零输出错误注入；不调用模型。
python scripts/validate_module_flow_backend.py
```

`resume/retry` 继承批次流程，不能把旧仓库流程 attempt 切换成模块流程。新模式另建批次，历史结果不改写。模块规划、片段生成修正与功能修复分别记录；首次完整候选的验证是首次生成结果，最终独立复验是修复后结果，最多允许 15 个完整候选修订。模块模式遇到验证环境或必需图谱错误会保存进度并标为 `interrupted / tool_error`，可排除环境问题后续跑；不会自动重做已结束样本。

完整编译跨进程串行；`compile_output.json` 分别记录 `compile_queue_seconds` 和实际执行的 `duration_seconds`，排队时间不计入编译超时。

```bash
source .zerorepo/bin/activate

# 60 个模块；默认数据根目录 RealBench/，可用 --dataset 指定其他路径。
python scripts/run_rtl_experiments.py list --benchmark realbench

# 三种 Agent 的组合预检：不编译，不调用模型。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_sbox sd_crc_7 aes_key_expand_128 \
  --agents zerorepo codex claude_code --repeats 5 \
  --concurrency-per-task 2 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml --dry-run

# 单模块，5 次独立运行。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks sd_crc_7 --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# SDC 整组：按 benchmark_info.py 顺序依次运行全部 14 个模块。
# 每个模块内并发跑 5 次；本模块全部结束（含最终复验）后再运行下一个。
# 可先加 --dry-run 查看展开后的模块顺序，不调用模型。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks sdc_controller_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# AES 正向：4 个模块；逆向：5 个模块。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_cipher_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks aes_inv_cipher_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# E203 CPU：40 个模块；也可只跑 IFU（6 项）或 EXU ALU（8 项）。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks e203_cpu_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks e203_ifu --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks e203_exu_alu --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# 仅测试某个顶层模块自身，不展开子模块。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks module:aes_cipher_top --agents zerorepo --repeats 5 \
  --concurrency-per-task 5 --config configs/zerorepo_config.yaml

# 全部模块，3 种 Agent；全批次并发默认 5，也可显式指定。
python scripts/run_rtl_experiments.py run --benchmark realbench \
  --tasks all --agents zerorepo codex claude_code --repeats 5 \
  --concurrency-per-task 2 --max-active-runs 5 \
  --config configs/zerorepo_config.yaml

# 只校准原版验证环境，不调用模型；结果在输出根目录 _calibrations/realbench/。
python scripts/calibrate_realbench_modules.py --workers 3

python scripts/run_rtl_experiments.py watch --batch <batch_id>
python scripts/run_rtl_experiments.py status --batch <batch_id> --json
# 中断后按原顺序继续，保留已结束的成功/失败结果，不创建新 attempt。
python scripts/run_rtl_experiments.py resume --batch <batch_id> --dry-run
python scripts/run_rtl_experiments.py resume --batch <batch_id>

# 仅在明确需要重做实验时使用，默认重做所有未通过项。
python scripts/run_rtl_experiments.py retry --batch <batch_id>

# check_dir 为每轮 verify 打印的工件目录；查询时间以 VCD ticks 为单位。
python scripts/run_rtl_experiments.py wave --check-dir <check_dir> --mode signals
python scripts/run_rtl_experiments.py wave --check-dir <check_dir> \
  --mode probe --signals tb.CRC_dut tb.CRC_ref --time-range 0 100
python scripts/run_rtl_experiments.py wave --check-dir <check_dir> --mode first-divergence
```

每个任务只生成目标模块与必要的私有 helper，依赖由原验证环境提供。模型配置、ZeroRepo 规划方法与 debug 后端沿用 YAML。实际启动前先校准原版实现；成功结果复用，失败仅阻塞对应任务。校准、每轮仿真和最终独立复验都保留证据，源数据集不会被修改。

模块级实验由框架强制限制为首次提交加 15 次修订，最多接收 16 个 RTL 版本。未修改代码的重复验证复用结果、不消耗次数；回退至先前版本属于一次修订。编译错误、接口错误和功能失败均属于候选验证。达到上限后，Worker 停止 Agent 及子进程，对最后获准版本单独复验；最终复验不额外占用修复次数，也不会接受超额的新代码。最后版本通过仍记为 `completed / pass`，否则执行状态为 `repair_budget_exhausted`，实际功能结果另行记录。

计数、源码快照和验证账本保存在批次目录 `repair_budgets/<run_id>/attempt_*/`，由 Worker 的验证服务维护。Agent 通过本 attempt 的文件队列请求验证，不直接写账本。`status/watch` 显示 `repairs=已用/上限`，JSON/CSV 增加 `repair_rounds_used`、`candidate_submissions`、`max_repair_rounds`、`repair_budget_exhausted` 和 `stop_reason`，不依赖 Agent 自报。ZeroRepo 的原生 debug 预算仍不超过 15，YAML 更小的预算保留；系统级预算保持原设置。

`resume` 默认继续原批次：已结束的成功、失败、环境错误、超时、预算耗尽与阻塞项均保持原结果；仅继续中断项和未开始项，并保持模块顺序、并发配置、原 attempt、RTL、日志与已用预算。Codex 使用原 `CODEX_HOME` 内的明确会话 ID，通过 `codex exec resume` 续接上下文；缺少会话时拒绝悄悄重新生成。ZeroRepo 在原工作目录使用检查点，Claude Code 使用原会话，自定义 Agent 的已开始任务需要配置 `resume_command`。最终复验被中断时只恢复复验，不再调用模型。暂停时间不计入硬时限，暂停前的执行耗时仍保留。

若 Codex 进程在首次会话建立前就被中断，日志、工作文件、候选提交和 token 记录均为空，并确认本地状态库（包括 WAL）中没有 thread，则在原 attempt 中完成首次启动；已有任何生成或会话证据却缺失会话时，仍拒绝重新生成。不会修改已结束结果或清零预算。

`retry` 是显式重做：创建新的独立 attempt，预算重新开始，默认包含此前失败项；不要用它代替批次恢复。旧 ZeroRepo 检查点复制模式改用 `resume --checkpoint`，仍创建新 attempt 并继承模块预算。旧 attempt 已有验证历史却无强制预算账本时，恢复会报错，不会重置次数。策略对新启动的 Worker 生效，不会自动中止或重启现有付费实验。

顶层任务组包括 `sdc_controller_top` / `sdc_controller`（14 项）、`aes_cipher_top`（4 项）、`aes_inv_cipher_top`（5 项）、`e203_cpu_top`（40 项）、`e203_ifu`（6 项）、`e203_exu_alu`（8 项），按 `benchmark_info.py` 的传递依赖展开，只包含该顶层及其依赖的模块任务。外部固定依赖仍由验证器提供；不作为生成任务。顺序采用该文件的模块定义顺序，E203 CPU 展开包含原 `system_info` 漏列的 `e203_cpu`。

设计族整组入口 `sdc`（14 项）、`aes`（6 项）和 `e203_hbirdv2`（40 项）继续可用。前一个模块的所有 Agent 和重复运行结束后，才启动后一个，失败或阻塞也会继续下一模块。`retry/resume` 继承该顺序。组选项可混用，按首次出现去重；混用时整批按展开顺序执行。上述顶层名现在表示整组；仅测试自身用 `module:<模块名>`（所有模块均支持）。其他单模块名及 `all` 沿用原并行调度。

资源检查、校准与 dry-run 应在目标服务器重新执行；本机测量报告不纳入版本控制。

输出路径与系统实验相同，汇总记录 `benchmark=realbench`、`task_level=module`、设计族和首次/最终验证结果。`initial_evaluation_status` 是首次验证结果，`evaluation_status` 是最终 RTL 的独立复验结果；修复后结果不能混作一次生成 pass@k。`retry` 显式创建新 attempt；`resume` 在原 attempt 中继续未完成项，保留已结束结果；均继承批次并发配置。现有不带 `--benchmark` 的系统任务命令保持原义。

## 原 Agent 命令

激活uv环境：
source .zerorepo/bin/activate
bash scripts/run_main.sh

指定单个 RTL spec 文件：
bash scripts/run_main.sh rtl_dataset/aes_cipher_top/aes_cipher_system.md

指定一个文件夹的spec

bash scripts/run_main.sh rtl_dataset/sdc_controller

按阶段停止和继续（启动脚本默认开启恢复）：

```bash
# 规划：Stage4 门控通过后停止
bash scripts/run_main.sh rtl_dataset/sdc_controller --plan

# 生成：完成分块生成与拼装，在统一 debug 前停止
bash scripts/run_main.sh rtl_dataset/sdc_controller --generate

# 继续统一验证和功能 debug
bash scripts/run_main.sh rtl_dataset/sdc_controller

# 批量运行到规划阶段
bash scripts/run_main.sh --plan
```

`--plan` 和 `--generate` 互斥。当前统一版本为 `planning_compact_v1`：Stage4 无模型调用，生成任务只保存块引用和顺序；Stage5 code-only，Stage6 优先确定性拼装。编译和功能问题交给统一验证及 YAML debug 后端，不再额外启动模块语法修复循环。

新版目录用 `--resume` 恢复阶段/片段，保留原 attempt、已结束结果、修复后的 RTL 和累计预算。旧检查点不自动转换；历史 ZeroRepo 批次改用：

```bash
.legacy_runtimes/pre_compact_20261121T114921Z/resume.sh \
  --batch rtl_experiments/_batches/<旧批次ID> --dry-run
```

检查列表后去掉 `--dry-run`。该入口校验冻结文件哈希，读取旧批次原配置，仅从当前配置取得凭据。不得删除旧目录或清空预算来迁移实验。

实际 API usage 见 `workspace/plan/state/request_usage.jsonl`、`plan/metrics.json`；初始/纠错/工具上下文字符计数见 `plan/payload_usage.jsonl`。首次完整候选的验证结果与修复后独立复验结果分开统计。字段审计、离线成本比较和完整恢复说明见 [精简规划](docs/compact-planning.md)。


不传参数时：
按 `rtl_dataset` 目录中的 `.md` 文件名排序顺序依次执行


  model: "deepseek-v4-pro"
  max_tokens: 65536
  temperature: 0.6
  reasoning_effort: "high"
  provider: "openai"
  api_key: "${DEEPSEEK_API_KEY}"
  base_url: "https://api.deepseek.com"

  model: "gpt-6.1-sol"
  max_tokens: 65536
  temperature: 0.6
  reasoning_effort: "high"
  provider: "openai"
  api_key: "${ZEROREPO_API_KEY}"
  base_url: "https://www.inroi.shop/v1"

  model: "gpt-5.6-sol"
  max_tokens: 65536
  temperature: 0.6
  reasoning_effort: "high"
  provider: "openai"
  api_key: "${ZEROREPO_API_KEY}"
  base_url: "https://xtoken.work/v1"
