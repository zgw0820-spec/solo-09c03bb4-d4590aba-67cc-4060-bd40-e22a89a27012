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
