# 架构与核心设计 · meal_combo_feats · 外卖套餐搭配线上特征版本演进与超时兜底

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：以 SQLite WAL 半开区间校验与 `BEGIN IMMEDIATE` 乐观锁管理菜单特征世代并生成确定性 `schema_digest`，前置点单水位线防穿越过滤与旧版算子字段桥接，采用 Welford 单趟方差与掩码层归一化保证 `1e5` 大偏置、常量序列及 `batch=1/8` 推理一致，结合口味 PSI 监测与位掩码超时兜底，最终通过 `schema_digest` 联动三大下游模块缓存失效并落盘回执。
- **业务场景**：午餐高峰外卖套餐搭配实时特征服务，兼顾旧算子兼容、时空因果防泄漏与高并发超时兜底。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `menu_schema_catalog` | 菜单特征世代 SQLite WAL 持久化、半开效期校验、乐观锁与旧版字段别名桥接 | `src/meal_combo_feats/menu_schema_catalog/contracts.py` `src/meal_combo_feats/menu_schema_catalog/edition_store.py` `src/meal_combo_feats/menu_schema_catalog/service.py` | `tests/test_menu_schema_catalog.py` |
| `order_watermark_guard` | 下单时刻水位线防穿越过滤、时钟偏斜保护、确定性排序与去重 | `src/meal_combo_feats/order_watermark_guard/contracts.py` `src/meal_combo_feats/order_watermark_guard/watermark_filter.py` `src/meal_combo_feats/order_watermark_guard/service.py` | `tests/test_order_watermark_guard.py` |
| `combo_seq_encoder` | Welford 单趟稳定序列标准化、口味熵与近因加权编码及摘要缓存 | `src/meal_combo_feats/combo_seq_encoder/contracts.py` `src/meal_combo_feats/combo_seq_encoder/sequence_encoder.py` `src/meal_combo_feats/combo_seq_encoder/service.py` | `tests/test_combo_seq_encoder.py` |
| `taste_psi_monitor` | 口味分布 PSI/JS 漂移监测与空桶/全空值除零安全防护 | `src/meal_combo_feats/taste_psi_monitor/contracts.py` `src/meal_combo_feats/taste_psi_monitor/psi_calculator.py` `src/meal_combo_feats/taste_psi_monitor/service.py` | `tests/test_taste_psi_monitor.py` |
| `rush_timeout_fallback` | 高峰超时与 PSI 漂移显式位掩码降级路由及门店先验向量合成 | `src/meal_combo_feats/rush_timeout_fallback/contracts.py` `src/meal_combo_feats/rush_timeout_fallback/fallback_router.py` `src/meal_combo_feats/rush_timeout_fallback/service.py` | `tests/test_rush_timeout_fallback.py` |
| `meal_batch_packer` | 掩码池化与逐行独立归一化，保障 batch=1 与填充 batch=8 特征一致 | `src/meal_combo_feats/meal_batch_packer/contracts.py` `src/meal_combo_feats/meal_batch_packer/batch_tensor_ops.py` `src/meal_combo_feats/meal_batch_packer/service.py` | `tests/test_meal_batch_packer.py` |
| `combo_feat_receipt` | 特征批次快照与审计回执 SQLite WAL 落盘、降级汇总与原子 JSON 导出 | `src/meal_combo_feats/combo_feat_receipt/contracts.py` `src/meal_combo_feats/combo_feat_receipt/receipt_journal.py` `src/meal_combo_feats/combo_feat_receipt/service.py` | `tests/test_combo_feat_receipt.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | `menu_schema_catalog`：跨午高峰新旧菜单特征版本生效窗口边界重叠：采用 `[effective_start_ts, effective_end_ts)` 半开区间重叠判别，冲突即抛 `SchemaIntervalOverlapError` | `src/meal_combo_feats/menu_schema_catalog/edition_store.py:42` | `tests/test_menu_schema_catalog.py::TestMenuSchemaCatalog::test_interval_overlap_rejected_half_open` |
| INV-02 | `menu_schema_catalog`：并发发布菜单世代时旧版本号覆盖新生效配置：`BEGIN IMMEDIATE` 事务内校验 `expected_revision`，不匹配即回滚并抛 `StaleMenuRevisionError` | `src/meal_combo_feats/menu_schema_catalog/edition_store.py:112` | `tests/test_menu_schema_catalog.py::TestMenuSchemaCatalog::test_optimistic_lock_rejects_stale_revision` |
| INV-03 | `combo_seq_encoder`：价格/热量特征带 `1e5` 大偏置或全相同常量序列：Welford 单趟归约配合 `sqrt(var + eps)`，方差 `<=1e-12` 时安全置零 | `src/meal_combo_feats/combo_seq_encoder/sequence_encoder.py:20` | `tests/test_combo_seq_encoder.py::TestComboSeqEncoder::test_welford_large_offset_stability_and_constant_sequence` |
| INV-04 | `order_watermark_guard`：下单后补点击或时钟偏斜区间内未来事件混入序列：严格拦截 `event_ts > order_cutoff_ts - skew_guard_ms` 事件并计数审计 | `src/meal_combo_feats/order_watermark_guard/watermark_filter.py:29` | `tests/test_order_watermark_guard.py::TestOrderWatermarkGuard::test_rejects_post_order_leakage_clicks` |
| INV-05 | `taste_psi_monitor`：门店新菜单空桶或全为 `null/unknown` 口味记录：显式拦截 `valid_total == 0` 返回 `EMPTY_MENU_BUCKET` 并置 `zero_div_guarded=True` | `src/meal_combo_feats/taste_psi_monitor/psi_calculator.py:57` | `tests/test_taste_psi_monitor.py::TestTastePsiMonitor::test_empty_and_all_null_menu_buckets_guarded` |
| INV-06 | `rush_timeout_fallback`：午高峰计算超时或发生大幅口味漂移：设置显式降级位掩码 `downgrade_mask` 并切换至确定性门店先验或阻尼混合 | `src/meal_combo_feats/rush_timeout_fallback/fallback_router.py:48` | `tests/test_rush_timeout_fallback.py::TestRushTimeoutFallback::test_rush_timeout_sets_bitmask_and_store_prior` |
| INV-07 | `meal_batch_packer`：`batch=1` 单条推理与填充为 `batch=8` 批推理特征不一致：掩码池化跳过 `mask==0` 步且逐行独立 LayerNorm，二者最大差 `<=1e-9` | `src/meal_combo_feats/meal_batch_packer/batch_tensor_ops.py:49` | `tests/test_meal_batch_packer.py::TestMealBatchPacker::test_batch1_vs_padded_batch8_feature_invariance` |
| INV-08 | `combo_seq_encoder`：上游菜单版本升版后编码/PSI/打包模块仍命中旧缓存：`schema_digest` 变更触发 `combo_seq_encoder`、`taste_psi_monitor`、`meal_batch_packer` 清空缓存并递增 `cache_epoch` | `src/meal_combo_feats/combo_seq_encoder/service.py:25` | `tests/test_combo_seq_encoder.py::TestComboSeqEncoder::test_cache_invalidation_on_schema_digest_change` |
