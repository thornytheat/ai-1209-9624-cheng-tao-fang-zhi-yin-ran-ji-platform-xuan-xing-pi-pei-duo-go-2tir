> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 成套纺织印染机台选型与工艺分片合并引擎 (`textile_loom_select`)

面向喷气织机与高温溢流染缸成套选型推荐系统的纯 Python 3.11 标准库后端服务。系统跨织造、染整多工艺分片采集纱支（Ne）、面料克重（GSM）、浴比与经纱张力特征，在严格隔离停机空锭位、未来订单窗口与异常张力干扰的前提下，完成可重现的选型分值归约与排序权重累积，并通过 SQLite WAL 账本支持工艺撤单重算与规则版本回滚。

## Quick Start (Local Pure Python 3.11)

Zero third-party dependencies — run directly with Python 3.11 standard library:

```bash
# 1. Run full sub-second unit test suite
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
PYTHONPATH=src pytest -q

# 2. Probe CLI pipelines and benchmarks directly
PYTHONPATH=src python3 -m textile_loom_select.cli demo
PYTHONPATH=src python3 -m textile_loom_select.cli bench --items 400
PYTHONPATH=src python3 -m textile_loom_select.cli fault-replay

# 3. Start local stdlib HTTP API server
PYTHONPATH=src python3 -m textile_loom_select.cli serve --host 0.0.0.0 --port 8000
```

## 核心能力

- **纯标准库零依赖**：仅使用 Python 3.11 标准库（`sqlite3`、`http.server`、`decimal`、`math`、`tracemalloc`、`dataclasses`、`unittest`），兼容 `linux/arm64` 与 `linux/amd64` 裸容器环境。
- **跨工艺分片精确对齐**：按规范主键排序并采用高精定标十进制/双分量残差累计，保证单条流式、微批切分、全量整批、乱序重排与多染缸分片并发合并输出一致。
- **停机空锭与时间窗口隔离**：停机/维保锭位及无效哨兵读数严格执行零权重贡献；超出评估截止时间戳的后续工单分片不参与特征校准与推荐打分。
- **数值边界与异常张力防护**：通过首样本基线平移二阶矩消除大偏置抵消误差；在线性排序累积阶段执行 L2 范数裁剪与 epoch 衰减调度；对超限经纱张力基于中位绝对偏差执行平滑阻尼。
- **SQLite WAL 账本与撤单回滚**：支持 `BEGIN IMMEDIATE` 乐观锁并发控制、幂等键去重、迟到撤单重算以及规则版本回滚后的跨模块状态隔离。
- **洪峰偏差甄别与新机留用凭据 (`retention_guard`)**：以全量台账的中位数/MAD 稳健基线与物理可行域识别“超高纱支/克重”尖峰，按稳定工单单位裁决整批偏差；单条污染只做记录级阻尼/截断，不代替整批偏差，也不连带清除同批真实新机。少样本新机型凭连贯、物理可行的存活样本获得 `NEW_PROVISIONAL` 留用凭据，零可信证据的异常机型才进入隔离。
- **台账锚定的切分无关榜单**：协调器在每次提交（含幂等重放）、撤单、规则激活与回滚后，都从 WAL 全量 ACTIVE 分片一次性执行权威管线并单次重建累积榜单；任意微批切分、乱序、同片重试、回滚后迟到补录得到的名次、权重与有效留用集合逐权重一致（`retention-replay` 内置 9 项不变量自检，最大差值为 0）。

## 目录结构

- `src/textile_loom_select/dye_vat_ingest/`：染整与织造工艺分片接入、批切分、空锭掩码与未来时间窗口守卫
- `src/textile_loom_select/idle_spindle_mask/`：纱支/克重/浴比特征缩放、基线平移统计量与空锭零方差防护
- `src/textile_loom_select/warp_outlier_gate/`：经纱张力离群阻尼门控与过期工艺规则 epoch 围栏
- `src/textile_loom_select/loom_match_reduce/`：跨工艺选型分值确定性归约与乱序不变性校验
- `src/textile_loom_select/weave_score_accum/`：机台选型排序权重累积、范数裁剪与衰减调度
- `src/textile_loom_select/mill_order_wal/`：SQLite WAL 工艺规则版本库、乐观锁提交、撤单重算与版本回滚
- `src/textile_loom_select/retention_guard/`：洪峰稳健甄别、批次偏差裁决、单条污染阻尼与少样本新机留用凭据
- `src/textile_loom_select/vat_cancel_probe/`：多工艺分片等价性探测、撤单重算核验与内存基准探针
- `src/textile_loom_select/coordinator.py`：全链路选型编排协调器
- `src/textile_loom_select/http_api.py`：基于 `ThreadingHTTPServer` 的诊断与选型 HTTP 服务
- `src/textile_loom_select/cli.py`：命令行入口（`demo` / `bench` / `fault-replay` / `serve`）

## 快速运行

```bash
# 运行全量单元测试（纯标准库 unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端选型与撤单回滚演示
PYTHONPATH=src python3 -m textile_loom_select.cli demo

# 运行 O(N) 内存与吞吐基准探测
PYTHONPATH=src python3 -m textile_loom_select.cli bench --items 400

# 运行异常输入与并发故障回放
PYTHONPATH=src python3 -m textile_loom_select.cli fault-replay

# 运行洪峰切分/回滚补录/新机凭据/同片重试不变量回放
PYTHONPATH=src python3 -m textile_loom_select.cli retention-replay

# 启动 HTTP 服务（容器默认 0.0.0.0:8000，Compose 映射宿主机 18383）
PYTHONPATH=src python3 -m textile_loom_select.cli serve --host 0.0.0.0 --port 8000
```

## HTTP 接口

- `GET /healthz`：服务健康状态与 SQLite WAL 锁版本检查
- `GET /routes`：注册路由清单
- `POST /api/v1/ingest-reduce`：提交工艺分片批次并返回机台选型归约排序结果
- `POST /api/v1/retract-order`：按订单号撤销工艺分片并重算排序榜单
- `POST /api/v1/rules/rollback`：回滚选型规则版本并隔离旧版本累积权重
- `GET /api/v1/probe/parity`：返回最近一次多切分等价性与撤单一致性校验摘要
- `POST /api/v1/retention/evaluate`：对载荷执行洪峰甄别与新机留用凭据评估（不落账本）
- `GET /api/v1/retention/summary`：返回最近一次全量台账留用甄别摘要（批次/机台裁决与摘要指纹）

## Optional Docker Compose Deployment

Single `app` service container (no external databases or message brokers; maps host `18383` -> `8000`):

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:18383/healthz
docker compose down --remove-orphans -v
```
