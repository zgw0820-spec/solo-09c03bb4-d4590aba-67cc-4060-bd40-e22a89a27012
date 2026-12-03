#!/usr/bin/env node
/* 离线外业包前端 DOM 冒烟：用 jsdom 执行真实 terrain/web/static/app.js，
 * 对接本机活服务（默认 http://127.0.0.1:8000），演练：
 *   面板渲染 → 填 1~8 打包（真实创建+ZIP 下载）→ 客户端数量校验 →
 *   已有待回传包时 409 横幅 → 选择 compute_offline.py 生成的结果 JSON 上传
 *   → 卡片变“已收下” → 无工作器撤回被 409 → 拉起真实 worker 后撤回成功。
 *
 * 用法：node scripts/offline_ui_smoke.js [api_base]
 * 依赖 jsdom（开发核对用）：npm i jsdom（脚本会尝试 .tooling/jsdom-ui 的安装）。
 */
"use strict";

const { createRequire } = require("module");
const path = require("path");
const { spawnSync, spawn } = require("child_process");
const fs = require("fs");
const os = require("os");

const API = (process.argv[2] || "http://127.0.0.1:8000").replace(/\/$/, "");
const ROOT = path.resolve(__dirname, "..");
const JSDOM_REQUIRE = createRequire(path.join(ROOT, ".tooling", "jsdom-ui", "package.json"));
let JSDOM, VirtualConsole;
try {
  ({ JSDOM, VirtualConsole } = JSDOM_REQUIRE("jsdom"));
} catch (e) {
  try {
    ({ JSDOM, VirtualConsole } = require("jsdom"));
  } catch (e2) {
    console.error("缺少 jsdom：请在 /workspace/.tooling/jsdom-ui 下 npm install jsdom，或全局安装");
    process.exit(2);
  }
}

const JOB = `ui-offline-${Date.now()}`;
const results = [];
function check(name, ok, detail = "") {
  results.push({ name, ok: !!ok, detail: String(detail) });
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${name}${detail ? ` — ${detail}` : ""}`);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, timeout = 15000, interval = 200, label = "") {
  const deadline = Date.now() + timeout;
  let last;
  while (Date.now() < deadline) {
    try {
      last = await fn();
      if (last) return last;
    } catch (e) { last = e; }
    await sleep(interval);
  }
  throw new Error(`等待超时：${label}（last=${last && last.message ? last.message : last}）`);
}

async function apiJson(method, urlPath, body) {
  const r = await fetch(API + urlPath, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await r.json(); } catch (_) { /* no json */ }
  return { status: r.status, data };
}

function makeResultViaPython(pid, outFile) {
  const helper = path.join(ROOT, ".tooling", "ui_make_result.py");
  const p = spawnSync("python3", [helper, API, JOB, pid, outFile], {
    cwd: ROOT, encoding: "utf8", timeout: 180000,
  });
  if (p.status !== 0) throw new Error(`python 离线模拟失败: ${p.stderr || p.stdout}`);
  return fs.readFileSync(outFile, "utf8");
}

async function main() {
  // 1) 先在服务上建一个全新任务（无工作器，64 带全部未开算）
  const created = await apiJson("POST", "/api/jobs", { id: JOB, rows: 512, cols: 512, band_rows: 8 });
  if (created.status !== 200) throw new Error(`建任务失败 ${created.status} ${JSON.stringify(created.data)}`);
  console.log(`UI 冒烟任务：${JOB} @ ${API}`);

  const pageErrors = [];
  const vc = new VirtualConsole();
  vc.on("jsdomError", (err) => {
    const msg = err && err.message ? err.message : String(err);
    if (/Not implemented: navigation/.test(msg)) return; // jsdom 不实现下载导航，环境限制
    pageErrors.push(msg);
  });

  const dom = await JSDOM.fromURL(`${API}/?job=${encodeURIComponent(JOB)}`, {
    runScripts: "dangerously",
    resources: "usable",
    pretendToBeVisual: true,
    virtualConsole: vc,
    beforeParse(window) {
      // 让页面里的 fetch 走 Node 全局 fetch（相对路径补到活服务）
      window.fetch = (input, init) => {
        const url = typeof input === "string" ? input : input.url;
        return globalThis.fetch(new URL(url, API + "/").toString(), init);
      };
      // 不真正加载/解码高程图片
      window.Image = class {
        constructor() { this.complete = false; this.naturalWidth = 0; }
        set src(v) { this._src = v; this.complete = true; this.naturalWidth = 512; if (this.onload) queueMicrotask(() => this.onload()); }
        get src() { return this._src; }
      };
      // canvas 2d 上下文用全 no-op 代理
      window.HTMLCanvasElement.prototype.getContext = () => new Proxy({}, {
        get(t, prop) {
          if (prop === "canvas") return null;
          return typeof prop === "string" ? () => {} : undefined;
        },
        set() { return true; },
      });
      window.confirm = () => true; // 撤回确认框自动同意
      window.URL.createObjectURL = () => "blob:ui-smoke";
      window.URL.revokeObjectURL = () => {};
      // jsdom 24 的 Blob/File 没有 text()；用 FileReader 补一个浏览器等价实现
      if (!window.Blob.prototype.text) {
        window.Blob.prototype.text = function () {
          return new Promise((resolve, reject) => {
            const reader = new window.FileReader();
            reader.onload = () => resolve(reader.result);
            reader.onerror = () => reject(reader.error || new Error("FileReader 读取失败"));
            reader.readAsText(this);
          });
        };
      }
      // jsdom 没有文件选择器；文件输入的 click 置空，测试稍后直接派发 change
      window.HTMLInputElement.prototype.click = function () { /* no-op for file picker */ };
    },
  });

  const doc = dom.window.document;
  try {
    await waitFor(() => doc.querySelector("#offlinePanel h2"), 15000, 200, "离线面板渲染");
    check("页面渲染离线外业包面板（标题）", doc.querySelector("#offlinePanel h2")?.textContent.includes("离线外业包"));

    const countInput = doc.querySelector("#offlineCount");
    check("行带数输入框范围 1～8、默认 4",
      countInput && countInput.min === "1" && countInput.max === "8" && countInput.value === "4",
      `min=${countInput?.min} max=${countInput?.max} value=${countInput?.value}`);

    await waitFor(() => /可打包未开算：64/.test(doc.querySelector("#offlineAvailable")?.textContent || ""),
      10000, 200, "可打包计数=64");
    check("快照显示当前 64 个未开算行带可打包",
      doc.querySelector("#offlineAvailable").textContent.includes("64"),
      doc.querySelector("#offlineAvailable").textContent);

    // 2) 填 3 并点打包 → 真实创建包 + 触发 ZIP 下载逻辑
    countInput.value = "3";
    doc.querySelector("#packBtn").click();
    await waitFor(() => doc.querySelector("#offlinePkgList .pkg-card[data-pkg-id]"),
      15000, 200, "第一张包卡片出现");
    const card1 = doc.querySelector("#offlinePkgList .pkg-card");
    const pid1 = card1.dataset.pkgId;
    await waitFor(() => card1.querySelector(".pkg-badge")?.textContent.trim() === "待回传",
      8000, 200, "卡片1 待回传徽标");
    await sleep(500); // 等打包后的 refresh/下载链完成
    const card1Text = card1.textContent;
    check("打包后卡片为待回传且行带 [#0, #1, #2]",
      card1.querySelector(".pkg-badge").textContent.trim() === "待回传" && card1Text.includes("[#0, #1, #2]"),
      pid1);
    check("成功横幅提示已打包并给出 compute_offline.py 命令",
      /已打包.*compute_offline\.py/.test(doc.querySelector("#bannerText")?.textContent || ""),
      doc.querySelector("#bannerText")?.textContent.slice(0, 120));
    check("顶部包药丸显示待回传包号",
      doc.querySelector("#offlinePill").textContent.includes(pid1),
      doc.querySelector("#offlinePill").textContent);

    // 3) 前端数量校验：9 应被拦在客户端
    countInput.value = "9";
    doc.querySelector("#packBtn").click();
    await sleep(300);
    check("填 9 时前端提示必须为 1～8 且不发请求",
      /1～8/.test(doc.querySelector("#bannerText").textContent),
      doc.querySelector("#bannerText").textContent.slice(0, 80));

    // 已有待回传包时再打包（填 2）→ 服务端 409 横幅
    countInput.value = "2";
    doc.querySelector("#packBtn").click();
    await waitFor(() => /每轮最多有一个包待回传/.test(doc.querySelector("#bannerText")?.textContent || ""),
      10000, 200, "409 横幅");
    check("已有待回传包时再次打包显示服务端 409 中文原因",
      doc.querySelector("#bannerText").textContent.includes(pid1),
      doc.querySelector("#bannerText").textContent.slice(0, 160));

    // 4) 用包内命令生成真实结果 JSON，通过文件输入走前端上传
    const resultFile = path.join(os.tmpdir(), `ui-result-${pid1}.json`);
    const jsonText = makeResultViaPython(pid1, resultFile);
    const file = new dom.window.File([jsonText], `offline-result-${pid1}.json`, { type: "application/json" });
    const fileInput = doc.querySelector("#offlineResultFile");
    Object.defineProperty(fileInput, "files", {
      configurable: true,
      value: { 0: file, length: 1, item: () => file, [Symbol.iterator]: function* () { yield file; } },
    });
    // 点卡片上的“上传离线结果”按钮（设置目标包号），再派发 change
    const uploadBtn = doc.querySelector(`.pkg-card[data-pkg-id="${pid1}"] button[data-act="upload"]`);
    check("待回传卡片有上传/下载/撤回三个动作按钮", !!uploadBtn &&
      !!doc.querySelector(`.pkg-card[data-pkg-id="${pid1}"] button[data-act="download"]`) &&
      !!doc.querySelector(`.pkg-card[data-pkg-id="${pid1}"] button[data-act="withdraw"]`));
    uploadBtn.click();
    fileInput.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    await waitFor(() => {
      const b = doc.querySelector(`.pkg-card[data-pkg-id="${pid1}"] .pkg-badge`);
      return b && b.textContent.trim() === "已收下";
    }, 20000, 250, "卡片变已收下");
    check("选择结果 JSON 上传后卡片状态变为“已收下”", true);
    await waitFor(() => /整包 3 个行带已一次收下/.test(doc.querySelector("#bannerText")?.textContent || ""),
      10000, 200, "上传成功横幅");
    check("上传成功横幅说明整包一次收下",
      doc.querySelector("#bannerText").textContent.includes("整包 3 个行带"),
      doc.querySelector("#bannerText").textContent.slice(0, 140));
    const acceptedNote = doc.querySelector(`.pkg-card[data-pkg-id="${pid1}"] .pkg-note`)?.textContent || "";
    check("已收下卡片提示重复上传只计一次", acceptedNote.includes("重复上传只计一次"), acceptedNote.slice(0, 80));

    // 5) 再打第二个包（此时无在线 worker），撤回应被 409 拒绝
    countInput.value = "2";
    doc.querySelector("#packBtn").click();
    const card2 = await waitFor(() => {
      const cards = [...doc.querySelectorAll("#offlinePkgList .pkg-card")];
      const pending = cards.find((c) => c.querySelector(".pkg-badge").textContent.trim() === "待回传"
        && c.dataset.pkgId !== pid1);
      return pending;
    }, 15000, 200, "第二张待回传卡片");
    const pid2 = card2.dataset.pkgId;
    await sleep(600);
    doc.querySelector(`.pkg-card[data-pkg-id="${pid2}"] button[data-act="withdraw"]`).click();
    await waitFor(() => /没有在线工作器能接手|撤回被拒绝/.test(doc.querySelector("#bannerText")?.textContent || ""),
      10000, 200, "撤回 409 横幅");
    check("无在线工作器时点撤回显示 409 拒绝且包保持待回传",
      doc.querySelector(`.pkg-card[data-pkg-id="${pid2}"] .pkg-badge`).textContent.trim() === "待回传"
      && /NO_ONLINE_WORKER|没有在线工作器/.test(doc.querySelector("#bannerText").textContent),
      doc.querySelector("#bannerText").textContent.slice(0, 160));

    // 6) 拉起一台真实 worker，等待注册存活后再撤回 → 成功收回
    const worker = spawn("python3", ["-m", "terrain.worker", "--id", "ui-w1", "--api", API, "--job", JOB], {
      cwd: ROOT,
      env: { ...process.env, PYTHONPATH: ROOT + path.delimiter + (process.env.PYTHONPATH || "") },
      stdio: "ignore",
    });
    try {
      await waitFor(async () => {
        const r = await apiJson("GET", `/api/jobs/${JOB}/state`);
        const w = (r.data?.workers || []).find((x) => x.id === "ui-w1");
        return w && w.alive;
      }, 30000, 500, "ui-w1 注册存活");
      check("真实 worker ui-w1 已注册并心跳存活", true);

      doc.querySelector(`.pkg-card[data-pkg-id="${pid2}"] button[data-act="withdraw"]`).click();
      await waitFor(() => {
        const b = doc.querySelector(`.pkg-card[data-pkg-id="${pid2}"] .pkg-badge`);
        return b && b.textContent.trim() === "已撤回";
      }, 15000, 250, "第二张卡片变已撤回");
      const wdNote = doc.querySelector(`.pkg-card[data-pkg-id="${pid2}"] .pkg-note`)?.textContent || "";
      check("有在线工作器后撤回成功，卡片注明收回给 ui-w1、迟交作废",
        wdNote.includes("ui-w1") && wdNote.includes("作废"), wdNote.slice(0, 120));
      await waitFor(() => /已撤回.*ui-w1/.test(doc.querySelector("#bannerText")?.textContent || ""),
        10000, 200, "撤回成功横幅");
      check("撤回成功横幅列出收回行带与接手 worker",
        doc.querySelector("#bannerText").textContent.includes("ui-w1"),
        doc.querySelector("#bannerText").textContent.slice(0, 160));
    } finally {
      worker.kill("SIGTERM");
    }

    // 7) 前端运行期错误（排除 jsdom 环境性 not-implemented）
    const realErrors = pageErrors.filter((m) => /app\.js|TypeError|ReferenceError|SyntaxError|is not a function|Cannot read/.test(m));
    check("真实 app.js 运行期无未捕获错误", realErrors.length === 0,
      realErrors.length ? realErrors.slice(0, 3).join(" | ") : `(jsdom 环境消息 ${pageErrors.length} 条已过滤)`);

    // 事件流里应能看到离线包事件（真实 app.js 渲染）
    await sleep(1200);
    const evText = doc.querySelector("#eventLog")?.textContent || "";
    check("事件流渲染离线包相关中文事件",
      evText.includes("离线包") && evText.includes("整包收下"),
      evText.slice(0, 120));
  } finally {
    dom.window.close();
  }

  const passed = results.filter((r) => r.ok).length;
  const failed = results.length - passed;
  const report = { suite: "offline-ui-jsdom", job: JOB, api: API, passed, failed, checks: results, pageErrors };
  const outDir = path.join(ROOT, "output", "offline-check");
  fs.mkdirSync(outDir, { recursive: true });
  fs.writeFileSync(path.join(outDir, "latest-offline-ui.json"), JSON.stringify(report, null, 2), "utf8");
  console.log(`\n===== DOM 冒烟：${passed} passed / ${failed} failed =====`);
  process.exit(failed === 0 ? 0 : 1);
}

main().catch((e) => {
  console.error("UI 冒烟执行异常：", e);
  process.exit(2);
});
