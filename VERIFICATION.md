# 核对报告：地形坡度出图页（3×3 Sobel · 分布式行带）

日期：2026-12-03 ｜ 工作区：`/workspace` ｜ 分支：`main`（初始提交 `dc2892d`，开工前工作区干净）

本报告记录需求逐条落地情况、在本环境**实际执行**的核对命令与结果，以及未完成/受限项。
所有端到端断言脚本与原始日志保存在 `output/integration/`，可重复执行。

---

## 1. 需求 → 实现 → 实测证据

| 需求 | 实现位置 | 实测结果 |
| --- | --- | --- |
| FastAPI 地形出图页 | `terrain/web/app.py`、`terrain/web/static/`（`index.html`/`app.js`/`styles.css`） | `GET /` 返回页面且含标题；`/static/app.js` 200；jsdom 执行真实前端 14/14 通过、无 JS 错误 |
| 内置高程栅格 | `terrain/terrain.py::build_elevation`（固定种子 20261203，512×512 float64，山峰/河谷/谐波地形） | 确定性测试：同种子逐字节相同、异种子不同；工作器经 `/api/jobs/main/elevation` 拉取同一份数组 |
| 3×3 Sobel 渲染坡度 PNG | `terrain/slope.py`（Gx/Gy 标准卷积、edge 边界、坡度角→固定 45° 满量程量化→灰度 + 固定色带 RGB） | 参考 CLI 产出 `output/reference-slope.png`（65,660 B）与彩色版（192,758 B）；目视为连续坡度图（缓坡绿、陡环红、河谷岸白） |
| 第一台本地工作器先开算 | `terrain/worker.py`；`docker-compose.yml` 的 `worker1` 服务；任务创建即把 64 个行带全部 `claimed` 给 `worker-1` | main 流程中 worker-1 先完成 #0–#6 共 7 带 |
| 第二台网页加入，接手第一台“已领未开算”行带 | `POST /api/workers/join` → 在 Web 进程内 `Popen` 真实 `terrain.worker` 子进程 + `Coordinator._rebalance`（把 donor 名下 claimed 行带靠后的一半改派） | 接口返回 `created=True pid=509/544`；`join_takeover` 事件：worker-1 → worker-2 接管 **31 带 `#33–#63`**；接管后 owner 全部为 worker-2，且均未完成 |
| 腾出工作器：只算完手头行带，余下立即转另一台 | `POST /api/workers/{id}/drain`：受理瞬间把该 worker 所有 `claimed` 带改派给同任务在线 fallback；当前 `running` 带保留到完成；worker 领不到新带后上报 `drained` 并以 0 退出 | drain worker-1 → 200，target=worker-2，**立即转移 29 带 `#4–#32`**（隔离场景）/ **26 带 `#7–#32`**（main 场景，当时手头为 #3/#6）；w1 进程 `returncode=0`，协调器状态 `drained`，其日志含“排空完成” |
| 另一台无法接活则拒绝下线、按原分工继续 | 排空前按**同任务 + 在线存活 + 未排空**筛选候选；无候选抛 `DrainRejected` → HTTP 409 `code=NO_FALLBACK_WORKER`，不置 `drain_requested` | 两次实测 409：① A 场景 w1 已排空后再 drain w2；② B 场景唯一工作器开局即 drain。响应含中文“拒绝下线…按原分工继续”；被拒 worker `drain_requested=false`、状态 busy，3 秒内行带完成数继续增长（5→7 / 8→10） |
| 网页可调慢工作器 | 每张工作器卡片有 0–300 ms/行滑块（API 允许 0–500）；worker 每行上报进度，响应带回最新延迟，下一行睡眠即生效 | API 持久化断言 `delay=150`；1.6 s 内 w2 推进 9 行；jsdom 模拟滑块 input → API 生效 `delay=80`；测试末置 0 全速完成 |
| 查看各行带派工/完成状态 | 1 s 轮询 `/state`：画布叠加 64 个行带（owner 配色、状态填充、running 白色进度）、行带芯片网格（序号/行范围/进度条/tooltip）、工作器卡片（状态/当前带/心跳/日志）、141 条事件流（中文） | jsdom 断言 64 芯片、64 done、事件 >10 条、画布 512×512；API 快照含每带 state/owner/progress |
| 每个输出行只算一次 | 状态机 `claimed→running→done` 在锁内原子迁移；`claim-next` 只领本 worker 名下 claimed；结果提交校验 owner/state/字节数；事件台账审计 | 两个 E2E 任务均断言：64 带各**恰好 1 次** `band_started` 与 `band_done`，且 start/done 同一 worker；行范围无缝覆盖 `[0,512)` |
| 全图齐了才发布 | `submit_result` 仅在 64 带全 done 时拼装、编码、写盘、置 `published_at`；`/slope*.png` 未发布返回 404 | 新建门控任务实测两 PNG 端点均 **404**；完成后 200；事件 `job_published` |
| 像素与单台整图一致 | 工作器逐行调用与整图同一表达式的 `slope_gray_row`；`tests/test_core.py` 逐行/逐带 `np.array_equal`；发布按序拼接 | E2E 下载分布式 PNG 与 `terrain.reference` 同参数参考数组比对：灰度 **差异像素 0/262144**、彩色 **0**；`output/slope.png` 与 `output/reference-slope.png` **md5 相同** `e3befbc0…4420e0`，彩色 md5 相同 `e30303ae…a10aba`；三个不同编排（双工加入+排空、main 固定 id、单工）产物 md5 一致 |
| Docker Compose 启动网页 | `Dockerfile`（python:3.12-slim，装依赖、拷 `terrain/`、健康检查）、`docker-compose.yml`（`web` 8000 端口+健康检查+`./output` 卷；`worker1` 自动启动；`worker-remote` 可选 profile） | Compose YAML 解析通过、服务/命令/端口核对无误；**但本沙箱无 docker 二进制/守护进程（见第 4 节），未实际 `compose up`**；等价进程拓扑已全链路实测 |

## 2. 实际执行的核对命令与结果

### 2.1 核心像素等价性（快、确定性）

```bash
$ .venv/bin/python tests/test_core.py
PASS test_band_partition_reassembles_full
PASS test_boundary_rows_use_edge_replication
PASS test_elevation_deterministic_and_shape
PASS test_every_band_matches_full_slice
PASS test_every_row_matches_full_image
PASS test_png_roundtrip_and_color_lut
6/6 passed

$ .venv/bin/python -m pytest tests/ -q
......                                                                   [100%]
6 passed in 0.50s

$ .venv/bin/python -m compileall -q terrain scripts tests   # OK
$ node --check terrain/web/static/app.js                     # app.js syntax OK
```

### 2.2 端到端：中途加入 + 排空受理 + 无接活拒绝 + 像素核对（isolated）

命令：

```bash
.venv/bin/python scripts/integration_check.py --api http://127.0.0.1:8000 --profile isolated
# 完整日志：output/integration/run-isolated.log
# 结构化结果：output/integration/latest-isolated.json
```

结果：**33 passed / 0 failed，用时 14.05 s**。关键输出摘录：

```
w1 已完成 1 带，准备网页加入 it-a-w2
[PASS] 网页加入接口返回 created/worker — created=True pid=509
[PASS] 第二台接手了 ≥16 个 w1 已领但未开算的行带 — donor=it-a-w1 接管 31 带: #[33, 34, 35, 36, 37]...
[PASS] 被接管行带当前 owner 全部变为第二台
[PASS] 调速 API 生效并持久化 — delay=150
[PASS] 调速后第二台仍在逐行推进（1.6s 内推进 ≥3 输出行） — rows 0 -> 9 (delta=9)
[PASS] 排空第一台返回 200 受理 — ... "target":"it-a-w2","transferred":[4,...,32],"current_band":3
[PASS] 排空时剩余未开算行带立即转给第二台 — target=it-a-w2 转移 29 带
[PASS] 第一台算完手头行带后进程以 0 退出 — returncode=0
[PASS] 协调器中第一台状态为 drained/offline — status=drained
[PASS] 无接活方时排空第二台返回 409 — status=409
[PASS] 拒绝码为 NO_FALLBACK_WORKER 且带中文说明 — detail=工作器 it-a-w2 没有可接活的同任务在线工作器，拒绝下线；该工作器按原分工继续计算。
[PASS] 被拒绝后排空标志未置位、状态仍为在线/忙碌 — drain_requested=False status=busy
[PASS] 拒绝下线后第二台按原分工继续出活 — bands_done 5 -> 7
[PASS] 全图齐套后任务发布 — 耗时 7.43s
[PASS] it-a-... 灰度 PNG 与单台整图逐像素一致 — shape=(512, 512) 差异像素=0
[PASS] it-a-... 彩色 PNG 与参考色带逐像素一致 — 差异像素=0
[PASS] 全部 64 个行带都有且仅有一次 band_started / band_done
[PASS] 每个行带 start/done 归属同一工作器（无重复计算/错拼）
[PASS] 行带范围无缝覆盖 [0,512) 且全部 done
[PASS] 场景B：唯一工作器请求排空被 409 拒绝
[PASS] 场景B：单台分工最终发布 — 耗时 1.89s
[PASS] 场景B 像素/台账全部一致
===== 结果：33 passed / 0 failed （14.05s）=====
```

场景 B（单工作器，`default_delay_ms=0`）专门覆盖“只有一台时拒绝下线、按原分工
完成”的分支。

> 代码收尾（lifespan 改造、快照按任务过滤工作器）并重启服务后，又用最终代码
> 复跑一次 isolated：**33 passed / 0 failed，17.62 s**（`output/integration/run-isolated-final.log`、
> `result-isolated-20261203-021801.json`），结论不变。

### 2.3 默认 `main` 任务全流程（与 Compose 拓扑同构）

```bash
.venv/bin/python scripts/integration_check.py --profile main --spawn-w1
# 日志 output/integration/run-main-2.log；结果 output/integration/latest-main.json
```

结果：**27 passed / 0 failed，用时 8.88 s**。最终快照（`GET /api/jobs/main/state`）：

```
job: published bands 64 / 64 duration 7.21
workers: [('worker-1', 'drained', 40, 'main'), ('worker-2', 'offline', 80, 'main')]
band states: Counter({'done': 64})
owners: Counter({'worker-2': 57, 'worker-1': 7})     # w1=#0..#6；w2=#7..#63
events: job_created, dispatch_initial, worker_registered×2, worker_joined,
        join_takeover, band_started×64, band_done×64, speed_changed×3,
        drain_accepted, worker_drained, drain_rejected, job_published, worker_stopped
md5 output/slope.png          = e3befbc023dc7592d7709b3d5a4420e0  (== output/reference-slope.png)
md5 output/slope-color.png    = e30303ae25f2bc215839c559aff10aba  (== output/reference-slope-color.png)
```

> 说明：`worker-2` 最终 `offline` 是核对脚本收尾调用 `/api/workers/worker-2/stop`
> 终止网页托管子进程所致；其日志 `output/logs/worker-worker-2.log` 末尾为
> “行带 #63 已提交 … job_complete=True / 全图已齐套并发布；转入待命轮询”。

### 2.4 网页 DOM 冒烟（jsdom 24，执行真实 `app.js` 对接活服务）

```
[PASS] jobPill 显示已发布
[PASS] 行带芯片渲染 64 个 / 完成态芯片 64 个
[PASS] 工作器卡片 2 张（任务级过滤后仅 worker-1/worker-2）
[PASS] 事件流渲染多条（141 条）
[PASS] 成品结果区出现彩色坡度图 + 两个下载链接
[PASS] 画布尺寸 512×512
[PASS] 滑块 input 触发调速 API 并生效 — delay=80
[PASS] 每个工作器卡片都有排空按钮 / 加入按钮 / 重置按钮
[PASS] 前端运行期无 JS 错误
DOM smoke: 14/14 passed
```

### 2.5 发布门控

```bash
# 新建 64×64 任务后、无工作器计算时：
$ curl -o /dev/null -w '%{http_code}\n' .../api/jobs/gate-.../slope.png        # 404
$ curl -o /dev/null -w '%{http_code}\n' .../api/jobs/gate-.../slope-color.png  # 404
```

## 3. 产物与可复现入口

- 成品：`output/slope.png`（灰度权威）、`output/slope-color.png`（彩色）、
  `output/by-job/main/`（含 elevation.png）；参考：`output/reference-slope*.png`。
- 核对产物：`output/integration/run-*.log`、`result-*.json`、
  `latest-*.json`、各场景分布式 PNG 与工作器日志。
- 一键复跑（先启动服务）：

  ```bash
  .venv/bin/python -m uvicorn terrain.web.app:app --host 127.0.0.1 --port 8000 &
  .venv/bin/python tests/test_core.py
  .venv/bin/python scripts/integration_check.py --profile isolated
  .venv/bin/python scripts/integration_check.py --profile main --spawn-w1
  ```

- Docker 复跑（在有 Docker 的环境）：

  ```bash
  docker compose up --build -d
  # 浏览器打开 http://localhost:8000 → 点“＋ 网页加入第二台工作器”
  # 对 worker-1 点“请求下线”观察受理与转交；对仅剩的 worker-2 再点一次应看到红色拒绝横幅
  ```

## 4. 未完成项 / 已知限制（如实说明）

1. **Docker Compose 未在本沙箱实跑**：环境中没有 `docker`/`docker compose`
   可执行文件、没有 `/var/run/docker.sock`、没有 podman/containerd，且当前用户
   无 sudo/root，无法安装或启动容器运行时。已完成的验证是：`docker-compose.yml`
   通过 YAML 解析并逐条核对服务/端口/依赖/命令/卷/健康检查；`Dockerfile` 按
   python:3.12-slim + `requirements.txt` 编写。等价拓扑（FastAPI 单进程 +
   独立 worker 子进程 + 网页 join 端点在 Web 进程内 Popen 第二台）已用本机
   uvicorn 全链路实测，代码路径与容器内一致（join 子进程用
   `sys.executable -m terrain.worker` 并注入 `PYTHONPATH=/app`）。**建议在
   具备 Docker 的环境执行第 3 节命令做最终冒烟。**
2. **无崩溃自愈**：排空/转交是优雅流程且已完整验证；若工作器进程在
   `running` 中途崩溃或断网，reaper 只会把它标记 `offline`，不会把该 running
   行带重新入队，任务会停在未发布（需要人工重置任务）。需求要求的“下线转交 /
   无法接活则拒绝”均为优雅排空语义，已实现并测试；崩溃级故障转移不在本次范围。
3. **状态为单 Web 进程内存态**：未接 SQLite/Redis；Web 重启后任务与事件清空
   （工作器有退避重连，但不会自动重建任务）。多副本/持久化未做。
4. **未做真实浏览器像素截图**：沙箱无 Chromium 且缺系统库、无法 apt 安装；
   改用 jsdom 执行真实 `app.js` 完成 14 项 DOM/交互断言并确认无运行时错误，
   页面视觉效果以 CSS + 已验证的 DOM 结构为准。
5. **栅格为合成内置地形**（题目要求“内置高程栅格”），不是真实 DEM；像元地面
   尺寸 50 m、坡度满量程 45°、色带等为展示参数，集中在
   `terrain/terrain.py` 常量与任务 `JobConfig`，可调整。
6. 无鉴权/多用户体系，CORS 全开，面向本地或可信网络部署。
7. 按任务要求未执行 git commit（改动均在工作区未提交）；`.venv/` 与
   `output/` 产物已在 `.gitignore`（`output/.gitkeep` 保留目录）。

## 5. 结论

题目要求的全部核心行为均已实现并通过自动化实测：网页出图、3×3 Sobel 坡度
PNG、第一台开算、网页加入第二台并接手“已领未开算”行带、排空时只结当前带且
剩余行带即时转交、无接活方时 409 拒绝并继续原分工、网页调速与逐带状态可视化、
每行一次/齐套发布、分布式像素与单台整图**零差异（PNG 字节级相同）**、
Docker Compose 编排文件齐备。唯一未在本环境完成的是 Docker 构建/运行本身
（沙箱无容器运行时），已用同构本地拓扑替代验证并在上方明确标注。

---

# 第二轮交付（2026-12-03）：离线外业包 —— 没有网络的外业电脑也能算坡度

本节记录新增“离线外业包”需求的逐条落地与**本环境实际执行**的自测结果。
所有新脚本/报告/产物在 `output/offline-check/`（结构化结果
`latest-offline.json`、`latest-offline-ui.json`、`run-offline-final.log`、
各场景 ZIP/结果 JSON/PNG/worker 日志），回归日志在
`output/integration/run-regression-offline-feature.log`，均可复跑。

## 6. 需求 → 实现 → 实测证据

| 需求（原题要点） | 实现位置 | 实测结果 |
| --- | --- | --- |
| 断网电脑也能帮忙算坡度；出图页填行带数 **1～8**，从**从未开算**的行带打包下载 | 网页新面板 `index.html#offlinePanel` + `app.js packOffline/renderOffline`；`POST /api/jobs/{id}/offline-packages`（Pydantic `Field(ge=1,le=8)`）；`Coordinator.create_offline_package` 选 `state=claimed & started_at is None & package_id is None` 最前 N 带；`offline_pkg.build_package_zip` 生成 ZIP | E2E 场景 A：count=4 → 201，包 `op-20261203-100400-9b9d58…`，行带 `[0,1,2,3]`；count=0/9 → **422**；jsdom 冒烟断言输入框 min=1/max=8/默认 4、快照“可打包未开算：64”、点击后卡片“待回传 [#0, #1, #2]”并触发 ZIP 下载链，**18/18 通过** |
| ZIP 用包里的高程在断网电脑算结果，再到网页上传；提供命令 | ZIP 含 `manifest.json`、`elevation.bin`（同一份 float64 小端，2,097,152 B）、`compute_offline.py`（仓库 `terrain/offline_compute.py` 原样打入，**仅标准库**）、中文 README；命令 `python compute_offline.py [--pkg-dir … --out …]`；网页文件选择器读取结果 JSON 后 POST 上传 | ① 全新解压目录里**不带参数**运行文档原命令 `python3 -I compute_offline.py`（cwd=解压目录）rc=0，生成 `offline-result-op-….json`；② E2E 每次把 ZIP 解压到独立新目录并以 `python -I`（隔离模式、禁用 user site、无 numpy）运行包内脚本，61 项中“ZIP 四件套齐全”“隔离模式算成功”均 PASS；③ 脚本产出的 4/2/3/2 带字节与 `compute_band_gray` numpy 路径逐像素比对 **总差异 0**；专项全量核对 512 行×64 带=262144 像素 **零差异** |
| 行带不够就提示；包没打成就继续原分工 | 数量/在途包/候选数全部在锁内、任何修改前校验；不足抛 `NOT_ENOUGH_UNSTARTED_BANDS`（409，中文“从未开算的行带只有 X 个，不足…本次未生成离线包，原分工继续执行”） | 场景 E：32 行/8 行带=**4 带**的任务要 8 → 409 且详情含“只有 4 个”“8”；要 5 同样 409；随后 `GET packages` 为空、`available_unstarted=4`、4 带仍全部 owner=`small-w1`、`package_id=None`、`claimed`；count=4 恰好成功 |
| 每轮最多一个包待回传；包内行带只等离线结果，其余照常派工 | 每任务 `pending` 包唯一约束 → `PACKAGE_ALREADY_PENDING`（409，带现有包号）；包带 owner 改 `offline-pkg:<id>` 并置 `Band.package_id`；`claim_next` 按 worker id 匹配天然跳过；`_rebalance` 显式排除 `package_id is not None`；drain 只转本 worker owner 的 claimed 带 | A：第二个 count=2 → 409 `PACKAGE_ALREADY_PENDING`，详情含首个包号；jsdom 中再次打包显示同一中文横幅。**并发证据**：A 中包仍 pending 时拉起真实 worker，轮询到在线已完成带 `[4,5,6,7,8,9,10,11]`（≥3）而包内 `[0–3]` 仍 `claimed + package_id=pid`（新增断言 PASS）；发布事件 workers 同时含 `off-ok-…-w1` 与 `offline-pkg:op-…` |
| 上传核对包号、行带齐全、数据格式，通过后一次收下整包 | `offline_pkg.parse_result_payload`：格式标识、body 包号==路径包号、bands 非空、序号属于本包、不重复、Base64 strict、字节数==`行数×列数`、可选 SHA-256；`Coordinator.submit_offline_package` 锁内原子写全部带并置 accepted，随后统一 `_publish` | A 的 6 类坏上传全部 **400** 且码正确：包号不符 `PACKAGE_ID_MISMATCH`、坏 Base64 `RESULT_BAD_BASE64`、长度错 `RESULT_BAD_LENGTH`、缺带 `PACKAGE_BANDS_INCOMPLETE`（详情列出缺少 #2,#3）、包外带 `RESULT_BAND_NOT_IN_PACKAGE`、重复带 `RESULT_BAND_DUPLICATE`；每次坏传后包仍 pending、4 带仍锁定、done=0。合法上传 → 200 `accepted=true idempotent=false bands=[0,1,2,3] bytes=16384`，一次收下 |
| 同一份结果传两次只计一次 | 收下时存整包灰度拼接 SHA-256；accepted 状态下重传哈希相同 → `idempotent=true` 直接返回，不重写、不重发 | A：第二次同一 JSON → 200 `idempotent=true`；快照 `result_sha256` 存在；事件台账 `offline_package_accepted` 恰 **1 条**、`offline_upload_duplicate` 恰 **1 条** |
| 包丢了可网页撤回；有在线工作器能接手才收回行带 | `withdraw_offline_package`：候选=同 job、`_alive`（进程/心跳 8s）、未 drain、状态非 draining/drained/offline；无候选 → 409 `NO_ONLINE_WORKER` 且包保持 pending；有候选 → 选积压最少者，包带清 `package_id`、owner 改派，状态 withdrawn、记 `reclaim_worker` | 场景 C：无 worker 撤回 → 409 `NO_ONLINE_WORKER`（中文“没有在线且可接活的工作器…包保持待回传”），包仍 pending、带仍锁定，事件 `offline_withdraw_rejected`；脚本拉起 `off-now-…-w1` 注册后再撤 → 200 `reclaimed=[0,1] target=该 worker`。场景 B：worker 在线时撤回 → 200 收回 `[0,1,2]`，快照 owner 全部回到 worker、`package_id=None`，事件 `offline_package_withdrawn`；jsdom 冒烟同样走完“无 worker 撤回 409 横幅 → 拉起 ui-w1 → 撤回成功卡片注明收回 ui-w1” |
| 撤回或重置后，旧包迟交也作废 | 撤回后状态 `withdrawn` → 上传 409 `PACKAGE_WITHDRAWN`；`create_job(replace=True)` 重置时把该任务 pending/accepted 包全部置 `void`（记 `voided_at` + `offline_package_voided` 事件）→ 上传 409 `PACKAGE_VOID` | B：撤回后上传**原结果** → 409 `PACKAGE_WITHDRAWN`（详情含“撤回…作废”），再传仍 409；且 64 带最终全部由 `off-wd-…-w1` 各恰好一次 start/done（证明旧结果未入账、行带确实被在线重算）。C 撤回后迟交同样 409。D：重置后旧包上传 → 409 `PACKAGE_VOID`（详情含“重置作废”），快照新任务 64 带 0 完成、旧包 `void`；重置后新 worker-1 完成发布 |
| 齐套后 PNG 与单机整图逐像素一致 | 离线脚本与 `terrain/slope.py` 同表达式/同分组/同量化；服务端只按字节拼装；发布走原 `_publish` 拼接+PNG 编码 | 场景 A（4 离线带+60 在线带）、B（撤回收回后全在线）、C（同 B 分支）、D（重置后全在线）下载发布 PNG 与 `terrain.reference` 同参数参考数组比对：**灰度差异像素均 0/262144、彩色均 0**；回归 main 产物 md5 仍为 `e3befbc023dc7592d7709b3d5a4420e0`（灰）/`e30303ae25f2bc215839c559aff10aba`（彩色），与第一轮基线字节相同 |
| 沿用可启动的 Docker Compose | `docker-compose.yml`/`Dockerfile` 拓扑与命令不变；新模块都在 `terrain/` 包内，`COPY terrain /app/terrain` 自动带上；离线功能纯 HTTP+内存打包，无需新服务/卷/端口 | `docker-compose.yml` YAML 解析通过，服务 `web/worker1/worker-remote`、端口 8000、healthcheck、卷与命令逐项核对；`Dockerfile` 关键指令与新文件存在性断言通过。**本沙箱仍无 docker 二进制/daemon/sock 且无法安装**（尝试下载 compose 二进制因 GitHub 网络中断失败），未实跑 `compose up`；最终代码的等价进程拓扑（uvicorn + 真实 worker 子进程 + 真实 ZIP 内脚本）已全链路实测 |
| 交付前核对改动、自测正常回包与撤回后迟交、写明功能/结果/未完成项 | 见第 7–9 节命令与本报告；新增 `tests/test_offline_package.py` 7 项 | `pytest tests/ -q` → **13 passed**；离线 E2E **61/0**；UI DOM **18/0**；旧编排回归 **60/0**；`compileall`、`node --check` 均通过 |

## 7. 本轮实际执行的核对命令与结果（可复跑）

```bash
# 环境准备（本沙箱原先无 numpy/pip；已用 get-pip --user 安装 requirements + pytest）
python3 -m pip install --user --break-system-packages -r requirements.txt pytest
# 前端 DOM 冒烟依赖（装在工作区外的工具目录，不影响项目）
mkdir -p .tooling/jsdom-ui && cd .tooling/jsdom-ui && npm i jsdom@24

# 1) 核心像素测试（原 6 项 + 新增离线包 7 项）
python3 -m pytest tests/ -q
# → 13 passed in ~1.3s
python3 tests/test_core.py                       # 6/6 passed
python3 -m compileall -q terrain scripts tests   # OK
node --check terrain/web/static/app.js           # OK
node --check scripts/offline_ui_smoke.js         # OK

# 2) 离线包专项端到端（脚本自行拉起 uvicorn:8012 与真实 worker，约 34s）
python3 scripts/offline_package_check.py
# → ===== 离线包核对结果：61 passed / 0 failed （33.9s）=====
#   报告 output/offline-check/result-offline-<ts>.json 与 latest-offline.json
#   日志 output/offline-check/run-offline-final.log

# 3) 真实 app.js 的 jsdom DOM/交互冒烟（先在 8000 起最终代码服务）
python3 -m uvicorn terrain.web.app:app --host 127.0.0.1 --port 8000 &
node scripts/offline_ui_smoke.js http://127.0.0.1:8000
# → ===== DOM 冒烟：18 passed / 0 failed =====
#   报告 output/offline-check/latest-offline-ui.json

# 4) 旧功能回归（isolated 33 + main 27，共 60 项）
python3 scripts/integration_check.py --api http://127.0.0.1:8000 \
    --profile all --spawn-w1
# → ===== 结果：60 passed / 0 failed （20.94s）=====
#   日志 output/integration/run-regression-offline-feature.log

# 5) 断网命令原样验证：解压任意场景 ZIP 到新目录后
python3 -I compute_offline.py      # 无参数；rc=0，写出 offline-result-<包号>.json
```

`offline_package_check.py` 的 5 个场景：A 正常回包+幂等+并发派工+混合齐套
（约 27 项）、B 有 worker 撤回+迟交作废+全在线像素（约 12 项）、
C 无 worker 撤回被拒→上线后撤回（约 10 项）、D 重置作废旧包（约 8 项）、
E 行带不足提示与原分工不变（约 4 项），合计 61 项断言全部通过。

## 8. 本轮改动/新增文件清单

**新增（产品代码与测试/自测）**

- `terrain/offline_compute.py` —— 随包分发的纯标准库离线计算命令（标量
  复刻 `slope_gray_row` 表达式与量化；含 `--pkg-dir/--out`，也可无参运行）。
- `terrain/offline_pkg.py` —— 离线包 manifest/ZIP 构建、README 生成、
  回传结果 `parse_result_payload` 全套格式核对、整包哈希。
- `scripts/offline_package_check.py` —— 离线包一键 E2E（可自起服务/worker/
  解压运行包内命令；输出 JSON 报告与产物）。
- `scripts/offline_ui_smoke.js` —— jsdom 执行真实 `app.js` 的 18 项 UI 冒烟。
- `tests/test_offline_package.py` —— 7 项 pytest：包内脚本与 numpy 逐像素
  一致（`-I` 子进程）、打包规则/数量/不足、收下+幂等+发布、格式错误保留
  pending、撤回门控与迟交作废、重置 void、HTTP 路由与 ZIP 下载。

**修改**

- `terrain/state.py` —— 新增 `OfflinePackage`/包状态常量/`OfflinePackageError`、
  `Band.package_id`、`Coordinator.packages`；`create_offline_package`、
  `submit_offline_package`（幂等）、`withdraw_offline_package`（接活门控）、
  `package_summary`、快照 `offline_packages/offline_available` 与 band
  `package_id`；重置时旧包 void；`_rebalance` 排除包锁定带。
- `terrain/web/app.py` —— 新增 `OfflinePackCreateIn/OfflineWithdrawIn` 与
  5 个路由（创建/列表/下载/上传/撤回）及统一错误码响应。
- `terrain/web/static/index.html` —— 右侧新增「离线外业包」面板（数量输入、
  打包按钮、包列表、隐藏文件输入）、图例紫色离线包行带、页脚命令说明。
- `terrain/web/static/app.js` —— 离线面板渲染/轮询签名刷新、打包+ZIP 下载、
  结果文件读取上传、撤回确认与 409 横幅、8 类新事件中文文案、离线 owner
  配色与芯片 tooltip、重置联动。
- `terrain/web/static/styles.css` —— 离线面板/包卡片/徽标/表单样式。
- `README.md` —— 新增离线包专章、API 表 5 行、目录结构与自测命令更新。
- `VERIFICATION.md` —— 本节。

**运行产物（`output/` 已被 `.gitignore` 忽略）**：`output/offline-check/`
（61 项 JSON 报告、18 项 UI JSON、最终日志、各场景 ZIP/结果/PNG/worker 日志）、
`output/integration/run-regression-offline-feature.log`。

## 9. 未完成项 / 已知限制（如实说明）

1. **Docker 仍未在本沙箱实跑**：环境无 `docker`/`docker compose` 二进制、
   无 `/var/run/docker.sock`、无 root/sudo；尝试下载 compose 独立二进制时
   GitHub 连接中断。已完成 Compose YAML 解析、服务/端口/健康检查/卷/命令核对
   与 Dockerfile 指令/路径断言；最终代码用本机 uvicorn + 真实 worker 子进程
   全链路实测（与容器内同构：join/自测拉起子进程均用
   `sys.executable -m terrain.worker` + `PYTHONPATH`）。**建议在有 Docker
   的环境执行 `docker compose up --build -d` 后，在页面右侧面板走一遍
   打包→断网命令→上传→撤回。**
2. **未做真实浏览器截图**：沿用 jsdom 24 执行真实 `app.js` 的方式做 18 项
   DOM/交互断言（含 fetch 桥接、canvas 2d 桩、Blob.text polyfill），运行期
   无 `app.js`/TypeError 类错误；视觉以 CSS 与 DOM 结构为准。
3. **离线脚本的跨平台浮点说明**：脚本以标量 double 按与 numpy 完全相同的
   运算分组实现（`+,-,*,/` 逐操作舍入一致，`math.hypot/atan/degrees` 对应
   平台 libm），在本环境（Linux x86_64、glibc、Python 3.11，`python -I`）
   对题目固定栅格全量 262144 像素与 numpy 结果**零差异**；服务端按设计只
   校验格式/长度/哈希而不重算（离线计算本来就是外业电脑的贡献）。若在极端
   异构 libm 上出现恰好落在量化半整数边界的像素，理论上可能有 1 级差异；
   当前固定地形实测未出现。
4. **状态仍为单 Web 进程内存态**（与第一轮相同）：Web 重启后任务与离线包
   记录清空；未接 SQLite/Redis、无鉴权（面向本地/可信网络）。
5. 本工作区 git 索引处于平台归档留下的特殊状态（HEAD 含初始归档、索引为空、
   工作区文件为未跟踪/改动状态）；按规则**未执行 git commit**，全部交付在
   工作区；`.tooling/`（pip 引导、jsdom 安装、临时核对脚本）为环境脚手架，
   不属于产品代码，可随时删除（UI 冒烟在缺 jsdom 时会给出安装提示）。

## 10. 第二轮结论

题目新增的离线外业包能力已全部落地并在本环境实测通过：1～8 行带打包下载、
行带不足提示且不影响原分工、每轮单包待回传且包带锁定/其余照常派工（含并发
证据）、包内纯标准库命令在隔离模式下产出与 numpy 零差异的结果、上传四项
核对后整包原子收下、重复结果幂等一次、撤回的在线接活门控与撤回/重置后迟交
作废均有专门场景断言、混合产物 PNG 逐像素一致且既有编排 60 项回归全过、
Docker Compose 文件沿用且结构有效。唯一环境性缺口仍是沙箱内无法真正
`docker compose up` 与真实浏览器截图，已用同构进程拓扑 + jsdom 替代并标注。
