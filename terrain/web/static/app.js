/* 地形坡度出图页前端：轮询协调器快照并渲染派工态势 / 工作器 / 事件 / 成品。 */
(() => {
  "use strict";

  const JOB = new URLSearchParams(location.search).get("job") || "main";
  const POLL_MS = 1000;

  const $ = (sel, root = document) => root.querySelector(sel);
  const canvas = $("#mapCanvas");
  const ctx = canvas.getContext("2d");
  const elevImg = new Image();
  let elevEpoch = null;
  let state = null;
  const cardEls = new Map(); // worker id -> card element
  const speedTimers = new Map();

  const OWNER_COLORS = {
    "worker-1": "#3b82f6",
    "worker-2": "#f59e0b",
  };

  function ownerColor(id) {
    if (OWNER_COLORS[id]) return OWNER_COLORS[id];
    let h = 0;
    for (const ch of String(id)) h = (h * 31 + ch.charCodeAt(0)) % 360;
    return `hsl(${h}, 70%, 52%)`;
  }

  function hexToRgba(color, alpha) {
    if (color.startsWith("hsl(")) {
      return color.replace("hsl(", "hsla(").replace(")", `, ${alpha})`);
    }
    const m = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(color);
    if (!m) return color;
    return `rgba(${parseInt(m[1], 16)}, ${parseInt(m[2], 16)}, ${parseInt(m[3], 16)}, ${alpha})`;
  }

  function fmtTime(ts) {
    if (!ts) return "--:--:--";
    const d = new Date(ts * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function fmtDuration(s) {
    if (s == null) return "-";
    if (s < 60) return `${s.toFixed(1)} 秒`;
    return `${Math.floor(s / 60)} 分 ${Math.round(s % 60)} 秒`;
  }

  let bannerTimer = null;
  function showBanner(message, kind = "info", sticky = false) {
    const box = $("#banner");
    $("#bannerText").textContent = message;
    box.className = `banner ${kind}`;
    if (bannerTimer) clearTimeout(bannerTimer);
    if (!sticky) {
      bannerTimer = setTimeout(() => box.classList.add("hidden"), 8000);
    }
  }
  $("#bannerClose").addEventListener("click", () => $("#banner").classList.add("hidden"));

  async function api(path, options = {}) {
    const opts = { headers: { "Content-Type": "application/json" }, ...options };
    if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    const r = await fetch(path, opts);
    let data = null;
    try { data = await r.json(); } catch (_) { /* non-json */ }
    if (!r.ok) {
      const err = new Error(data?.detail || data?.message || `HTTP ${r.status}`);
      err.status = r.status;
      err.code = data?.code;
      err.data = data;
      throw err;
    }
    return data;
  }

  // --------------------------------------------------------------- canvas
  elevImg.onload = () => { $("#canvasHint").classList.add("hidden"); drawMap(); };
  elevImg.onerror = () => {
    $("#canvasHint").textContent = "高程栅格加载失败";
  };

  function ensureElevImage(s) {
    const epoch = s.job.epoch;
    if (epoch === elevEpoch) return;
    elevEpoch = epoch;
    elevImg.src = `/api/jobs/${encodeURIComponent(JOB)}/elevation.png?epoch=${epoch}&t=${Date.now()}`;
  }

  function drawMap() {
    if (!state) return;
    const cfg = state.job.config;
    if (canvas.width !== cfg.cols) canvas.width = cfg.cols;
    if (canvas.height !== cfg.rows) canvas.height = cfg.rows;
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    if (elevImg.complete && elevImg.naturalWidth > 0) {
      ctx.drawImage(elevImg, 0, 0, W, H);
    } else {
      ctx.fillStyle = "#0b1220";
      ctx.fillRect(0, 0, W, H);
    }
    for (const b of state.bands) {
      const y = (b.row_start / cfg.rows) * H;
      const h = ((b.row_end - b.row_start) / cfg.rows) * H;
      const col = ownerColor(b.owner);
      if (b.state === "done") {
        ctx.fillStyle = hexToRgba(col, 0.10);
        ctx.fillRect(0, y, W, Math.max(h, 1));
      } else if (b.state === "running") {
        ctx.fillStyle = hexToRgba(col, 0.30);
        ctx.fillRect(0, y, W, Math.max(h, 1));
        const frac = b.progress_rows / (b.row_end - b.row_start);
        ctx.fillStyle = "rgba(255,255,255,0.6)";
        ctx.fillRect(0, y, W * frac, Math.max(h, 1));
      } else {
        ctx.fillStyle = hexToRgba(col, 0.22);
        ctx.fillRect(0, y, W, Math.max(h, 1));
      }
      ctx.strokeStyle = b.state === "running" ? "rgba(255,255,255,0.95)" : hexToRgba(col, 0.85);
      ctx.lineWidth = b.state === "running" ? 1.4 : 0.7;
      ctx.strokeRect(0.5, y + 0.5, W - 1, Math.max(h - 1, 1));
    }
  }

  // --------------------------------------------------------------- bands
  function renderBands(s) {
    const grid = $("#bandGrid");
    $("#bandCount").textContent = `共 ${s.job.band_total} 个行带 · 每带 ${s.job.config.band_rows} 行`;
    $("#progressText").textContent =
      `行带 ${s.job.band_done}/${s.job.band_total} · 输出行 ${s.job.rows_done}/${s.job.rows_total}`;
    // 只在数量变化时重建，避免无谓抖动
    if (grid.childElementCount !== s.bands.length) {
      grid.innerHTML = "";
      for (const b of s.bands) {
        const chip = document.createElement("div");
        chip.className = "chip";
        chip.dataset.index = b.index;
        chip.innerHTML =
          `<span class="chip-idx">#${b.index}</span>` +
          `<span class="chip-rows">行${b.row_start}–${b.row_end - 1}</span>` +
          `<span class="chip-bar"><i></i></span>`;
        grid.appendChild(chip);
      }
    }
    s.bands.forEach((b) => {
      const chip = grid.children[b.index];
      if (!chip) return;
      const col = ownerColor(b.owner);
      chip.style.setProperty("--owner", col);
      chip.className = `chip state-${b.state} owner-${b.owner}`;
      const frac = b.state === "done" ? 1 : b.progress_rows / (b.row_end - b.row_start);
      chip.querySelector(".chip-bar i").style.width = `${Math.round(frac * 100)}%`;
      const stateText = { claimed: "已派工未开算", running: `计算中 ${b.progress_rows}/${b.row_end - b.row_start} 行`, done: "已完成" }[b.state];
      chip.title = `行带 #${b.index}（输出行 ${b.row_start}–${b.row_end - 1}）\n` +
        `归属工作器：${b.owner}\n状态：${stateText}`;
    });
  }

  // ------------------------------------------------------------- workers
  const STATUS_TEXT = {
    idle: "在线待命",
    busy: "计算中",
    draining: "排空中",
    drained: "已排空",
    offline: "离线",
  };

  function ensureWorkerCard(w) {
    let card = cardEls.get(w.id);
    if (card) return card;
    card = document.createElement("div");
    card.className = "wcard";
    card.dataset.id = w.id;
    card.innerHTML =
      `<div class="wcard-head">
         <span class="wdot"></span>
         <span class="wname"></span>
         <span class="wbadge"></span>
       </div>
       <div class="wmeta"></div>
       <div class="speed-row">
         <span>慢化</span>
         <input type="range" min="0" max="300" step="10" value="40" aria-label="每行行延迟毫秒" />
         <span class="speed-val"></span>
       </div>
       <div class="wactions">
         <button class="btn btn-danger drain-btn" type="button">请求下线（只算完手头行带）</button>
         <button class="btn btn-neutral log-btn" type="button">查看日志</button>
       </div>
       <pre class="wlog hidden"></pre>`;
    $("#workerList").appendChild(card);
    cardEls.set(w.id, card);

    const slider = card.querySelector('input[type="range"]');
    const val = card.querySelector(".speed-val");
    slider.addEventListener("pointerdown", () => { slider.dataset.dragging = "1"; });
    window.addEventListener("pointerup", () => { slider.dataset.dragging = ""; });
    slider.addEventListener("input", () => {
      val.textContent = `${slider.value} ms/行`;
      clearTimeout(speedTimers.get(w.id));
      speedTimers.set(w.id, setTimeout(async () => {
        try {
          await api(`/api/workers/${encodeURIComponent(w.id)}/speed`, {
            method: "POST", body: { delay_per_row_ms: Number(slider.value) },
          });
        } catch (e) { showBanner(`调速失败：${e.message}`, "error"); }
      }, 250));
    });
    card.querySelector(".drain-btn").addEventListener("click", () => drainWorker(w.id));
    card.querySelector(".log-btn").addEventListener("click", async (ev) => {
      const pre = card.querySelector(".wlog");
      const hidden = pre.classList.toggle("hidden");
      ev.currentTarget.textContent = hidden ? "查看日志" : "收起日志";
      if (!hidden) {
        pre.textContent = "加载中…";
        try {
          const data = await api(`/api/workers/${encodeURIComponent(w.id)}/log?tail=160`);
          pre.textContent = data.log || "（暂无日志）";
          pre.scrollTop = pre.scrollHeight;
        } catch (e) { pre.textContent = `日志加载失败：${e.message}`; }
      }
    });
    return card;
  }

  function renderWorkers(s) {
    const list = $("#workerList");
    if (s.workers.length === 0) {
      list.innerHTML = `<p class="worker-empty">暂无工作器注册。第一台工作器由 Docker Compose 启动；或在仓库执行
        <code>python -m terrain.worker --id worker-1 --api http://localhost:8000</code>。</p>`;
      cardEls.clear();
      return;
    }
    // 移除已不存在的卡片
    for (const [id, el] of Array.from(cardEls.entries())) {
      if (!s.workers.find((w) => w.id === id)) { el.remove(); cardEls.delete(id); }
    }
    for (const w of s.workers) {
      const card = ensureWorkerCard(w);
      card.querySelector(".wname").textContent = w.id;
      const dot = card.querySelector(".wdot");
      const badge = card.querySelector(".wbadge");
      dot.className = `wdot st-${w.status}`;
      badge.className = `wbadge st-${w.status}`;
      badge.textContent = STATUS_TEXT[w.status] || w.status;
      const bandTxt = w.current_band != null ? `行带 #${w.current_band}` : "无手头行带";
      card.querySelector(".wmeta").textContent =
        `任务 ${w.job_id || "-"} · pid ${w.pid ?? "-"} · ${bandTxt} · 心跳 ${w.last_seen_age_s}s 前` +
        (w.spawned ? " · 网页托管进程" : " · 外部进程");
      const slider = card.querySelector('input[type="range"]');
      const val = card.querySelector(".speed-val");
      if (document.activeElement !== slider && slider.dataset.dragging !== "1") {
        slider.value = String(w.delay_per_row_ms);
      }
      val.textContent = `${slider.value} ms/行`;
      const drainBtn = card.querySelector(".drain-btn");
      drainBtn.disabled = w.status === "draining" || w.status === "drained" || w.status === "offline";
      drainBtn.textContent = w.drain_requested && w.status === "draining"
        ? "排空中（算完当前行带即退出）…"
        : "请求下线（只算完手头行带）";
    }
  }

  async function drainWorker(id) {
    const ok = window.confirm(
      `请求工作器 ${id} 下线（排空）？\n\n` +
      `· 该工作器只算完手头正在计算的行带；\n` +
      `· 它已领取但尚未开算的其余行带会立即转给另一个同任务在线工作器；\n` +
      `· 若没有其他工作器能接活，请求将被拒绝，${id} 按原分工继续。`,
    );
    if (!ok) return;
    try {
      const r = await api(`/api/workers/${encodeURIComponent(id)}/drain`, { method: "POST" });
      const n = r.transferred?.length ?? 0;
      showBanner(
        `排空已受理：${id} 算完当前行带后退出；${n} 个未开算行带已立即转给 ${r.target}。`,
        "success",
      );
      await refresh();
    } catch (e) {
      if (e.status === 409) {
        showBanner(`下线被拒绝（${e.code || "NO_FALLBACK_WORKER"}）：${e.message}。${id} 按原分工继续计算。`, "error", true);
      } else {
        showBanner(`排空请求失败：${e.message}`, "error", true);
      }
    }
  }

  // --------------------------------------------------------------- events
  const EVENT_TEXT = {
    job_created: (e) => `任务 ${e.job_id} 创建：${e.config?.rows}×${e.config?.cols}，行带 ${e.config?.band_count} 个`,
    dispatch_initial: (e) => `初始派工：全部 ${e.band_count} 个行带（输出行 ${e.row_start}–${e.row_end}）归 ${e.worker} 领取`,
    worker_registered: (e) => `工作器 ${e.worker} 注册上线（pid ${e.pid ?? "-"}）`,
    worker_joined: (e) => `🌐 网页加入第二台工作器 ${e.worker}（pid ${e.pid}）`,
    join_takeover: (e) => `🤝 中途接手：${e.new_worker} 从 ${e.donor} 接管 ${e.band_count} 个“已领未开算”行带 [#${(e.bands || []).join(", #")}]`,
    band_started: (e) => `▶ 行带 #${e.band}（输出行 ${e.row_start}–${e.row_end - 1}）由 ${e.worker} 开算`,
    band_done: (e) => `✓ 行带 #${e.band} 由 ${e.worker} 完成（${e.bytes} 字节，用时 ${e.elapsed_s}s）`,
    speed_changed: (e) => `工作器 ${e.worker} 行延迟调整为 ${e.delay_per_row_ms} ms/行`,
    drain_accepted: (e) => `⏏ 排空受理：${e.worker} 只算完手头行带 #${e.current_band ?? "-"}；${e.transfer_count} 个剩余行带 [#${(e.transferred || []).join(", #")}] 立即转给 ${e.target}`,
    drain_rejected: (e) => `⛔ 排空拒绝：${e.worker} 找不到可接活的另一台（${e.reason}），按原分工继续`,
    worker_drained: (e) => `工作器 ${e.worker} 已完成排空并退出`,
    worker_stopped: (e) => `工作器 ${e.worker} 被停止`,
    worker_exited: (e) => `工作器 ${e.worker} 进程退出（returncode ${e.returncode}）`,
    worker_offline_timeout: (e) => `工作器 ${e.worker} 心跳超时，标记离线（${e.last_seen_age_s}s）`,
    job_published: (e) => `🎉 全图 ${e.band_count} 个行带齐套（${e.rows}×${e.cols}，耗时 ${e.duration_s}s，参与：${(e.workers || []).join("、")}），坡度 PNG 已发布`,
  };

  function renderEvents(s) {
    const log = $("#eventLog");
    const events = [...s.events].reverse();
    if (log.childElementCount === events.length && log.dataset.lastSeq === String(s.events.at(-1)?.seq ?? 0)) return;
    log.dataset.lastSeq = String(s.events.at(-1)?.seq ?? 0);
    log.innerHTML = events.map((e) => {
      const text = (EVENT_TEXT[e.kind] || ((x) => x.kind))(e);
      return `<div class="ev kind-${e.kind}"><time>${fmtTime(e.t)}</time><span>${text}</span></div>`;
    }).join("");
  }

  // --------------------------------------------------------------- result
  function renderResult(s) {
    const pill = $("#publishState");
    const box = $("#resultBox");
    if (!s.job.published_at) {
      pill.className = "pill pill-run";
      pill.textContent = `计算中 ${s.job.band_done}/${s.job.band_total}`;
      box.innerHTML = `<p class="muted">全部行带完成、拼装并通过长度/顺序校验后，坡度 PNG 才会发布。每个输出行只计算一次。</p>
        <div class="result-stats">
          <div><b>${s.job.band_done}/${s.job.band_total}</b>已完成行带</div>
          <div><b>${s.job.rows_done}/${s.job.rows_total}</b>已完成输出行</div>
        </div>`;
      return;
    }
    pill.className = "pill pill-ok";
    pill.textContent = `已发布 ${fmtTime(s.job.published_at)}`;
    const cacheBust = `?t=${s.job.published_at}`;
    const workers = [...new Set(s.bands.map((b) => b.owner))];
    box.innerHTML =
      `<img class="result-img" alt="彩色坡度 PNG" src="${s.urls.slope_color}${cacheBust}" />
       <div class="result-links">
         <a class="btn btn-primary" href="${s.urls.slope_color}${cacheBust}" download="slope-color.png">下载彩色坡度 PNG</a>
         <a class="btn btn-neutral" href="${s.urls.slope_gray}${cacheBust}" download="slope.png">下载灰度坡度 PNG（权威像素）</a>
       </div>
       <div class="result-stats">
         <div><b>${s.job.config.cols}×${s.job.config.rows}</b>栅格尺寸（列×行）</div>
         <div><b>${s.job.band_total}</b>行带数（每带 ${s.job.config.band_rows} 行）</div>
         <div><b>${fmtDuration(s.job.duration_s)}</b>任务总耗时</div>
         <div><b>${workers.join("、")}</b>实际参与工作器</div>
       </div>
       <p class="muted">分布式拼装结果与 <code>python -m terrain.reference</code> 单台整图计算逐像素一致（见 VERIFICATION.md）。</p>`;
  }

  function renderHeader(s) {
    const pill = $("#jobPill");
    if (s.job.status === "published") {
      pill.className = "pill pill-ok";
      pill.textContent = `● 任务 ${s.job.id} 已发布 · ${s.job.band_total} 行带`;
    } else {
      pill.className = "pill pill-run";
      pill.textContent = `● 任务 ${s.job.id} 计算中 · ${s.job.band_done}/${s.job.band_total} 行带`;
    }
  }

  async function refresh() {
    try {
      state = await api(`/api/jobs/${encodeURIComponent(JOB)}/state`);
      renderHeader(state);
      ensureElevImage(state);
      renderBands(state);
      renderWorkers(state);
      renderEvents(state);
      renderResult(state);
      drawMap();
    } catch (e) {
      $("#jobPill").className = "pill pill-err";
      $("#jobPill").textContent = `协调器连接失败：${e.message}`;
    }
  }

  $("#joinBtn").addEventListener("click", async () => {
    const btn = $("#joinBtn");
    btn.disabled = true;
    try {
      const r = await api("/api/workers/join", {
        method: "POST",
        body: { job_id: JOB, worker_id: "worker-2" },
      });
      showBanner(
        r.created
          ? `第二台工作器 ${r.worker_id} 已在网页后端拉起（pid ${r.pid}），正在接管第一台“已领未开算”的行带。`
          : `工作器 ${r.worker_id} 已在运行，无需重复加入。`,
        "success",
      );
      await refresh();
    } catch (e) {
      showBanner(`加入第二台工作器失败：${e.message}`, "error", true);
    } finally {
      btn.disabled = false;
    }
  });

  $("#resetBtn").addEventListener("click", async () => {
    const ok = window.confirm("重置当前任务？现有行带状态与事件将清空（工作器会跟随新 epoch 继续领工）。");
    if (!ok) return;
    try {
      await api(`/api/jobs/${encodeURIComponent(JOB)}/reset`, { method: "POST", body: {} });
      elevEpoch = null;
      cardEls.clear();
      $("#workerList").innerHTML = "";
      showBanner("任务已重置为全新 64 行带，worker-1 将重新领取全部行带。", "info");
      await refresh();
    } catch (e) {
      showBanner(`重置失败：${e.message}`, "error", true);
    }
  });

  $("#refreshBtn").addEventListener("click", refresh);

  refresh();
  setInterval(refresh, POLL_MS);
})();
