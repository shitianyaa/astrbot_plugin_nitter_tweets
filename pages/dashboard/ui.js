'use strict';
/* Dashboard 分片（经典 script 按序加载）：Select / Confirm / Sheet / CmdK / 终端 / Theme
加载顺序见 index.html 与 core.js 头注。 */

/* ==========================================================================
   6. Select（自绘下拉,替代原生 select 的割裂观感）
   ========================================================================== */
let openDropdown = null;

function createSelect({ id = "", value = "", options = [] } = {}) {
  const root = h("div", { class: "dd" });
  if (id) root.id = id;
  let current = String(value ?? "");
  let opts = options.map(o => ({ value: String(o.value), text: o.text }));
  let onChange = null;

  const labelEl = h("span", { class: "dd-label" });
  const trigger = h("button", {
    type: "button", class: "dd-trigger", "aria-haspopup": "listbox", "aria-expanded": "false",
  }, [labelEl, h("span", { class: "dd-caret", html: svgIcon("chevron", 14) })]);
  const list = h("div", { class: "dd-list", role: "listbox", hidden: true });
  root.append(trigger, list);

  const labelOf = v => (opts.find(o => o.value === v) || { text: v }).text;
  function syncTrigger() {
    const text = labelOf(current);
    labelEl.textContent = text;
    trigger.title = text;
  }
  function renderList() {
    list.replaceChildren(...opts.map(o => h("button", {
      type: "button",
      class: `dd-option${o.value === current ? " selected" : ""}`,
      role: "option",
      "aria-selected": o.value === current ? "true" : "false",
      text: o.text,
      onClick: () => { pick(o.value); close(true); },
    })));
  }
  function pick(v) {
    const changed = v !== current;
    current = v;
    syncTrigger();
    renderList();
    if (changed && typeof onChange === "function") onChange(current);
  }
  function onDocClick(e) { if (!root.contains(e.target)) close(); }
  function open() {
    if (openDropdown && openDropdown !== api) openDropdown._close();
    renderList();
    list.hidden = false;
    root.classList.add("open");
    trigger.setAttribute("aria-expanded", "true");
    document.addEventListener("click", onDocClick, true);
    openDropdown = api;
    (list.querySelector(".dd-option.selected") || list.firstElementChild)?.focus();
  }
  function close(restoreFocus = false) {
    if (list.hidden) return;
    list.hidden = true;
    root.classList.remove("open");
    trigger.setAttribute("aria-expanded", "false");
    document.removeEventListener("click", onDocClick, true);
    if (openDropdown === api) openDropdown = null;
    if (restoreFocus) trigger.focus();
  }
  trigger.addEventListener("click", e => {
    e.preventDefault();
    if (list.hidden) open();
    else close();
  });
  trigger.addEventListener("keydown", e => {
    if (["ArrowDown", "ArrowUp"].includes(e.key)) { e.preventDefault(); open(); }
    else if (["Enter", " "].includes(e.key)) { e.preventDefault(); if (list.hidden) open(); else close(); }
  });
  list.addEventListener("keydown", e => {
    const items = [...list.querySelectorAll(".dd-option")];
    const idx = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown") { e.preventDefault(); items[Math.min(idx + 1, items.length - 1)]?.focus(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); items[Math.max(idx - 1, 0)]?.focus(); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
    else if (e.key === "Tab") close();
  });

  const api = { _close: close };
  Object.defineProperty(root, "value", {
    get: () => current,
    set: v => pick(String(v ?? "")),
  });
  root.setOptions = next => {
    opts = next.map(o => ({ value: String(o.value), text: o.text }));
    // 当前选中项被移出新选项时 current 会静默重置为第一项：必须回调 onChange，
    // 否则调用方 state 还留着旧值，与下拉显示脱钩（如删除分组后的历史筛选）。
    // 注意这个回调也会因「选项消失」而触发，不只是用户点击。
    let resetToDefault = false;
    if (!opts.some(o => o.value === current)) {
      current = opts[0]?.value ?? "";
      resetToDefault = true;
    }
    syncTrigger();
    if (!list.hidden) renderList();
    if (resetToDefault && onChange) onChange();
  };
  root.onChange = fn => { onChange = fn; };
  syncTrigger();
  return root;
}

function setBusy(isBusy) {
  state.loading = isBusy;
  const busy = isBusy || state.actionBusy;
  [els.cleanCacheBtn, els.refreshBtn, els.createGroupBtn, els.historyRefreshBtn, els.historyOrphanBtn,
   els.historyPrevBtn, els.historyNextBtn, els.mirrorProbeBtn, els.historySelectAllBtn].forEach(b => { if (b) b.disabled = busy; });
  document.querySelectorAll("[data-busy-control]").forEach(control => { control.disabled = busy; });
  document.body.classList.toggle("ui-busy", busy);
  syncStatusNotice();
}

/* ==========================================================================
   7. Confirm Dialog
   ========================================================================== */
function openConfirm({ title, desc, confirmText = "确认", danger = false, action }) {
  state.lastFocusedElement = document.activeElement;
  state.pendingAction = action;
  els.confirmTitle.textContent = title || "确认操作？";
  els.confirmDesc.replaceChildren(typeof desc === "string" ? document.createTextNode(desc) : desc);
  els.confirmActionBtn.textContent = confirmText;
  els.confirmActionBtn.className = `btn btn-sm ${danger ? "btn-danger" : "btn-primary"}`;
  els.confirmDialog.classList.toggle("is-danger", !!danger);
  els.confirmDialog.hidden = false;
  els.confirmActionBtn.focus();
}
function closeConfirm() {
  els.confirmDialog.hidden = true;
  els.confirmActionBtn.disabled = false;
  els.confirmDesc.replaceChildren();
  els.confirmDialog.classList.remove("is-danger");
  state.pendingAction = null;
  if (state.lastFocusedElement?.focus) state.lastFocusedElement.focus();
}

/* 共享会话选择器：供分组推送目标与链接预览群聊名单复用，支持按名称/别名/平台/ID 搜索。 */
async function openSessionPicker({
  button,
  title = "选择会话",
  existing = new Set(),
  filter = null,
  emptyText = "暂无已知群聊或私聊，请先在目标会话发送一条消息后再刷新选择。",
  errorText = "无法读取已知会话，请检查 AstrBot 版本或刷新重试。",
  hintText = "仅列出 AstrBot 已记录的会话，支持按名称、别名、平台或 ID 搜索。",
  isStillActive = () => true,
  onAdd,
}) {
  if (state.actionBusy || button.disabled) return;
  const idleText = button.textContent;
  button.disabled = true;
  button.textContent = "读取中…";
  let sessions;
  try {
    ({ sessions } = await apiGet("web/targets/sessions"));
  } catch {
    if (isStillActive()) showAlert(errorText, "error");
    return;
  } finally {
    button.textContent = idleText;
    button.disabled = false;
  }
  if (!isStillActive() || state.actionBusy || state.pendingAction) return;
  const candidates = (sessions || []).filter(item => !filter || filter(item));
  if (!candidates.length) {
    showAlert(emptyText, "warn");
    return;
  }
  const existingSet = existing instanceof Set ? existing : new Set(existing);
  const selected = new Set();
  const search = h("input", {
    type: "search", value: "", placeholder: "搜索群名、别名、平台或会话 ID", "aria-label": "搜索已知会话",
    onInput: () => render(),
  });
  const list = h("div", { class: "replay-targets session-options" });
  function render(limit = 50) {
    const query = search.value.trim().toLowerCase();
    const matches = candidates.filter(({ umo, alias, name }) =>
      [umo, alias, name, replayTargetParts(umo).label].some(v => v.toLowerCase().includes(query)));
    list.replaceChildren(...matches.slice(0, limit).map(({ umo, alias, name }) => {
      const added = existingSet.has(umo);
      const { label, id } = replayTargetParts(umo);
      const labelTitle = [...new Set([alias, name].filter(Boolean))].join(" · ") || id;
      return h("label", { class: "replay-target" + (added ? " offline" : "") }, [
        h("input", {
          type: "checkbox", value: umo, disabled: added, checked: added || selected.has(umo),
          onChange: e => {
            if (e.target.checked) selected.add(umo); else selected.delete(umo);
            els.confirmActionBtn.disabled = !selected.size;
            els.confirmActionBtn.textContent = selected.size ? `添加 (${selected.size})` : "添加";
          },
        }),
        h("span", { class: "session-label" }, [
          h("strong", { text: labelTitle }),
          h("span", { class: "hint-subtle", text: label + (added ? " · 已添加" : "") }),
          h("span", { class: "mono", text: umo }),
        ]),
      ]);
    }));
    if (!matches.length) list.append(h("span", { text: "没有匹配的会话" }));
    if (matches.length > limit) list.append(h("button", {
      type: "button", class: "btn btn-sm", text: "显示更多", onClick: () => render(limit + 50),
    }));
  }
  render();
  openConfirm({
    title, confirmText: "添加",
    desc: h("div", { class: "vstack" }, [
      search, list, h("span", { class: "hint-subtle", text: hintText }),
    ]),
    action: () => { if (isStillActive()) onAdd([...selected]); },
  });
  els.confirmActionBtn.disabled = true;
  search.focus();
}

/* ==========================================================================
   7b. Sheet（右侧详情抽屉）
   分组编辑与推文详情共用同一抽屉：内容由调用方构造后传入，抽屉本身只负责
   开合、遮罩、Escape 关闭与焦点圈/焦点恢复。
   ========================================================================== */
let sheetOpen = false;
/* 抽屉用途：分组编辑器要拦截「有未保存修改时关闭」，推文详情不需要 */
let sheetKind = "";

function openSheet({ title, body, footer = [], onClose = null, kind = "" }) {
  if (!els.detailSheet) return;
  if (!sheetOpen) state.sheetReturnFocus = document.activeElement;
  sheetOpen = true;
  sheetKind = kind;
  els.sheetTitle.textContent = title || "详情";
  els.sheetBody.replaceChildren(...(Array.isArray(body) ? body : [body]));
  els.sheetFooter.replaceChildren(...(Array.isArray(footer) ? footer.filter(Boolean) : [footer].filter(Boolean)));
  els.detailSheet._onClose = onClose;
  els.detailSheet.hidden = false;
  // 先解除 hidden 再加 open，否则首帧拿不到过渡起点
  requestAnimationFrame(() => {
    els.detailSheet.classList.add("open");
    els.sheetScrim?.classList.add("open");
  });
  const focusTarget = els.sheetBody.querySelector("input, select, textarea, button") || els.sheetCloseBtn;
  focusTarget?.focus?.();
}

/* 关闭抽屉。分组编辑器有未保存修改时先确认：点空白处/关闭按钮/Escape 都走这里，
   确认后丢弃草稿，取消则留在原地继续编辑。 */
function closeSheet({ restoreFocus = true, force = false } = {}) {
  if (!els.detailSheet || !sheetOpen) return;
  if (!force && sheetKind === "group" && sheetHasDraftChanges()) {
    openConfirm({
      title: "放弃未保存的修改？",
      desc: "当前分组有未保存的改动，关闭后这些修改将丢失。",
      confirmText: "放弃并关闭", danger: true,
      action: () => { discardGroupDraft(); closeSheet({ restoreFocus, force: true }); },
    });
    return;
  }
  sheetOpen = false;
  sheetKind = "";
  const onClose = els.detailSheet._onClose;
  els.detailSheet._onClose = null;
  els.detailSheet.classList.remove("open");
  els.sheetScrim?.classList.remove("open");
  const finish = () => { if (!sheetOpen) els.detailSheet.hidden = true; };
  els.detailSheet.addEventListener("transitionend", finish, { once: true });
  // 无过渡（prefers-reduced-motion / 隐藏窗口）时兜底
  setTimeout(finish, 320);
  if (typeof onClose === "function") onClose();
  if (restoreFocus && state.sheetReturnFocus?.focus) state.sheetReturnFocus.focus();
  state.sheetReturnFocus = null;
}

/* 抽屉内焦点圈：Tab 到首尾时回绕，避免焦点跑到被遮住的页面上 */
function trapFocus(container, e) {
  const focusable = [...container.querySelectorAll('button, input, select, textarea, a[href], [tabindex]:not([tabindex="-1"])')]
    .filter(el => !el.disabled && el.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0], last = focusable[focusable.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}

/* ==========================================================================
   7c. ⌘K 命令面板
   命令表由视图元信息 + 当前分组 + 全局动作动态生成；↑↓ 选择、Enter 执行、
   Escape 关闭。只做前端可达动作，不新增后端能力。
   ========================================================================== */
let cmdkItems = [];
let cmdkIndex = 0;
let cmdkOpen = false;

function buildCmdkItems() {
  const items = Object.entries(VIEW_META).map(([view, meta]) => ({
    title: `切换到${meta.title}`,
    sub: "视图",
    run: () => switchView(view),
  }));
  for (const g of state.groups) {
    const count = g.group_type === "list" ? (g.watch_lists || []).length : (g.watch_users || []).length;
    const unit = g.group_type === "list" ? "列表" : "博主";
    items.push({
      title: `编辑分组：${g.name}`,
      sub: `${count} ${unit}`,
      run: () => { switchView("groups"); selectGroup(g.group_id); },
    });
  }
  items.push({ title: "刷新全部数据", sub: "动作", run: () => reloadAll({ preserveDrafts: false }) });
  items.push({ title: "清理媒体缓存", sub: "动作", run: () => { switchView("overview"); confirmClearCache(); } });
  return items;
}

function renderCmdk(query = "") {
  const q = query.trim().toLowerCase();
  const filtered = cmdkItems.filter(it => !q || it.title.toLowerCase().includes(q) || it.sub.toLowerCase().includes(q));
  if (cmdkIndex >= filtered.length) cmdkIndex = 0;
  if (!filtered.length) {
    els.cmdkList.replaceChildren(h("div", { class: "pal-empty", text: "没有匹配的命令" }));
    return;
  }
  els.cmdkList.replaceChildren(...filtered.map((it, i) => h("div", {
    class: `pal-item ${i === cmdkIndex ? "selected" : ""}`,
    role: "button",
    tabindex: "-1",
    onClick: () => { closeCmdk(); it.run(); },
  }, [
    h("span", { text: it.title }),
    h("span", { class: "pal-sub", text: it.sub }),
  ])));
  // 只滚动当前项，不动整页
  els.cmdkList.children[cmdkIndex]?.scrollIntoView({ block: "nearest" });
}

function openCmdk() {
  if (!els.cmdkOverlay || cmdkOpen) return;
  cmdkOpen = true;
  state.cmdkReturnFocus = document.activeElement;
  cmdkItems = buildCmdkItems();
  cmdkIndex = 0;
  els.cmdkInput.value = "";
  renderCmdk("");
  els.cmdkOverlay.classList.add("open");
  els.cmdkInput.focus();
}

function closeCmdk() {
  if (!els.cmdkOverlay || !cmdkOpen) return;
  cmdkOpen = false;
  els.cmdkOverlay.classList.remove("open");
  if (state.cmdkReturnFocus?.focus) state.cmdkReturnFocus.focus();
  state.cmdkReturnFocus = null;
}

/* ==========================================================================
   7d. 诊断终端（真实插件日志）
   数据来自 web/logs 的内存环缓冲，只含插件自身经安全辅助函数发出的事件。
   轮询只在实例诊断视图可见时运行，切走即停。
   ========================================================================== */
const LOG_POLL_MS = 3000;

function logTime(ts) {
  const d = new Date((ts || 0) * 1000);
  const pad = n => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function renderTerminal(container, entries, { title = "probe.sh", empty = "暂无日志事件" } = {}) {
  if (!container) return;
  container.classList.add("mac-terminal");
  // 复用同一个 body 节点：轮询每 3 秒重渲染一次，整块替换会让用户翻看历史时
  // 被强制弹回底部。保留节点 + 只在“本来就贴着底部”时跟随新日志。
  let body = container.querySelector(".mac-terminal-body");
  const wasAtBottom = body
    ? body.scrollHeight - body.scrollTop - body.clientHeight < 24
    : true;

  const lines = [];
  for (const entry of entries) {
    const level = entry.level || "info";
    for (const text of entry.lines || []) {
      lines.push(h("div", { class: "term-line" }, [
        h("span", { class: "term-time", text: logTime(entry.ts) }),
        h("span", { class: `term-tag ${level}`, text: level.toUpperCase() }),
        h("span", { class: "term-msg", text }),
      ]));
    }
  }
  const focusedLevel = container.contains(document.activeElement)
    ? document.activeElement?.dataset?.logsLevel : null;
  const bar = h("div", { class: "mac-terminal-bar" }, [
    h("div", { class: "mac-dots" }, [
      h("span", { class: "mac-dot red" }),
      h("span", { class: "mac-dot yellow" }),
      h("span", { class: "mac-dot green" }),
    ]),
    h("span", { class: "mac-terminal-title", text: title }),
    h("div", { class: "terminal-levels", role: "group", "aria-label": "日志档位" }, [
      ...[["main", "摘要与告警"], ["debug", "DEBUG 过程"]].map(([level, label]) =>
        h("button", {
          type: "button", class: "nav-btn terminal-level-btn",
          "data-logs-level": level, "aria-pressed": String(state.logsLevel === level),
          text: label, onClick: () => setLogsLevel(level),
        })
      ),
    ]),
    // 轮询停了就不能再显示「实时」：连续失败达阀值或切走视图都会停掉
    h("span", { class: `mac-terminal-status${state.logsTimer ? "" : " paused"}` }, [
      h("span", { class: "mac-status-indicator" }),
      h("span", { text: state.logsTimer ? "实时" : "已暂停" }),
    ]),
  ]);

  if (body) {
    // 只换行内容，body 节点本身留着：滚动位置与用户的选择都不会被重置
    body.replaceChildren(...(lines.length ? lines : [h("div", { class: "term-empty", text: empty })]));
  } else {
    body = h("div", { class: "mac-terminal-body" }, lines.length ? lines : [h("div", { class: "term-empty", text: empty })]);
  }
  container.replaceChildren(bar, body);
  if (focusedLevel) bar.querySelector(`[data-logs-level="${focusedLevel}"]`)?.focus({ preventScroll: true });
  // 只有本来就在底部才跟随新日志；用户往上翻看时保持原位
  if (wasAtBottom) body.scrollTop = body.scrollHeight;
}

async function copyPlainText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (_) {}
  const previous = document.activeElement;
  const ta = h("textarea", { style: { position: "fixed", opacity: "0" } });
  ta.value = text;
  document.body.appendChild(ta);
  try {
    ta.select();
    return document.execCommand("copy");
  } catch (_) {
    return false;
  } finally {
    ta.remove();
    previous?.focus?.({ preventScroll: true });
  }
}

/* ==========================================================================
   7e. 错误追踪终端（macOS 仿苹果黑曜石终端）
   专用于推文发送失败时的 ActionFailed 等错误追踪，支持状态提取、高亮与一键复制。
   ========================================================================== */
function renderErrorTerminal(rawError, { title = "delivery_error.log", status = "FAILED", uncertain = false } = {}) {
  const str = String(rawError || "");
  let retcode = "";
  const m = str.match(/retcode[=:]\s*(\d+)/i);
  if (m) retcode = m[1];
  const exitStatus = uncertain ? "投递待核实" : retcode ? `EXIT ${retcode}` : status;

  const copyBtn = h("button", {
    class: "mac-copy-btn",
    type: "button",
    title: "复制完整错误信息",
    html: `${svgIcon("copy", 11)}<span>复制</span>`,
    onClick: async (e) => {
      e.stopPropagation();
      const copied = await copyPlainText(str);
      if (copied) {
        copyBtn.innerHTML = `${svgIcon("check", 11)}<span>已复制</span>`;
        copyBtn.classList.add("copied");
        setTimeout(() => {
          copyBtn.innerHTML = `${svgIcon("copy", 11)}<span>复制</span>`;
          copyBtn.classList.remove("copied");
        }, 1800);
      }
    },
  });

  const bar = h("div", { class: "mac-terminal-bar" }, [
    h("div", { class: "mac-dots" }, [
      h("span", { class: "mac-dot red" }),
      h("span", { class: "mac-dot yellow" }),
      h("span", { class: "mac-dot green" }),
    ]),
    h("span", { class: "mac-terminal-title mono", text: title }),
    h("div", { class: "mac-terminal-actions" }, [
      copyBtn,
      h("span", { class: `mac-terminal-status-badge ${uncertain ? "warn" : "bad"}` }, [
        h("span", { class: "status-dot" }),
        h("span", { text: exitStatus }),
      ]),
    ]),
  ]);

  const body = h("div", { class: "mac-terminal-body mac-error-body" });
  let msgMatch = str.match(/message=['"]([^'"]+)['"]/);
  let mainMsg = msgMatch ? msgMatch[1] : "";

  const lines = [
    h("div", { class: "term-line prompt-line" }, [
      h("span", { class: "term-prompt", text: "$" }),
      h("span", { class: "term-cmd", text: "bot.send_forward_msg --verbose" }),
    ]),
  ];

  if (retcode || mainMsg) {
    lines.push(
      h("div", { class: "term-line error-highlight-line" }, [
        h("span", { class: "term-tag critical", text: exitStatus }),
        h("span", { class: "term-msg term-error-msg", text: mainMsg || str }),
      ])
    );
  }

  lines.push(
    h("div", { class: "term-line raw-log-line" }, [
      h("span", { class: "term-msg mono", text: str }),
    ])
  );

  body.replaceChildren(...lines);
  return h("div", { class: "mac-terminal mac-error-terminal" }, [bar, body]);
}

/* 在途守卫：轮询与「进入视图时的 reset 拉取」可能重叠，两次请求会拿到同一批
   seq 各自 concat，同一批日志在终端里出现两遍（接口慢于 3s 轮询间隔即可复现）。
   reset 请求优先：它清空后重拉，普通增量请求直接让位。代际号作废 reset 之前
   出发的在途增量——只拦新请求拦不住已经发出去的，旧响应会把刚清空的 state
   重新填满；seq 去重防重不防序，写入后再按 seq 排序兜底。 */
let logsInFlight = null;
let logsResetPending = false;
let logsGeneration = 0;

async function setLogsLevel(level) {
  if (!["main", "debug"].includes(level) || level === state.logsLevel) return;
  state.logsLevel = level;
  logPollFailures = 0;
  const request = reloadLogs({ reset: true });
  const generation = logsGeneration;
  markData("logs");
  try { await request; } catch (error) {
    if (generation === logsGeneration) showAlert(error.message || "日志读取失败", "error");
  }
}

async function reloadLogs({ reset = false } = {}) {
  if (reset) {
    logsResetPending = true;
    logsGeneration += 1;
    state.logs = [];
    state.logsAfterSeq = 0;
  } else if (logsInFlight || logsResetPending) {
    // 跳过的一轮既不算成功也不算失败：返回值让调用方别拿去重置失败计数
    return "skipped";
  }
  const myGeneration = logsGeneration;
  const myLevel = state.logsLevel;
  const request = (async () => {
    const res = await apiGet("web/logs", { after_seq: state.logsAfterSeq || undefined, level: myLevel });
    if (myGeneration !== logsGeneration || myLevel !== state.logsLevel) return "skipped";
    if (res.level && res.level !== myLevel) throw new Error("日志档位响应不一致");
    // 插件进程重启后 seq 从 1 重新计数：旧游标可能已小于新序号（重启后
    // 又刷出更多条），只靠 next_seq 兜不住，以会话标识为准清空重拉。
    if (res.session_id) {
      if (state.logsSession && res.session_id !== state.logsSession) {
        state.logsSession = res.session_id;
        return reloadLogs({ reset: true });
      }
      state.logsSession = res.session_id;
    }
    // 二级兜底：游标不可能存在（比服务端下一个序号还大）时同样重拉
    if (state.logsAfterSeq && res.next_seq && res.next_seq <= state.logsAfterSeq) {
      return reloadLogs({ reset: true });
    }
    const incoming = res.entries || [];
    state.logsMax = res.max_entries || state.logsMax;
    if (incoming.length) {
      // 按 seq 去重：即便守卫失效（例如 reset 与增量交错），也不会重复追加
      const seen = new Set(state.logs.map(e => e.seq));
      const fresh = incoming.filter(e => !seen.has(e.seq));
      if (fresh.length) {
        state.logs = state.logs.concat(fresh).sort((a, b) => a.seq - b.seq);
        // 取最大值而不是「最后一个」：已经按 seq 排序兜底，这行不该再依赖
        // 后端一定按升序返回
        state.logsAfterSeq = Math.max(state.logsAfterSeq, ...fresh.map(e => e.seq));
      }
      // 前端与后端同上限，避免长时间停留后无限增长
      if (state.logsMax && state.logs.length > state.logsMax) {
        state.logs = state.logs.slice(-state.logsMax);
      }
    }
    markData("logs");
  })();

  logsInFlight = request;
  try {
    return await request;
  } catch (error) {
    if (myGeneration !== logsGeneration || myLevel !== state.logsLevel) return "skipped";
    throw error;
  } finally {
    if (logsInFlight === request) logsInFlight = null;
    if (reset && myGeneration === logsGeneration) logsResetPending = false;
  }
}

/* 轮询失败容错：一次网络抖动不该永久杀掉终端（切回视图才会重启），
   连续 LOG_POLL_MAX_FAILURES 次失败才认定通道坏了主动停掉。 */
const LOG_POLL_MAX_FAILURES = 5;
let logPollFailures = 0;

function startLogPolling() {
  stopLogPolling();
  logPollFailures = 0;
  const timer = setInterval(() => {
    const generation = logsGeneration;
    reloadLogs()
      .then(result => {
        if (state.logsTimer === timer && generation === logsGeneration && result !== "skipped") logPollFailures = 0;
      })
      .catch(() => {
        if (state.logsTimer !== timer || generation !== logsGeneration) return;
        logPollFailures += 1;
        if (logPollFailures >= LOG_POLL_MAX_FAILURES) stopLogPolling();
      });
  }, LOG_POLL_MS);
  state.logsTimer = timer;
  markData("logs");   // 让终端状态标签从「已暂停」回到「实时」
}

function stopLogPolling() {
  if (!state.logsTimer) return;
  clearInterval(state.logsTimer);
  state.logsTimer = 0;
  markData("logs");   // 让终端状态标签跟着变成「已暂停」
}

/* ==========================================================================
   8. Theme
   ========================================================================== */
/* 主题切换只在本次会话内生效，不做持久化：AstrBot Plugin Pages 的 iframe 使用
   sandbox="allow-scripts allow-forms allow-downloads"（无 allow-same-origin），
   opaque origin 下浏览器存储任何访问都抛 SecurityError，曾拖垮整页启动
   （529ee81，见 Progress/2026-09-04.md）。跨会话主题由宿主 WebUI 负责，
   onContext 会把宿主的主题推送下来。故页面内禁止访问浏览器存储。 */
function initTheme() {
  const context = bridge?.getContext?.() || {};
  const initialDark = document.documentElement.classList.contains("dark-theme");
  applyTheme(typeof context.isDark === "boolean" ? context.isDark : initialDark);
  // 嵌入时主题由 AstrBot 统一管理；独立预览仍可手动切换。
  if (els.themeToggleBtn) els.themeToggleBtn.hidden = window.parent !== window;
  bridge?.onContext?.(nextContext => {
    if (typeof nextContext?.isDark === "boolean") applyTheme(nextContext.isDark);
  });
}
function applyTheme(isDark) {
  document.documentElement.classList.toggle("dark-theme", !!isDark);
  document.documentElement.classList.toggle("light-theme", !isDark);
  if (els.themeLabel) els.themeLabel.textContent = isDark ? "亮色模式" : "暗色模式";
}
function toggleTheme() {
  if (window.parent !== window) return;
  applyTheme(!document.documentElement.classList.contains("dark-theme"));
}
