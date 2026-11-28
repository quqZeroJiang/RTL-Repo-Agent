# 规划字段审计

“消费”以修改前冻结的实际代码为准。模型输出与程序派生产物分开：旧 Stage3 的来源 ID 会被程序展开，旧 Stage4 大合同主要由程序复制；并非这些展开内容都由模型直接生成，但它们会再次进入下游提示。下表逐项说明处理，不把存储缩减冒充 token 节省。

| 旧字段 | 模型生成 | 下游消费/主要用途 | 仅自检 | 新版处理 |
| --- | --- | --- | --- | --- |
| `SourceEvidence.source_file` | 部分；也由程序展开 | 溯源、绑定及提示 | 否 | 路径只在 sources 索引存一次 |
| `SourceEvidence.quote` | Stage1 部分生成；Stage3 程序展开 | 原文匹配、合同传播 | 主要是 | 完整原文保留；只传短来源 ID 与相关原文 |
| `section_path/start_line/end_line` | 混合 | 绑定定位与重复序列化 | 主要是 | 程序位置索引；不要求模型填写 |
| `content_hash` | 程序 | 来源一致性、跨阶段副本 | 否 | sources/检查点单独维护，不进模型上下文 |
| `fact_ledger/text_grounding/image_grounding` | Stage1 | 三元组/端口绑定、重复整理 | 部分 | 简短需求 + 来源 ID；图片原件保留 |
| `responsibility_id/description` | 模型 | 设计职责 | 否 | 需求 ID 由程序生成；保留简短文本 |
| `state_objects/owned_state` | Stage2/3 | 所有权、角色与覆盖证明 | 部分 | 真实存储声明与写入归属由骨架/AST 表示 |
| `state_accesses/state_role` | Stage2/3；下游复制 | 跨层状态角色全覆盖 | 是 | 删除字段、传播与门控 |
| `behavioral_obligations/obligation_id` | Stage3 草稿 | 形式化行为链与覆盖 | 主要是 | 行为保留为需求；RTL/TB 判功能 |
| `supporting_obligation_ids` | 程序派生 | 支持义务闭包 | 是 | 删除 |
| `task_contract` | Stage4 程序复制 | Stage5 输入、合同检查 | 主要是 | 删除；任务只引用块 ID |
| `constraint_refs/applies_to_responsibility_ids` | 模型/程序 | 逐层约束传播、覆盖 | 主要是 | 简短需求引用；原文可按需读取 |
| `block_behavior_overlays` | 程序 | RU—义务—块映射复查 | 是 | 删除；块仅 `requirement_refs` |
| `module_behavior/reset/hold/latency` 的重复摘要 | 模型/程序 | 重复说明与一致性 | 部分 | reset/hold/latency 等保留在需求及原文 |
| `module_frame` | Stage3 | 拼装与接口 | 否 | 拆为唯一 header/shared declarations；冻结接口由程序直接使用 |
| `code_shape/placeholder` | Stage3 | 重复骨架形状/拼装标记 | 部分 | 删除；依赖块 ID 和实际代码拼装 |
| `block_id/block_kind/purpose` | Stage3 | 功能块、生成定位 | 否 | `id/kind/goal` |
| `fragment_contract.requires` | Stage3 | 片段读边界 | 否 | `reads`，仅共享信号名 |
| `provides/owns` | Stage3 | 重复驱动权限、所有权 | 部分 | 合并为 `writes`；程序派生 driver index |
| `declares` | Stage3 | 片段/共享重复声明权限 | 部分 | 共享声明集中；私有局部量留给块内代码 |
| `clock_events` | Stage3 | 真实寄存器事件与 AST 对照 | 否 | 保留，只对时序块必需 |
| `behavior`（块内重复） | Stage3 | 再次复述需求 | 部分 | 短 goal 与需求引用，不逐层复制 |
| `decision_ledger/rationale/confidence` | 模型 | 记录自评和设计解释 | 主要是 | 删除；架构选择保留一句理由 |
| `must_appear/may_appear/retrieval_focus` | Stage3 | 自建形状/检索契约 | 主要是 | 删除；工具按来源/模块/块读取 |
| `timing_obligation_ids/logical_value_tags` | 兼容字段 | 要求必须为空的检查 | 是 | 删除类型、字段及检查分支 |
| 时序规划 DTO/配置 | 旧代码；配置已被忽略 | 无有效主线消费者 | 是 | 删除 |
| 候选架构/排名/仲裁 | 模型 | 架构比较 | 否 | 保留三候选、双轮排名及必要仲裁；共享需求清单 |
| `subtask.description/spec_refs/task_contract` 副本 | 程序 | Stage4 再复制块和来源 | 部分 | 确定性 `block_ids` 顺序，无模型调用 |
| Stage5 自报合同 | 已在 lightweight 路径非必需 | 自报与独立检查 | 主要是 | 统一 code-only；实际 AST 仍保留 |
| 运行 ID/路径/版本/状态/指纹 | 程序（部分旧 DTO 要求模型回填） | 记录与恢复 | 否 | 全部由程序维护，不进模型输出 Schema |
| 请求日志/API usage/预算 | 程序 | 成本、时限与公平性 | 否 | 保留真实调用，未知 usage 不推算成已知 token |
| 编译/TB/波形/验证证据 | 工具 | 实际正确性与修复 | 否 | 保留统一后端、15 轮预算、最终复验 |

新版完整决策类型见 `schemas/compact.py`；它不继承旧义务或合同 DTO，也不创建空旧对象适配下游。旧提示词、传播器、检查链及无消费者类型已退役到冻结运行目录。旧 Stage6 对 unpacked array / generate 的专用禁用门控也已移除；实际 AST 诊断仍作为拼装证据保留，编译器负责最终语法判断。
