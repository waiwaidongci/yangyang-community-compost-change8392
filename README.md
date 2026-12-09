# 社区堆肥站交班记录变点定位

小蒲社区园艺站四人值班组，负责公共堆放棚交接的纯后端工作流。值班组分时记录棚内空气温湿度和进场周转箱重量。按日均值核对时会漏掉半日换班偏移，多通道同时位移时难定位起始记录，翻日志时常重复查看已经核对过的时段。向园艺站领班发布记录分段和疑似换班断点，按可用查册次数生成带前后窗口范围的复核单。

## 目录结构

```text
├── backend/                   构建 FastAPI 服务和后台计算进程
│   ├── migrations/            PostgreSQL 建表脚本，定义用户、数据集、计算任务和审核记录
│   ├── scripts/               装载演示账号和样本数据
│   │   └── seed_demo.py       创建演示用户并导入本项目的样本批次
│   ├── src/                   API 和后台任务共用的 Python 源码
│   │   ├── app.py             FastAPI 应用入口，挂载路由和中间件
│   │   ├── worker.py          后台进程入口，领取并执行队列中的计算任务
│   │   ├── domain/            社区堆肥站交班记录变点定位的输入约束、算法和样本生成逻辑
│   │   │   ├── contract.py    定义观测字段、取值范围和计算参数
│   │   │   ├── algorithm.py   实现稳健双窗 CUSUM 变点检测
│   │   │   └── fixture.py     生成演示用的合成观测数据
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务和审计记录
│   │   ├── routes/            提供登录、数据集导入、任务查询和结果审核接口
│   │   ├── schemas/           校验数据集和计算任务的请求字段
│   │   └── services/          处理数据导入、执行计算，并导出审核通过的结果
│   ├── Dockerfile             构建 API 和后台进程共用的镜像
│   └── requirements.txt       后端 Python 依赖
├── gateway/                   Nginx 入口配置，将 HTTP 请求转发至后端 API
└── docker-compose.yml         配置网关、API、后台进程、PostgreSQL 和 Redis
```

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18299/healthz
curl --fail http://127.0.0.1:18299/api/workflow
```

直接访问 API 使用端口 19299，通过网关使用 18299，PostgreSQL 映射至 17799。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `xiaopu-yard-shift-X14.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-community-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/compost-station-shift-log` 定位 `xiaopu-yard-shift-X14.csv`。自有批次通过 `POST /api/compost-station-shift-log` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 稳健双窗 CUSUM 变点检测 指标 `holdout_confirmed_share`。门槛为 ≥ 0.67，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18299/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-community-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/shift-log-windows?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

上游为社区园艺站棚内的空气温湿度与进场周转箱的总称量记录。值班员导入 `xiaopu-yard-shift-X14.csv` 对应的连续时段 JSON，领班按排班本逐次核对最可能发生转折的记录。种子以 180 个等间距时段模拟进场和棚内读数，其中第 44、90 和 133 槽发生水平变化。

相邻双窗以两侧读数中位数的差作为稳健 CUSUM 对比，用检出子集相邻差的 MAD 估计通道尺度，再取跨通道差向量的二范数识别候选。每三个时段抽出第二个，独立于候选计算，在两侧窗口上复算幅度并核对主通道方向。验收指标是候选的留出确认比例。没有检出候选的批次按 1.0 计，并独立报告候选计数为零。导入槽号有重复、间断，或批次长度不足三倍窗口时应拦截。模型使用前后窗口，仅用于离线复核。

`capacity` 以可人工对照的前后记录窗口对计。容量规划优先分配留出证据强的断点，重叠的窗口仅派发证据更强的一份，最终按时间顺序给出窗口起止槽号以及要对照的读数。偏移可能源于记录方式、天气或运营班次变化，仍需检查原值班记录。

验证时可将额度设为 0、1、4，确认耗用数及未派发量；以固定无变化输入检查零候选行为；打乱行顺序并重新计算可比较断点槽号，移除任何中间槽号可复核间断处理。

## 整班分段交班

`xiaopu-yard-shift-X14.csv` 若在导入入口被拆成两段（如槽位 1–90 与 91–180）分别导入，旧逻辑对每段单独跑 CUSUM：切分处（第 90 槽附近的换班点，整班结果落在边界槽 89）的前后窗被切到两段，候选消失，两段各自 `holdout_confirmed_share=1.0`（两段满分），却没有任何一段交出完整换班点。现新增**整班分段交班**闭环：分段只负责把记录归入同一原班次，检测与定案一律按合并后的整班读数重放，分段与一次性整班导入得到同一交班（`[46, 89, 136]` 三个边界、指标与 `review_ids` 逐位一致）。

纯规则在 `backend/src/domain/shift_handoff.py`（`replay_shift` / `merge_segments` / `signature_state`，另有 `shift_segments`、`segment_handoff`、`segments`、`shift`、`shift_replay`、`whole_shift` 等兼容门面），表结构见 `backend/migrations/002_shift_segment_handoff.sql`，路由为 `backend/src/routes/shift_handoff.py`，业务编排在 `backend/src/services/shift_handoff.py`。`backend/tests/` 下 `test_shift_domain.py`、`test_shift_openapi.py` 不依赖数据库/Redis，可在 `backend/` 下 `python -m pytest tests/test_shift_domain.py tests/test_shift_openapi.py -q` 直接运行；`test_shift_api.py` 在 PostgreSQL+Redis 可达时跑完整 HTTP 闭环，否则自动跳过。

1. **分段归入原班次**：`POST /api/shift-segments`（`analyst`）body 给 `shift`（也接受 `shift_code`/`shift_id`/`班次` 等别名）、`segment_key`（也接受 `segment`/`part`/`段号`；缺省用名称或内容校验和）、可选 `seq` 与 `rows`。同一 `shift_code` 下的段按 `seq, created_at` 顺序合并；晚到的段永远按其原班次回读，不会新建或并入“当前班”。走旧入口 `POST /api/compost-station-shift-log` 时，可在 body 带 `shift_code`/`segment_key`/`seq`，或直接用 `<班次>-part-1`、`<班次>_segment_2`、`<班次>分段3`、`<班次>-2` 这类段名自动绑定。
2. **合并即整班重放**：同槽多行视为更正，后到段（顺序靠后）的读数生效，每个槽的全部版本与更正清单保留在重放报告 `merge.corrections` 中。合并序列铺满连续槽位时直接走既有 `algorithm.evaluate`，数值与整班单批完全一致；存在缺口时走覆盖感知评估，缺口两侧候选仍列出但交界窗不完整者强制 `confirmed=false`。
3. **交界窗未补齐不算已确认**：每个候选附带 `junction_windows`（`window_start_slot/window_end_slot/complete/missing_slots/junction`）。交界窗（边界 ±`window_slots`）内缺任一槽，该候选不得计入留出确认；例如只缺第 90 槽时切分处候选 89 保留但 `confirmed=false`，`holdout_confirmed_share=2/3≈0.666667 < 0.67`，门槛不通过、`approve` 返回 409 `gate_not_met`，窗口规划也不派发该点。
4. **签字留痕、按含更正整班定案**：`PUT /api/shifts/{shift_code}/sign`（`reviewer`，也接受 `POST .../sign`、`.../review`、`.../finalize` 及 `verdict/decision/action`、`note/comment/reason` 别名）对**当前重放版本的内容哈希**追加一条不可改的签字（`shift_signatures` 台账，`GET .../signatures` 可查）。首段签过后第二段更正同槽会产生新的重放版本（新 `input_sha256` 与版本号）；旧签字原样保留，但只对旧版有效（`signature_state.state="re_review_required"`，策略 `wait_for_new_signature`）——未开工的复核**等新签**，不沿用旧签发布含更正的整班。领班对最新含更正整班读数签 `approve` 后，`GET /api/shifts/{shift_code}/release` 与 `.../release.csv` 才发布；版本不匹配时返回 409 `release_not_signed` 并说明旧签效力。拒绝则为 `rejected`，发布关闭。
5. **重跑重传不重复出单**：`(shift_id, segment_key)` 唯一，同段同内容重传返回原段（HTTP 200、`segment_created=false`）；重放单按 `(shift_id, input_sha256)` 唯一（`shift_replays` 即每版一张交班单，带 `code`/`version`），同一份合并读数重跑或重复触发 `POST /api/shifts/{shift_code}/replay`（支持 `Idempotency-Key`）返回原单（`replay_created=false`）。同段键改内容则把旧载荷存入 `shift_segment_revisions` 并推进 `revision`，仍只产生新的重放版本单。
6. **窗口规划与容量**：`GET /api/shifts/{shift_code}/windows?capacity=0..500`（别名 `/shift-handovers/{code}/shift-log-windows` 等）复用既有 `handoff.plan`，只派发已确认且证据最强、重叠去重后的窗口，按时间顺序给出槽号与对照读数；规划视图不要求先签，发布视图要求当前版本签字。
7. **性能**：对比内核已改为滑动窗口向量化中位数（与原逐边界循环逐位一致，5000 行对比耗时约 14 ms）；五千条记录拆两段的整班合并+CUSUM+哈希重放本机约 45 ms，预算 500 ms 内。

主要路由别名（同构）：`/api/shift-segments`（`/shift-segment`、`/segments`、`/compost-station-shift-log/segments`）、`/api/shifts`（`/shift-handovers`、`/shift-handover`、`/compost-shifts`）及其 `/{code}`、`/replay`（`/recompute`、`/playback`）、`/sign`（`/review`、`/finalize`、`/signature`）、`/signatures`（`/reviews`）、`/release[.csv]`、`/windows`（`/shift-log-windows`）。所有写操作仍经登录角色、Redis 配额与 `audit_events` 审计；`GET /api/workflow` 的 `shift_segment_handoff` 段列出全部路由与规则。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `slot` | 1–99999 |
| `shed_air_c` | -20–60 |
| `shed_rh_pct` | 0–100 |
| `cart_inbound_kg` | 0–300 |

调优字段为 `window_slots`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本；`shift_handoff.py` 与同名兼容门面实现整班分段合并、同槽更正、交界窗完整性与签字版本策略（纯函数，可单测）。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询；整班分段交班见 `routes/shift_handoff.py`、`schemas/shift_handoff.py`、`services/shift_handoff.py`、`models/shift_handovers.py`，表结构见 `migrations/002_shift_segment_handoff.sql`。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。
- `backend/tests/` 为整班分段交班的领域/OpenAPI 测试（无需外部服务）与可达服务时的 HTTP 闭环、旧流程回归测试（`python -m pytest tests/ -q`）。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
