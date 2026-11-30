# RTL 上下文与产物精简

新任务的 `run.json` 包含 `artifact_storage: rtl_shared_json_v1`。旧任务不添加此标记，不自动迁移或清理已有产物。`artifacts.retention` 继续控制诊断保留量，不控制合同或证据的完整性。

规划和合同的重复密集 JSON 使用文件内共享表示：`artifact_encoding`、`payload`、`shared_values` 和逻辑校验值。小文件及公开执行清单保持普通 JSON。Python 读取方统一使用 `zerorepo.rtl_impl.compact_artifacts.read_artifact(path)`，得到完整原始逻辑对象；不要直接把编码文件交给 Pydantic。编码版本与领域 schema 分开，引用缺失、循环及校验失败都会拒绝读取。

Stage5 的不可变 bundle 共用重复上下文与历史片段，保存完整可还原快照；活动 checkpoint 可以是带校验身份的 bundle 引用。恢复、发布和清理均先验证引用及 bundle，不依赖文档摘要。`skeleton.md` 是阅读视图，JSON 才是规划依据。

Stage5 模型请求对所有输入统一共享证据，按完整绑定表选择依赖；绑定未完成时保留完整上下文。Stage6 组合模型只返回动作修改和内部重命名；程序保留关系、义务归属、指纹及检查证据。完整合同检查仍在合成后执行。

## 工具读取

- `probe_vcd(detail="auto")` 在所有模式下返回最多 12 行摘要。`columns` 给出列名，`rows` 是对应值数组；`summary_basis` 只统计原查询返回的样本。时间为 VCD ticks，单位由 `timescale` 解释。
- `probe_vcd(detail="full")` 保留原查询的字典行格式；`read_wave_observation(observation_id, offset=0, limit=80)` 可分页取出已保存查询行。源查询截断和摘要省略是两回事，分页不会扩展原查询范围。旧 revision 的 observation 不能作为当前波形读取。
- 大型验证或 KG 结果默认显示摘要。使用 `read_debug_evidence(evidence_id, offset=0, max_chars=12000)` 读取完整 JSON 文本页，按 `next_offset` 拼接；历史证据带有 revision 和 stale 标记。
- Stage6 的 `read_merge_context` 支持 `index_only`、`cursor`、`snapshot`，合同还可通过 `ids` 选择任务。按 `next_cursor` 和 `snapshot` 继续，文本不会跳过中间内容。索引不满足必需证据门槛，完整且连续的分页共用一次逻辑读取预算。

## 用量与离线对比

`plan/state/request_usage.jsonl` 区分实际 token 用量、缓存用量、reasoning 用量与请求字符数；供应方未提供的统计保持未知。Stage6 语义合并观察 SDK 的实际 HTTP 尝试，流式累计快照只计一次。完整回退提示词只在回退发生时构建。

可在不调用模型、不修改输入案例的情况下重放长度比较：

```bash
python scripts/audit_generation_context.py rtl_outputs/i2c_master_system \
  --json-output /tmp/i2c_context_audit.json \
  --markdown-output /tmp/i2c_context_audit.md
```

[I2C 离线对比报告](context_optimization_benchmark.md) 分别记录磁盘字节与请求字符。实际生成质量、重试次数和付费收益需要后续真实生成验证；离线压缩比例不是费用降幅。

恢复与合同专项回归：148 项通过、2 项跳过，覆盖编码还原、快照与别名恢复、发布中断、冻结合同、子模块接口、检索计量和增量细化。路由与上下文专项回归：149 项通过、2 项跳过，覆盖波形表格、完整证据分页及各工具适配。更大范围的回归另覆盖规划、MCP及语义合并。未执行付费生成流程。
