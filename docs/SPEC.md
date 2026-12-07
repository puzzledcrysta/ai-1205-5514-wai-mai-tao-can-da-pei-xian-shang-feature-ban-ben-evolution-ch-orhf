# 契约规范 · meal_combo_feats

## 1. 领域模型与存储表

SQLite WAL 模式（`PRAGMA journal_mode=WAL`）持久化五张核心表：

1. `menu_schema_editions`：`edition_id`（主键）、`revision`（递增乐观锁版本号）、`effective_start_ts` / `effective_end_ts`（半开区间 `[start, end)`）、`schema_digest`（SHA-256 规范哈希）、`payload_json`、`is_active`、`updated_at_ms`。
2. `combo_feat_snapshots`：`snapshot_id`、`edition_id`、`schema_digest`、`downgrade_mask`、`batch_rows`、`snapshot_json`、`created_at_ms`。
3. `meal_audit_events`：`event_seq`、`request_id`、`store_id`、`edition_id`、`schema_digest`、`downgrade_mask`、`leakage_dropped`、`psi_score`、`cache_epoch`、`detail_json`、`recorded_at_ms`。
4. `store_prior_registry`：复合主键 `(store_id, schema_digest)`、`edition_id`、`prior_vector_json`、`source`（`MANUAL_REGISTERED` / `DETERMINISTIC_STORE_PRIOR`）、`created_at_ms`、`updated_at_ms`。门店先验随 WAL 落盘，重启后仍可按同一 `schema_digest` 命中；新菜单版本的 `schema_digest` 在表中没有对应行，旧先验绝不跨版本兜底。
5. `feature_issuance_journal`：`request_id`（主键）、`event_seq`、`store_id`、`edition_id`、`schema_digest`、`downgrade_mask`、`fallback_tier`、`feature_vector_json`、`batch_id`、`issued_at_ms`。记录每个请求首次冻结的签发结果，是同单重试幂等的唯一裁决依据。

## 2. 降级位掩码定义

| 常量 | 掩码值 | 触发条件 |
|---|---:|---|
| `BIT_RUSH_TIMEOUT` | `1` | `elapsed_ms > deadline_ms`，触发逐槽位仲裁并置 `late_click_cutoff=True` |
| `BIT_PSI_DRIFT` | `2` | `taste_psi.drift_alert == True` |
| `BIT_EMPTY_SEQ` | `4` | 过滤后有效点击序列长度 `seq_len == 0` |
| `BIT_SCHEMA_BRIDGE` | `8` | 触发旧版算子字段别名桥接 |

## 3. 午高峰超时逐槽位仲裁

超时后不再整单切换先验，而是对 5 个特征槽位逐一裁定（门槛定义见 `rush_timeout_fallback/fallback_router.py::SLOT_MIN_CLICKS = (2,2,1,2,1)`）：

| 槽位 | 含义 | 保留实时特征所需点击数 |
|---|---|---:|
| 0 | `norm_price_z` 价格 z-score | 2 |
| 1 | `norm_calorie_z` 热量 z-score | 2 |
| 2 | `spicy_ratio` 辣度占比 | 1 |
| 3 | `combo_affinity_entropy` 口味熵 | 2 |
| 4 | `drink_pair_rate` 饮品搭配率 | 1 |

- `seq_len >= 槽位门槛`：槽位标记 `LIVE`，保留已算准的实时值；否则标记 `STORE_PRIOR`，以门店先验填充该槽位。
- 层级：五槽位全 LIVE → `TIER_3_TIMEOUT_LIVE_RETAINED`；混合 → `TIER_3_TIMEOUT_PARTIAL_LIVE`；零槽位达标 → `TIER_3_TIMEOUT_STORE_PRIOR`。
- 仲裁封口后晚到的点击不得进入本次打包：水位线先行拦截 `event_ts > order_cutoff_ts - skew_guard_ms` 的事件，幂等层再保证重试携带的新点击无法改写冻结向量。

## 4. 幂等签发与重试冻结

`ComboFeatReceiptService.issue_once()` 在单个 `BEGIN IMMEDIATE` 事务内先查 `feature_issuance_journal`：命中即回滚只读并回传首次回执（`idempotent_replay=True`），不新增 `meal_audit_events`、不覆盖快照；未命中才插入审计事件、快照与签发记录。因此即使重试时点击已补齐或菜单已经换版，返回的 `feature_vector`、`fallback_tier`、`downgrade_mask` 与 `schema_digest` 仍与首次签发完全一致。并发重试由 SQLite 写事务串行化，保证同一 `request_id` 全局只有一条签发。

## 5. 跨模块版本传播链

`menu_schema_catalog` 发布或升级菜单版本生成新 `schema_digest` 后，通过 `MealComboFeaturePipeline.propagate_digest()` 同步失效 `combo_seq_encoder`、`taste_psi_monitor` 与 `meal_batch_packer` 的内存缓存并递增 `cache_epoch`，随后在 `combo_feat_receipt` 落盘新 `schema_digest` 与新 `cache_epoch`。`store_prior_registry` 不做内存失效——它以 `(store_id, schema_digest)` 为复合键持久化，版本切换天然隔离旧先验。
