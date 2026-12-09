# 数据契约与接口规范 (`SPEC`)

## 1. 工艺分片输入记录 (`CraftLotRecord`)

每条来自喷气织造车间或高温溢流染整车间的工艺分片记录包含以下核心字段：

| 字段名 | 类型 | 约束与语义说明 |
| --- | --- | --- |
| `order_id` | `str` | 纺织工单唯一编号（非空） |
| `craft_stage` | `str` | 工艺阶段，取值 `WEAVING` 或 `DYEING` |
| `machine_model` | `str` | 候选机台型号，如 `AJL-9100-AirJet`、`HTD-600-Overflow` |
| `vat_id` | `str` | 染缸或织轴槽位标识 |
| `yarn_count_ne` | `float` | 纱支（英支 Ne），空锭哨兵值（如 `NaN`、`-999.0`）将被掩码清零 |
| `fabric_gsm` | `float` | 面料克重（g/m²），支持大基线偏置偏移场景 |
| `liquor_ratio` | `float` | 溢流染缸浴比（织造段可填标称值 `0.0` 并按空浴比或有效标志处理） |
| `warp_tension_cn` | `float` | 经纱或织物运行张力（cN），超出 MAD 阈值将受阻尼缩放 |
| `raw_match_score` | `float` | 单条分片初步工艺匹配度分值 |
| `spindle_active` | `bool` | 锭位/染缸激活标志；`False` 表示停机或空锭占位 |
| `rule_epoch` | `int` | 所属选型规则版本号，必须与当前激活版本一致 |
| `dispatch_seq` | `int` | 车间调度序列号，用于确定性规范排序 |
| `cut_ts` | `int` | 工艺采集时间戳（秒），严禁超过 `eval_horizon_ts` |

## 2. 确定性归约与停机空锭不变式

1. **停机空锭零贡献**：当 `spindle_active=False` 或任一核心读数为 `NaN`/`Inf`/缺失哨兵时，该记录不计入活跃样本计数，不参与均值、方差、基线偏移和排序 logits 最大值计算，其输出权重与选型贡献严格为 `0.0`。
2. **未来时间窗口防泄漏**：所有 `cut_ts > eval_horizon_ts` 的记录在接入层即被截断隔离；特征缩放器拟合仅使用 `cut_ts <= calibration_cutoff_ts` 的样本。
3. **分片合并顺序无关性**：按 `(machine_model, craft_stage, order_id, vat_id, dispatch_seq)` 规范排序，并通过高精度十进制/双分量残差统计量进行跨分片汇总，保证单条流式、微批切分、整批运行与多缸并发归约结果在 `1e-12` 容差内一致。
4. **排序权重防溢出与裁剪**：权重累积步执行 `max_step_norm` 范数裁剪与 `decay_rate` 指数衰减，拒绝非有限数值污染状态。

## 3. SQLite WAL 持久化与并发契约

- `selection_rules(rule_epoch PK, yarn_weight, gsm_weight, liquor_weight, tension_mad_threshold, is_active, created_ts)`
- `mill_ledger_meta(id PK, lock_rev, active_rule_epoch, updated_ts)`
- `order_shards(shard_id PK, idempotency_key UNIQUE, payload_hash, order_id, rule_epoch, status, payload_json, committed_ts)`
- `ranking_snapshots(snapshot_id PK, rule_epoch, lock_rev, machine_model, accumulated_weight, norm_before_clip, active_count, status)`

并发写入均在 `BEGIN IMMEDIATE` 事务中核对 `expected_lock_rev`，发生版本冲突返回 `409 Conflict`；重复 `idempotency_key` 且载荷哈希一致返回幂等回执；撤单或版本回滚操作原子更新账本状态并同步刷新内存累积器。
