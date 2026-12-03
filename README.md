# 野课 · 自然教育团体课程编排

北门自然教育馆的 9 人研学组从预约邮件抄录学校人数、年龄和入离场时间，再用两张表核对教具位与跨场地转场。相关课程集中在同一主题，池岸和工作室之间常排得太紧，另一所学校确认后表格里的旧余位还会继续流转。

野课接收团体需求和已开放班次，计算可执行课单，交给馆方审核占位。馆方能释放原课单，后续团体可按恢复的余位确认。班次与学校均为合成示例。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://localhost:18394/health
```

通过 `http://localhost:18394` 的网关访问，直连后端为 `http://localhost:19394`，PostgreSQL 映射端口为 `17894`。接口合约在 `GET /openapi.json`。调用 `POST /auth/login` 并提交 `{"username":"operator","password":"operator-wangxu-demo"}`，后续请求使用 `Authorization: Bearer <token>`。

| 账号 | 演示口令 | 操作 |
| --- | --- | --- |
| viewer | viewer-wangxu-demo | 查询课程、班次余位、团体需求和课单 |
| operator | operator-wangxu-demo | 登记团体，提交 worker 编排 |
| admin | admin-wangxu-demo | 运营权限、审核占位、释放课单、读取审计 |

## 团体晨班剧本

1. 08:00 档案员读 `GET /lessons` 与 `GET /slots?day=2026-12-06`，核对课程及当天余位。
2. 08:10 核对 `GET /cohorts/HEMIAO-6`。禾苗小学团体 16 人、8–10 岁，08:50 入场、11:40 前离开，要求无台阶，偏好水与植物。
3. 08:12 运营向 `POST /cohorts/HEMIAO-6/plans` 发送空 JSON 对象，轮询 `/jobs/{id}` 取得课单编号。
4. 08:13 通过 `GET /plans/{plan_id}` 检查首排与实际选课。优先两节水主题课的初排换成 09:00 池岸观察、09:50 种子拓印，两活动间有 15 分钟，其中 12 分钟留给转场。
5. 08:20 运营登记同一时间来访的宁浦自然小组并生成候选。管理员向 `POST /plans/{禾苗课单}/book` 发送空对象，两个 26 人班次各为禾苗小学预留 16 位。
6. 08:22 宁浦课单依赖的两班因此各剩 10 位，发布时收到容量冲突。其提案保持 `review`，馆方能继续检查。
7. 08:45 禾苗接驳延期，管理员在 `POST /plans/{禾苗课单}/release` 填写 `{"reason":"禾苗小学接驳延期"}`。容量恢复，管理员可重新发布宁浦课单。
8. 09:00 核对 `GET /plans?state=booked`，并向学校发出账号系统之外的课单通知。

## 首排、重排和容量口径

排除未开放、超出访问窗口、不适龄、无台阶要求未满足及余位不足的班次。首排的学习适配分等于 (8 × 兴趣覆盖比例 + 0.6 ÷ (1 + 年龄中点距离))。覆盖比例按学校填写的标签数计算。

重排对按开始时间排列的 2–3 节组合检查课程互异、互不重叠和最短转场。可行组合按适配分之和、主题数乘 5、剩余等候分钟乘 −0.035 计算总分，同分取较早与编号字典序较小的结果。算法精确比较不超过 100 个合规候选；超过上限会返回缩短访问时段的提示。排不满请求节数时返回 `shortfall` 和已找到的最长可行建议，馆方不能直接确认。

预订时先锁定团体和目标班次，再以当前余位复核状态并一次性写入所有占位；不同团体争同一班次也经过该检查。释放保留原记录并把座位重新计入余量。课程内容和日程来自馆方预载的合成目录，演示日为 2026-12-06。当前跨场地转场分钟为固定馆内路径数据。

## 推荐权重换版试算

评分系数不再只写死在算法里：`domain/weights.py` 定义 `interest`（兴趣覆盖，旧版 8）、`age`（年龄距离，旧版 0.6）、`theme`（主题数加分，旧版 5）、`wait`（等候分钟扣分，旧版 0.035）四个权重；旧版系数与上文公式逐位一致（禾苗首排仍为 `LENS-0900` + `SEED-0950`、总分 22.795）。迁移 `013_weight_rollout.sql` 增加权重版本表 `wild_weight_profiles`、单行总闸 `wild_weight_rollout`、课单权重快照列与影子试算表 `wild_plan_trials`。

换版按“先试算、齐了才一起切”的口径执行：

1. **启动试算**：运营/管理员 `POST /weight-rollout/trials`，请求体可带 `{"weights":{"interest":10,"age":0.6,"theme":2,"wait":0.02},"profile_code":"v2","plan_ids":[…]}`；省略 `weights` 时使用内置候选 v2（10 / 0.6 / 2 / 0.02），省略 `plan_ids` 时覆盖当时全部 `review` 课单。接口返回每张课单的试算编号与 worker 任务，worker 以候选权重对**最新余位**计算影子结果（`ready` 完整或 `shortfall` 排不满），不改动正式课单。
2. **试算期间照常营业**：登记团体、生成编排、审核预订与释放都不受影响；新编排任务在执行时读取总闸的 `active_code`，试算未切换前始终是 `legacy`。已经 `booked`/`released` 的课单保留自己的 `weight_profile_code` 与 `weights` 快照，永远照旧。
3. **余位变化即失效重算**：预订或释放事务会调用失效检查，把同一访问日、仍未完结的试算置为 `stale` 并重新排队；试算结果还保存当日班次余位指纹，切闸前再次比对，指纹不符同样拒绝切换并重算。
4. **排齐才一起切**：`POST /weight-rollout/cutover` 检查**当前所有** `review` 课单是否都有“最新指纹下完整可行”的候选试算。任一缺失、仍在算、已失效或 `shortfall`，返回 409 与 `gate.blockers`，总闸保持 `trialing` + `legacy`（有团排不齐就沿用旧版）。全部齐备时，切换在单个事务内完成：用候选班次替换这批待审课单的 `wild_plan_slots` 与 `ranking`、把课单快照定格为候选权重，候选版本转为 `active`、旧版转为 `retired`，总闸置 `switched`。已在队列中的编排任务与切换后新接的团体，从各自执行/创建起使用新版。
5. **中断可恢复**：试算行与任务都落库；worker 启动时执行迁移与 `reconcile`，运行中每 5 秒补建缺失试算行、为丢失的任务重新排队；也可 `POST /weight-rollout/resume` 立即恢复。算齐并成功切闸之前，生产路径一直使用旧版。中止试算用 `POST /weight-rollout/abort`（试算记录置 `superseded`，可同版本号重新发起）。
6. **核对用课单接口**：`GET /plans/{plan_id}` 在原有 `plan` 与 `itinerary` 之外返回 `weight_profile_code`（别名 `weight_version`）、`weights`（别名 `recommendation_weights`、`weight_profile.weights`）以及 `trial`（候选版本、系数、状态、`selected` 推荐班次、`ranking` 明细与容量指纹）；`GET /weight-rollout`（别名 `GET /weights`、`/weights/rollout`）与 `GET /weight-rollout/trials` 可查看整批进度。`GET /weight-profiles` / `POST /weight-profiles` 分别用于列出和预先登记权重版本。

接口同时注册了 `POST /weight-trials`、`/weight-rollout/start`、`/weights/trial`、`/weights/cutover`、`/weights/activate`、`/weights/abort`、`/weights/resume` 等别名；完整合约见 `GET /openapi.json`。

## 运维

| 模块 | 实现 |
| --- | --- |
| API、鉴权、审计 | FastAPI 与 JWT，`backend/main.py`、`backend/core/` |
| 业务词汇 | `domain/contracts.py` 的 `Interest`、`PlanState`；与 `migrations/011_school_groups.sql`、`migrations/012_field_itineraries.sql` 中的值同步 |
| 课程编排与占位 | `domain/itinerary_search.py`、`domain/relevance.py`（权重参数化见 `domain/weights.py`）、`domain/bookings.py`、PostgreSQL 16 |
| 权重换版试算 | `domain/rollout.py`（试算/失效/恢复/切闸）、`domain/weight_routes.py`、`migrations/013_weight_rollout.sql`，任务 kind 为 `wild_weight_trial` |
| 任务与代理 | Python 3.11.2 worker、Redis 7 健康状态、Nginx 网关 |

Compose 启动 gateway、backend、worker、db、redis。运行 `docker compose ps` 确认服务，`docker compose logs backend worker` 排查。开发机安装 `backend/requirements.txt`，在 `backend/` 运行 `uvicorn main:app --reload`，另设 `DATABASE_URL`、`JWT_SECRET` 与 `REDIS_URL`。Compose 端口使用 `GATEWAY_PORT`、`BACKEND_PORT`、`DB_PORT`，自动演示数据使用 `SEED_DEMO`。在共享环境部署前请改用独立口令及密钥。清理环境时使用 `docker compose down -v`。

MIT 许可。详见 [LICENSE](LICENSE)。
