# 系统架构与模块设计 (`DESIGN`)

## 1. 模块边界与单向依赖拓扑

系统按职责划分为 7 个物理隔离的子包，跨模块引用严格限定在各子包的 `__init__.py`、`contracts.py` 与 `service.py` 公开接口，形成无环有向图：

- `dye_vat_ingest`：最上游接入模块，校验字段合法性、识别停机空锭与缺失哨兵、阻断越界未来时间戳记录并生成批切分片段。
- `idle_spindle_mask`：依赖 `dye_vat_ingest.contracts`。在活跃锭位上执行基线平移二阶矩拟合与特征标准化，内置极值缩放保护与零方差退化处理。
- `warp_outlier_gate`：依赖 `dye_vat_ingest.contracts` 与 `idle_spindle_mask.contracts`。基于活跃样本的中位绝对偏差对异常经纱张力执行平滑阻尼，并对过时 `rule_epoch` 实施围栏拦截。
- `loom_match_reduce`：依赖 `idle_spindle_mask.contracts` 与 `warp_outlier_gate.contracts`。采用规范主键排序与双分量残差/高精度累计器执行跨工艺分片归约，计算温度缩放后的机台匹配概率。
- `weave_score_accum`：依赖 `loom_match_reduce.contracts`。管理分机台排序权重累积、L2 范数裁剪、epoch 衰减调度以及版本化权重槽位隔离。
- `mill_order_wal`：依赖 `dye_vat_ingest.contracts`、`loom_match_reduce.contracts` 与 `weave_score_accum.contracts`。封装 SQLite WAL 持久化、乐观锁控制、幂等提交、工单撤销及规则版本回滚。
- `retention_guard`：依赖 `dye_vat_ingest.contracts`。基于全量台账稳健中位数/MAD 与物理可行域执行三层甄别（单条污染阻尼、工单批次偏差裁决、机台留用凭据），输出切分无关的 `RetentionReport` 与处置后的记录流。
- `vat_cancel_probe`：依赖上述业务模块公开门面，提供单条/微批/整批/乱序等价性检验、撤单重算差值校验以及基于 `tracemalloc` 的线性内存探测。

## 2. 数值稳定与多工艺合并机制

1. **大偏置消除**：面对克重或纱支长期漂移带来的超大基线常量（例如 `1e9 + delta`），统计器以首个有效活跃观测值作为本地基准锚点，仅在平移残差域累积一阶与二阶矩；跨分片合并时按活跃样本数比例执行锚点重定位，避免直接平方差带来的有效数字丢失。
2. **极值对数域概率归一化**：候选机台 affinity logits 仅在非掩码活跃条目上提取最大值偏移，对极端大值或极小值执行指数边界保护，确保空锭掩码项概率恒为 `0.0` 且分母不含非有限项。
3. **版本隔离与回滚净化**：当规则从高版本回滚至历史版本时，持久化层将高版本工单分片与快照标记为 `ROLLED_BACK`，协调器同步重置张力门控的规则版本围栏，并仅基于目标版本下状态为 `ACTIVE` 的分片重建排序权重累积器，彻底隔绝高版本残余状态。
4. **台账锚定的切分无关榜单**：协调器的权威榜单不是“每个提交分片各走一次局部校准+衰减累积”的增量产物；每次 `submit_craft_shard`（含幂等重放与同 `shard_id` 异键重试）、撤单、规则激活与回滚之后，都从 WAL 读取当前版本全部 `ACTIVE` 记录，经 `RetentionGuard` 全量甄别后执行一次确定性管线并以单步重放重建累积器。因此榜单权重、名次与有效留用集合是全量台账内容的纯函数：任意微批切分、哈希分片、乱序、回滚后迟到补录与重试均收敛到同一结果（`cli retention-replay` 与 `tests/test_retention_guard.py` 锁定，跨切分最大权重差为 0）。
5. **洪峰三层甄别与新机凭据**：`RetentionGuard` 仅在全量活跃样本上计算中位数/MAD 稳健尺度（对 <50% 污染崩点免疫）并叠加纱支/克重物理可行域。单条硬性极端记录若所在工单批次未整体偏差，只做 `DAMP`（`threshold/z` 平滑阻尼 + 稳健界 winsorize），不否定批次或机型；当工单内硬性极端占比 ≥ `batch_deviation_fraction` 时裁决 `BATCH_DEVIATION`，仅隔离偏差记录。机台留用按其存活证据裁决：目录机型凭目录身份保留；未知机型需有 ≥ `new_model_min_evidence` 条内部连贯（相对稳健离散度有界）且中位数在物理可行域内的样本，标记 `NEW_PROVISIONAL`；全部记录被隔离或证据不连贯的机型才进入 `QUARANTINED/NO_EVIDENCE`。这样“拦得严”不会清掉读数真实但少样本的新机型，而异常洪峰模型因零可信证据不进入榜单。

## 3. 故障处理与恢复路径

- **乐观锁冲突**：写入方携带过期 `expected_lock_rev` 提交分片或撤单时，事务立即回滚并抛出冲突异常，调用方读取最新 `lock_rev` 后可安全重试。
- **幂等重放**：同一 `idempotency_key` 重复到达且载荷哈希匹配时直接返回原提交回执，不重复累积权重；若载荷篡改则拒绝写入。
- **非有限数值注入**：任何传入的 `NaN`/`Inf` 读数在接入掩码层或权重裁剪层即被识别隔离，不进入累加状态。
