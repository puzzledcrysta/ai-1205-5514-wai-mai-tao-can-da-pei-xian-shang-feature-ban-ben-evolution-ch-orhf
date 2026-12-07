> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# meal_combo_feats · 外卖套餐搭配线上特征版本演进与超时兜底

Python 3.11 纯标准库后端工程，面向午餐高峰外卖套餐搭配推荐场景：负责门店菜单特征世代管理、旧版算子字段桥接、下单时刻水位线防穿越、Welford 数值稳定序列编码、口味 PSI 漂移监测、**午高峰超时逐槽位特征仲裁与门店先验降级**、Batch=1/Batch=8 对齐打包，以及 **`request_id` 幂等签发（重试永不覆盖已发出的特征与回执）**。

## 午高峰超时仲裁与幂等语义

- **逐槽位仲裁而非整单兜底**：请求超过 `deadline_ms` 时，系统按槽位所需点击门槛（z-score/熵槽位需 ≥2 条、比率槽位需 ≥1 条）裁定已算完的实时特征是否足以支撑推荐；达标的口味特征原样保留，证据不足的槽位才用门店先验补齐，避免“整单先验抹掉已算准口味”。裁决结果以 `slot_arbitrations`、`live_slots_retained`、`prior_slots_applied` 与 `late_click_cutoff` 显式落痕。
- **晚到点击截止**：一旦超时仲裁封口，其后到达的点击不得混入本次打包（水位线先于仲裁拦截，幂等重试再兜底），对应请求的特征向量被冻结。
- **门店先验持久化且绑定 `schema_digest`**：先验落 SQLite WAL，服务重启后仍可用；查表始终带当前菜单 `schema_digest`，换版后旧先验不会给新版订单兜底，未命中时退回确定性合成先验。
- **同单重试幂等**：`feature_issuance_journal` 以 `request_id` 为主键，在 `BEGIN IMMEDIATE` 事务内去重；重试（即使补齐了点击或菜单已换版）返回首次冻结的特征、层级与回执，不追加审计事件。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行正常演进演示与脏数据退化演示
PYTHONPATH=src python3 -m meal_combo_feats.cli demo
PYTHONPATH=src python3 -m meal_combo_feats.cli degraded

# 启动标准库 HTTP API 服务（默认端口 8000，Compose 映射 18514:8000）
PYTHONPATH=src python3 -m meal_combo_feats.server
```

## HTTP API 端点

- `GET /healthz`：存活检查与当前生效菜单世代摘要
- `GET /routes`：列出全部注册路由
- `GET /v1/menu/schema`：查询当前生效菜单特征世代与历史版本
- `POST /v1/menu/schema/publish`：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁与半开区间检验发布菜单特征版本
- `POST /v1/combo/features/pack`：执行水位线防穿越、序列编码、口味 PSI 检验、超时逐槽位仲裁、幂等签发与对齐打包
- `POST /v1/combo/features/parity`：核验 `batch=1` 与填充后 `batch=8` 首行特征一致性
- `GET /v1/combo/receipts`：查询 SQLite WAL 持久化回执与降级统计
- `GET /v1/taste/psi`：获取最近窗口口味 PSI 漂移报告与缓存纪元
- `POST /v1/stores/priors`：按当前生效 `schema_digest` 持久化注册门店先验（重启可用、换版隔离）
- `GET /v1/stores/priors`：列出当前 `schema_digest` 下的持久化门店先验
