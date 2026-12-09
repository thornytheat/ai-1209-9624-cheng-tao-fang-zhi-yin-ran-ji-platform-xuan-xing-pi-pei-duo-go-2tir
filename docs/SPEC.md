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

并发写入均在 `BEGIN IMMEDIATE` 事务中核对 `expected_lock_rev`，发生版本冲突返回 `409 Conflict`；重复 `idempotency_key` 且载荷哈希一致返回幂等回执；撤单或版本回滚操作原子更新账本状态并同步刷新内存累积器。同一 `shard_id` 重试即使更换 `idempotency_key`，只要载荷哈希与已提交分片一致，也按幂等回执处理，不产生重复累积。

## 4. 洪峰甄别、留用凭据与切分一致性契约

1. **切分无关性**：协调器对外榜单（`ranking`/`top_machines`）与 `RetentionReport.digest` 必须只由当前规则版本下账本中全部 `ACTIVE` 记录集合决定；同一台账无论按单条、任意不规则微批、按工单/染缸哈希分片、乱序重排或多次同片重试提交，最终榜单的模型集合、名次、权重（`1e-12` 容差）与留用摘要指纹完全一致。回滚后迟到记录补录与撤单重算同样走全量重建，不得改变既有有效留用范围。
2. **空锭洪峰**：`spindle_active=False`、`NaN/Inf`、哨兵值（如 `-999`）记录在接入层即零贡献掩码，不计入稳健统计与留用证据；空锭洪峰只影响掩码/审计计数。
3. **单条污染 vs 整批偏差**：以稳定业务主键 `order_id` 为批次单位（不使用任意微切分边界）。单条或少数极端读数在正常批次中仅触发记录级 `DAMP`（阻尼系数 ∈ [`containment_floor`, 1] 并对极端轴 winsorize），不得据此剔除整个批次或机台；当批次内硬性极端（稳健 MAD-z ≥ `robust_z_hard` 或超过物理可行域 `physical_yarn_ne_max/physical_gsm_max`）占比 ≥ `batch_deviation_fraction` 时裁决 `BATCH_DEVIATION`，隔离该批偏差记录（处置为零贡献掩码 `BATCH_DEVIATION`），但同批中通过甄别 的可信记录仍保留。
4. **新机保留凭据**：机台级留用结论输出 `retained/tier/evidence_lots/quarantined_lots/reason_codes`。`machine_catalog` 内机型为 `CATALOG`；目录外机型在存在 ≥ `new_model_min_evidence` 条经筛选存活、内部相对稳健离散度 ≤ `coherence_max_relative_spread` 且中位读数位于物理可行域的记录时，保留为 `NEW_PROVISIONAL` 并计入 `new_models_retained`；零存活证据或证据不连贯/越界的机型标记 `QUARANTINED`/`NO_EVIDENCE` 且不进入排序累积榜单。
5. **性能不退化**：甄别为 O(N log N)（排序中位数/MAD）与 O(N) 裁决，额外峰值内存为 O(N)；`cli bench --items 400` 的耗时、`tracemalloc` 峰值与 `bytes_per_item < 8192` 线性约束保持原有量级，纯标准库依赖不变。
