# 系统设计文档 · 外卖套餐搭配线上特征版本演进与超时兜底（`meal_combo_feats`）

## 1. 系统定位与架构概览

- **领域**：AI/ML - 搜索与推荐
- **核心机制**：以 SQLite WAL 半开区间校验与 `BEGIN IMMEDIATE` 乐观锁管理菜单特征世代并生成确定性 `schema_digest`，前置点单水位线防穿越过滤与旧版算子字段桥接，采用 Welford 单趟方差与掩码层归一化保证 `1e5` 大偏置、常量序列及 `batch=1/8` 推理一致，结合口味 PSI 监测与位掩码超时兜底，最终通过 `schema_digest` 联动三大下游模块缓存失效并落盘回执。
- **使用场景**：午餐高峰外卖套餐搭配实时特征服务，兼顾旧算子兼容、时空因果防泄漏与高并发超时兜底。
- **业务对象与输出**：对象：午餐高峰点单实时行为特征与门店菜单特征世代元数据；结果：兼容旧版算子且带高峰超时降级标记的套餐推荐特征批次
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `menu_schema_catalog` | 菜单特征世代 SQLite WAL 持久化、半开效期校验、乐观锁与旧版字段别名桥接 | 模块门面 `service.py` | `src/meal_combo_feats/menu_schema_catalog/contracts.py` `src/meal_combo_feats/menu_schema_catalog/edition_store.py` `src/meal_combo_feats/menu_schema_catalog/service.py` | `tests/test_menu_schema_catalog.py` |
| `order_watermark_guard` | 下单时刻水位线防穿越过滤、时钟偏斜保护、确定性排序与去重 | 模块门面 `service.py` | `src/meal_combo_feats/order_watermark_guard/contracts.py` `src/meal_combo_feats/order_watermark_guard/watermark_filter.py` `src/meal_combo_feats/order_watermark_guard/service.py` | `tests/test_order_watermark_guard.py` |
| `combo_seq_encoder` | Welford 单趟稳定序列标准化、口味熵与近因加权编码及摘要缓存 | 模块门面 `service.py` | `src/meal_combo_feats/combo_seq_encoder/contracts.py` `src/meal_combo_feats/combo_seq_encoder/sequence_encoder.py` `src/meal_combo_feats/combo_seq_encoder/service.py` | `tests/test_combo_seq_encoder.py` |
| `taste_psi_monitor` | 口味分布 PSI/JS 漂移监测与空桶/全空值除零安全防护 | 模块门面 `service.py` | `src/meal_combo_feats/taste_psi_monitor/contracts.py` `src/meal_combo_feats/taste_psi_monitor/psi_calculator.py` `src/meal_combo_feats/taste_psi_monitor/service.py` | `tests/test_taste_psi_monitor.py` |
| `rush_timeout_fallback` | 高峰超时逐槽位特征仲裁（LIVE/STORE_PRIOR）、PSI 漂移显式位掩码降级路由及门店先验向量合成 | 模块门面 `service.py` | `src/meal_combo_feats/rush_timeout_fallback/contracts.py` `src/meal_combo_feats/rush_timeout_fallback/fallback_router.py` `src/meal_combo_feats/rush_timeout_fallback/service.py` | `tests/test_rush_timeout_fallback.py` `tests/test_timeout_arbitration.py` |
| `store_prior_registry` | 门店先验 SQLite WAL 持久化，`(store_id, schema_digest)` 复合键绑定，重启可用、换版隔离 | 模块门面 `service.py` | `src/meal_combo_feats/store_prior_registry/contracts.py` `src/meal_combo_feats/store_prior_registry/prior_store.py` `src/meal_combo_feats/store_prior_registry/service.py` | `tests/test_store_prior_registry.py` |
| `meal_batch_packer` | 掩码池化与逐行独立归一化，保障 batch=1 与填充 batch=8 特征一致 | 模块门面 `service.py` | `src/meal_combo_feats/meal_batch_packer/contracts.py` `src/meal_combo_feats/meal_batch_packer/batch_tensor_ops.py` `src/meal_combo_feats/meal_batch_packer/service.py` | `tests/test_meal_batch_packer.py` |
| `combo_feat_receipt` | 特征批次快照、审计回执与 `request_id` 幂等签发日志 SQLite WAL 落盘、降级汇总与原子 JSON 导出 | 模块门面 `service.py` | `src/meal_combo_feats/combo_feat_receipt/contracts.py` `src/meal_combo_feats/combo_feat_receipt/receipt_journal.py` `src/meal_combo_feats/combo_feat_receipt/service.py` | `tests/test_combo_feat_receipt.py` `tests/test_idempotent_issuance.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 (`menu_schema_catalog`) | 跨午高峰新旧菜单特征版本生效窗口边界重叠；常见误区：使用闭区间或忽略相邻时间窗碰撞，导致同一时间戳歧义命中双版本 | 采用 `[effective_start_ts, effective_end_ts)` 半开区间重叠判别，冲突即抛 `SchemaIntervalOverlapError` | `src/meal_combo_feats/menu_schema_catalog/edition_store.py:42` | `tests/test_menu_schema_catalog.py::TestMenuSchemaCatalog::test_interval_overlap_rejected_half_open` |
| 并发更新乐观锁冲突拦截 (`menu_schema_catalog`) | 并发发布菜单世代时旧版本号覆盖新生效配置；常见误区：直接 `INSERT OR REPLACE` 不检查前置版本，造成配置回退 | `BEGIN IMMEDIATE` 事务内校验 `expected_revision`，不匹配即回滚并抛 `StaleMenuRevisionError` | `src/meal_combo_feats/menu_schema_catalog/edition_store.py:112` | `tests/test_menu_schema_catalog.py::TestMenuSchemaCatalog::test_optimistic_lock_rejects_stale_revision` |
| 单趟方差归约与零方差保护 (`combo_seq_encoder`) | 价格/热量特征带 `1e5` 大偏置或全相同常量序列；常见误区：朴素 `E[x^2]-E[x]^2` 引发灾难性相消负方差 NaN，或常数方差除零 | Welford 单趟归约配合 `sqrt(var + eps)`，方差 `<=1e-12` 时安全置零 | `src/meal_combo_feats/combo_seq_encoder/sequence_encoder.py:20` | `tests/test_combo_seq_encoder.py::TestComboSeqEncoder::test_welford_large_offset_stability_and_constant_sequence` |
| 时序防穿越与折外隔离 (`order_watermark_guard`) | 下单后补点击或时钟偏斜区间内未来事件混入序列；常见误区：仅按请求顺序拼接点击流，导致未来成交信息泄露 | 严格拦截 `event_ts > order_cutoff_ts - skew_guard_ms` 事件并计数审计 | `src/meal_combo_feats/order_watermark_guard/watermark_filter.py:29` | `tests/test_order_watermark_guard.py::TestOrderWatermarkGuard::test_rejects_post_order_leakage_clicks` |
| 空集与零正样本安全评测 (`taste_psi_monitor`) | 门店新菜单空桶或全为 `null/unknown` 口味记录；常见误区：计算分桶占比直接除以有效总数触发 `ZeroDivisionError` | 显式拦截 `valid_total == 0` 返回 `EMPTY_MENU_BUCKET` 并置 `zero_div_guarded=True` | `src/meal_combo_feats/taste_psi_monitor/psi_calculator.py:57` | `tests/test_taste_psi_monitor.py::TestTastePsiMonitor::test_empty_and_all_null_menu_buckets_guarded` |
| 置信度校准与分布外拒识 (`rush_timeout_fallback`) | 午高峰计算超时或发生大幅口味漂移；常见误区：整单静默切先验抹掉已算准口味，或返回截断空向量让下游误作正常样本 | 超时时按槽位门槛 `(2,2,1,2,1)` 逐槽位仲裁，证据充分的 LIVE 特征保留、不足槽位填门店先验；显式降级位掩码与 `slot_arbitrations` 全程留痕 | `src/meal_combo_feats/rush_timeout_fallback/fallback_router.py:60` | `tests/test_timeout_arbitration.py::TestTimeoutArbitration::test_live_features_that_finished_in_time_are_not_erased_by_prior` |
| 先验重启可用与换版隔离 (`store_prior_registry`) | 门店先验仅存内存会在重启后丢失，而跨版本复用旧先验会污染新版订单；常见误区：只按 `store_id` 建索引 | 先验以 `(store_id, schema_digest)` 复合键落 SQLite WAL，重启命中同 digest、新 digest 未命中即退回确定性合成先验 | `src/meal_combo_feats/store_prior_registry/prior_store.py:33` | `tests/test_store_prior_registry.py::TestStorePriorRegistry::test_registered_prior_persists_across_service_restart` |
| 同单重试幂等冻结 (`combo_feat_receipt`) | 超时后重试即使补齐点击或菜单换版也不能覆盖已发出的特征与回执；常见误区：按请求重算并 `INSERT OR REPLACE` 快照 | `feature_issuance_journal` 以 `request_id` 为主键，`BEGIN IMMEDIATE` 事务内去重，重试返回冻结签发且不新增审计事件 | `src/meal_combo_feats/combo_feat_receipt/receipt_journal.py:43` | `tests/test_idempotent_issuance.py::TestIdempotentIssuance::test_timeout_retry_with_completed_clicks_does_not_override_prior_pack` |
| 单条与拼批推理结果一致性 (`meal_batch_packer`) | `batch=1` 单条推理与填充为 `batch=8` 批推理特征不一致；常见误区：跨批行统计均值方差或未掩码零填充污染有效行特征 | 掩码池化跳过 `mask==0` 步且逐行独立 LayerNorm，二者最大差 `<=1e-9` | `src/meal_combo_feats/meal_batch_packer/batch_tensor_ops.py:49` | `tests/test_meal_batch_packer.py::TestMealBatchPacker::test_batch1_vs_padded_batch8_feature_invariance` |
| 版本与参数变更缓存自动失效 (`combo_seq_encoder`) | 上游菜单版本升版后编码/PSI/打包模块仍命中旧缓存；常见误区：缓存键未绑定 `schema_digest` 导致跨版本特征错配 | `schema_digest` 变更触发 `combo_seq_encoder`、`taste_psi_monitor`、`meal_batch_packer` 清空缓存并递增 `cache_epoch` | `src/meal_combo_feats/combo_seq_encoder/service.py:25` | `tests/test_combo_seq_encoder.py::TestComboSeqEncoder::test_cache_invalidation_on_schema_digest_change` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。
- **超时仲裁可解释性**：超时请求按槽位证据门槛裁定 LIVE/STORE_PRIOR，仲裁封口后晚到点击不得混入本次打包，每个槽位的来源与理由随回执落盘。
- **先验版本隔离**：门店先验持久化且绑定 `schema_digest`，重启可用但绝不跨菜单版本兜底。
- **签发幂等冻结**：同一 `request_id` 的特征、层级、位掩码与回执仅首次落盘生效，任意重试（含补点击、换版）只读回传冻结结果。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
