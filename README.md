# 地形坡度出图页（FastAPI + 3×3 Sobel + 可加入/排空的行带工作器 + 离线外业包）

用 FastAPI 提供地形出图网页：内置一份确定性高程栅格，用 **3×3 Sobel 算子**
计算坡度并渲染成 PNG；计算按**行带（band）**切分，由一个中央协调器派工给
多个工作器。第一台工作器先领走全部行带并逐带计算；第二台可以在**网页上一键
加入**，接手第一台“已经领到但还没开算”的行带。需要腾出某台工作器时发起
**排空下线**：它只算完手头当前行带，其余已领未算的行带立即转给另一台；
若没有任何同任务在线工作器能接活，排空请求被 **409 拒绝**，该工作器按原
分工继续。网页可实时调节每台工作器的行延迟（慢化），并查看每个行带的
派工/进度/完成状态与事件流。全部行带齐套、拼装校验通过后才发布 PNG；
分布式结果与单台整图计算**逐像素（实测连 PNG 字节）一致**。

**没有网络的外业电脑也能帮忙算坡度**：在出图页「离线外业包」面板填入要
派出的行带数（**1～8**），系统从**从未开算**的行带中打包下载一个 ZIP
（内含同一份高程、行带清单和一个**只用 Python 标准库**的计算命令
`compute_offline.py`）。断网电脑解压后运行 `python compute_offline.py`
即可算出结果 JSON，再回到网页上传；服务端核对包号、行带齐全与数据格式后
**整包一次收下**。每轮每任务最多一个包待回传，包内行带只等离线结果，其余
行带照常派工；行带不足会中文提示且不影响原分工。包丢了可在网页撤回——
**只有存在同任务在线工作器时才把行带收回在线分工**；撤回或重置后旧包迟交
一律作废；同一份结果传两次只计一次。混合离线/在线结果发布的 PNG 同样与
单机整图计算**逐像素一致**（实测 262144 像素零差异）。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 网页：      http://localhost:8000
# 接口文档：  http://localhost:8000/docs
# 成品 PNG：  ./output/slope.png（灰度，权威像素）
#             ./output/slope-color.png（彩色坡度图）
# 工作器日志：./output/logs/worker-1.log、worker-worker-2.log
```

`docker compose up` 会启动：

| 服务 | 作用 |
| --- | --- |
| `web` | FastAPI 网页 + 协调器（状态机/事件流/PNG 发布），端口 8000，带健康检查 |
| `worker1` | 第一台本地工作器（同一镜像），启动后注册并领取 `main` 任务全部 64 个行带 |

然后在网页右上角点击 **「＋ 网页加入第二台工作器」**：Web 服务会在自己的
容器内拉起一个真实的 `worker-2` 进程（`POST /api/workers/join`），并把
worker-1 名下约一半“已领未开算”的行带改派给它。

想让**没有网络的外业电脑**帮忙算坡度时，在网页右侧「离线外业包」面板填
`1～8` 个行带并打包下载 ZIP，按包内说明在断网电脑运行
`python compute_offline.py` 后回传结果即可（详见下文
[离线外业包](#离线外业包断网电脑帮忙算坡度18-行带)一节）；该功能全部走
HTTP，不需要为 Compose 增加服务或端口。

可选的“第二台是独立容器/另一台机器”方式（与网页按钮二选一，id 用
`worker-remote` 避免与网页加入的 `worker-2` 冲突）：

```bash
docker compose --profile remote up -d worker-remote
# 或在另一台机器上：
pip install -r requirements.txt
python -m terrain.worker --id worker-remote --api http://<web 主机>:8000 --job main
```

只启动网页、在宿主机跑第一台工作器（真正的“本地工作器”拓扑）：

```bash
docker compose up --build -d web
pip install -r requirements.txt
python -m terrain.worker --id worker-1 --api http://localhost:8000 --job main
# 然后打开 http://localhost:8000 点“加入第二台”
```

## 本地裸跑（无 Docker 时用于开发/核对）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# 终端 1：网页 + 协调器
uvicorn terrain.web.app:app --host 127.0.0.1 --port 8000

# 终端 2：第一台工作器
python -m terrain.worker --id worker-1 --api http://127.0.0.1:8000 --job main
# 浏览器打开 http://127.0.0.1:8000，点“加入第二台”
```

## 单台参考基线与自动化核对

```bash
# 单台整图计算，输出参考 PNG
python -m terrain.reference --out output/reference-slope.png \
    --color-out output/reference-slope-color.png

# 核心等价性测试（逐行/逐带 vs 整图，要求 bitwise 相等）
python tests/test_core.py          # 或 pytest tests/ -q

# 端到端核对：自动拉起真实工作器，演练加入/调速/排空受理/排空被拒/像素比对
python scripts/integration_check.py --profile isolated   # 两个隔离场景，33 项断言
python scripts/integration_check.py --profile main --spawn-w1  # 默认 main 全流程，27 项断言

# 离线外业包专项：自拉起服务+工作器+真实解压运行包内命令，61 项断言
python scripts/offline_package_check.py                 # 默认自起 127.0.0.1:8012
python scripts/offline_package_check.py --api http://127.0.0.1:8000  # 或对已运行服务

# 前端 DOM 冒烟（需 jsdom；开发核对用）：真实执行 app.js 走打包/上传/撤回
node scripts/offline_ui_smoke.js http://127.0.0.1:8000  # 18 项 DOM/交互断言
```

最近一次实测结果见 **[VERIFICATION.md](VERIFICATION.md)**（含离线包第二轮核对）。

## 离线外业包：断网电脑帮忙算坡度（1～8 行带）

网页右侧「**离线外业包 · 断网电脑也能算坡度**」面板是完整入口，后端协议如下。

### 网页操作流程

1. 在数字框填要派出的行带数（**1～8**，框旁实时显示当前“可打包未开算”数量），
   点「**打包并下载离线包**」。后端从该任务 `state=claimed`、从未 `running`、
   未被其他包锁定的行带中，按序号取前 N 个：
   - 成功 → 创建包 `op-<时间>-<随机>`，行带 owner 改为 `offline-pkg:<包号>`
     （画布/芯片上紫色叠加），ZIP 自动下载；
   - 数量不在 1～8 → HTTP 422（前端也会先拦）；
   - 已有一个 `pending` 包 → **409 `PACKAGE_ALREADY_PENDING`**（每轮最多一个
     待回传包，提示现有包号）；
   - 未开算行带不足 N → **409 `NOT_ENOUGH_UNSTARTED_BANDS`**，中文说明
     “只有 X 个，不足 N 个”，**不生成包、不改任何分工**，在线工作器继续原流程。
2. 把 `offline-package-<包号>.zip` 拷到断网电脑，解压到**新空目录**，确认有
   Python 3.8+，执行包里提供的命令：

   ```bash
   python compute_offline.py
   # 或显式指定：python compute_offline.py --pkg-dir <解压目录> --out result.json
   ```

   脚本**只用标准库**（`math`/`json`/`base64`/`hashlib`/`array`/`zip` 无关），
   读取 `elevation.bin`（服务端同一份 float64 小端高程）与 `manifest.json`，
   按与 `terrain/slope.py::slope_gray_row` 逐字相同的 Sobel 表达式/运算分组/
   量化顺序逐行计算，生成 `offline-result-<包号>.json`（每带 Base64 uint8 +
   SHA-256）。实测在 `python -I` 隔离模式下对 512×512 全 64 带产出的
   262144 个像素与 numpy 路径**零差异**。
3. 回到网页该包卡片点「**📤 上传离线结果 JSON**」，选择断网电脑生成的结果文件。
   服务端依次核对：包存在且属于本任务、包状态（待回传/已收下/已撤回/已作废）、
   结果包号一致、`bands` 非空、每带序号属于本包且不重复、Base64 合法、
   解码字节数恰为 `行数×列数`、可选 SHA-256 相符、**行带集合与包内完全一致**
   （缺带报 `PACKAGE_BANDS_INCOMPLETE` 并列出缺号，多带/重复/坏格式各有
   400 错误码与中文说明）。全部通过后在协调器锁内**一次原子收下整包**：
   各带 `claimed→done` 并入账，若此时 64 带齐套立即发布 PNG。
4. **幂等**：同一结果 JSON 再次上传（内容 SHA-256 相同）返回
   `idempotent=true`，不重复入账、不重复发事件；已收下但内容不同 → 409。
5. **撤回**：包丢失时点卡片「撤回包（包丢了）」。后端只在存在同任务、心跳
   存活、未排空的在线工作器时受理：把包内行带 `package_id` 清空、owner 改派
   给积压最少的在线工作器，状态 `withdrawn` 并记录接手者；若无接活方 →
   **409 `NO_ONLINE_WORKER`**，包保持 `pending`（网页红色横幅说明）。
   撤回成功后旧包的迟交上传一律 **409 `PACKAGE_WITHDRAWN`**。
6. **重置**任务会把该任务所有 `pending/accepted` 旧包置为 `void`，旧包迟交
   一律 **409 `PACKAGE_VOID`**；快照 `offline_packages` 保留历史卡片与状态。

### 离线包 ZIP 内容

| 文件 | 说明 |
| --- | --- |
| `manifest.json` | 包号、任务 id、epoch、栅格/坡度参数、包内行带 `[row_start,row_end)` 与期望字节数、结果格式说明 |
| `elevation.bin` | 协调器持有高程的 raw float64 小端字节（512×512×8 = 2,097,152 B），与 `/api/jobs/{id}/elevation` 同比特 |
| `compute_offline.py` | 纯标准库计算命令（仓库 `terrain/offline_compute.py` 原样打入；也可在仓库直接 `python terrain/offline_compute.py --pkg-dir <目录>` 调试） |
| `README-离线计算说明.txt` | 外业操作步骤与注意事项（中文） |

### 离线包 HTTP API

| 方法/路径 | 说明 |
| --- | --- |
| `POST /api/jobs/{id}/offline-packages` | body `{"count":1..8}`；201 返回包摘要（含 download/upload/withdraw URL）；不足/超限/已有待回传包 → 4xx + `code` |
| `GET /api/jobs/{id}/offline-packages` | 该任务全部包摘要 + `available_unstarted` 计数 |
| `GET /api/jobs/{id}/offline-packages/{pkg}/download` | 下载 ZIP（`application/zip`，`Content-Disposition` 带包号） |
| `POST /api/jobs/{id}/offline-packages/{pkg}/upload` | 上传结果 JSON；核对通过整包收下；重复同结果幂等；撤回/重置后迟交 409 |
| `POST /api/jobs/{id}/offline-packages/{pkg}/withdraw` | 撤回；无在线接活方 409 `NO_ONLINE_WORKER`，成功则收回行带给该 worker |

状态快照 `GET /api/jobs/{id}/state` 新增 `offline_packages[]`（每包状态/行带/
哈希/接手者/时间戳/URL）与 `offline_available`；每个 band 新增 `package_id`
字段；事件流新增 `offline_package_created/rejected/accepted/upload_rejected/
upload_duplicate/withdrawn/withdraw_rejected/voided`。

## 计算与一致性保证

- 内置栅格：`terrain/terrain.py::build_elevation` 用固定参数+固定种子生成
  512×512 `float64` 高程（缓坡、5 座固定山峰、蜿蜒河谷、种子谐波细节），
  任何实例生成结果相同；工作器也会通过 `GET /api/jobs/{id}/elevation`
  拉取协调器持有的同一份原始数组。
- Sobel（`terrain/slope.py`），边界 `edge` 复制：

  ```
  Gx = (z[i-1,j+1] + 2z[i,j+1] + z[i+1,j+1])
       - (z[i-1,j-1] + 2z[i,j-1] + z[i+1,j-1])
  Gy = (z[i+1,j-1] + 2z[i+1,j] + z[i+1,j+1])
       - (z[i-1,j-1] + 2z[i-1,j] + z[i-1,j+1])
  slope_deg = degrees(atan(hypot(Gx, Gy) / 50m))
  gray      = uint8(round(clip(slope_deg / 45°, 0, 1) * 255))
  ```

  色带 PNG 由固定 256 级 LUT 对 gray 着色。
- 每个输出行的像素只依赖自身 3×3 邻域；行带计算多取一行 halo，切回本带
  输出行，运算表达式与整图完全相同。`tests/test_core.py` 断言**每一行、
  每一个行带都与整图结果 `np.array_equal`**。
- 状态机保证每个行带只被领取一次：`claimed → running → done` 全部在协调器
  锁内原子迁移；结果上传校验 owner/状态/字节长度；发布时按行带顺序拼接，
  并要求 64 个带全部 done。
- 实测分布式产物与参考实现的 PNG **md5 相同**
  （`output/slope.png` 与 `output/reference-slope.png` 同为
  `e3befbc023dc7592d7709b3d5a4420e0`）。

## 协作协议（HTTP API 摘要）

| 方法/路径 | 说明 |
| --- | --- |
| `GET /` | 出图网页（`terrain/web/static/index.html`） |
| `GET /api/health` | 健康检查 |
| `POST /api/jobs` | 新建任务（可指定尺寸/带高/种子/初始工作器） |
| `POST /api/jobs/{id}/reset` | 同 id 重置（新 epoch） |
| `GET /api/jobs/{id}/state` | 网页轮询快照：任务、行带、工作器、事件 |
| `GET /api/jobs/{id}/spec` / `/elevation` | 工作器拉取配置与 float64 高程 |
| `GET /api/jobs/{id}/slope.png` / `slope-color.png` | 发布后的成品（未发布 404） |
| `POST /api/workers/register` | 工作器注册 |
| `POST /api/workers/join` | **网页加入第二台**：拉起子进程 + 行带再平衡 |
| `POST /api/workers/{id}/claim-next` | 原子领取本工作器名下最早的 claimed 带 |
| `POST /api/bands/{job}/{idx}/progress` | 逐行进度，响应带回当前行延迟（调速即时生效） |
| `POST /api/bands/{job}/{idx}/result` | 上传行带 uint8 Base64；齐套即发布 |
| `POST /api/workers/{id}/speed` | 设置 `delay_per_row_ms`（0–500） |
| `POST /api/workers/{id}/drain` | 排空下线；无接活方返回 **409 `NO_FALLBACK_WORKER`** |
| `POST /api/workers/{id}/drained` | 工作器排空完成后上报并退出 |
| `GET /api/workers/{id}/log` | 网页托管工作器的日志尾部 |
| `POST /api/jobs/{id}/offline-packages` | **离线包**：`{"count":1..8}` 从未开算行带打包；不足/已有待回传包 → 4xx |
| `GET /api/jobs/{id}/offline-packages` | 离线包列表 + 可派未开算带数 |
| `GET /api/jobs/{id}/offline-packages/{pkg}/download` | 下载离线包 ZIP（高程 + `compute_offline.py` + 清单 + 说明） |
| `POST /api/jobs/{id}/offline-packages/{pkg}/upload` | 上传离线结果 JSON；核包号/齐全/格式后整包收下；重复幂等；撤回/重置后 409 |
| `POST /api/jobs/{id}/offline-packages/{pkg}/withdraw` | 撤回离线包；有在线工作器才收回行带，否则 409 `NO_ONLINE_WORKER` |

## 目录结构

```
terrain/
  terrain.py            内置确定性高程栅格
  slope.py              Sobel/坡度量化/LUT/PNG（行、带、整图同一套函数）
  state.py              协调器：状态机、派工/接手/排空、离线包状态机、事件流、进程托管、发布
  offline_pkg.py        离线包 ZIP 构建（清单/高程/脚本/说明）与回传结果核对
  offline_compute.py    包内纯标准库计算命令（原样打入 ZIP，断网电脑 python compute_offline.py）
  worker.py             工作器进程
  reference.py          单台整图参考 CLI
  web/app.py            FastAPI 路由（含离线包 5 个端点）
  web/static/           网页 index.html / styles.css / app.js（离线包面板与上传/撤回交互）
scripts/integration_check.py  在线编排端到端演练与断言（加入/调速/排空/拒绝/像素）
scripts/offline_package_check.py  离线包端到端自测（61 项：打包/格式/幂等/撤回/重置/像素）
scripts/offline_ui_smoke.js    jsdom 执行真实 app.js 的离线面板 DOM 冒烟（18 项）
tests/test_core.py            像素等价性测试
tests/test_offline_package.py 离线包状态机/校验/ZIP 脚本等价/HTTP 测试（7 项）
Dockerfile  docker-compose.yml  requirements.txt
VERIFICATION.md               已实现功能 / 实测结果 / 未完成项（含离线包第二轮）
```
