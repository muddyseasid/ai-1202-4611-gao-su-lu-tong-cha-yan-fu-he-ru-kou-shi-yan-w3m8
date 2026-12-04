# 高速绿通查验复核入口实验接口与数据契约规范

## 1. 服务定位

- **包名**：`tollappeal`
- **使用角色**：高速收费稽核运营师
- **主业务对象**：鲜活农产品绿通复核引导会话
- **主业务结果**：经互斥层哈希分流并带异常熔断保护的复核入口
- **核心指标字段**：`pass_latency_ms`（标准单位 `ms`，兼容辅助单位 `sec`，换算倍率 `1000.0`）
- **业务分区字段**：`plaza_region`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `tol_edition_ledger` | 五维世代台账（lexicon/catalog/restriction/telemetry/**experiment**） | `PRIMARY KEY (tol_domain_slot)` |
| `tol_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (tol_rule_id)` |
| `tol_active_appeals` | 在线主目录记录 | `PRIMARY KEY (lane_id)` |
| `tol_staged_appeals` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (tol_batch_id, lane_id)` |
| `tol_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (tol_generation)` |
| `tol_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (lane_id, tol_win_start)` |
| `tol_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水（含 `tol_layer`、`tol_ratio_version`、`tol_expected_ratio`） | 索引 `(lane_id, tol_sampled_at)`、`(tol_layer, tol_sampled_at)` |
| `tol_issued_receipts` | 已签发回执与五维世代摘要台账（含 `tol_layer_versions_json` 配比版本绑定） | `PRIMARY KEY (tol_receipt_id)` |
| `tol_runtime_state` | 授权凭据、Schema 版本与熔断开关状态（含 `tol_experiment_breaker:<layer>` 分层熔断键） | `PRIMARY KEY (tol_state_key)` |
| `tol_experiment_layer_state` | 实验层当前配比版本指针（如 `photo_quick_review` 绿通拍照快审层） | `PRIMARY KEY (tol_layer_id)` |
| `tol_experiment_layer_versions` | 实验层配比版本台账（一成 v1=0.10 / 五成 v2=0.50，含生效时间与观测窗口） | `PRIMARY KEY (tol_layer_id, tol_version)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/appeals` → `200 OK`：执行主查询，返回 `routed_entries`、词典解析、可见性决策、召回轨迹、遥测摘要及绑定世代的 `receipt`。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：校验 `expected_generation` 乐观锁后签发新世代。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代；遥测载荷可带 `layer`、`ratio_version`（或 `config_version`）、`expected_ratio`/`ratio`，护栏按采样当时配比版本归因。
- `GET /api/v1/experiment/layers[?at=...]` → `200 OK`：列出全部实验层及其配比版本（绿通拍照快审规范层名 `photo_quick_review`，接受 `photo`、`拍照快审`、`绿通拍照快审` 等别名）。
- `GET /api/v1/experiment/layers/<layer_id>` → `200 OK` / `404 Not Found`：查询单层层配比分版与某时刻生效版本。
- `POST /api/v1/experiment/layers`（兼容 `POST /api/v1/experiment/ratio`、`/api/v1/experiment/config`、`/api/v1/experiments/layers`）→ `200 OK` / `400 Bad Request`：签发新配比版本（如 `{"layer_id":"photo_quick_review","ratio":0.50,"version":2,"effective_from":"...","window_hours":6}`，`ratio` 接受 `0.5`、`50`、`"50%"`），单调推进 `experiment` 世代；配比改版后旧回执验真返回 `409 Conflict`。
- `GET /api/v1/experiment/assignment?subject_id=...&layer=...&at=...` → `200 OK`：预览同一司机在同层同版下的确定性分桶（`bucket_slot`/`arm`/`sticky_key`）。
- `POST /api/v1/breaker/trip` / `POST /api/v1/breaker/reset` → `200 OK`：支持请求体 `layer` 做分层熔断；命名层熔断键为 `tol_experiment_breaker:<layer>`，并受全局熔断总开关约束。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `409 Conflict`（世代已漂移，含 `experiment` 配比世代与 `ratio_mismatched_layers`） / `404 Not Found`。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `409 Conflict`（陈旧回执拦截，目录或配比改版均触发）。

## 3.1 绿通拍照快审实验层语义契约

- **入口不变**：司机始终经 `POST|GET /api/v1/appeals`（`layer=photo_quick_review` 或中文别名）获取 `routed_entries` 引导清单（响应同时给出 `guidance_checklist` 别名与 `experiment_layer` 分流块）。
- **粘性分桶**：`sha256("{layer}:{salt}:{subject}")` 前 8 位 mod 100 得稳定档位；阈值为该查询时刻生效配比 `ratio*100`。同一司机在同层同版（同一份配比版本）反复查询结果恒定；调比只移动阈值、不重掷哈希环。
- **版本化护栏**：遥测按 `sampled_at` 当时生效的配比版本（或显式 `ratio_version`/`expected_ratio`）分层做卡方拟合后求和，并应用各版本 `window_hours` 观测窗口；双时点门控保证晚到样本到达前不泄漏。正常调比且各队列贴合配比时 `breached=false`，继续实验排序；SRM/错误率越界时该层熔断并把生效臂切回 `control`。
- **回执防漂移**：回执绑定五维世代向量（含 `experiment`）与 `layer_versions` 配比版本摘要；目录发布/回滚或配比签发任一发生，旧回执 `GET` 与 feedback 均被拒收。

## 4. CLI 子命令约定

- `python3 -m tollappeal init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m tollappeal status`：打印当前数据库状态与四维世代。
- `python3 -m tollappeal route-appeal --query "..." [--at ...] [--zone ...]`：执行单次查询并输出结构化 JSON。
- `python3 -m tollappeal demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m tollappeal stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移。
- `python3 -m tollappeal layers [--at ...]`：查看实验层配比版本台账与某时刻生效版本。
- `python3 -m tollappeal set-ratio --layer photo_quick_review --ratio 50 [--version 2] [--effective-from ...] [--window-hours 6]`：签发配比新版本（一成扩五成）并推进 `experiment` 世代。
- `python3 -m tollappeal trip-breaker / reset-breaker [--layer ...]`：分层手工熔断与复位。
