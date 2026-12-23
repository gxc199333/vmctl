/* vmctl 通用控制台前端（零构建、原生 JS）。
 *
 * 与旧实现的根本区别：本文件不含任何业务场景字面量——分组、动作、工作流、日志源
 * 全部在启动时从 GET /api/config 读取并动态渲染，资源来自 /api/resources，任务走
 * 白名单 POST /api/tasks，实时事件由 /api/stream（SSE）推送。换一个 profile 即换一套界面，
 * 前端源码无需改动。
 */
(function () {
  "use strict";

  var TOKEN_KEY = "vmctl_console_token";
  var PREFS_KEY = "vmctl_console_prefs";

  var state = {
    token: sessionStorage.getItem(TOKEN_KEY) || "",
    config: null,
    resources: [],
    resById: {},
    tasks: {},        // id -> 完整任务
    order: [],        // 最新在前
    activity: { current: null, queue: [] },
    slotTask: { actions: "", workflows: "" },
    evtSrc: null,
    currentView: "overview",
    logMeta: null,       // GET /api/logs/meta 自描述（视图/默认值/范围/落盘）
    logLive: {},         // scope -> {running, interval, updated_at, nodes}
    logScope: "",        // 当前选中的日志视图（分段按钮，不绑定资源组）
    logFilter: "",       // 实时视图客户端过滤关键字（已 lower）
    logAssembled: true,  // 503 后置 false，日志页保持空态且不再轮询
    logVoice: true,      // 监控期间发现此前未见的 SSH 公钥时语音告警
    logVoiceArmed: {},   // scope -> 是否已建立公钥基线，避免把存量密钥当新增
    logKnownKeys: {},    // scope -> {nodes: 已建立基线的节点, keys: 节点公钥指纹}
    logAudioCtx: null,
    logAudioUnlocked: false,
    logVoiceCooldown: 0
  };

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $all(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  /* ---------------- 日志行内编码按需解码（只作用于弹窗展示，不改原始日志/落盘） ----------------
     覆盖无状态、有明确签名的九类：MySQL 0x hex、URL 编码、CHAR()/CHR()、UNHEX()/HEXTORAW()、
     \uXXXX/\u{码点}、\xNN/\x{NN} 十六进制转义、HTML 实体、Base64(候选)、
     PowerShell -EncodedCommand(UTF-16LE base64)。
     点击一次即由 autoDecode 自动 BFS 逐层剥到底，无需手动"继续解码"；
     拼接/加密类不在能力范围内，识别不到时如实提示，不硬猜。 */
  function bytesToText(bytes) {
    try {
      return new TextDecoder("utf-8", { fatal: false }).decode(Uint8Array.from(bytes));
    } catch (e) {
      try { return bytes.map(function (b) { return String.fromCharCode(b); }).join(""); }
      catch (e2) { return ""; }
    }
  }
  // 可打印率：过滤解码出二进制乱码的候选（tab/CR/LF 视为可打印，UTF-8 替换符按不可打印计）
  function printableRatio(s) {
    if (!s) return 0;
    var ok = 0;
    for (var i = 0; i < s.length; i++) {
      var c = s.charCodeAt(i);
      if (c === 0xFFFD) continue;
      if (c >= 0x20 || c === 9 || c === 10 || c === 13) ok++;
    }
    return ok / s.length;
  }
  function b64ToBytes(b64) {
    var bin = atob(b64), out = [];
    for (var i = 0; i < bin.length; i++) out.push(bin.charCodeAt(i) & 0xff);
    return out;
  }
  // 严格 UTF-8：非法序列返回 null（区别于 bytesToText 的宽容替换，用于候选可信度校验）
  function utf8Strict(bytes) {
    try {
      return new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(bytes));
    } catch (e) {
      return null;
    }
  }
  // HTML 实体解码：用 textarea 的 textContent 能力，纯文本环境不会执行任何标签/脚本。
  // 仅解码数字实体（&#..;/&#x..;）与白名单命名实体；& 在 SQL 里是位运算符，白名单避免误伤
  var HTML_ENTITY_RE = /&#x[0-9a-fA-F]{2,};|&#\d{2,};|&(?:amp|lt|gt|quot|apos|nbsp|copy|reg|hellip);/g;
  function decodeHtmlEntities(s) {
    var ta = document.createElement("textarea");
    return s.replace(HTML_ENTITY_RE, function (ent) {
      ta.innerHTML = ent;
      return ta.value;
    });
  }
  // 返回 [{enc, out}]；同一编码在一行内出现多次时一次性全部替换
  function decodeCandidates(text) {
    text = String(text == null ? "" : text);
    var out = [], m, seen = {};
    // fold=true 表示该候选只是包装/控制字符改写（如纯 CHAR(13)/CHAR(10) 换行），
    // autoDecode 静默折叠、不占解码层；DECODE_SIG 也不会为此类行挂按钮
    function push(enc, decoded, fold) {
      if (decoded && decoded !== text && printableRatio(decoded) >= 0.9 && !seen[enc]) {
        seen[enc] = 1;
        out.push({ enc: enc, out: decoded, fold: !!fold });
      }
    }
    // 1. MySQL hex 字面量 0x..（偶数位、至少 2 字节）
    if (/0x[0-9a-fA-F]{4,}/.test(text)) {
      push("hex (0x)", text.replace(/0x([0-9a-fA-F]+)/g, function (all, h) {
        if (h.length % 2 !== 0 || h.length < 4) return all;
        var bytes = [];
        for (var i = 0; i < h.length; i += 2) bytes.push(parseInt(h.substr(i, 2), 16));
        return bytesToText(bytes);
      }));
    }
    // 2. URL 编码（要求至少两个 %XX 连续，降低普通链接误判）
    if (/%[0-9a-fA-F]{2}(?:[^%]*%[0-9a-fA-F]{2})?/.test(text) && /(?:%[0-9a-fA-F]{2}.*){2}/.test(text)) {
      try { push("URL 编码", decodeURIComponent(text)); } catch (e) { /* 非法序列跳过 */ }
    }
    // 3. MySQL CHAR(..) / Oracle CHR(..)
    //    区分包装型（参数全是 0-31 控制字符，如 CHAR(13)/CHAR(10) 换行）与载荷型（含可打印字节，
    //    如 CHAR(115,121,115,...) 拼 sys_eval）：前者仅静默折叠、不挂按钮；后者作为正常解码层
    var charRe = /\bCH(?:AR(?:_UTF8(?:MB4)?)?|R)\s*\(([0-9\s,]+)\)/gi;
    if (charRe.test(text)) {
      charRe.lastIndex = 0;
      var charFold = true, cm;
      while ((cm = charRe.exec(text)) !== null) {
        var hasPrintable = cm[1].split(",").some(function (n) {
          var v = parseInt(n, 10);
          return !isNaN(v) && (v & 0xff) >= 32;
        });
        if (hasPrintable) { charFold = false; break; }
      }
      charRe.lastIndex = 0;
      push("CHAR()/CHR()", text.replace(charRe, function (all, nums) {
        var bytes = nums.split(",").map(function (n) { return parseInt(n, 10) & 0xff; })
          .filter(function (n) { return !isNaN(n); });
        return bytes.length ? bytesToText(bytes) : all;
      }), charFold);
    }
    // 4. \uXXXX / \u{码点}（至少两个，避免误匹配单个）；兼容 JSON 落盘后反斜杠被转义成 \\u
    var uRe = /\\{1,2}u(?:\{[0-9a-fA-F]{2,8}\}|[0-9a-fA-F]{4})/g;
    if (uRe.test(text)) {
      uRe.lastIndex = 0;
      push("\\uXXXX", text.replace(uRe, function (all) {
        var inner = all.match(/\{([0-9a-fA-F]+)\}|([0-9a-fA-F]{4})$/);
        return String.fromCodePoint(parseInt(inner[1] || inner[2], 16));
      }));
    }
    // 5. PHP/JS 风格十六进制转义 \xNN（兼容 \x{NN} 与落盘双反斜杠 \\xNN）；
    //    连续 \xNN 段按字节聚合后整体 UTF-8 解码，正确还原中文等多字节字符，孤立 SQL 语法不受影响
    var xRe = /(?:\\{1,2}x(?:\{[0-9a-fA-F]{1,2}\}|[0-9a-fA-F]{2})){2,}/g;
    if (xRe.test(text)) {
      xRe.lastIndex = 0;
      push("\\xNN 十六进制转义", text.replace(xRe, function (seg) {
        var bytes = [], hm = /[0-9a-fA-F]{1,2}/g, h;
        while ((h = hm.exec(seg)) !== null) bytes.push(parseInt(h[0], 16));
        return bytesToText(bytes);
      }));
    }
    // 6. HTML 实体（&#..; / &#x..; / 白名单命名实体），textarea 纯文本解码，无脚本执行风险
    var heRe = /&#x[0-9a-fA-F]{2,};|&#\d{2,};|&(?:amp|lt|gt|quot|apos|nbsp|copy|reg|hellip);/g;
    if (heRe.test(text)) {
      heRe.lastIndex = 0;
      push("HTML 实体", decodeHtmlEntities(text));
    }
    // 7. MySQL UNHEX() / Oracle HEXTORAW()：函数式 hex，与 0x 字面量同义
    var ufRe = /\b(?:UNHEX|HEXTORAW)\s*\(\s*'?([0-9a-fA-F]{4,})'?\s*\)/gi;
    if (ufRe.test(text)) {
      ufRe.lastIndex = 0;
      push("UNHEX()/HEXTORAW()", text.replace(ufRe, function (all, h) {
        if (h.length % 2 !== 0) return all;
        var bytes = [];
        for (var k = 0; k < h.length; k += 2) bytes.push(parseInt(h.substr(k, 2), 16));
        return bytesToText(bytes);
      }));
    }
    // 8. Base64：长 token + 长度为 4 倍数 + 解码可打印率校验，只作候选
    var b64Re = /\b[A-Za-z0-9+/]{16,}={0,2}\b/g;
    while ((m = b64Re.exec(text)) !== null) {
      var tok = m[0];
      if (tok.length % 4 !== 0) continue;
      // 去掉 0x 前缀后若只含十六进制字母表，说明它是 hex 字面量（规则 1 已处理），
      // 真正的 Base64 长 token 几乎必然含 g-z/G-Z/+//= 之一
      var bare = tok.replace(/^0x/, "");
      if (!/[g-zG-Z+/=]/.test(bare)) continue;
      var dec = utf8Strict(b64ToBytes(tok));
      if (dec === null) continue;             // 非法 UTF-8：解码结果是二进制而非文本
      try {
        if (printableRatio(dec) >= 0.95 && /[ \t]|[^\x00-\x7f]/.test(dec)) {
          push("Base64（候选）", text.split(tok).join(dec));
        }
      } catch (e) { /* 非法 base64 跳过 */ }
    }
    // 9. PowerShell -EncodedCommand：UTF-16LE 编码的 base64，关键字本身即强签名（纯字母数字 token 也可靠它识别）
    var psRe = /-(?:encodedcommand|enc)\s+([A-Za-z0-9+/]{16,}={0,2})/gi;
    while ((m = psRe.exec(text)) !== null) {
      var pTok = m[1];
      if (pTok.length % 4 !== 0) continue;
      try {
        var psText = new TextDecoder("utf-16le").decode(Uint8Array.from(b64ToBytes(pTok)));
        if (psText && printableRatio(psText) >= 0.9) {
          push("PowerShell EncodedCommand (UTF-16LE)", text.split(pTok).join(psText));
        }
      } catch (e) { /* 非合法 UTF-16LE 跳过 */ }
    }
    return out;
  }
  // 自动深度解码：从原文 BFS 逐层应用所有可用解码器，直到没有新签名/达到深度上限/出现重复。
  // 返回去重后的终端结果 [{chain:[编码器名…], text}]。
  // CHAR()/CHR() 分两类：包装型（参数全为控制字符，如 REPLACE(...,CHAR(13),'') 换行）只折叠、
  // 不进解码链也不挂按钮；载荷型（含可打印字节，如 CHAR(115,121,..) 拼命令）才作为正常一层。
  // fold 标记由 decodeCandidates 按参数是否含可打印字节给出。
  function autoDecode(original) {
    var MAX_DEPTH = 8, MAX_RESULTS = 6;
    var queue = [{ text: String(original == null ? "" : original), chain: [], depth: 0 }];
    var visited = {}, results = [], resultSeen = {};
    visited[original] = 1;
    while (queue.length) {
      var cur = queue.shift();
      var cands = decodeCandidates(cur.text);
      if (!cands.length) {
        if (cur.chain.length && !resultSeen[cur.text]) {
          resultSeen[cur.text] = 1;
          results.push({ chain: cur.chain.slice(), text: cur.text });
        }
        continue;
      }
      for (var i = 0; i < cands.length; i++) {
        var ntext = cands[i].out;
        if (visited[ntext]) continue;
        visited[ntext] = 1;
        var isFold = cands[i].fold === true;
        var nchain = isFold ? cur.chain : cur.chain.concat(cands[i].enc);
        var ndepth = isFold ? cur.depth : cur.depth + 1;
        if (ndepth > MAX_DEPTH) {
          if (nchain.length && !resultSeen[ntext]) {
            resultSeen[ntext] = 1;
            results.push({ chain: nchain, text: ntext });
          }
          continue;
        }
        queue.push({ text: ntext, chain: nchain, depth: ndepth });
      }
    }
    return results.slice(0, MAX_RESULTS);
  }
  // 行内是否出现任一已知编码签名（粗筛，避免给每行都挂按钮）。
  // CHAR 只认载荷型：括号内须出现 ≥32 的可打印数值；纯 CHAR(13)/CHAR(10) 这类控制字符包装不挂按钮，
  // 与 decodeCandidates 的 fold 判定保持一致（挂按钮的范围 = 确实能解出内容的范围）。
  // Base64 只认高置信形态：带 = 填充，或 ≥16 字符且含 +//（SQL 标识符与 hex 均不含这三个字符）。
  // 无填充且纯字母数字的 base64（如 Y2F0...IGlk）与 information_schema 形态不可区分，宁可漏报不可误报。
  var DECODE_SIG = /0x[0-9a-fA-F]{4,}|(?:%[0-9a-fA-F]{2}.*){2}|\bCH(?:AR|R)\s*\([0-9\s,]*\b(?:[3-9][2-9]|\d{3,})\b|\b(?:UNHEX|HEXTORAW)\s*\(|(?:\\{1,2}u(?:\{[0-9a-fA-F]{2,8}\}|[0-9a-fA-F]{4})){2,}|(?:\\{1,2}x(?:\{[0-9a-fA-F]{1,2}\}|[0-9a-fA-F]{2})){2,}|&#x[0-9a-fA-F]{2,};|&#\d{2,};|&(?:amp|lt|gt|quot|apos|nbsp|copy|reg|hellip);|\b[A-Za-z0-9+/]{12,}={1,2}|(?=[A-Za-z0-9+/]{16})[A-Za-z0-9+/]*[+/][A-Za-z0-9+/]*|-(?:encodedcommand|enc)(?=\s)/i;

  // 解码只服务攻击 payload：仅带 [SQL]/[ROW]/[ERR] 标签的审计行可挂按钮，
  // 数据库自身日志、UDF 子进程输出和访问日志一律不挂，避免普通文本误判。
  var AUDIT_LINE_RE = /\[(?:SQL|ROW|ERR)\]/;
  function isAuditLine(line) { return AUDIT_LINE_RE.test(String(line == null ? "" : line)); }

  /* ---------------- 偏好（主题/侧栏） ---------------- */
  function loadPrefs() {
    try { return JSON.parse(localStorage.getItem(PREFS_KEY) || "{}"); }
    catch (e) { return {}; }
  }
  function savePrefs(patch) {
    var p = loadPrefs();
    Object.keys(patch).forEach(function (k) { p[k] = patch[k]; });
    localStorage.setItem(PREFS_KEY, JSON.stringify(p));
  }
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme === "light" ? "light" : "dark");
    var btn = $("#themeBtn");
    if (btn) btn.textContent = theme === "light" ? "☀️" : "🌙";
  }

  /* ---------------- HTTP（token 头；401 回登录） ---------------- */
  function api(path, opts) {
    opts = opts || {};
    opts.headers = Object.assign(
      { "X-Vmctl-Token": state.token, "Content-Type": "application/json" },
      opts.headers || {});
    return fetch(path, opts).then(function (r) {
      if (r.status === 401) { showLogin("访问令牌无效或已过期"); throw new Error("未授权"); }
      return r.json().then(function (data) {
        if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
        return data;
      });
    });
  }

  function toast(msg, kind) {
    var t = $("#toast");
    t.textContent = msg;
    t.className = "toast " + (kind || "");
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.classList.add("hidden"); }, 2800);
    t.classList.remove("hidden");
  }

  /* ---------------- 登录 / 退出 ---------------- */
  function showLogin(errMsg) {
    $("#app").classList.add("hidden");
    $("#login").classList.remove("hidden");
    var err = $("#loginError");
    if (errMsg) { err.textContent = errMsg; err.classList.remove("hidden"); }
    else { err.classList.add("hidden"); }
  }
  function showApp() {
    $("#login").classList.add("hidden");
    $("#app").classList.remove("hidden");
  }
  function logout() {
    if (state.evtSrc) { state.evtSrc.close(); state.evtSrc = null; }
    sessionStorage.removeItem(TOKEN_KEY);
    state.token = "";
    showLogin();
  }

  $("#loginForm").addEventListener("submit", function (e) {
    e.preventDefault();
    state.token = $("#loginToken").value.trim();
    if (!state.token) return;
    api("/api/config").then(function () {
      sessionStorage.setItem(TOKEN_KEY, state.token);
      boot();
    }).catch(function (err) {
      showLogin(err.message === "未授权" ? "访问令牌无效" : "无法连接控制台服务");
    });
  });
  $("#logoutBtn").addEventListener("click", logout);

  /* ---------------- 启动 ---------------- */
  function boot() {
    showApp();
    Promise.all([
      api("/api/config"),
      api("/api/resources"),
      api("/api/tasks"),
      api("/api/activity")
    ]).then(function (res) {
      state.config = res[0];
      state.resources = res[1].resources || [];
      state.resById = {};
      state.resources.forEach(function (r) { state.resById[r.id] = r; });
      ingestTaskList(res[2].tasks || []);
      state.activity = res[3] || state.activity;

      document.title = state.config.title;
      $("#sideTitle").textContent = state.config.title;
      $("#loginTitle").textContent = state.config.title;
      var hostBadge = $("#hostBadge");
      var hostIp = state.config.host_ip || "";
      $("#sideLogo").textContent = hostIp ? hostIp.split(".").pop() : "VM";
      hostBadge.textContent = hostIp;
      hostBadge.classList.toggle("hidden", !hostIp);
      const demoCard = $("#demoCard");
      if (demoCard) demoCard.classList.toggle("hidden", !state.config.demo);

      renderOverview();
      renderActionTargets();
      renderWorkflows();
      renderTasks();
      renderSlotConsoles();
      renderActivity(state.activity);
      connectSSE();
      initLogging();
    }).catch(function (err) {
      if (err.message !== "未授权") toast(err.message, "err");
    });
  }

  var TASK_STATUS_RANK = {
    queued: 0, running: 1, ok: 2, fail: 2, cancelled: 2, interrupted: 2
  };
  // 详情/列表 GET 可能早于或晚于 SSE 返回。任务事件只追加、状态只前进，
  // 不能让迟到的旧快照截断已显示的日志或把运行中退回排队。
  function mergeTaskSnapshot(oldTask, nextTask) {
    if (!oldTask || oldTask.id !== nextTask.id) return nextTask;
    var oldEvents = oldTask.events || [];
    if (oldEvents.length > (nextTask.events || []).length) {
      nextTask.events = oldEvents;
    }
    if ((TASK_STATUS_RANK[oldTask.status] || 0) >
        (TASK_STATUS_RANK[nextTask.status] || 0)) {
      nextTask.status = oldTask.status;
      nextTask.rc = oldTask.rc;
      nextTask.started_at = oldTask.started_at;
      nextTask.ended_at = oldTask.ended_at;
    }
    return nextTask;
  }

  function ingestTaskList(tasks) {
    var previous = state.tasks;
    state.tasks = {};
    state.order = [];
    tasks.forEach(function (t) {
      state.tasks[t.id] = mergeTaskSnapshot(previous[t.id], t);
      state.order.push(t.id);
    });
  }

  function refreshAll(silent) {
    Promise.all([api("/api/resources"), api("/api/tasks"), api("/api/activity")])
      .then(function (res) {
        state.resources = res[0].resources || [];
        state.resById = {};
        state.resources.forEach(function (r) { state.resById[r.id] = r; });
        ingestTaskList(res[1].tasks || []);
        state.activity = res[2] || state.activity;
        renderOverview();
        renderActionTargets(true);
        renderTasks();
        renderActivity(state.activity);
        renderSlotConsoles();
        renderDrawerIfOpen();
        if (silent !== true) toast("已刷新", "ok");
      }).catch(function () {});
  }
  $("#refreshBtn").addEventListener("click", refreshAll);

  /* ---------------- 视图切换 / 主题 / 侧栏 ---------------- */
  var VIEW_SUBS = {
    overview: ["环境总览", "资源清单与分组状态"],
    actions: ["资源操作", "执行单步操作"],
    workflows: ["工作流", "顺序执行多步操作"],
    tasks: ["操作记录", "控制台触发的所有操作记录"],
    logs: ["日志监控", "实时汇聚运行日志"]
  };
  function activateView(v) {
    state.currentView = v;
    $all(".nav-item").forEach(function (n) {
      n.classList.toggle("active", n.getAttribute("data-view") === v);
    });
    $all(".view").forEach(function (sec) {
      sec.classList.toggle("hidden", sec.id !== "view-" + v);
    });
    var sub = VIEW_SUBS[v] || ["", ""];
    $("#viewTitle").textContent = sub[0];
    $("#viewSub").textContent = sub[1];
    savePrefs({ view: v });
    if (v === "logs") refreshLogState();
  }
  $all(".nav-item").forEach(function (item) {
    item.addEventListener("click", function () {
      activateView(item.getAttribute("data-view"));
    });
  });

  $("#themeBtn").addEventListener("click", function () {
    var next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
    applyTheme(next);
    savePrefs({ theme: next });
  });
  $("#sideToggle").addEventListener("click", function () {
    var collapsed = $("#app").classList.toggle("side-collapsed");
    $("#sideToggle").textContent = collapsed ? "»" : "«";
    savePrefs({ collapsed: collapsed });
  });

  /* ---------------- SSE（EventSource 无法自定义头，token 走 query） ---------------- */
  function connectSSE() {
    if (state.evtSrc) state.evtSrc.close();
    var url = "/api/stream" + (state.token ? ("?token=" + encodeURIComponent(state.token)) : "");
    var es = new EventSource(url);
    state.evtSrc = es;
    ["task_new", "task_start", "task_done"].forEach(function (kind) {
      es.addEventListener(kind, function (e) {
        var p = JSON.parse(e.data);
        fetchTask(p.id);
      });
    });
    es.addEventListener("task_event", function (e) {
      var p = JSON.parse(e.data);
      var t = state.tasks[p.id];
      if (t) {
        t.events.push(p.event);
        renderSlotConsoles();
        renderDrawerIfOpen();
      } else {
        fetchTask(p.id);
      }
    });
    es.addEventListener("activity", function (e) {
      renderActivity(JSON.parse(e.data));
    });
    // 真实模式后台状态轮询：仅当某资源状态实际变化时重渲染总览，避免无谓整页刷新。
    es.addEventListener("resource_state", function (e) {
      var states = (JSON.parse(e.data) || {}).states || {};
      var changed = false;
      state.resources.forEach(function (r) {
        if (Object.prototype.hasOwnProperty.call(states, r.id) &&
            r.state !== states[r.id]) {
          r.state = states[r.id];
          changed = true;
        }
      });
      if (changed && state.currentView === "overview") renderOverview();
    });
    es.addEventListener("log_update", function (e) {
      var p = JSON.parse(e.data);
      var live = state.logLive[p.scope] || { nodes: {} };
      Object.keys(p.nodes || {}).forEach(function (rid) {
        live.nodes[rid] = p.nodes[rid];
      });
      live.updated_at = nowText();
      state.logLive[p.scope] = live;
      handleSshKeyAlert(p.scope, p.nodes || {});
      if (state.currentView === "logs" && state.logScope === p.scope) {
        renderLogLive();
      }
    });
    es.addEventListener("log_status", function (e) {
      var p = JSON.parse(e.data);
      if (p.error) toast("日志采集异常：" + p.error, "err");
      refreshLogState();
    });
    es.addEventListener("resync", function () {
      refreshAll(true);
    });
    es.onopen = function () {
      setConn(true);
      // 首次连接及每次重连都重新拉取快照，兜住 REST 首屏与 SSE 订阅之间、
      // 以及断线期间漏掉的任务和资源状态；静默刷新不弹“已刷新”。
      refreshAll(true);
    };
    es.onerror = function () { setConn(false); };
  }
  function setConn(online) {
    var c = $("#connState");
    c.className = "conn " + (online ? "online" : "offline");
    c.querySelector("em").textContent = online ? "连接正常" : "连接异常，重连中…";
    $("#hostBadge").classList.toggle("offline", !online);
  }
  function fetchTask(tid) {
    api("/api/tasks/" + encodeURIComponent(tid)).then(function (full) {
      var oldTask = state.tasks[full.id];
      if (!oldTask) state.order.unshift(full.id);
      state.tasks[full.id] = mergeTaskSnapshot(oldTask, full);
      renderTasks();
      renderActivityFromTasks();
      renderSlotConsoles();
      renderDrawerIfOpen();
    }).catch(function () {});
  }

  /* ---------------- 总览 ---------------- */
  function stateBadge(st) {
    if (st === "running") return '<span class="badge b-running"><span class="b-dot"></span>运行</span>';
    if (st === "crashed") return '<span class="badge b-bad"><span class="b-dot"></span>异常</span>';
    if (st === "paused") return '<span class="badge b-warn"><span class="b-dot"></span>暂停</span>';
    if (st === "shut off") return '<span class="badge b-shut"><span class="b-dot"></span>关机</span>';
    return '<span class="badge b-shut"><span class="b-dot"></span>未知</span>';
  }
  function stat(num, lbl, cls, ico) {
    return '<div class="stat ' + cls + '"><span class="ico">' + ico + '</span>' +
      '<div class="num">' + num + '</div><div class="lbl">' + esc(lbl) + '</div></div>';
  }
  function renderOverview() {
    var rs = state.resources;
    var running = rs.filter(function (r) { return r.state === "running"; }).length;
    var stopped = rs.filter(function (r) { return r.state === "shut off" || r.state === "paused"; }).length;
    var bad = rs.filter(function (r) { return r.state === "crashed"; }).length;
    var protectedN = rs.filter(function (r) { return r.protected; }).length;
    $("#statGrid").innerHTML =
      stat(rs.length, "资源总数", "info", "◉") +
      stat(running, "运行中", "good", "▶") +
      stat(stopped, "关机/暂停", "warn", "❚❚") +
      stat(bad || protectedN, bad ? "异常" : "受保护", bad ? "bad" : "warn", bad ? "✕" : "⛨");

    $("#resourceRows").innerHTML = rs.map(function (r) {
      return "<tr>" +
        "<td><b>" + esc(r.id) + "</b></td>" +
        '<td><span class="tag">' + esc(r.kind) + "</span></td>" +
        "<td>" + r.groups.map(function (g) {
          return '<span class="tag lin">' + esc(g) + "</span>";
        }).join(" ") + "</td>" +
        "<td>" + esc((r.providers && r.providers.length ? r.providers : [r.provider]).join(" | ")) + "</td>" +
        "<td>" + stateBadge(r.state) + "</td>" +
        "<td>" + (r.address ? esc(r.address) : '<span class="muted">-</span>') + "</td>" +
        "<td>" + (r.protected ? '<span class="tag prot">受保护</span>' : '<span class="muted">-</span>') + "</td>" +
        "</tr>";
    }).join("");
    $("#statusMeta").textContent =
      "共 " + rs.length + " 个资源 · " + state.config.groups.length + " 个分组 · " +
      state.config.actions.length + " 个动作 · " + state.config.workflows.length + " 个工作流 · 服务器时间 " +
      state.config.server_time;
  }

  /* ---------------- 资源操作 ---------------- */
  function resourcesOfTarget(target) {
    var group = state.config.groups.filter(function (g) { return g.name === target; })[0];
    var ids = group ? group.members : [target];
    return ids.map(function (rid) { return state.resById[rid]; }).filter(Boolean);
  }

  function actionMatchesResource(a, r) {
    if ((a.exclude_resources || []).indexOf(r.id) >= 0) return false;
    if (a.kinds && a.kinds.length && a.kinds.indexOf(r.kind) < 0) return false;
    if (a.groups && a.groups.length &&
        !a.groups.some(function (g) { return (r.groups || []).indexOf(g) >= 0; })) {
      return false;
    }
    if (a.resources && a.resources.length && a.resources.indexOf(r.id) < 0) return false;
    var providers = r.providers && r.providers.length ? r.providers : [r.provider];
    return !a.providers || !a.providers.length ||
      a.providers.some(function (p) { return providers.indexOf(p) >= 0; });
  }

  function renderActionTargets(keepSelection) {
    var sel = $("#actionTarget");
    var prev = keepSelection ? sel.value : "";
    var groupOpts = state.config.groups.map(function (g) {
      return '<option value="' + esc(g.name) + '">' + esc(g.name) +
        "（分组，" + g.members.length + " 个资源）</option>";
    }).join("");
    var resOpts = state.resources.map(function (r) {
      return '<option value="' + esc(r.id) + '">' + esc(r.id) + "（" + esc(r.kind) + "）</option>";
    }).join("");
    sel.innerHTML =
      '<optgroup label="按分组">' + groupOpts + "</optgroup>" +
      '<optgroup label="单资源">' + resOpts + "</optgroup>";
    if (prev) sel.value = prev;
    renderActionOptions();
  }

  // 按目标内所有资源的内置能力求并集；分组提交后由后端逐台执行并跳过不适用成员。
  function builtinActionsForTarget(target) {
    var names = {};
    resourcesOfTarget(target).forEach(function (r) {
      (r.builtin_actions || []).forEach(function (name) { names[name] = true; });
    });
    return (state.config.builtin_actions || []).filter(function (a) {
      return Object.prototype.hasOwnProperty.call(names, a.name);
    });
  }

  function renderActionOptions() {
    var target = $("#actionTarget").value;
    var targetResources = resourcesOfTarget(target);
    var sel = $("#actionSelect");
    var profileOpts = state.config.actions
      .filter(function (a) {
        // 分组目标中至少一个资源满足类型/分组/资源/通道白名单即显示；
        // 后端执行时仍逐资源过滤，不会把动作派给不匹配的成员。
        return targetResources.some(function (r) {
          return actionMatchesResource(a, r);
        });
      })
      .map(function (a) {
        return '<option value="' + esc(a.name) + '">' + esc(a.label) + "</option>";
      }).join("");
    var builtinOpts = builtinActionsForTarget(target).map(function (a) {
      return '<option value="' + esc(a.name) + '">' + esc(a.label) +
        "（" + esc(a.name) + "）</option>";
    }).join("");
    sel.innerHTML =
      (profileOpts ? '<optgroup label="节点操作">' + profileOpts + "</optgroup>" : "") +
      (builtinOpts ? '<optgroup label="VM操作">' + builtinOpts + "</optgroup>" : "");
    updateActionHint();
  }

  function updateActionHint() {
    var a = currentAction();
    var runBtn = $("#actionRun");
    var readonly = !!(a && a.readonly);
    runBtn.classList.toggle("btn-primary", readonly);
    runBtn.classList.toggle("btn-danger", !readonly);
    if (!a) { $("#actionHint").textContent = ""; renderActionParams(); return; }
    $("#actionHint").textContent = a.readonly
      ? "只读操作"
      : ("写操作，进入串行队列" + (a.dangerous ? "（危险操作，需二次确认）" : "，执行前需确认"));
    renderActionParams();
  }
  function currentAction() {
    var name = $("#actionSelect").value;
    var fromProfile = state.config.actions.filter(function (a) {
      return a.name === name;
    })[0];
    if (fromProfile) return fromProfile;
    // 内置能力动作与 profile 动作同构使用 label/readonly/dangerous 字段。
    return (state.config.builtin_actions || []).filter(function (a) {
      return a.name === name;
    })[0] || null;
  }

  // 通用表单控件：static select/text 与 resource 选择器共用，data-param 存提交 key。
  function paramControl(p, wfName, emptyLabel) {
    var wfAttr = wfName ? (' data-wf="' + esc(wfName) + '"') : ' data-action-param="1"';
    var base = '<label class="wf-sel param-ctl" title="' + esc(p.label) + '">' +
      '<span class="param-label">' + esc(p.label) +
      (p.required ? '<em class="req">*</em>' : "") + "</span>";
    if (p.type === "text") {
      // 文本参数用 default 预填，提示语已并入 label 文案。
      return base + '<input type="text" data-param="' + esc(p.name) + '"' + wfAttr +
        ' value="' + esc(p.default || "") +
        '"' + (p.required ? " required" : "") + " /></label>";
    }
    // resource 选择器保留空白首项（留空=整组）；static/group 下拉的 default 已由后端
    // 规范化，始终有选中值，不渲染空白首项（group 选中即重定目标组）。
    var opts = p.source === "resource"
      ? '<option value="">' + esc(emptyLabel || "整组（默认）") + "</option>"
      : "";
    opts += (p.options || []).map(function (o) {
      var val = p.source === "resource" ? o.id : o;
      var label = p.source === "resource" ? o.label : o;
      var sel = val === p.default ? " selected" : "";
      return '<option value="' + esc(val) + '"' + sel + ">" + esc(label) + "</option>";
    }).join("");
    return base + '<select data-param="' + esc(p.name) + '"' + wfAttr +
      (p.required ? " required" : "") + ">" + opts + "</select></label>";
  }

  // 资源操作页：按当前动作声明的 static 参数动态渲染输入控件。
  function renderActionParams() {
    var box = $("#actionParams");
    if (!box) return;
    var a = currentAction();
    var params = (a && a.params) || [];
    box.innerHTML = params.length
      ? params.map(function (p) { return paramControl(p, null, ""); }).join("")
      : "";
  }

  $("#actionTarget").addEventListener("change", renderActionOptions);
  $("#actionSelect").addEventListener("change", updateActionHint);

  function submitTask(payload, slot) {
    return api("/api/tasks", { method: "POST", body: JSON.stringify(payload) })
      .then(function (d) {
        rememberSlotTask(slot, d.task_id);
        return fetchTask(d.task_id);
      })
      .catch(function (err) { toast(err.message, "err"); });
  }

  // 收集资源操作页动态参数；required 缺失时返回 null 并提示。
  function collectActionParams() {
    var params = {};
    var missing = null;
    $all("#actionParams [data-action-param][data-param]").forEach(function (el) {
      var name = el.getAttribute("data-param");
      if (el.value) { params[name] = el.value; }
      else if (el.hasAttribute("required") && missing === null) { missing = name; }
    });
    if (missing !== null) { toast("请填写必填参数：" + missing, "err"); return null; }
    return params;
  }

  $("#actionRun").addEventListener("click", function () {
    var action = $("#actionSelect").value;
    var target = $("#actionTarget").value;
    if (!action) return;
    var a = currentAction();
    var params = collectActionParams();
    if (params === null) return;
    var run = function () {
      submitTask({ action: action, target: target, params: params,
        title: a ? a.label : action }, "actions");
    };
    // 只读动作直接提交；所有写动作（无论是否 dangerous）均二次确认。
    if (a && a.readonly) { run(); return; }
    confirmModal(
      "确认执行写操作",
      "将对「" + target + "」执行写动作「" + (a ? a.label : action) +
        "」，该操作进入串行队列，是否继续？",
      run);
  });

  $("#demoStatus").addEventListener("click", function () {
    submitTask({ action: "demo:status", title: "演示巡检（只读）", readonly: true }, "actions");
  });
  $("#demoReset").addEventListener("click", function () {
    confirmModal("确认演示重置", "演示引擎将按 profile 分组回放关机/回滚/开机事件，不产生真实副作用。",
      function () {
        submitTask({ action: "demo:reset", title: "演示重置" }, "actions");
      });
  });

  /* ---------------- 工作流 ---------------- */
  function renderWorkflows() {
    var box = $("#workflowList");
    if (!state.config.workflows.length) {
      box.innerHTML = '<div class="log-empty">当前 profile 未声明任何工作流。</div>';
      return;
    }
    // 展开状态持久化：默认全部展开，仅当用户手动收起过（prefs 记为 false）才折叠。
    var wfOpen = loadPrefs().wfOpen || {};
    box.innerHTML = state.config.workflows.map(function (wf) {
      var commonNames = (wf.common_params || []).map(function (p) { return p.name; });
      var commonControls = (wf.common_params || []).map(function (p) {
        return paramControl(p, wf.name, "");
      }).join("");
      var commonBar = commonControls
        ? '<span class="wf-common">' + commonControls + "</span>"
        : "";
      var steps = wf.steps.map(function (s, i) {
        // only_kinds / only_fields 都作为过滤徽章；无过滤则不显示。
        var kindBadge = s.only_kinds.length
          ? s.only_kinds.map(function (k) {
              return '<span class="step-tag kind">' + esc(k) + "</span>";
            }).join("")
          : "";
        var fieldBadge = Object.keys(s.only_fields || {}).map(function (k) {
          return '<span class="step-tag kind">' +
            esc(k + "=" + s.only_fields[k]) + "</span>";
        }).join("");
        var optionalBadge = s.optional
          ? '<span class="step-tag opt">可选' +
            (s.optional_key ? "·" + esc(s.optional_key) : "") + "</span>"
          : "";
        // 目标徽章：target_type=resource 单资源步 vs group 分组步。
        var groupParam = (s.params || []).filter(function (p) {
          return p.source === "group";
        })[0];
        var targetParam = groupParam
          ? ' data-target-param="' + esc(groupParam.name) + '"' : "";
        var targetBadge = s.target_type === "resource"
          ? '<span class="step-tag target" title="单资源目标">' + esc(s.target) + "</span>"
          : '<span class="step-tag group"' + targetParam + ">" + esc(s.target) + "</span>";
        // 复选框在标号前：必选步骤固定勾选且置灰（不提交，引擎默认必跑）；可选步骤可勾选。
        var checkbox;
        if (s.optional) {
          var flagKey = s.optional_key || s.action;
          checkbox = '<input type="checkbox" data-wf="' + esc(wf.name) +
            '" data-flag="' + esc(flagKey) + '" title="' +
            (s.optional_key ? "同一开关控制该组所有步骤" : "勾选才执行此步") + '" />';
        } else {
          checkbox = '<input type="checkbox" checked disabled title="必选步骤，始终执行" />';
        }
        // 工作流公共参数已在步骤列表上方统一渲染；其余参数仍属于当前步骤。
        var controls = (s.params || []).filter(function (p) {
          return commonNames.indexOf(p.name) < 0;
        }).map(function (p) {
          return paramControl(p, wf.name, "整组（默认）");
        }).join("");
        // 步骤显示名优先用 profile 的 label 覆盖，否则查动作/内置能力目录。
        var stepLabel = s.label || "";
        var profAction = state.config.actions.filter(function (a) {
          return a.name === s.action;
        })[0];
        if (!stepLabel && profAction) stepLabel = profAction.label;
        if (!stepLabel) {
          var builtin = (state.config.builtin_actions || []).filter(function (a) {
            return a.name === s.action;
          })[0];
          if (builtin) stepLabel = builtin.label;
        }
        if (!stepLabel) stepLabel = s.action;
        return '<li class="flow-step"><span class="step-box">' + checkbox +
          '<b class="step-no">' + (i + 1) + "</b></span>" +
          '<span class="step-main"><code class="step-action">' + esc(s.action) +
          '</code><span class="step-tag kind">' + esc(stepLabel) + "</span>" +
          targetBadge + kindBadge + fieldBadge + optionalBadge + "</span>" + controls + "</li>";
      }).join("");
      // 手风琴：默认全展开，展开/收起状态按工作流名持久化到 prefs，刷新后保留。
      var open = wfOpen[wf.name] === false ? "" : " open";
      return '<details class="wf-card"' + open + ' data-wf-card="' + esc(wf.name) + '">' +
        '<summary class="wf-head"><span class="wf-caret" aria-hidden="true"></span>' +
        '<span class="n-name">' + esc(wf.label) + "</span>" +
        '<span class="n-role">' + esc(wf.name) + "</span>" +
        '<span class="wf-count">' + wf.steps.length + " 步</span>" + commonBar +
        '<button class="btn btn-sm btn-danger wf-run" type="button" data-wf-run="' +
        esc(wf.name) + '">执行</button></summary>' +
        '<div class="wf-body"><ol class="flow">' + steps + "</ol></div></details>";
    }).join("");

    // 折叠头部点击：阻止“执行”按钮误触发 summary 的展开/收起。
    $all(".wf-run, .wf-common").forEach(function (el) {
      el.addEventListener("click", function (ev) { ev.stopPropagation(); });
    });
    // 记录每张卡片的展开/收起，刷新或重渲染后保留用户选择。
    $all(".wf-card").forEach(function (card) {
      var paramInputs = $all("[data-param]", card);
      var sharedValues = {};
      // 同名参数以第一次声明的默认值为准，避免各行初始值不一致时提交值取决于 DOM 顺序。
      paramInputs.forEach(function (input) {
        var key = input.getAttribute("data-param");
        if (Object.prototype.hasOwnProperty.call(sharedValues, key)) {
          input.value = sharedValues[key];
        } else {
          sharedValues[key] = input.value;
        }
      });
      function refreshTargetBadges(key, value) {
        $all("[data-target-param]", card).forEach(function (badge) {
          if (badge.getAttribute("data-target-param") === key && value) {
            badge.textContent = value;
          }
        });
      }
      Object.keys(sharedValues).forEach(function (key) {
        refreshTargetBadges(key, sharedValues[key]);
      });
      paramInputs.forEach(function (input) {
        var eventName = input.tagName === "SELECT" ? "change" : "input";
        input.addEventListener(eventName, function () {
          var key = input.getAttribute("data-param");
          paramInputs.forEach(function (other) {
            if (other !== input && other.getAttribute("data-param") === key) {
              other.value = input.value;
            }
          });
          refreshTargetBadges(key, input.value);
        });
      });
      // 同一 optional_key 的多个步骤共用一个开关：任一行勾选/取消时同步同组复选框。
      $all("[data-flag]", card).forEach(function (cb) {
        cb.addEventListener("change", function () {
          var flag = cb.getAttribute("data-flag");
          $all("[data-flag]", card).forEach(function (other) {
            if (other.getAttribute("data-flag") === flag) {
              other.checked = cb.checked;
            }
          });
        });
      });
      card.addEventListener("toggle", function () {
        var prefs = loadPrefs();
        var openMap = prefs.wfOpen || {};
        openMap[card.getAttribute("data-wf-card")] = card.open;
        savePrefs({ wfOpen: openMap });
      });
    });

    $all("[data-wf-run]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var name = btn.getAttribute("data-wf-run");
        var wf = state.config.workflows.filter(function (w) { return w.name === name; })[0];
        var params = {};
        // 可选步骤复选框（必选置灰框无 data-flag，不收集）；未勾选则不提交，引擎默认跳过。
        $all('[data-wf="' + name + '"][data-flag]').forEach(function (cb) {
          if (cb.checked) { params[cb.getAttribute("data-flag")] = true; }
        });
        // 步骤参数（group 组选择器/resource 选择器/static select/text）：非空才提交，required 先拦一道。
        var missing = null;
        $all('[data-wf="' + name + '"][data-param]').forEach(function (el) {
          var key = el.getAttribute("data-param");
          if (el.value) { params[key] = el.value; }
          else if (el.hasAttribute("required") && missing === null) { missing = key; }
        });
        if (missing !== null) { toast("工作流存在必填参数未填写：" + missing, "err"); return; }
        var checkedSteps = $all(
          '.flow-step input[type="checkbox"]:checked', btn.closest(".wf-card")).length;
        confirmModal("确认执行工作流", "将执行工作流「" + wf.label + "」，含 " + checkedSteps +
          " 个编排步骤。", function () {
          submitTask({ action: name, params: params, title: wf.label }, "workflows");
        });
      });
    });
  }

  /* ---------------- 日志监控（实时轮询 + full 历史检索） ---------------- */
  function nowText() {
    var d = new Date(), p = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      "T" + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  // 独立于主启动链：日志服务未装配（503）时静默降级，不影响其他页面。
  function initLogging() {
    var prefs = loadPrefs();
    state.logFilter = (prefs.logFilter || "").toLowerCase();
    state.logVoice = prefs.logVoice !== false;
    $("#logFilter").value = state.logFilter;
    $("#logAutoScroll").checked = prefs.logAutoScroll !== false;
    $("#logVoice").checked = state.logVoice;
    var cfgOpen = !!prefs.logCfgOpen;
    $("#logSettings").classList.toggle("hidden", !cfgOpen);
    $("#logCfgToggle").setAttribute("aria-expanded", String(cfgOpen));
    api("/api/logs/meta").then(function (meta) {
      state.logMeta = meta;
      renderLogScope();
      renderLogSettings();
      return api("/api/logs/state");
    }).then(function (all) {
      ingestLogState(all);
    }).catch(function () {
      state.logAssembled = false;
      renderLogScope();
    });
  }

  function refreshLogState() {
    if (!state.logAssembled) return Promise.resolve();
    return api("/api/logs/state").then(ingestLogState).catch(function () {});
  }

  // 后端快照合并到本地：nodes 整体替换（后端每源带内容哈希去重，流量有界）。
  function ingestLogState(all) {
    var scopes = (all && all.scopes) || {};
    Object.keys(scopes).forEach(function (scope) {
      var snap = scopes[scope];
      var live = state.logLive[scope] || { nodes: {} };
      live.running = snap.running;
      live.interval = snap.interval;
      live.updated_at = snap.updated_at;
      state.logLive[scope] = live;
      if (snap.nodes && Object.keys(snap.nodes).length) {
        live.nodes = snap.nodes;
        handleSshKeyAlert(scope, snap.nodes);
      }
    });
    renderLogActive();
    if (state.currentView === "logs") renderLogLive();
  }

  function logViews() {
    return (state.logMeta && state.logMeta.views) || {};
  }

  function logViewLabel(scope) {
    var view = logViews()[scope];
    return (view && view.label) || scope;
  }

  function logViewSources(scope) {
    var view = logViews()[scope];
    return (view && view.sources) || [];
  }

  // 日志视图切换：页签由 profile.views 独立声明，不要求与资源组同名。
  function renderLogScope() {
    var seg = $("#logScopeSeg");
    if (!seg) return;
    var views = logViews();
    var names = Object.keys(views);
    if (!names.length) {
      seg.innerHTML = '<span class="muted small">（无可用日志视图）</span>';
      state.logScope = "";
      renderLogLive();
      renderLogActive();
      return;
    }
    var prev = loadPrefs().logScope;
    if (!state.logScope || names.indexOf(state.logScope) < 0) {
      state.logScope = names.indexOf(prev) >= 0 ? prev : names[0];
    }
    seg.innerHTML = names.map(function (name) {
      var view = views[name] || {};
      return '<button type="button" data-scope="' + esc(name) + '"' +
        (name === state.logScope ? ' class="active"' : "") + ">" +
        esc(view.label || name) + "</button>";
    }).join("");
    renderLogIntervalTxt();
    renderLogLive();
    renderLogActive();
  }

  function renderLogIntervalTxt() {
    var live = state.logScope && state.logLive[state.logScope];
    var d = state.logMeta && state.logMeta.defaults;
    var iv = (live && live.interval) || (d && d.interval) || "";
    $("#logIntervalTxt").textContent = iv ? "每 " + iv + "s 轮询" : "";
  }

  function renderLogSettings() {
    var meta = state.logMeta;
    if (!meta) return;
    var d = meta.defaults || {}, r = meta.ranges || {};
    setNumField("#logInterval", d.interval, r.interval);
    setNumField("#logTail", d.tail_lines, r.tail);
    setNumField("#logKeep", d.keep_lines, r.keep);
    $("#logPersist").textContent = meta.persist
      ? "落盘已开启 · " + (meta.log_dir || "data/logs")
      : "落盘已关闭（仅内存快照）";
  }
  function setNumField(sel, val, rng) {
    var el = $(sel);
    el.value = val == null ? "" : val;
    if (rng) { el.min = rng[0]; el.max = rng[1]; }
  }

  // 工具条按钮单按钮式翻转（hidden 互换），状态文案：采集中 · 视图 · 节点 x/y 在线 · 更新于。
  function renderLogActive() {
    var scope = state.logScope;
    var live = scope && state.logLive[scope];
    var running = !!(live && live.running);
    $("#logStart").classList.toggle("hidden", running);
    $("#logStop").classList.toggle("hidden", !running);
    $("#logStart").disabled = !state.logAssembled || !scope;
    var txt = scope ? "未开始监控" : "未配置日志视图";
    if (live) {
      txt = (running ? "采集中" : "已停止") + " · " + logViewLabel(scope);
      var ids = Object.keys(live.nodes || {});
      if (ids.length) {
        var ok = ids.filter(function (id) { return live.nodes[id].ok; }).length;
        txt += " · 节点 " + ok + "/" + ids.length + " 在线";
      }
      if (live.updated_at) txt += " · 更新于 " + shortLogTime(live.updated_at);
      if (running && live.interval) {
        $("#logInterval").value = live.interval;
        renderLogIntervalTxt();
      }
    }
    $("#logStatusTxt").textContent = txt;
    $("#logActive").textContent = live
      ? (running ? "采集中 · 周期 " + live.interval + "s" : "已停止") : "";
  }

  // 实时节点卡片：失败节点置顶；只消费后端快照既有键，不硬编码任何组名/源名。
  function renderLogLive() {
    var box = $("#logLive");
    var scope = state.logScope;
    var live = state.logLive[scope];
    var oldScroll = {};
    $all("#logLive .node-card[data-node]").forEach(function (card) {
      var rid = card.getAttribute("data-node");
      $all(".src-box[data-source]", card).forEach(function (srcBox) {
        var logbox = $(".logbox", srcBox);
        if (logbox) {
          oldScroll[rid + "\u0000" + srcBox.getAttribute("data-source")] = logbox.scrollTop;
        }
      });
    });
    if (!live || !Object.keys(live.nodes || {}).length) {
      box.innerHTML = logEmptyHtml(!!(live && live.running));
      return;
    }
    var rids = Object.keys(live.nodes).sort(function (a, b) {
      var ao = live.nodes[a].ok ? 1 : 0, bo = live.nodes[b].ok ? 1 : 0;
      return ao - bo || (a < b ? -1 : a > b ? 1 : 0);
    });
    box.innerHTML = rids.map(function (rid) {
      return nodeCardHtml(scope, rid, live.nodes[rid]);
    }).join("");
    $all("#logLive .src-expand").forEach(function (btn) {
      btn.addEventListener("click", function () {
        openLogViewer(scope, btn.getAttribute("data-node"),
                      btn.getAttribute("data-source"));
      });
    });
    var autoScroll = $("#logAutoScroll").checked;
    $all("#logLive .node-card[data-node]").forEach(function (card) {
      var rid = card.getAttribute("data-node");
      $all(".src-box[data-source]", card).forEach(function (srcBox) {
        var logbox = $(".logbox", srcBox);
        if (!logbox) return;
        if (autoScroll) {
          logbox.scrollTop = logbox.scrollHeight;
        } else {
          var top = oldScroll[rid + "\u0000" + srcBox.getAttribute("data-source")];
          if (top != null) logbox.scrollTop = top;
        }
      });
    });
  }

  // 无节点数据时使用统一的居中空态，不再铺开整个视图的日志源标签。
  function logEmptyHtml(running) {
    var title = "尚未开始日志采集";
    var desc = "点击上方「开始监控」，各节点日志会按日志源显示在这里。";
    if (!state.logScope) {
      title = "暂无可用日志视图";
      desc = "请先在 profile 的 log_sources.views 中声明日志视图。";
    } else if (running) {
      title = "正在等待首批日志";
      desc = "正在连接各节点，日志返回后会自动显示。";
    }
    var icon = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" ' +
      'stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" ' +
      'aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"></rect>' +
      '<path d="m7 9 3 3-3 3M13 15h4"></path></svg>';
    return '<div class="log-empty">' +
      '<div class="log-empty-icon">' + icon + "</div>" +
      '<div class="log-empty-title">' + esc(title) + "</div>" +
      '<div class="log-empty-desc">' + esc(desc) + "</div></div>";
  }

  function shortLogTime(v) {
    var s = String(v || "");
    return s.length >= 19 ? s.slice(11, 19) : s;
  }

  function resourceRole(rid) {
    var r = state.resById[rid] || {};
    var groups = r.groups || [];
    return groups.length ? groups.join(" / ") : (r.kind || "资源");
  }

  function resourceIp(rid) {
    var r = state.resById[rid] || {};
    return (r.extra && r.extra.ip) || r.address || r.host || "";
  }

  function orderedSourceKeys(scope, sources) {
    var keys = Object.keys(sources || {});
    var order = logViewSources(scope);
    var result = [];
    order.forEach(function (spec) {
      if (keys.indexOf(spec.key) >= 0) result.push(spec.key);
    });
    keys.forEach(function (key) {
      if (result.indexOf(key) < 0) result.push(key);
    });
    return result;
  }

  function logSourceSpec(scope, key) {
    var order = logViewSources(scope);
    return order.filter(function (spec) { return spec.key === key; })[0] || null;
  }

  function nodeCardHtml(scope, rid, node) {
    var ip = resourceIp(rid);
    var meta = '<span class="nstate ' + (node.ok ? "on" : "off") + '">' +
      '<span class="ndot"></span>' + (node.ok ? "在线" : "采集失败") + "</span>" +
      (node.latency_ms != null ? "<span>" + node.latency_ms + "ms</span>" : "") +
      "<span>" + esc(shortLogTime(node.updated_at)) + "</span>";
    var srcs = orderedSourceKeys(scope, node.sources).map(function (key) {
      var s = node.sources[key];
      var title = '<div class="src-title">' +
        esc(s.label || key) +
        '<span class="stype">' + esc(s.type || "") + "</span>" +
        '<span class="' + (s.ok ? "fresh" : "stale") + '">' +
        esc(s.updated_at ? shortLogTime(s.updated_at) : "-") + "</span>" +
        '<button class="src-expand" type="button" title="放大查看完整日志" aria-label="放大查看完整日志" ' +
        'data-node="' + esc(rid) + '" data-source="' + esc(key) + '">' +
        '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" ' +
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">' +
        '<path d="M5.8 3.2 2 8l3.8 4.8M10.2 3.2 14 8l-3.8 4.8"/></svg></button></div>';
      var body = s.ok ? sourceLogbox(s)
        : '<div class="logbox"><span class="src-err">' +
          esc(s.error || "本轮未采集到") + "</span></div>";
      return '<div class="src-box" data-source="' + esc(key) + '">' + title + body + "</div>";
    }).join("");
    var err = node.ok ? "" :
      '<div class="pad"><p class="muted small">最近采集错误：' +
      '<span class="src-err">' + esc(node.error || "采集失败") + "</span></p></div>";
    return '<div class="node-card" data-node="' + esc(rid) + '">' +
      '<div class="node-head"><span class="n-name">' + esc(rid) + '</span>' +
      '<span class="n-role">' + esc(resourceRole(rid)) + "</span>" +
      (ip ? '<span class="n-ip">' + esc(ip) + "</span>" : "") +
      '<span class="n-meta">' + meta + "</span></div>" +
      '<div class="src-grid">' + srcs + "</div>" + err + "</div>";
  }

  function sourceLogbox(s) {
    var all = s.lines || [];
    if (!all.length) {
      return '<div class="logbox"><span class="empty-tip">暂无日志行</span></div>';
    }
    var low = state.logFilter;
    var shown = 0;
    var html = all.map(function (ln) {
      var line = String(ln);
      var cls = logLineClass(line);
      if (low) {
        if (line.toLowerCase().indexOf(low) >= 0) { cls += " hit"; shown++; }
        else cls += " dim";
      }
      return '<span class="ln' + cls + '">' + esc(line) + "</span>";
    }).join("");
    var tail = low
      ? '<div class="small muted" style="padding:4px 2px">' + shown + " 行匹配</div>"
      : "";
    return '<div class="logbox">' + html + "</div>" + tail;
  }

  // 通用日志级别着色：只认显式级别标记（[error] 方括号形式或独立大写级别 token），
  // 避免 error.log 这类路径/文件名里的 error 误染整行。不含任何场景字面量。
  function logLineClass(ln) {
    if (/\[(fatal|error|err|exception|fail(ed|ure)?)\]/i.test(ln)) return " src-err";
    if (/\[(warn(ing)?)\]/i.test(ln)) return " src-warn";
    if (/(^|\s)(FATAL|ERROR|EXCEPTION|FAIL(ED|URE)?)(\s|$)/.test(ln)) return " src-err";
    if (/(^|\s)WARN(ING)?(\s|$)/.test(ln)) return " src-warn";
    return "";
  }

  // SSH 公钥只按“类型 + 密钥体”去重，忽略尾部注释；扫描全部动态日志源，
  // 不依赖旧版固定的 outfiles 源名或 [AK_MTIME] 场景锚点。
  var SSH_KEY_RE = /\b(ssh-rsa|ssh-ed25519|ssh-dss|ecdsa-sha2-[a-z0-9-]+|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-[a-z0-9-]+@openssh\.com)\s+([A-Za-z0-9+\/]+={0,2})/g;

  function extractSshKeys(lines) {
    var set = {};
    (lines || []).forEach(function (line) {
      var m;
      SSH_KEY_RE.lastIndex = 0;
      while ((m = SSH_KEY_RE.exec(String(line))) !== null) {
        set[m[1] + " " + m[2]] = true;
      }
    });
    return Object.keys(set);
  }

  function nodeSshKeys(node) {
    var keys = [];
    var sources = (node && node.sources) || {};
    Object.keys(sources).forEach(function (source) {
      keys = keys.concat(extractSshKeys(sources[source].lines || []));
    });
    return keys;
  }

  function armSshKeyBaseline(scope) {
    var known = { nodes: {}, keys: {} };
    var live = state.logLive[scope];
    var nodes = (live && live.nodes) || {};
    Object.keys(nodes).forEach(function (rid) {
      known.nodes[rid] = true;
      var reported = known.keys[rid] || (known.keys[rid] = {});
      nodeSshKeys(nodes[rid]).forEach(function (fp) { reported[fp] = true; });
    });
    state.logKnownKeys[scope] = known;
    state.logVoiceArmed[scope] = true;
  }

  function unlockLogAudio() {
    if (state.logAudioUnlocked) return;
    state.logAudioUnlocked = true;
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {
        state.logAudioCtx = state.logAudioCtx || new Ctx();
        if (state.logAudioCtx.state === "suspended") state.logAudioCtx.resume();
      }
    } catch (e) { state.logAudioCtx = null; }
    if (window.speechSynthesis && typeof window.speechSynthesis.getVoices === "function") {
      try { window.speechSynthesis.getVoices(); } catch (e) {}
    }
  }

  function playLogBeep() {
    var ctx = state.logAudioCtx;
    if (!ctx) return;
    try {
      [880, 1175].forEach(function (freq, i) {
        var osc = ctx.createOscillator();
        var gain = ctx.createGain();
        var t = ctx.currentTime + i * 0.22;
        osc.type = "sine";
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.0001, t);
        gain.gain.exponentialRampToValueAtTime(0.25, t + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.18);
        osc.connect(gain).connect(ctx.destination);
        osc.start(t);
        osc.stop(t + 0.2);
      });
    } catch (e) {}
  }

  function speakSshAlert(nodeIds) {
    var text = "检测到 SSH 公钥写入，节点 " + nodeIds.join("、");
    if (!("speechSynthesis" in window) || !window.speechSynthesis) {
      playLogBeep();
      return;
    }
    try {
      var u = new SpeechSynthesisUtterance(text);
      u.lang = "zh-CN";
      u.rate = 1;
      u.pitch = 1;
      var voices = window.speechSynthesis.getVoices() || [];
      var zh = voices.filter(function (v) { return /^zh(-|_)?(CN|Hans)?/i.test(v.lang); })[0];
      if (zh) u.voice = zh;
      u.onerror = playLogBeep;
      window.speechSynthesis.cancel();
      window.speechSynthesis.speak(u);
      playLogBeep();
    } catch (e) { playLogBeep(); }
  }

  function handleSshKeyAlert(scope, nodes) {
    if (!state.logVoice) return;
    var live = state.logLive[scope];
    if (!live || !live.running) return;
    // 页面刷新或外部已启动监控时，以首个运行中快照为存量基线，避免把旧密钥全部当成新增。
    if (!state.logVoiceArmed[scope]) {
      armSshKeyBaseline(scope);
      return;
    }
    var known = state.logKnownKeys[scope];
    if (!known || !known.nodes || !known.keys) {
      known = { nodes: {}, keys: {} };
      state.logKnownKeys[scope] = known;
    }
    var hitNodes = [];
    Object.keys(nodes || {}).forEach(function (rid) {
      var firstSnapshot = !known.nodes[rid];
      known.nodes[rid] = true;
      var reported = known.keys[rid] || (known.keys[rid] = {});
      var fresh = nodeSshKeys(nodes[rid]).filter(function (fp) { return !reported[fp]; });
      fresh.forEach(function (fp) { reported[fp] = true; });
      if (!firstSnapshot && fresh.length) hitNodes.push(rid);
    });
    if (!hitNodes.length) return;
    var now = Date.now();
    if (now - state.logVoiceCooldown < 3000) return;
    state.logVoiceCooldown = now;
    if (state.logAudioUnlocked) speakSshAlert(hitNodes);
  }

  // 分段按钮事件委托：点击视图名切换 state.logScope 并记忆偏好。
  $("#logScopeSeg").addEventListener("click", function (e) {
    var btn = e.target.closest("button[data-scope]");
    if (!btn) return;
    state.logScope = btn.getAttribute("data-scope");
    savePrefs({ logScope: state.logScope });
    renderLogScope();
  });
  // 实时过滤：回车应用、留空显示全部；命中高亮，非命中行只变暗。
  $("#logFilter").addEventListener("keydown", function (e) {
    if (e.key !== "Enter") return;
    state.logFilter = this.value.trim().toLowerCase();
    savePrefs({ logFilter: state.logFilter });
    renderLogLive();
  });
  $("#logAutoScroll").addEventListener("change", function () {
    savePrefs({ logAutoScroll: this.checked });
    if (this.checked) renderLogLive();
  });
  $("#logVoice").addEventListener("change", function () {
    state.logVoice = this.checked;
    savePrefs({ logVoice: state.logVoice });
    if (state.logVoice) {
      unlockLogAudio();
      state.logVoiceArmed = {};
      state.logKnownKeys = {};
      if (state.logScope) armSshKeyBaseline(state.logScope);
      Object.keys(state.logLive).forEach(function (scope) {
        if (scope !== state.logScope && state.logLive[scope].running) {
          armSshKeyBaseline(scope);
        }
      });
    }
  });
  $("#logStart").addEventListener("click", function () {
    var scope = state.logScope;
    if (!scope || !state.logAssembled) return;
    unlockLogAudio();
    armSshKeyBaseline(scope);
    api("/api/logs/start", {
      method: "POST", body: JSON.stringify({ scope: scope })
    }).then(function () {
      toast("已开始采集：" + scope, "ok");
      refreshLogState();
    }).catch(function (err) {
      state.logVoiceArmed[scope] = false;
      toast(err.message, "err");
    });
  });
  $("#logStop").addEventListener("click", function () {
    var scope = state.logScope;
    api("/api/logs/stop", {
      method: "POST", body: JSON.stringify({ scope: scope })
    }).then(function (d) {
      if (scope) state.logVoiceArmed[scope] = false;
      toast("已停止：" + (d.stopped || []).join(", "), "ok");
      refreshLogState();
    }).catch(function (err) { toast(err.message, "err"); });
  });
  $("#logCfgToggle").addEventListener("click", function () {
    var hidden = $("#logSettings").classList.toggle("hidden");
    this.setAttribute("aria-expanded", String(!hidden));
    savePrefs({ logCfgOpen: !hidden });
  });
  $("#logApply").addEventListener("click", function () {
    var scope = state.logScope;
    var payload = { scope: scope };
    [["interval", "#logInterval"], ["tail_lines", "#logTail"],
     ["keep_lines", "#logKeep"]].forEach(function (pair) {
      var v = $(pair[1]).value.trim();
      if (v !== "") payload[pair[0]] = Number(v);
    });
    api("/api/logs/config", {
      method: "POST", body: JSON.stringify(payload)
    }).then(function (cfg) {
      $("#logInterval").value = cfg.interval;
      $("#logTail").value = cfg.tail_lines;
      $("#logKeep").value = cfg.keep_lines;
      toast(cfg.changed ? "轮询参数已应用" : "参数无变化", "ok");
      refreshLogState();
    }).catch(function (err) { toast(err.message, "err"); });
  });

  /* ---------------- 日志历史检索弹层（/api/logs/full + 分批渲染） ---------------- */
  var RENDER_BATCH = 1500;
  var RANGE_MS = { "5m": 5 * 60000, "30m": 30 * 60000, "1h": 60 * 60000 };
  var lv = null;

  function viewerSpec() {
    return lv ? logSourceSpec(lv.scope, lv.source) : null;
  }

  function viewerBaseMeta() {
    var spec = viewerSpec();
    return "视图 " + logViewLabel(lv.scope) + " · 日志源 " + (spec ? spec.label : lv.source) +
      " · 后端 " + (spec ? spec.type : "-");
  }

  function resetViewerToolbar() {
    $all("#lvRangeSeg button[data-range]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-range") === "all");
    });
    $("#lvStart").value = "";
    $("#lvEnd").value = "";
    $("#lvKw").value = "";
  }

  function resetViewerWindow() {
    lv.windowStart = Math.max(0, lv.full.length - RENDER_BATCH);
  }

  function openLogViewer(scope, node, source) {
    var liveNode = state.logLive[scope] && state.logLive[scope].nodes[node];
    var src = liveNode && (liveNode.sources || {})[source];
    lv = {
      scope: scope, node: node, source: source,
      loading: true, error: "", full: (src && src.lines) || [], note: "",
      view: { range: "all", kw: "", start: null, end: null },
      reqSeq: 0, windowStart: 0
    };
    var spec = viewerSpec();
    $("#logViewerTitle").textContent = node + " · " + (spec ? spec.label : source);
    resetViewerToolbar();
    resetViewerWindow();
    $("#logViewerMask").classList.remove("hidden");
    renderLogViewer("正在加载完整历史…", true);
    requestViewerLines();
  }

  function closeLogViewer() {
    lv = null;
    $("#logViewerMask").classList.add("hidden");
  }

  function applyViewerSearch() {
    if (!lv) return;
    lv.view.kw = $("#lvKw").value.trim().toLowerCase();
    requestViewerLines();
  }

  $("#logViewerClose").addEventListener("click", closeLogViewer);
  $("#logViewerMask").addEventListener("click", function (e) {
    if (e.target === this) closeLogViewer();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && lv) closeLogViewer();
  });
  $("#lvQuery").addEventListener("click", applyViewerSearch);
  $("#lvKw").addEventListener("keydown", function (e) {
    if (e.key === "Enter") applyViewerSearch();
  });

  $("#lvRangeSeg").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("button[data-range]") : null;
    if (!btn || !lv) return;
    var range = btn.getAttribute("data-range");
    $all("#lvRangeSeg button[data-range]").forEach(function (b) {
      b.classList.toggle("active", b === btn);
    });
    $("#lvStart").value = "";
    $("#lvEnd").value = "";
    var v = lv.view;
    v.range = range;
    if (range === "all") {
      v.start = null; v.end = null;
    } else if (RANGE_MS[range]) {
      v.end = Date.now(); v.start = v.end - RANGE_MS[range];
    } else if (range === "today") {
      var d = new Date(); d.setHours(0, 0, 0, 0);
      v.start = d.getTime(); v.end = null;
    }
    requestViewerLines();
  });

  $("#lvApplyRange").addEventListener("click", function () {
    if (!lv) return;
    var startMs = datetimeToMs($("#lvStart").value);
    var endMs = datetimeToMs($("#lvEnd").value);
    if (Number.isNaN(startMs) || Number.isNaN(endMs)) {
      toast("时间格式不正确", "err");
      return;
    }
    lv.view.start = startMs;
    lv.view.end = endMs;
    lv.view.range = "custom";
    $all("#lvRangeSeg button[data-range]").forEach(function (b) {
      b.classList.remove("active");
    });
    requestViewerLines();
  });

  function datetimeToMs(v) {
    if (!v) return null;
    var t = new Date(v).getTime();
    return Number.isNaN(t) ? NaN : t;
  }

  function requestViewerLines() {
    if (!lv) return;
    var current = lv;
    var seq = ++current.reqSeq;
    var v = current.view;
    current.loading = true;
    current.error = "";
    var q = "scope=" + encodeURIComponent(current.scope) +
      "&node=" + encodeURIComponent(current.node) +
      "&source=" + encodeURIComponent(current.source);
    if (v.kw) q += "&kw=" + encodeURIComponent(v.kw);
    if (v.start != null) q += "&start=" + v.start;
    if (v.end != null) q += "&end=" + v.end;
    renderLogViewer(v.kw || v.start != null || v.end != null
      ? "正在按条件筛选…" : "正在加载完整历史…", false);
    api("/api/logs/full?" + q).then(function (res) {
      if (!lv || lv !== current || seq !== current.reqSeq) return;
      current.loading = false;
      current.full = res.lines || [];
      resetViewerWindow();
      current.note = buildViewerNote(res);
      renderLogViewer(current.note, true);
    }).catch(function (err) {
      if (!lv || lv !== current || seq !== current.reqSeq) return;
      current.loading = false;
      current.error = err.message;
      resetViewerWindow();
      current.note = "历史加载失败，显示内存最近 " + current.full.length + " 行";
      renderLogViewer(current.note, true);
    });
  }

  function buildViewerNote(res) {
    var n = (res.lines || []).length;
    var filtered = res.filtered != null ? res.filtered
      : !!(lv && (lv.view.kw || lv.view.start != null || lv.view.end != null));
    var parts = [];
    if (res.truncated) {
      parts.push((filtered ? "命中过多，" : "") + "仅返回最新 " + n + " 行（共匹配 " +
        res.total_matched + " 行，上限 " + res.cap + "），请收窄时段或关键字");
    } else {
      parts.push(filtered ? "命中 " + res.total_matched + " 行" : "共 " + n + " 行");
    }
    if (res.files) parts.push("来自 " + res.files + " 个按天日志文件");
    if (res.fallback && res.reason) parts.push(res.reason);
    return parts.join(" · ");
  }

  // full 为时间升序；首屏只渲染最新 RENDER_BATCH 行，向前展开时保持滚动位置。
  function renderLogViewer(metaText, stickBottom, keepPos) {
    if (!lv) return;
    var body = $("#logViewerBody");
    $("#logViewerSub").textContent = viewerBaseMeta() +
      (metaText ? " · " + metaText : "");
    if (!lv.full || !lv.full.length) {
      $("#logViewerCount").textContent = "";
      body.innerHTML = lv.error
        ? '<span class="src-err">' + esc(lv.error) + "</span>"
        : lv.loading
          ? '<span class="empty-tip">正在加载完整历史…</span>'
          : '<span class="empty-tip">没有符合当前时段/关键字的日志行</span>';
      return;
    }
    var kw = lv.view.kw;
    var total = lv.full.length;
    var startIdx = lv.windowStart;
    $("#logViewerCount").textContent = "显示 " + (startIdx + 1) + "-" + total +
      " / 共 " + total + " 行";
    var oldHeight = body.scrollHeight, oldTop = body.scrollTop;
    var html = "";
    if (startIdx > 0) {
      var earlier = Math.min(RENDER_BATCH, startIdx);
      html += '<button type="button" class="btn btn-sm" id="lvShowEarlier">显示更早的 ' +
        earlier + " 行</button>";
    }
    html += lv.full.slice(startIdx).map(function (line, k) {
      var i = startIdx + k;
      var cls = logLineClass(line);
      if (kw && String(line).toLowerCase().indexOf(kw) >= 0) cls += " hit";
      var decode = (isAuditLine(line) && DECODE_SIG.test(line))
        ? '<button class="ln-decode" data-i="' + i +
          '" title="自动深度解码（hex/URL/CHAR/unicode/Base64/PowerShell 等）">解码</button>'
        : "";
      return '<span class="ln' + cls + '">' + decode + esc(line) + "</span>";
    }).join("");
    body.innerHTML = html;
    if (keepPos) {
      body.scrollTop = body.scrollHeight - oldHeight + oldTop;
    } else if (stickBottom) {
      body.scrollTop = body.scrollHeight;
    }
  }

  $("#logViewerBody").addEventListener("click", function (e) {
    if (!lv) return;
    var earlierBtn = e.target.closest ? e.target.closest("#lvShowEarlier") : null;
    if (earlierBtn) {
      lv.windowStart = Math.max(0, lv.windowStart - RENDER_BATCH);
      renderLogViewer(lv.note, false, true);
      return;
    }
    var btn = e.target.closest ? e.target.closest(".ln-decode") : null;
    if (!btn) return;
    var lineEl = btn.closest(".ln");
    if (!lineEl) return;
    var existing = lineEl.nextElementSibling;
    if (existing && existing.classList.contains("ln-decoded")) {
      existing.remove();
      return;
    }
    var i = parseInt(btn.getAttribute("data-i"), 10);
    var results = autoDecode(lv.full[i]);
    var box = document.createElement("span");
    box.className = "ln-decoded";
    if (!results.length) {
      box.innerHTML = '<span class="dec-title">未识别可解码签名（可能为拼接/加密/语义绕过，需人工分析）</span>';
    } else {
      box.innerHTML = results.map(function (r) {
        return '<span class="dec-cand"><b>' + esc(r.chain.join(" → ")) + ' →</b>' +
          '<span class="dec-text">' + esc(r.text) + "</span></span>";
      }).join("");
    }
    lineEl.insertAdjacentElement("afterend", box);
  });

  /* ---------------- 操作记录 ---------------- */
  function statusText(t) {
    var map = { queued: "排队中", running: "执行中", ok: "成功", fail: "失败",
      cancelled: "已取消", interrupted: "已中断" };
    return map[t.status] || t.status;
  }
  function taskTarget(t) {
    var argv = t.argv || [];
    return argv.length > 1 && argv[1].indexOf("--") !== 0 ? argv[1] : "";
  }
  function taskTitle(t, target) {
    var title = t.title || t.cmd;
    var prefix = target + " · ";
    return target && title.indexOf(prefix) === 0 ? title.slice(prefix.length) : title;
  }
  function renderTasks() {
    $("#taskRows").innerHTML = state.order.map(function (tid) {
      var t = state.tasks[tid];
      if (!t) return "";
      var target = taskTarget(t);
      return "<tr>" +
        "<td>" + esc(taskTitle(t, target)) + "</td>" +
        "<td>" + (target ? esc(target) : '<span class="muted">-</span>') + "</td>" +
        "<td>" + esc(t.cmd) + "</td>" +
        "<td>" + (t.readonly ? '<span class="tag lin">只读</span>' : '<span class="tag write">写</span>') + "</td>" +
        '<td><span class="st-' + esc(t.status) + '">' + esc(statusText(t)) + "</span></td>" +
        "<td>" + (t.rc == null ? '<span class="muted">-</span>' : esc(t.rc)) + "</td>" +
        "<td>" + esc(t.created_at) + "</td>" +
        '<td><button class="btn btn-sm" data-task="' + esc(t.id) + '">详情</button></td>' +
        "</tr>";
    }).join("");
    $all("[data-task]").forEach(function (b) {
      b.addEventListener("click", function () { openDrawer(b.getAttribute("data-task")); });
    });
  }
  $("#reloadTasks").addEventListener("click", function () {
    api("/api/tasks").then(function (d) {
      ingestTaskList(d.tasks || []);
      renderTasks();
      renderSlotConsoles();
      toast("已刷新操作记录", "ok");
    }).catch(function () {});
  });

  /* ---------------- 任务控制台（两个页面各一个槽位） ---------------- */
  function eventLine(ev) {
    if (ev._cmdline) return "";
    if (ev._status) {
      var vms = ev._status.vms || [];
      var running = vms.filter(function (v) { return v.state === "running"; }).length;
      return '<div class="log-line"><span class="m muted">[status] 共 ' + vms.length +
        " 台，running " + running + " 台</span></div>";
    }
    // 纯文本输出与旧版一致：只显示时间和正文，不插入 RAW、节点占位和步骤名。
    if (ev.state === "raw" && (!ev.vm || ev.vm === "-")) {
      var rawTime = ev.ts ? '<span class="t">' + esc(String(ev.ts).slice(11)) + "</span>" : "";
      return '<div class="log-line">' + rawTime +
        '<span class="m">' + esc(ev.msg || "") + "</span></div>";
    }
    var cls = "s-" + (ev.state || "raw");
    var ts = ev.ts ? '<span class="t">' + esc(String(ev.ts).slice(11)) + "</span>" : "";
    var state = ev.state
      ? '<span class="s ' + cls + '">' + esc(String(ev.state).toUpperCase()) + "</span>" : "";
    var vm = ev.vm && ev.vm !== "-"
      ? '<span class="v">' + esc(ev.vm) + "</span>"
      : '<span class="v muted">·</span>';
    var ms = ev.ms != null ? ' <span class="muted">(' + esc(ev.ms) + "ms)</span>" : "";
    return '<div class="log-line">' + ts + state + vm +
      '<span class="m">' + esc(ev.msg || "") + ms + "</span></div>";
  }
  function renderConsole(el, t, follow) {
    if (!t) {
      if (el.dataset.taskId) {
        delete el.dataset.taskId;
        el.innerHTML = '<div class="console-empty">暂无任务</div>';
      }
      return;
    }
    var sameTask = el.dataset.taskId === t.id;
    var oldScrollTop = el.scrollTop;
    var stickBottom = follow !== false && (!sameTask ||
      el.scrollHeight - oldScrollTop - el.clientHeight < 48);
    var html = ['<div class="log-line"><span class="m"></span><span class="log-cmd">$ vmctl ' +
      esc((t.argv || []).join(" ")) + "</span></div>"];
    (t.events || []).forEach(function (ev) { html.push(eventLine(ev)); });
    if (t.status === "queued") {
      html.push('<div class="log-line"><span class="m muted">任务排队中，等待前序写操作完成…</span></div>');
    }
    if (t.ended_at) {
      var statusName = { ok: "成功", fail: "失败", cancelled: "已取消", interrupted: "已中断" }[t.status] || t.status;
      var statusCls = t.status === "ok" ? "s-ok"
        : (t.status === "cancelled" || t.status === "interrupted") ? "muted" : "s-fail";
      html.push('<div class="log-line"><span class="m ' + statusCls + '">—— 结束：' +
        esc(statusName) + "（rc=" + esc(t.rc == null ? "-" : t.rc) + "） " +
        esc(t.ended_at) + "</span></div>");
    }
    el.dataset.taskId = t.id;
    el.innerHTML = html.join("");
    if (stickBottom) el.scrollTop = el.scrollHeight;
    else if (sameTask) el.scrollTop = oldScrollTop;
  }
  var SLOT_UI = {
    actions: { select: "actionTaskSelect", console: "actionConsole" },
    workflows: { select: "wfTaskSelect", console: "wfConsole" }
  };

  function isWorkflowTask(t) {
    var workflows = (state.config && state.config.workflows) || [];
    return workflows.some(function (w) { return w.name === t.cmd; });
  }

  function rememberSlotTask(slot, tid) {
    state.slotTask[slot] = tid;
    var prefs = loadPrefs();
    var saved = Object.assign({}, prefs.slotTask || {});
    saved[slot] = tid;
    savePrefs({ slotTask: saved });
  }

  function renderSlotSelect(slot) {
    var ui = SLOT_UI[slot];
    var sel = $("#" + ui.select);
    var all = state.order.map(function (tid) { return state.tasks[tid]; })
      .filter(function (t) { return t && (slot === "workflows" ? isWorkflowTask(t) : !isWorkflowTask(t)); });
    var current = state.slotTask[slot];
    var exists = all.some(function (t) { return t.id === current; });
    if (!exists) current = all.length ? all[0].id : "";
    state.slotTask[slot] = current;

    var visible = all.slice(0, 30);
    if (current && !visible.some(function (t) { return t.id === current; })) {
      visible.unshift(state.tasks[current]);
    }
    var signature = (current || "") + "|" + visible.map(function (t) {
      return t.id + ":" + t.status;
    }).join(",");
    if (sel.dataset.signature !== signature) {
      sel.innerHTML = visible.length ? visible.map(function (t) {
        return '<option value="' + esc(t.id) + '">' + esc(t.title || t.cmd) +
          " · " + esc(statusText(t)) + "</option>";
      }).join("") : '<option value="">暂无任务</option>';
      sel.dataset.signature = signature;
    }
    sel.disabled = !visible.length;
    if (sel.value !== current) sel.value = current;
    return current ? state.tasks[current] : null;
  }

  function renderSlotConsoles() {
    Object.keys(SLOT_UI).forEach(function (slot) {
      var t = renderSlotSelect(slot);
      var autoId = slot === "actions" ? "actionAutoScroll" : "wfAutoScroll";
      renderConsole($("#" + SLOT_UI[slot].console), t, $("#" + autoId).checked);
    });
  }

  Object.keys(SLOT_UI).forEach(function (slot) {
    $("#" + SLOT_UI[slot].select).addEventListener("change", function (e) {
      var tid = e.target.value;
      rememberSlotTask(slot, tid);
      renderSlotConsoles();
      if (tid && !state.tasks[tid]) fetchTask(tid);
    });
  });

  /* ---------------- 队列弹层 ---------------- */
  function queueCommand(t) {
    // profile 资源动作经 deploy.sh 执行，旧控制台统一显示 exec；工作流等保留原命令。
    var actions = (state.config && state.config.actions) || [];
    var resourceAction = actions.some(function (a) { return a.name === t.cmd; });
    return resourceAction ? "exec" : t.cmd;
  }

  function queueItemHtml(t, canCancel) {
    var running = t.status === "running";
    var stopping = !!t.stop_requested;
    var label = stopping ? "停止中" : (running ? "执行中" : "排队中");
    var title = running
      ? (stopping ? "正在停止当前任务" : "停止当前任务")
      : "取消该排队任务";
    var cancel = canCancel
      ? '<button type="button" class="qi-cancel" data-cancel="' + esc(t.id) +
        '" data-running="' + (running ? "1" : "0") +
        '" title="' + title + '"' + (stopping ? " disabled" : "") + ">✕</button>"
      : "";
    return '<div class="queue-item">' +
      '<span class="qi-badge ' + esc(t.status) + '">' + label + "</span>" +
      '<div class="qi-main">' +
        '<div class="qi-title">' + esc(t.title) + "</div>" +
        '<div class="qi-meta">' + esc(queueCommand(t)) + " · " + esc(t.id) + "</div>" +
      "</div>" + cancel + "</div>";
  }

  function renderQueuePop() {
    var cur = state.activity.current;
    var queued = state.activity.queue || [];
    var pop = $("#queuePopBody");
    $("#queuePopCount").textContent =
      (cur ? "1 个执行中 · " : "") + queued.length + " 个排队";
    if (!cur && !queued.length) {
      pop.innerHTML = '<div class="queue-empty">当前没有执行中或排队的任务</div>';
      return;
    }
    var html = "";
    if (cur) {
      html += '<div class="queue-group-label">正在执行（点击 ✕ 停止后续操作）</div>' +
        queueItemHtml(cur, true);
    }
    if (queued.length) {
      html += '<div class="queue-group-label">排队中（点击 ✕ 取消，取消后不会执行）</div>' +
        queued.map(function (t) { return queueItemHtml(t, true); }).join("");
    }
    pop.innerHTML = html;
  }

  function renderActivity(act) {
    state.activity = act || { current: null, queue: [] };
    var cur = state.activity.current;
    var queue = state.activity.queue || [];
    var pill = $("#activityPill");
    if (cur) {
      pill.classList.remove("hidden");
      pill.textContent = "执行中：" + cur.title + "（队列 " + queue.length + "）";
    } else if (queue.length) {
      pill.classList.remove("hidden");
      pill.textContent = "队列中 " + queue.length + " 个任务";
    } else {
      pill.classList.add("hidden");
      $("#queuePop").classList.add("hidden");
    }
    renderQueuePop();
  }

  function renderActivityFromTasks() {
    var running = state.order.map(function (tid) { return state.tasks[tid]; })
      .filter(function (t) {
        return t && (t.status === "running" || t.status === "queued");
      });
    // /api/tasks 为最新在前；活动队列仍按提交先后展示，与后端 FIFO 快照一致。
    running.reverse();
    var cur = running.filter(function (t) { return t.status === "running"; })[0] || null;
    renderActivity({
      current: cur,
      queue: running.filter(function (t) { return t.status === "queued"; })
    });
  }
  $("#activityPill").addEventListener("click", function () {
    $("#queuePop").classList.toggle("hidden");
  });
  $("#queuePopBody").addEventListener("click", function (e) {
    var btn = e.target.closest ? e.target.closest("[data-cancel]") : null;
    if (!btn) return;
    var tid = btn.getAttribute("data-cancel");
    var wasRunning = btn.getAttribute("data-running") === "1";
    btn.disabled = true;
    btn.title = wasRunning ? "正在停止当前任务" : "正在取消";
    api("/api/tasks/" + encodeURIComponent(tid) + "/cancel", { method: "POST" })
      .then(function (r) {
        // 排队任务可立即取消；运行中任务等进程退出后由 SSE 置为 cancelled。
        if (!wasRunning && state.tasks[tid]) state.tasks[tid].status = "cancelled";
        renderTasks();
        renderActivity(r.activity || { current: null, queue: [] });
        toast(wasRunning ? "停止请求已发送" : "已取消排队任务", "ok");
      })
      .catch(function (err) {
        btn.disabled = false;
        toast(err.message, "err");
      });
  });
  document.addEventListener("click", function (e) {
    if (!e.target.closest || !e.target.closest(".activity-wrap")) {
      $("#queuePop").classList.add("hidden");
    }
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") $("#queuePop").classList.add("hidden");
  });

  /* ---------------- 详情抽屉 ---------------- */
  var drawerId = null;
  function openDrawer(id) {
    drawerId = id;
    var t = state.tasks[id];
    if (!t) return;
    $("#drawerTitle").textContent = t.title;
    $("#drawerMeta").textContent =
      "命令 " + (t.argv || []).join(" ") + " · 类型 " + (t.readonly ? "只读" : "写") +
      " · 状态 " + statusText(t) + " · 退出码 " + (t.rc == null ? "-" : t.rc) +
      " · 创建 " + t.created_at;
    renderConsole($("#drawerConsole"), t);
    $("#drawerMask").classList.remove("hidden");
    $("#drawer").classList.remove("hidden");
  }
  function closeDrawer() {
    drawerId = null;
    $("#drawerMask").classList.add("hidden");
    $("#drawer").classList.add("hidden");
  }
  function renderDrawerIfOpen() { if (drawerId) openDrawer(drawerId); }
  $("#drawerClose").addEventListener("click", closeDrawer);
  $("#drawerMask").addEventListener("click", closeDrawer);

  /* ---------------- 确认弹窗 ---------------- */
  var modalOkHandler = null;
  function confirmModal(title, body, onOk) {
    $("#modalTitle").textContent = title;
    $("#modalBody").textContent = body;
    modalOkHandler = onOk;
    $("#modalMask").classList.remove("hidden");
  }
  $("#modalOk").addEventListener("click", function () {
    $("#modalMask").classList.add("hidden");
    if (modalOkHandler) modalOkHandler();
  });
  $("#modalCancel").addEventListener("click", function () {
    $("#modalMask").classList.add("hidden");
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") {
      closeDrawer();
      closeLogViewer();
      $("#modalMask").classList.add("hidden");
    }
  });

  /* ---------------- 初始化偏好与启动探测 ---------------- */
  (function init() {
    var prefs = loadPrefs();
    applyTheme(prefs.theme === "light" ? "light" : "dark");
    var savedSlots = prefs.slotTask || {};
    Object.keys(state.slotTask).forEach(function (slot) {
      if (typeof savedSlots[slot] === "string") state.slotTask[slot] = savedSlots[slot];
    });
    if (prefs.collapsed) {
      $("#app").classList.add("side-collapsed");
      $("#sideToggle").textContent = "»";
    }
    if (prefs.view && VIEW_SUBS[prefs.view]) activateView(prefs.view);
    // 无 token 也先试一次：服务端未配置令牌（回环）时可直接进入。
    api("/api/config").then(function () {
      boot();
    }).catch(function (err) {
      if (err.message === "未授权") showLogin();
      else showLogin("无法连接控制台服务");
    });
  })();
})();
