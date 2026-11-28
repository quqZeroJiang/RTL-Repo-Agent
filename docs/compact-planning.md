# planning_compact_v1

仓库级与模块级共用现有 `PlannerRunner` 和阶段 Agent。没有另建 Runner，也没有保留可切换的 strict/旧合同流程。新版必须新建批次；旧检查点不转换、不重新抽样。

## 阶段与核心约束

| 阶段 | 模型输出 | 程序维护 |
| --- | --- | --- |
| Stage1 | 简短需求、来源 ID；仓库规格可报告明确顶层名 | R 编号、原文/图片唯一副本、位置索引、哈希 |
| Stage2 repo | 三个架构候选、两轮排名，必要时仲裁 | 候选 ID、层次有效性、子模块优先顺序 |
| Stage2 module | 内部职责及需求引用 | 冻结目标、固定依赖边界 |
| Stage3 | 共享声明与最小功能块；无冻结接口时生成模块头 | 冻结接口直接使用、声明/驱动索引、子模块接口登记 |
| Stage4 | **不调用模型** | 依赖排序，仅保存 `module/block_ids` |
| Stage5 | 仅 `code` | 块级检查点、实际 AST、当前块与直接依赖上下文 |
| Stage6 | 拼装成功不调用模型；结构集成失败最多一次合并请求 | 确定性拼装、统一验证与配置的 debug 后端 |

块字段为 `id/kind/goal/reads/writes/depends_on/requirement_refs/clock_events`。只有真正的时序块要求时钟事件。常量、ROM、组合查表不要求时钟或“提交块”。私有临时量无需预先穷举。AST 负责共享读写边界、驱动与时钟检查；编译、仿真、波形负责实际功能验证。

格式与结构问题按实体修正，例如只替换 `blocks[2]`。请求携带该实体、有关需求原文、固定接口和直接依赖，其他正确实体保留。多余说明字段丢弃，不因此重新生成项目。模型可以通过 `read_spec`、`read_context`、`read_header`、`query_rtl_kg` 按需读取原文、片段、公开宏头和分区图谱。

Stage5 的首次生成和片段纠错统一返回 `{"code":"..."}`；纠错只附当前片段和局部错误，不切换到规划实体的 `replacements` 协议。共享 `localparam` 必须在骨架中包含值，不能留空后再由片段重复声明；私有 ROM 查表函数及表内容由同一实现块生成。

模块模式中，原宏头文件直接复制并只读提供给 Stage3，不能让模型重建宏或生成一套替代参数。冻结接口和依赖接口的检查在首次模型调用前完成；模型生成的声明则在 Stage3 接受前编译检查。声明编译错误返回 `declarations` 的局部替换，保留正确功能块和固定接口，计入原节点的累计请求预算。Stage5 不再设置独立的共享骨架编译中断。Stage1 仅携带模块边界摘要，完整接口由原文和 Stage3 的固定接口输入提供，不在需求提取时复制整套依赖接口。

## 模块流程的保留与精简范围

核心保留规格理解、内部功能划分、共享骨架、按依赖分块生成、知识图谱与工具调用、原 TB 与波形反馈、最多 15 次修订、检查点恢复和最终独立复验。模块任务的外部边界固定，仓库架构搜索没有作用。

| 项目 | 当前实现与处理方向 |
| --- | --- |
| 顶层发现、多候选架构、两轮排名与仲裁 | 模块模式已有冻结顶层，不执行这些仓库规划请求。 |
| 父子模块层次与跨模块生成顺序 | 模块模式只有一个生成目标；固定依赖只使用其接口，不纳入生成任务。 |
| Stage2 内部职责与 Stage3 功能块描述 | 两者存在重复，后续可合并为一次模块内部规划请求；功能划分本身必须保留。目前仍保持两阶段，未改变核心方法。 |
| Stage4 独立模型规划 | 已取消，由程序对功能块依赖排序；保留任务索引用于分块恢复。 |
| 接口、宏和依赖的重复上下文 | Stage1 改用边界摘要；Stage3 使用冻结接口与原宏文件；片段继续只取相关需求与直接依赖。 |
| Stage3 接受后在 Stage5 再单独检查共享骨架 | 已合并到 Stage3 的声明局部纠错，避免把模型错误转为环境中断。 |
| Stage6 模型合并 | 正常拼装没有模型调用；现有最多一次异常合并仍保留。模块模式后续可把异常统一交给 TB/debug，避免两处模型修复。 |
| 图谱更新 | 规划和片段已使用 delta；生成后的代码图谱仍存在全分区刷新，可进一步缩小到目标模块，但本次不改数据库同步机制。 |
| 分块读写、驱动、时钟与最终验证 | 属于核心正确性约束，不能为了少中断直接跳过；应在责任所属阶段局部纠错。 |

Stage5 默认只带当前块的需求与来源 ID，不重复附整段规格；`read_spec` 仍可读取冻结原文，图片继续按需求引用提供。当前配置保持全流程 `reasoning_effort: high`，Stage5 推理与首次正文等待各为 600 秒、单请求总时限为 900 秒，正文流空闲时限仍为 120 秒；没有自动重启无正文的推理请求。新配置用于新批次，历史批次的冻结配置不会被自动覆盖。

KG 直接写入需求、模块、功能块、信号及依赖，固定依赖只存接口。按阶段/模块同步整图，片段只增量更新代码指纹与实际 AST 读写，保留 required/optional、查询隔离和 YAML debug 配置。必需 KG/验证环境异常保留候选，报告可恢复的基础设施中断。

RealBench 继续使用原 TB、固定依赖、宏配置、跨进程单编译锁、波形工具、首次候选加最多 15 个 RTL 修订版本，以及最终独立复验。首次验证通过率与修复后通过率分开统计。阶段/片段恢复不覆盖 debug 已修订的 RTL；已结束结果和累计预算保持原样。

## 产物与成本口径

- `plan/sources/index.json`：位置/指纹；原始 Markdown 和图片各存一份。
- `plan/stage1/requirements.json`、`plan/stage2/architecture.json`：需求与选择结果。
- `plan/stage3/modules/<name>/skeleton.json`、`signal_index.json`：骨架和程序派生读写索引。
- `plan/stage4/modules/<name>/tasks.json`：块 ID 与顺序，没有合同副本。
- `plan/state/execution/`：请求检查点、已接受实体与累计调用预算。
- `generate/fragments/<module>/`：片段及其来源/代码指纹；`generate/state/assembled/` 标记 RTL 已交给验证/debug。
- `generate/rtl/`：当前 RTL；`generate/metadata/static/`：实际 AST 检查。
- `plan/payload_usage.jsonl`、`plan/payload_metrics.json`：初始/纠错/工具上下文字符及完全重复组件计数。
- `plan/state/request_usage.jsonl`、`plan/metrics.json`：实际 API usage、未知用量次数、推理/缓存用量和重试记录。

离线审计：`python scripts/audit_compact_planning.py`。固定读取已有 AES、E203 IFU/ALU 仓库案例和 RealBench 叶模块/依赖模块，不修改原产物。保留旧说明与设计目标，投影到新类型后测量结构与请求体；这不是新模型的实际输出。宏任务没有对应历史模块规划样本，明确报告缺失，不伪造比较基线。

逐项成本数据（本地生成：`compact-planning-cost-audit.json`） 把历史实际 usage 与离线投影分开。规范化旧产物的缩减幅度不能当成模型输出 token 或账单降幅；尤其旧 Stage4 仓库任务原本就不调用模型，它的巨大合同副本主要增加下游输入。实际新 token 和费用只有正式新实验后才能测量。本次没有付费模型调用。

## 历史批次续跑

修改前的实际工作树（含未提交代码）已冻结在 `.legacy_runtimes/pre_compact_20261121T114921Z/`。`manifest.json` 记录 447 个运行文件及 SHA-256，排除模型配置、凭据、数据集、虚拟环境和实验输出；旧实现、提示词与工具保存在冻结目录。旧测试另有独立清单。

```bash
.legacy_runtimes/pre_compact_20261121T114921Z/resume.sh \
  --batch rtl_experiments/_batches/<旧批次ID> --dry-run

# 检查续跑列表后，去掉 --dry-run 才真正恢复旧批次。
```

入口先核验冻结文件哈希，再用该批次原有的脱敏配置启动旧版代码。仅从当前配置取得凭据并通过环境变量传递，不把密钥写进快照。也可加 `--credentials-config <配置路径>`。旧批次的原流程、原 attempt、未完成项、并发限制、已用预算保持原义。

新版的普通 `resume/retry` 拒绝旧 ZeroRepo 批次；新版 `watch/status` 读取旧结果时不重写汇总。Codex/CC 的原生 adapter 不切换规划流程。已有新版本批次沿用普通 `resume --batch ...`，不得手工改版本或清空预算。

## 离线回归

`tests/test_compact_planning.py` 验证原 Stage Agent 链路、架构比较、接口、常量/时钟、驱动冲突、局部纠错、工具、KG、分块与 debug 恢复。保留通用实验框架、15 轮预算、验证分类、最终复验、波形和请求时限测试。

旧义务/合同/全覆盖门控及旧阶段 DTO 的测试迁到 `tests/legacy_planning/legacy_*.py`，仅适用于冻结旧版，不与新类型混跑。它们也以原名称保存在冻结目录中，未丢弃历史测试。替代关系及移除代码清单见 [退役清单](compact-planning-retired-files.json)，字段去向见 [字段审计](compact-planning-fields.md)。

```bash
python -m pytest -q tests/test_compact_planning.py tests/test_rtl_experiments.py \
  tests/test_realbench_experiments.py tests/test_module_repair_budget.py
python scripts/check_module_flow_resources.py --output docs/compact-planning-resource-audit.json
python scripts/validate_module_flow_backend.py --output docs/compact-planning-backend-validation.json
```

## 本次离线测量结果

| 口径 | 修改前 | 精简投影 | 缩减 |
| --- | ---: | ---: | ---: |
| 五个案例规范化非 RTL 产物 | 2,288,459 字符 | 72,786 字符 | 96.82% |
| 保存的模型末次输出与新结构投影 | 305,094 字符 | 72,786 字符 | 76.14% |
| `aes_key_expand_128` Stage4 任务文件 | 157,685 字符 | 177 字符 | 99.89% |

第二行仍是离线投影，没有重新运行模型，也不包含已经丢失的失败回复。仓库案例的该项缩减为 59%—71%，模块案例约 92%；不能宣称所有任务的模型输出都已减少 80%。新上下文重放还排除了 system prompt、RTL 正文及按需工具新增内容，因此只用于检查重复输入的结构，不当成完整 API token 对比。正式运行后应以请求日志中的实际 usage 核实目标和费用。

本次验证的范围、回归结果与既有测试环境限制见 验证记录（本地生成：`compact-planning-validation.md`）。

## 生成片段的语法与结构检查

Stage5 和 Stage6 使用 Verilator 编译原始候选判断语法与可 elaboration 性，warning 不判失败。子模块仅提供已登记的接口 stub，不读入参考实现；编译使用冻结的公开头文件、已完成的直接及间接 helper。编译沿用跨进程锁，等待锁不计入编译超时。

Tree-sitter 继续提取读写、声明、时钟和驱动归属，但 ERROR 不再直接变成模型语法纠错。对于二维数组连续赋值，使用编译器 XML 确认下标位置，仅在内存中的 AST 解析视图消歧；提取的目标和跨度映射回原始 RTL，不修改实际候选。不同常量下标分别检查驱动，未知下标仍保守判断重叠。

编译成功但结构仍不可可靠提取时，记录 `structural_status=unavailable` 并以可恢复环境中断停止，不追加纠错请求、不认定结构检查通过。若编译器独立证明候选写入了其他块的共享信号，则仍可报告该具体违规；不依据不完整 AST 推断“缺少写入”或“缺少读取”。编译器缺失、超时、崩溃和缺少有效 XML 也按环境问题处理。

候选先写入请求检查点，再执行验证。环境恢复后重验原候选，保留 API 次数和累计预算。编译命令、原始候选、日志、XML、`result.json` 与 `analysis.json` 保存到 `generate/metadata/compiler/<module>/<block或assembly>/`；它们属于程序维护的验证证据，不加入模型输出 Schema。

代码变更仍受模板指纹保护，不能直接用新版在旧 attempt 内覆盖检查点；历史样本保持原样。本次检查器修改不自动启动或续跑付费实验。
