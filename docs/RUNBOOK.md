# 高速绿通查验复核入口实验运行与验收手册

## 1. 本地直接运行（零装包）

```bash
PYTHONPATH=src python3 -m tollappeal init-db --force
PYTHONPATH=src python3 -m tollappeal status
PYTHONPATH=src python3 -m tollappeal route-appeal --query "活鱼水车申诉 水产" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m tollappeal demo-dirty
```

## 2. 本地测试验证

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## 3. 容器化启动与重启持久化检查

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18250/healthz
curl -s http://127.0.0.1:18250/routes
docker compose restart
curl -s http://127.0.0.1:18250/api/v1/editions
docker compose down -v --remove-orphans
```

## 4. 常见问题排查

- **409 冲突（目录发布或回滚失败）**：先请求 `GET /api/v1/editions` 获取最新 `catalog` 世代号，再填入 `expected_generation`。
- **409 陈旧回执（反馈被拒）**：词典、目录、禁售约束或遥测读数之一发生过更新，需重新调用 `/api/v1/appeals` 获取新回执。
- **SQLite 路径覆盖**：通过环境变量 `TOLLAPPEAL_DB_PATH` 或命令行 `--db` 指定独立数据文件路径。

## 5. 绿通拍照快审实验层放量手册（一成 → 五成）

1. **确认基线配比**：`python3 -m tollappeal layers --at 2026-12-02T09:00:00Z`，应看到 `photo_quick_review` 当前 v1、`active_ratio=0.10`（一成）。种子已装载该版本。
2. **司机入口不变**：客户端仍调用 `POST /api/v1/appeals`，请求体带 `"layer": "photo_quick_review"`（或中文 `拍照快审`）与稳定 `subject_id`；响应 `routed_entries` 即引导清单，`experiment_layer` 给出 `version/bucket_slot/arm/sticky_key`。同一司机同层同版反复请求，分桶必须一致（可用 `GET /api/v1/experiment/assignment` 预检）。
3. **写入双时点遥测**：`POST /api/v1/telemetry` 每条聚合带 `layer="photo_quick_review"`、`ratio_version`（采样时所属配比版本）、`sampled_at` 与 `ingested_at`（晚到样本的到达时间）。护栏按采样当时配比（v1=10%、v2=50%）分层核算并应用 `window_hours` 窗口；晚到样本到达前不计入。
4. **签发调比**：评审通过后
   `POST /api/v1/experiment/layers`（或 CLI `set-ratio`）提交 `{"layer_id":"photo_quick_review","ratio":0.50,"version":2,"effective_from":"2026-12-02T10:00:00Z","window_hours":6}`。该操作推进 `experiment` 世代，**所有旧会话回执立即失效**：`GET /api/v1/receipts/<id>` 返回 409，`mismatched_slots` 含 `experiment`、`ratio_mismatched_layers` 含本层；需重新查询取新回执。
5. **护栏处置**：正常调比且各队列贴合配比时 `guardrail.breached=false`，继续实验排序；SRM 卡方越界（`TOL_SRM_IMBALANCE`）或失败率超阈（`TOL_ERROR_RATE_BREACH`）时，该层自动写 `tol_experiment_breaker:photo_quick_review` 并把生效臂切回 `control`，重复查询保持对照。熔断按层隔离，不影响全局开关与其他层；确认恢复后 `POST /api/v1/breaker/reset` 带 `layer` 复位（若偏斜数据仍在，下一次查询会再次触发，属预期）。
6. **回滚配比**：再次签发更低 `ratio` 的新版本（版本号单调递增，不复用旧版本号）；配比回退同样使旧回执失效，符合"配比改版即换会话"的防漂移契约。调度样例见 `configs/experiment_layers.json`。
