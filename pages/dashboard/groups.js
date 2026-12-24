'use strict';
/* Dashboard 分片（经典 script 按序加载）：分组列表 / 编辑器 / 草稿 / 订阅源 / 推送目标 / 黑名单
加载顺序见 index.html 与 core.js 头注。 */

/* ==========================================================================
   10. Groups — 列表 / 编辑器 / 草稿 / 订阅源 / 推送目标 / 黑名单
   ========================================================================== */
const EDITABLE_FIELDS = [
  "name","enabled","check_interval_minutes","daily_check_times","notify_no_updates","translate_enabled",
  "filter_reposts_enabled","filter_sensitive_enabled","filter_plain_text_enabled","media_only_enabled",
  "omit_status_url","hide_original_when_translated","max_tweets_per_check",
  "push_targets","watch_users","watch_queries","watch_lists",
];
const INVALID_GROUP_FIELDS = ["invalid_push_targets", "invalid_watch_users", "invalid_watch_queries", "invalid_watch_lists"];

function inferQueryType(value) {
  return String(value || "").trim().startsWith("#") ? "tag" : "phrase";
}

function partialSyncWarning(res, fallbackPrefix) {
  if (!res) return "";
  if (res.sync_error || res.runtime_error || res.cleanup_status === "partial_failure") {
    if (res.message) return res.message;
    const parts = [];
    if (res.runtime_error) parts.push(`运行数据清理失败：${res.runtime_error}`);
    if (res.sync_error) parts.push(`数据库同步失败：${res.sync_error}`);
    return parts.length ? `${fallbackPrefix}，${parts.join("；")}` : `${fallbackPrefix}，但存在部分同步失败`;
  }
  return "";
}

function mergeDraftAfterToggle(prevServer, prevDraft, nextServer) {
  const nextSnap = snapshotGroup(nextServer);
  if (!prevDraft || !prevServer) return nextSnap;
  const prevSnap = snapshotGroup(prevServer);
  for (const field of [...EDITABLE_FIELDS, ...INVALID_GROUP_FIELDS]) {
    if (field === "enabled") continue;
    if (JSON.stringify(prevDraft[field]) !== JSON.stringify(prevSnap[field])) {
      nextSnap[field] = Array.isArray(prevDraft[field])
        ? prevDraft[field].map(item => (item && typeof item === "object" ? { ...item } : item))
        : prevDraft[field];
    }
  }
  return nextSnap;
}

function snapshotGroup(group) {
  if (!group) return null;
  const snap = {};
  for (const f of EDITABLE_FIELDS) {
    if (f === "watch_lists") {
      snap.watch_lists = [...(group.watch_lists || [])];
    } else if (f === "filter_reposts_enabled") {
      snap.filter_reposts_enabled = group.filter_reposts_enabled !== false;
    } else if (f === "daily_check_times" || f === "push_targets" || f === "watch_users") {
      snap[f] = Array.isArray(group[f]) ? [...group[f]] : [];
    } else if (f === "watch_queries") {
      snap[f] = Array.isArray(group[f])
        ? group[f].map(q => typeof q === "string"
          ? { query: q, type: inferQueryType(q) }
          : { query: q.query, type: q.type || inferQueryType(q.query) })
        : [];
    } else if (f === "check_interval_minutes") {
      snap[f] = group[f] ?? 30;
    } else if (f === "max_tweets_per_check") {
      snap[f] = group[f] ?? 0;
    } else if (f === "media_only_enabled") {
      snap[f] = typeof group[f] === "string" ? group[f] : (group[f] ? "仅媒体（保留作者）" : "完整推文");
    } else if (["enabled","notify_no_updates","translate_enabled","filter_sensitive_enabled","filter_plain_text_enabled","omit_status_url","hide_original_when_translated"].includes(f)) {
      snap[f] = !!group[f];
    } else { snap[f] = group[f] || ""; }
  }
  snap.group_id = group.group_id; snap.group_type = group.group_type;
  for (const field of INVALID_GROUP_FIELDS) {
    snap[field] = Array.isArray(group[field]) ? [...group[field]] : [];
  }
  return snap;
}

/* 输入校验就地反馈：输入框轻微抖动红边，就地错误提示淡入，不向全局通知栈发射打扰弹窗 */
function flashInputError(input, errNode, message) {
  if (input) {
    input.classList.remove("input-error");
    void input.offsetWidth;
    input.classList.add("input-error");
    input.addEventListener("input", () => input.classList.remove("input-error"), { once: true });
  }
  if (errNode) {
    if (message) errNode.textContent = message;
    errNode.style.display = "";
  }
}

// 只有目标和博主列表接受原样写回的无效项。搜索词和 List 由后端严格校验。
function buildGroupPayload(d, serverGroup) {
  const base = snapshotGroup(serverGroup);
  const payload = base ? { group_id: d.group_id } : { ...d };
  const changed = field => !base || JSON.stringify(d[field]) !== JSON.stringify(base[field]);
  for (const field of EDITABLE_FIELDS) {
    if (field === "push_targets" || field === "watch_users") {
      const invalid = `invalid_${field}`;
      if (changed(field) || changed(invalid)) payload[field] = [...(d[field] || []), ...(d[invalid] || [])];
    } else if (base && changed(field)) payload[field] = d[field];
  }
  return payload;
}

function dailyTimesError(times) {
  return times.some(t => !/^([01]\d|2[0-3]):[0-5]\d$/.test(t))
    ? "每日检查时间无效，请按 HH:MM 填写，多个时间用逗号分隔。" : "";
}

function syncGroupDrafts() {
  for (const g of state.groups) {
    if (!state.groupDrafts[g.group_id]) state.groupDrafts[g.group_id] = snapshotGroup(g);
  }
}

/* 脏检查缓存：服务器快照 JSON 按分组对象身份缓存（state.groups 整体换新时
   自动失效）；draft JSON 按修订号缓存。元数据放 WeakMap 而非 draft 属性，
   保证 stringify 结果与 POST payload 形状不变。 */
const groupSnapJsonCache = new WeakMap();
const draftRevCache = new WeakMap();
const draftJsonCache = new WeakMap();

function draftJson(d) {
  const rev = draftRevCache.get(d) || 0;
  const cached = draftJsonCache.get(d);
  if (cached && cached.rev === rev) return cached.json;
  const json = JSON.stringify(d);
  draftJsonCache.set(d, { rev, json });
  return json;
}

function hasGroupDraftChanges(groupId) {
  const g = state.groups.find(x => x.group_id === groupId);
  const d = state.groupDrafts[groupId];
  if (!g || !d) return false;
  let snapJson = groupSnapJsonCache.get(g);
  if (snapJson === undefined) {
    snapJson = JSON.stringify(snapshotGroup(g));
    groupSnapJsonCache.set(g, snapJson);
  }
  return snapJson !== draftJson(d);
}

function isGroupDirty(groupId) {
  return hasGroupDraftChanges(groupId) || hasPendingBlacklist(groupId);
}

let groupListRenderPending = false;
/* 每键只调度一次列表重渲（rAF 合帧），列表重建成本不再随击键线性叠加 */
function scheduleGroupListRender() {
  if (groupListRenderPending) return;
  groupListRenderPending = true;
  requestAnimationFrame(() => {
    groupListRenderPending = false;
    renderGroupCards();
  });
}

function updateDraft(groupId, field, val) {
  const d = state.groupDrafts[groupId]; if (!d) return;
  d[field] = val;
  draftRevCache.set(d, (draftRevCache.get(d) || 0) + 1);
  scheduleGroupListRender();
  // 抽屉里的控件只改草稿：页脚保存按钮要立刻从「已保存」变成可点的「保存」
  if (groupId === state.selectedGroupId) refreshSheetSaveState();
}

/* --------------------------------------------------------------------------
   Group List（含健康徽标：服务端 attention_items + 无效条目计数）
   -------------------------------------------------------------------------- */
function groupHealthInfo(g, draft = g) {
  const attention = Array.isArray(g.attention_items) ? g.attention_items : [];
  // 服务端的无效条目提醒与草稿隔离区是同一批问题，只按条目计一次。
  const other = attention.filter(i => !INVALID_GROUP_FIELDS.includes(i.key));
  const invalidCount = INVALID_GROUP_FIELDS.reduce((n, key) => n + (draft[key]?.length || 0), 0);
  const count = other.length + invalidCount;
  const titles = other.map(i => i.title || "").filter(Boolean);
  if (invalidCount) titles.unshift(`${invalidCount} 个无效条目`);
  return {
    count,
    title: count
      ? `需注意：${titles.slice(0, 2).join("、") || "存在需要处理的问题"}${titles.length > 2 ? " 等" : ""}`
      : "运行正常",
  };
}

function renderGroupCards() {
  if (!els.groupsGrid) return;
  if (!state.groups.length) {
    els.groupsGrid.replaceChildren(h("div", { class: "panel empty-note", text: "暂无分组，点击右上角新建。" }));
    return;
  }
  const expandedChecks = new Set(
    [...els.groupsGrid.querySelectorAll('.gc-push-controls button[aria-expanded="true"]')]
      .map(button => button.getAttribute("aria-controls")),
  );
  els.groupsGrid.replaceChildren(...state.groups.map(g => groupCard(g, expandedChecks)));
}

function groupCard(g, expandedChecks) {
  const d = state.groupDrafts[g.group_id] || snapshotGroup(g);
  const scheduler = state.overview?.scheduler;
  const control = scheduler?.push_control?.groups?.[g.group_id];
  let pushStatus = "运行中";
  if (control?.paused) pushStatus = "已暂停";
  else if (!d.enabled) pushStatus = "已停用";
  else if (d.check_interval_minutes === 0 && !d.daily_check_times.length) pushStatus = "仅手动检查";
  else if (control?.pending?.length) pushStatus = "待重建基线";
  else if (!control) pushStatus = "推送状态暂不可用";
  else if (!scheduler.running) pushStatus = "调度器未启动";

  const dirtyLabel = hasGroupDraftChanges(g.group_id) ? "未保存" : hasPendingBlacklist(g.group_id) ? "黑名单未保存" : "";
  const isTag = g.group_type === "tag";
  const isList = g.group_type === "list";
  const typeLabel = isTag ? "关键词搜索" : isList ? "List 列表" : "博主订阅";
  // 后端 watch_queries 是 {query,type} 对象数组，chips 需要纯文本
  const sources = (isTag ? (d.watch_queries || []) : isList ? (d.watch_lists || []) : (d.watch_users || []))
    .map(v => (v && typeof v === "object" ? (v.query ?? v.value ?? "") : v))
    .filter(v => v !== "" && v != null);
  const targets = d.push_targets || [];
  const invalidTargets = d.invalid_push_targets || [];
  const intervalOn = d.check_interval_minutes > 0;
  const daily = (d.daily_check_times || []).join(", ");
  const repostFilter = d.filter_reposts_enabled ? "已开启" : "已关闭";
  const plainFilter = d.filter_plain_text_enabled ? "仅媒体" : "全部";
  const sensitiveFilter = g.filter_sensitive_available === false
    ? "仅 Nitter 对新推文不生效"
    : (d.filter_sensitive_enabled ? "已开启" : "已关闭");
  const health = groupHealthInfo(g, d);
  const preview = sources.slice(0, 8);
  // 无效条目隔离区：tag/list 分组的无效项由后端放在 invalid_watch_queries/lists，
  // 旧代码只处理了 invalid_watch_users，这里按分组类型补齐。
  const invalidSources = isTag
    ? (d.invalid_watch_queries || [])
    : isList
      ? (d.invalid_watch_lists || [])
      : (d.invalid_watch_users || []);

  return h("div", { class: `group-card${dirtyLabel ? " dirty" : ""}` }, [
    h("div", { class: "gc-header" }, [
      h("div", { class: "gc-title" }, [
        h("span", { class: "gc-title-text", text: d.name || g.name }),
        h("span", { class: "gc-type-tag", text: typeLabel }),
        dirtyLabel ? h("span", { class: "badge badge-warn", text: dirtyLabel }) : null,
      ]),
      h("span", {
        class: "gc-badge " + (pushStatus === "运行中" ? "active" : "disabled"),
        text: pushStatus,
      }),
    ]),
    h("div", { class: "gc-meta-grid" }, [
      h("div", {}, [h("span", { text: "检查间隔: " }), h("span", { text: intervalOn ? `${d.check_interval_minutes} 分钟` : "已关闭" })]),
      h("div", {}, [h("span", { text: "转推过滤: " }), h("span", { text: repostFilter })]),
      h("div", {}, [h("span", { text: "每日定时: " }), h("span", { text: daily || "无" })]),
      h("div", {}, [h("span", { text: "纯文本过滤: " }), h("span", { text: plainFilter })]),
      h("div", {}, [h("span", { text: "订阅翻译: " }), h("span", { text: d.translate_enabled ? "已开启" : "已关闭" })]),
      h("div", {}, [h("span", { text: "无更新提示: " }), h("span", { text: d.notify_no_updates ? "已开启" : "已关闭" })]),
      !isTag && !isList ? h("div", {}, [
        h("span", { text: "敏感推文过滤: " }),
        h("span", { text: sensitiveFilter }),
      ]) : null,
    ]),
    h("div", {}, [
      h("div", { class: "gc-chips-header" }, [
        h("span", { class: "row" }, [
          h("span", { class: `health-dot ${health.count ? "warn" : "ok"}`, title: health.title }),
          h("span", {
            text: isTag
              ? `搜索词（${sources.length} 个）`
              : isList ? `List（${sources.length} 个）` : `关注博主（${sources.length} 位）`,
          }),
        ]),
      ]),
      h("div", { class: "gc-chips", style: { marginTop: "6px" } },
        preview.length || invalidSources.length
          ? [
              ...preview.map(v => h("span", { class: "chip-entity", title: v }, [
                h("span", { text: isTag ? v : (isList ? `List:${v}` : `@${v}`) }),
              ])),
              sources.length > preview.length
                ? h("span", { class: "chip-entity more", text: `+${sources.length - preview.length} 更多` })
                : null,
              ...invalidSources.slice(0, 3).map(v => h("span", { class: "chip-entity invalid", title: "无效条目", text: v })),
            ].filter(Boolean)
          : [h("span", { class: "hint", text: "暂无订阅源" })],
      ),
    ]),
    h("div", { class: "gc-targets-box" }, [
      h("div", { class: "gc-targets-title", text: "接收目标群聊:" }),
      ...(targets.length || invalidTargets.length
        ? [
            ...targets.map(t => {
              const umo = typeof t === "string" ? t : (t?.umo || "");
              return h("div", { class: "target-row" }, [
                h("span", { text: replayTargetShortLabel(umo) }),
                h("span", { class: "mono target-umo", text: umo }),
              ]);
            }),
            ...invalidTargets.map(t => {
              const umo = typeof t === "string" ? t : (t?.umo || "");
              return h("div", { class: "target-row gone" }, [
                h("span", { text: replayTargetShortLabel(umo) }),
                h("span", { class: "mono target-umo", text: umo }),
              ]);
            }),
          ]
        : [h("div", { class: "hint", text: "未配置推送目标" })]),
    ]),
    h("div", { class: "gc-card-actions" }, [
      g.group_id !== "default"
        ? h("button", {
            class: "btn btn-sm btn-danger gc-del-btn",
            type: "button",
            text: "删除分组",
            title: `删除分组 [${g.name || g.group_id}]`,
            onClick: e => { e.stopPropagation(); confirmDeleteGroup(g.group_id); },
          })
        : h("span", { class: "gc-del-placeholder", "aria-hidden": "true" }),
      h("label", {
        class: "toggle gc-toggle",
        title: d.enabled ? "点击停用此分组" : "点击启用此分组",
        onClick: e => e.stopPropagation(),
      }, [
        h("input", {
          type: "checkbox",
          // 与同卡其它状态一样读草稿，不读服务器快照
          checked: !!d.enabled,
          onChange: e => toggleGroupEnabled(g.group_id, e.target.checked, e.target),
        }),
        h("span", { class: "toggle-track" }),
        h("span", { class: "gc-toggle-label", text: d.enabled ? "已启用" : "已停用" }),
      ]),
      h("button", {
        class: "btn btn-sm btn-primary gc-edit-btn",
        type: "button",
        text: "编辑详细配置",
        onClick: e => { e.stopPropagation(); openGroupSheet(g.group_id); },
      }),
    ]),
    control ? groupPushControls(g.group_id, control, expandedChecks) : null,
  ]);
}

function groupPushControls(groupId, control, expandedChecks) {
  const panelId = `gc-checks-${groupId}`;
  const expanded = expandedChecks.has(panelId);
  const sourcesId = `${panelId}-sources`;
  const previewLimit = 5;
  const pending = new Set(control.pending || []);
  const lastSuccess = control.last_success || {};
  const sources = [...new Set([...pending, ...Object.keys(lastSuccess)])];
  const remaining = sources.length - previewLimit;
  const showAll = remaining > 0 && expandedChecks.has(sourcesId);
  const rows = sources.map((source, index) => {
    const stamp = Object.hasOwn(lastSuccess, source) ? lastSuccess[source] : null;
    const awaitingBaseline = pending.has(source);
    return h("div", { class: "gc-checks-source", hidden: index >= previewLimit && !showAll }, [
      h("span", { text: source }),
      h("span", { class: "gc-checks-result" }, [
        awaitingBaseline ? h("span", { text: "待重建基线" }) : null,
        stamp ? h("span", { class: "gc-checks-time", text: formatDateTime(stamp), title: "上次成功检查" }) : null,
      ]),
    ]);
  });
  const sourceList = h("div", {
    id: sourcesId, class: "gc-checks-sources", tabindex: showAll ? "0" : null,
  }, rows);
  const showMoreLabel = `查看其余 ${remaining} 个来源`;
  const panel = h("div", { id: panelId, class: "gc-checks-panel", hidden: !expanded }, [
    h("div", { class: "gc-checks-stats" }, [
      h("span", { text: `历史过滤 ${control.historical_skipped || 0}` }),
      control.recovery_observed ? h("span", { text: `恢复扫描 ${control.recovery_observed}` }) : null,
      control.limit_skipped ? h("span", { text: `超额跳过 ${control.limit_skipped}` }) : null,
      control.sensitive_filtered ? h("span", { text: `敏感过滤 ${control.sensitive_filtered}` }) : null,
      h("span", { text: `待重试 ${control.preparation_retries || 0}` }),
      h("span", { text: `重试耗尽 ${control.preparation_exhausted || 0}` }),
    ]),
    sources.length ? sourceList : h("div", { text: "暂无成功检查记录" }),
    remaining > 0 ? h("button", {
      id: `${sourcesId}-toggle`,
      class: "btn btn-sm gc-checks-more", type: "button",
      "aria-controls": sourcesId, "aria-expanded": String(showAll),
      text: showAll ? "收起来源" : showMoreLabel,
      onClick: e => {
        e.stopPropagation();
        const button = e.currentTarget;
        const reveal = button.getAttribute("aria-expanded") === "false";
        rows.slice(previewLimit).forEach(row => { row.hidden = !reveal; });
        if (reveal) sourceList.tabIndex = 0;
        else {
          sourceList.removeAttribute("tabindex");
          sourceList.scrollTop = 0;
        }
        button.setAttribute("aria-expanded", String(reveal));
        button.textContent = reveal ? "收起来源" : showMoreLabel;
      },
    }) : null,
  ]);
  return h("div", { class: "gc-push-controls" }, [
    h("div", { class: "gc-push-toolbar" }, [
      h("button", {
        id: `${panelId}-toggle`, class: "btn btn-sm gc-checks-toggle", type: "button",
        "aria-controls": panelId, "aria-expanded": String(expanded),
        onClick: e => {
          e.stopPropagation();
          panel.hidden = !panel.hidden;
          e.currentTarget.setAttribute("aria-expanded", String(!panel.hidden));
        },
      }, [iconEl("chevron", 14), "最近检查"]),
      h("button", {
        id: `${panelId}-pause`, class: "btn btn-sm gc-pause-btn", type: "button",
        text: control.group_paused ? "解除分组暂停" : "暂停推送",
        onClick: e => { e.stopPropagation(); changePushPause(groupId, !control.group_paused, e.currentTarget); },
      }),
    ]),
    panel,
  ]);
}

/* 卡片上的启用开关：只翻 enabled 一个字段，落盘走部分更新。
   不读 state.groups 拼全量 payload——那会把别处刚改过的 push_targets /
   watch_users 用本页的旧值写回，也会把 tag/list 分组里通不过校验的无效
   订阅条目整段抹掉（update_group 对缺省字段保留原值）。 */
async function toggleGroupEnabled(gid, enabled, input) {
  if (!state.groups.some(g => g.group_id === gid)) return;
  const res = await withAction(async () => {
    const prevServer = state.groups.find(g => g.group_id === gid);
    const prevDraft = state.groupDrafts[gid];
    const updated = await apiPost("web/groups/update", { group_id: gid, enabled });
    const message = enabled ? "分组已启用" : "分组已停用";
    const warnMsg = partialSyncWarning(updated, message);
    if (updated?.group) {
      // update 响应带回与 web/groups 同一序列化的分组（含 attention_items）：
      // 原位替换卡片数据，并用最新服务端快照重建草稿（仅保留尚未保存的其他编辑字段），
      // 避免后续改名时把别处更新过的 push_targets / watch_users 用旧草稿覆盖回去。
      state.groups = state.groups.map(g =>
        g.group_id === updated.group.group_id ? updated.group : g,
      );
      state.groupDrafts[gid] = mergeDraftAfterToggle(prevServer, prevDraft, updated.group);
      markData("groups");
      // 启停会改变总览计数，刷新失败时保留旧快照。
      await reloadOverviewData().catch(() => {});
      markData("overview");
    } else {
      updateDraft(gid, "enabled", enabled);
      await reloadGroupState();
    }
    return warnMsg ? { message: warnMsg, alertKind: "warn" } : { message };
  }, undefined, { reload: false });
  // 失败或被在途动作丢弃时 withAction 返回 null，且不会重渲染：
  // 浏览器已经把勾选框翻过去了，必须手动退回。读草稿而不是 !enabled，
  // 免得依赖「渲染时的草稿值仍等于 !enabled」这个时序假设。
  if (res === null && input) {
    input.checked = !!(state.groupDrafts[gid] || {}).enabled;
  }
}

function selectGroup(gid, { force = false } = {}) {
  const prev = state.groups.find(g => g.group_id === state.selectedGroupId);
  if (!force && prev && isGroupDirty(state.selectedGroupId) && sheetOpen) {
    openConfirm({
      title: "丢弃未保存的更改？",
      desc: "当前分组的修改尚未保存，切换后将丢失。",
      confirmText: "丢弃并切换", danger: true,
      action: () => {
        state.groupDrafts[prev.group_id] = snapshotGroup(prev);
        delete state.pendingBlacklists[prev.group_id];
        selectGroup(gid, { force: true });
      },
    });
    return;
  }
  state.selectedGroupId = gid;
  renderGroupCards();
}

/* --------------------------------------------------------------------------
   Group Sheet（抽屉编辑器）
   内容分区与旧左右分栏一致：基础开关 / 订阅源 / 推送目标 / 黑名单，
   差异只在容器形态（抽屉）与打开时机（点卡片进入）。
   -------------------------------------------------------------------------- */
/* 分组编辑器是"本地草稿 + 显式保存"：所有控件只改 draft 并就地刷新，
   页脚「保存」一次性提交。删除类操作仍然弹确认框询问（移除订阅源/推送目标/
   黑名单），保存类不再逐次弹窗打断。 */
function openGroupSheet(gid) {
  const g = state.groups.find(x => x.group_id === gid);
  if (!g) return;
  state.selectedGroupId = gid;
  const d = state.groupDrafts[gid] || snapshotGroup(g);
  const sensitiveFilterHint = g.filter_sensitive_available === false
    ? "仅 Nitter 模式下，过滤敏感推文对新抓取的推文不生效。Nitter RSS 和 HTML 缺少敏感标记。"
    : "只过滤 FxTwitter 明确标记为敏感的推文。混合模式回退到 Nitter 后，新抓取的推文会照常推送。";

  const contentSelect = createSelect({
    value: d.media_only_enabled,
    options: ["完整推文", "仅媒体（保留作者）", "仅媒体（不含文字）"].map(value => ({ value, text: value })),
  });
  contentSelect.onChange(value => updateDraft(gid, "media_only_enabled", value));

  const body = h("div", { class: "vstack group-editor" }, [
    h("label", { class: "field" }, [
      h("span", { text: "分组名称" }),
      h("input", {
        type: "text",
        value: d.name,
        onInput: e => updateDraft(gid, "name", e.target.value.trim()),
      }),
    ]),
    toggleRow(d.enabled, "启用此分组", v => updateDraft(gid, "enabled", v)),
    h("div", { "data-editor-section": "entities" }, renderEntities(g, d)),
    h("div", { "data-editor-section": "targets" }, renderTargets(g, d)),
    h("section", { class: "vstack group-editor-section" }, [
      h("h3", { class: "section-head", text: "检查计划" }),
      h("div", { class: "editor-grid" }, [
        h("label", { class: "field" }, [
          h("span", { text: "检查间隔（分钟）" }),
          h("input", {
            id: "groupInterval", type: "number", min: 0, max: 1440, step: 1, required: true,
            value: d.check_interval_minutes, "aria-describedby": "groupIntervalHint",
            onInput: e => updateDraft(gid, "check_interval_minutes",
              e.target.value === "" ? "" : Number(e.target.value)),
          }),
          h("span", { id: "groupIntervalHint", class: "hint-line", text: "填 0 关闭间隔检查，最多 1440 分钟。" }),
        ]),
        h("label", { class: "field" }, [
          h("span", { text: "每日检查时间" }),
          h("input", {
            type: "text", placeholder: "08:00, 20:00", "aria-describedby": "dailyTimesHint",
            value: (d.daily_check_times || []).join(", "),
            onInput: e => {
              // 保留非法输入供保存前校验，只有主动留空才关闭每日检查。
              const raw = e.target.value.trim();
              const times = raw.split(/[,，\s]+/).filter(Boolean)
                .map(t => t.replace("：", ":").replace(/^(\d):/, "0$1:"));
              if (raw && !times.length) times.push(raw);
              const error = dailyTimesError(times);
              const hint = document.getElementById("dailyTimesHint");
              if (hint) {
                hint.textContent = error;
                hint.style.display = error ? "" : "none";
              }
              updateDraft(gid, "daily_check_times", times);
            },
          }),
          h("span", { class: "hint-line", text: "多个时间用逗号分隔，留空关闭。" }),
          h("span", { id: "dailyTimesHint", class: "field-error", style: { display: "none" } }),
        ]),
      ]),
      h("div", { class: "vstack-sm" }, [
        toggleRow(d.notify_no_updates, "无更新时也发送提示", v => updateDraft(gid, "notify_no_updates", v)),
        h("span", { class: "hint-line", text: "自动检查没有新推文或首次记录订阅时，通知本组推送目标。" }),
      ]),
    ]),
    h("section", { class: "vstack group-editor-section" }, [
      h("h3", { class: "section-head", text: "推送规则" }),
      h("div", { class: "editor-grid" }, [
        h("div", { class: "vstack-sm" }, [
          toggleRow(d.filter_reposts_enabled, "过滤转推", v => updateDraft(gid, "filter_reposts_enabled", v)),
          h("span", { class: "hint-line", text: "过滤本分组的纯转推，带评论的引用推文仍保留。" }),
        ]),
        g.group_type === "blogger" ? h("div", { class: "vstack-sm" }, [
          toggleRow(d.filter_sensitive_enabled, "过滤敏感推文", v => updateDraft(gid, "filter_sensitive_enabled", v)),
          h("span", { class: "hint-line", text: sensitiveFilterHint }),
        ]) : null,
        h("div", { class: "vstack-sm" }, [
          toggleRow(d.filter_plain_text_enabled, "过滤纯文本推文", v => updateDraft(gid, "filter_plain_text_enabled", v)),
          h("span", { class: "hint-line", text: "开启后跳过纯文字推文，只推送作者自己发了图片、视频或 GIF 的推文。" }),
        ]),
      ]),
      h("label", { class: "field" }, [
        h("span", { text: "分组每轮最多推送条数" }),
        h("input", {
          type: "number", min: 0, max: 200, step: 1, value: d.max_tweets_per_check,
          onInput: e => updateDraft(gid, "max_tweets_per_check",
            e.target.value === "" ? "" : Number(e.target.value)),
        }),
        h("span", { class: "hint-line", text: "填 0 表示不限。每轮统一挑选最新推文，超出名额的旧推文直接跳过。" }),
      ]),
      h("label", { class: "field" }, [
        h("span", { text: "推送内容形式" }),
        contentSelect,
        h("span", { class: "hint-line", text: "选「仅媒体」时不发正文和译文；「不含文字」连作者名、链接和提示也不发，没可用媒体就不发。QQ 合并转发设置仍生效。" }),
      ]),
      toggleRow(!d.omit_status_url, "附带推文链接", v => updateDraft(gid, "omit_status_url", !v)),
    ]),
    h("section", { class: "vstack group-editor-section" }, [
      h("h3", { class: "section-head", text: "翻译" }),
      h("div", { class: "editor-grid" }, [
        toggleRow(d.translate_enabled, "启用翻译", v => updateDraft(gid, "translate_enabled", v)),
        toggleRow(!d.hide_original_when_translated, "有译文时显示原文", v => updateDraft(gid, "hide_original_when_translated", !v)),
      ]),
      h("span", { class: "hint-line", text: "订阅与历史重推共用「AI 翻译」中的模型设置。启用后也会翻译转推原帖和可见引用。仅媒体推送跳过翻译。" }),
    ]),
  ]);

  const footer = [
    h("span", { class: "badge sheet-gid mono", text: g.group_id }),
    g.group_id !== "default"
      ? h("button", { class: "btn btn-danger", type: "button", text: "删除分组", onClick: () => confirmDeleteGroup(gid) })
      : null,
    h("button", { class: "btn", type: "button", text: "关闭", onClick: () => closeSheet() }),
    h("button", {
      class: "btn btn-primary", type: "button", text: "保存",
      "data-sheet-save": "true",
      onClick: () => saveGroup(gid, "分组已保存"),
    }),
  ];

  openSheet({ title: `编辑分组 · ${d.name || g.name}`, body, footer, kind: "group" });
  refreshSheetSaveState();
}

/* 抽屉是否有未保存改动：与卡片上的「未保存」徽标同一口径（isGroupDirty） */
function sheetHasDraftChanges() {
  const gid = state.selectedGroupId;
  return !!gid && isGroupDirty(gid);
}

/* 丢弃当前分组草稿，回到服务器快照 */
function discardGroupDraft() {
  const gid = state.selectedGroupId;
  const g = state.groups.find(x => x.group_id === gid);
  if (!g) return;
  state.groupDrafts[gid] = snapshotGroup(g);
  delete state.targetProbeResults[gid];
  delete state.pendingBlacklists[gid];
  markData("groups");
  refreshGroupSheet(gid);
}

/* 页脚保存按钮与抽屉标题跟随草稿状态：有改动时按钮高亮并显示「保存」，
   无改动时置灰为「已保存」，避免用户反复点保存却看不出结果。 */
function refreshSheetSaveState() {
  const btn = els.sheetFooter?.querySelector("[data-sheet-save]");
  if (!btn) return;
  const dirty = sheetHasDraftChanges();
  btn.disabled = !dirty || state.actionBusy;
  const gid = state.selectedGroupId;
  btn.textContent = !dirty ? "已保存" : hasGroupDraftChanges(gid) ? "保存" : "保存黑名单";
  const g = state.groups.find(x => x.group_id === gid);
  const d = state.groupDrafts[gid];
  if (els.sheetTitle && g) {
    els.sheetTitle.textContent = `编辑分组 · ${(d && d.name) || g.name}`;
  }
}


/* targets 区块局部重建：probe/黑名单等只影响该区块的操作不必整棵重建抽屉 */
function rerenderTargetsSection(gid) {
  if (gid !== state.selectedGroupId) return;   // 请求在途时用户已切换分组，跳过过期重渲
  const g = state.groups.find(x => x.group_id === gid);
  const d = g ? (state.groupDrafts[g.group_id] || snapshotGroup(g)) : null;
  const section = els.sheetBody?.querySelector('[data-editor-section="targets"]');
  if (!g || !d || !section) { if (sheetOpen) openGroupSheet(gid); return; }
  section.replaceChildren(renderTargets(g, d));
}

/* 抽屉原位刷新：chips 的移除按钮闭包捕获的是渲染时的下标，抽屉不跟着 draft
   重建就会按旧下标删错条目，用户也必须关掉抽屉重开才能看到结果。
   只重建 entities/targets 两个数据分区，标题与开关保持原节点（不打断焦点与输入法）。 */
function refreshGroupSheet(gid) {
  if (!sheetOpen || gid !== state.selectedGroupId) return;
  const g = state.groups.find(x => x.group_id === gid);
  const d = g ? (state.groupDrafts[g.group_id] || snapshotGroup(g)) : null;
  if (!g || !d) return;
  const entities = els.sheetBody?.querySelector('[data-editor-section="entities"]');
  if (entities) entities.replaceChildren(renderEntities(g, d));
  rerenderTargetsSection(gid);
  if (els.sheetTitle) els.sheetTitle.textContent = `编辑分组 · ${d.name || g.name}`;
  refreshSheetSaveState();
}

/* 添加类操作后的 chips 原位重绘：只动 chip 区，不重建分区（输入框在容器外，
   连续录入时焦点不丢）。removeChildren/replaceWith 语义见 renderEntityChips 尾部。 */
function rerenderEntityChips(gid) {
  const g = state.groups.find(x => x.group_id === gid);
  const d = g ? (state.groupDrafts[gid] || snapshotGroup(g)) : null;
  if (!g || !d) return;
  const container = els.sheetBody?.querySelector('[data-entity-chips="true"]');
  if (container) renderEntityChips(container, g, d);
}

function rerenderTargetChips(gid) {
  const g = state.groups.find(x => x.group_id === gid);
  const d = g ? (state.groupDrafts[gid] || snapshotGroup(g)) : null;
  if (!g || !d) return;
  const container = els.sheetBody?.querySelector('[data-target-chips="true"]');
  if (container) container.replaceWith(renderTargetChips(g, d, state.targetProbeResults[gid]));
}

function toggleRow(checked, label, onChange) {
  return h("label", { class: "toggle" }, [
    h("input", { type: "checkbox", checked, onChange: e => onChange(e.target.checked) }),
    h("span", { class: "toggle-track" }),
    h("span", { text: label }),
  ]);
}

function renderEntityChips(container, group, draft) {
  const isTag = group.group_type === "tag";
  const isList = group.group_type === "list";
  const icon = isTag ? "hash" : isList ? "rss" : "user";
  const field = isTag ? "watch_queries" : isList ? "watch_lists" : "watch_users";
  // 按值删除而不是按渲染时下标：确认弹窗挂着时 draft 可能已被别的动作改过，
  // 下标会指向另一条订阅源，静默删错。
  const entityValue = item => (item && typeof item === "object" ? item.query : item);
  const nodes = (draft[field] || []).map(item => {
    const val = entityValue(item);
    return h("span", { class: "chip" }, [
      iconEl(icon, 12), h("span", { text: val }),
      h("button", { class: "btn-icon chip-remove", title: "移除", "aria-label": `移除 ${val}`, html: svgIcon("close", 12), onClick: () => {
        if (state.actionBusy) return;
        confirmGroupMutation(group.group_id, {
          title: "移除订阅源？",
          desc: `将从草稿中移除 ${val}，点击抽屉底部的「保存」后生效。`,
          confirmText: "移除",
          danger: true,
          successText: false,
          mutate: () => {
            const current = state.groupDrafts[group.group_id]?.[field] || [];
            updateDraft(group.group_id, field, current.filter(x => entityValue(x) !== val));
          },
        });
      }}),
    ]);
  });
  // 无效订阅源（仅博主分组的 watch_users 有隔离区）：可见、可显式移除
  if (!isTag && !isList) {
    (draft.invalid_watch_users || []).forEach(val => {
      nodes.push(h("span", { class: "chip chip-invalid", title: val }, [
        iconEl(icon, 12), h("span", { text: val }),
        h("span", { class: "badge badge-danger", text: "无效" }),
        h("button", { class: "btn-icon chip-remove", title: "移除", "aria-label": `移除 ${val}`, html: svgIcon("close", 12), onClick: () => {
          if (state.actionBusy) return;
          confirmGroupMutation(group.group_id, {
            title: "移除无效订阅源？",
            desc: `将从草稿中移除 ${val}，点击抽屉底部的「保存」后生效。`,
            confirmText: "移除",
            danger: true,
            successText: false,
            mutate: () => {
              const current = state.groupDrafts[group.group_id]?.invalid_watch_users || [];
              const idx = current.indexOf(val);
              if (idx >= 0) updateDraft(group.group_id, "invalid_watch_users", current.filter((_, i) => i !== idx));
            },
          });
        }}),
      ]));
    });
  }
  container.replaceChildren(...nodes);
}

function renderEntities(group, draft) {
  const isTag = group.group_type === "tag";
  const isList = group.group_type === "list";
  const icon = isTag ? "hash" : isList ? "rss" : "user";
  const label = isTag ? "标签或关键词" : isList ? "Twitter List ID" : "博主用户名";

  const field = isTag ? "watch_queries" : isList ? "watch_lists" : "watch_users";
  const chipList = h("div", { class: "chip-list", "data-entity-chips": "true" });
  renderEntityChips(chipList, group, draft);

  return h("div", { class: "vstack" }, [
    h("div", { class: "section-head" }, [iconEl(icon, 16), `订阅源 — ${label}`]),
    chipList,
    h("div", { class: "input-action-row" }, [
      h("input", { id: isList ? "newWatchListInput" : "newEntityInput", type: "text", placeholder: isTag ? "#tag 或关键词" : isList ? "纯数字 List ID" : "推特用户名", onInput: () => {
        const err = document.getElementById("entityError");
        if (err) err.style.display = "none";
      } }),
      h("button", { class: "btn btn-sm", html: svgIcon("plus", 14), text: "添加", onClick: () => {
        if (state.actionBusy) return;
        if (isList) { addWatchList(group.group_id); }
        else {
          const inp = document.getElementById("newEntityInput");
          const v = inp?.value.trim(); if (!v) return;
          const existing = (draft[field] || []).some(item => (typeof item === "object" ? item.query : item) === v)
            || (draft.invalid_watch_users || []).includes(v);
          if (existing) {
            flashInputError(inp, document.getElementById("entityError"), "订阅源已存在");
            return;
          }
          // 添加是纯增量操作：只写草稿，用户点「保存」时统一提交
          const current = state.groupDrafts[group.group_id]?.[field] || [];
          updateDraft(group.group_id, field, [...current, isTag ? { query: v, type: inferQueryType(v) } : v]);
          if (inp) inp.value = "";
          rerenderEntityChips(group.group_id);
        }
      }}),
    ]),
    h("span", { id: "entityError", class: "field-error", style: { display: "none" } }),
    (!isTag && !isList) ? renderBulkSubscriptions(group) : null,
  ]);
}

function renderBulkSubscriptions(group) {
  const area = h("textarea", { rows: 3, class: "ta-full", placeholder: "每行一个用户名，也可用逗号分隔" });
  const run = mode => {
    if (state.actionBusy) return;
    const entries = area.value.split(/[\n,，]+/).map(s => s.trim()).filter(Boolean);
    if (!entries.length) {
      flashInputError(area, null, "");
      showAlert("请先填写用户名", "warn");
      return;
    }
    // 草稿语义：批量增删与单个添加同权，页脚「保存」才落库（保存后由后端
    // 分组解析隔离无效条目），这里不发通知、不直接调接口
    const apply = () => {
      const d = state.groupDrafts[group.group_id]; if (!d) return;
      if (mode === "import") {
        const known = new Set([...(d.watch_users || []), ...(d.invalid_watch_users || [])]);
        const fresh = entries.filter(v => !known.has(v));
        updateDraft(group.group_id, "watch_users", [...(d.watch_users || []), ...fresh]);
      } else {
        const drop = new Set(entries);
        updateDraft(group.group_id, "watch_users", (d.watch_users || []).filter(v => !drop.has(v)));
        updateDraft(group.group_id, "invalid_watch_users", (d.invalid_watch_users || []).filter(v => !drop.has(v)));
      }
      rerenderEntityChips(group.group_id);
      area.value = "";
    };
    if (mode === "import") { apply(); return; }
    openConfirm({
      title: "确认从草稿移除订阅？",
      desc: `共 ${entries.length} 个用户名，保存后生效；未保存前可随时放弃更改恢复。`,
      confirmText: "移除",
      danger: true,
      action: apply,
    });
  };
  return h("div", { class: "subsection" }, [
    h("span", { class: "section-head", text: "批量导入 / 移除" }),
    area,
    h("div", { class: "input-action-row" }, [
      h("button", { class: "btn btn-sm", "data-busy-control": "true", text: "导入", onClick: () => run("import") }),
      h("button", { class: "btn btn-sm", "data-busy-control": "true", text: "移除", onClick: () => run("remove") }),
    ]),
  ]);
}

/* 推送目标 chips 独立成节点并带 data-target-chips 标记：添加类操作后
   rerenderTargetChips 用 replaceWith 原位替换这一块，其余控件不动。 */
function renderTargetChips(group, draft, probe) {
  const targets = draft.push_targets || [];
  return h("div", { class: "chip-list", "data-target-chips": "true" },
    targets.map(t => {
      const info = probe?.targets?.find(x => x.umo === t);
      const split = t.indexOf(":", t.indexOf(":") + 1);
      const prefix = split < 0 ? "" : t.slice(0, split);
      const suffix = split < 0 ? t : t.slice(split);
      return h("span", { class: "chip target-umo-chip", title: t }, [
        h("button", {
          type: "button", class: "target-umo-copy", "aria-label": "复制 " + t,
          onClick: async () => {
            const ok = await copyPlainText(t);
            pushNotice(ok ? "success" : "error", ok ? "已复制完整 UMO" : "复制失败，请检查剪贴板权限");
          },
        }, [
          prefix ? h("span", { class: "target-umo-prefix", text: prefix }) : null,
          h("span", { class: "target-umo-suffix", dir: "rtl" }, [h("bdi", { dir: "ltr", text: suffix })]),
        ]),
        info ? h("span", { class: `badge ${info.valid ? "badge-ok" : "badge-danger"}`, text: info.platform_kind || (info.valid ? "有效" : "失败") }) : null,
        h("button", { class: "btn-icon chip-remove", title: "移除", "aria-label": `移除 ${t}`, html: svgIcon("close", 12), onClick: () => {
          if (state.actionBusy) return;
          confirmGroupMutation(group.group_id, {
            title: "移除推送目标？",
            desc: `将从草稿中移除 ${t}，点击抽屉底部的「保存」后生效。`,
            confirmText: "移除",
            danger: true,
            successText: false,
            mutate: () => {
              const current = state.groupDrafts[group.group_id]?.push_targets || [];
              updateDraft(group.group_id, "push_targets", current.filter(x => x !== t));
            },
          });
        }}),
      ]);
    })
  );
}

function renderTargets(group, draft) {
  const targets = draft.push_targets || [];
  const invalidTargets = draft.invalid_push_targets || [];
  const probe = state.targetProbeResults[group.group_id];

  return h("div", { class: "subsection" }, [
    h("div", { class: "row row-between" }, [
      h("span", { class: "section-head" }, [iconEl("send", 16), "推送目标 (UMO)"]),
      h("span", { class: "row" }, [
        probe?.summary ? h("span", {
          class: `badge ${probe.summary.invalid ? "badge-warn" : "badge-ok"}`,
          title: `平台在线 ${probe.summary.platform_found}/${probe.summary.total}，支持合并转发 ${probe.summary.supports_merged_forward}/${probe.summary.total}`,
          text: `连通性 ${probe.summary.valid}/${probe.summary.total}`,
        }) : null,
        h("button", { class: "btn btn-sm btn-ghost", html: svgIcon("probe", 14), text: "测试连通性", disabled: !targets.length && !invalidTargets.length, onClick: () => probeTargets(group.group_id) }),
      ]),
    ]),
    renderTargetChips(group, draft, probe),
    renderInvalidTargets(group, draft, probe),
    h("div", { class: "input-action-row" }, [
      h("input", {
        id: "newTargetInput", type: "text", placeholder: "aiocqhttp:GroupMessage:123456",
        onInput: () => { const err = document.getElementById("targetError"); if (err) err.style.display = "none"; },
      }),
      h("button", { class: "btn btn-sm", html: svgIcon("plus", 14), text: "添加", onClick: () => {
        const inp = document.getElementById("newTargetInput");
        const v = inp?.value.trim(); if (!v) return;
        if (state.actionBusy) return;
        // 免确认路径用实时 draft 查重，避免保存失败重试时重复追加
        const live = state.groupDrafts[group.group_id] || draft;
        const known = new Set([...(live.push_targets || []), ...(live.invalid_push_targets || [])]);
        if (known.has(v)) {
          flashInputError(inp, document.getElementById("targetError"), "推送目标已存在");
          return;
        }
        // 纯增量可逆操作：只写草稿，点页脚「保存」时统一提交
        updateDraft(group.group_id, "push_targets", [...(live.push_targets || []), v]);
        if (inp) inp.value = "";
        rerenderTargetChips(group.group_id);
      }}),
    ]),
    h("span", { id: "targetError", class: "field-error", style: { display: "none" } }),
    renderTargetBlacklist(group, draft),
  ]);
}

/* 无效推送目标：后端隔离保存的条目，在此可见、可显式移除；保存时按原文回写保留 */
function renderInvalidTargets(group, draft, probe) {
  const invalid = draft.invalid_push_targets || [];
  if (!invalid.length) return null;
  return h("div", { class: "vstack-sm" }, [
    h("span", { class: "hint", text: "无效推送目标（保存时保留原文，不会收到推送；需显式移除）" }),
    h("div", { class: "chip-list" },
      invalid.map(t => h("span", { class: "chip chip-invalid", title: t }, [
        h("span", { text: t }),
        probe?.targets?.find(x => x.umo === t.trim()) ? h("span", { class: "badge badge-danger", text: "无效" }) : null,
        h("button", { class: "btn-icon chip-remove", title: "移除", "aria-label": `移除 ${t}`, html: svgIcon("close", 12), onClick: () => {
          if (state.actionBusy) return;
          confirmGroupMutation(group.group_id, {
            title: "移除无效推送目标？",
            desc: `将从草稿中移除 ${t}，点击抽屉底部的「保存」后生效。`,
            confirmText: "移除",
            danger: true,
            successText: false,
            mutate: () => {
              const current = state.groupDrafts[group.group_id]?.invalid_push_targets || [];
              updateDraft(group.group_id, "invalid_push_targets", current.filter(x => x !== t));
            },
          });
        }}),
      ]))
    ),
  ]);
}

/* 黑名单草稿（pending）：服务器名单 + 待增/待删合并出生效视图，页脚「保存」
   时随分组一起落库。加入/移除只动 pending，不发通知。 */
function pendingBlacklistFor(gid, target) {
  const rec = state.pendingBlacklists[gid];
  return rec ? rec[target] : null;
}

function ensurePendingBlacklist(gid, target) {
  if (!state.pendingBlacklists[gid]) state.pendingBlacklists[gid] = {};
  if (!state.pendingBlacklists[gid][target]) {
    state.pendingBlacklists[gid][target] = { adds: [], removes: [] };
  }
  return state.pendingBlacklists[gid][target];
}

function hasPendingBlacklist(gid) {
  const rec = state.pendingBlacklists[gid];
  return !!rec && Object.values(rec).some(p => p.adds.length || p.removes.length);
}

function renderBlacklistChips(group, target, serverUsers) {
  const gid = group.group_id;
  const p = pendingBlacklistFor(gid, target);
  const adds = p ? p.adds : [];
  const removes = new Set(p ? p.removes : []);
  const chip = (u, state_) => {
    const pendingAdd = state_ === "pending-add";
    const removing = state_ === "removing";
    return h("span", { class: `chip mono${removing ? " chip-removing" : ""}`, title: removing ? "保存后移除" : u }, [
      `@${u}`,
      pendingAdd ? h("span", { class: "badge badge-warn", text: "待保存" }) : null,
      h("button", {
        class: "btn-icon chip-remove",
        title: removing ? "撤销移除" : pendingAdd ? "撤销添加" : "移除",
        "aria-label": `${removing ? "撤销移除" : "移除"} ${u}`,
        html: svgIcon("close", 12),
        onClick: () => {
          if (state.actionBusy) return;
          const rec = ensurePendingBlacklist(gid, target);
          if (removing) { rec.removes = rec.removes.filter(x => x !== u); }
          else if (pendingAdd) { rec.adds = rec.adds.filter(x => x !== u); }
          else {
            confirmGroupMutation(gid, {
              title: "移除黑名单用户？",
              desc: `@${u} 将从草稿中移除，点击抽屉底部的「保存」后生效。`,
              confirmText: "移除", danger: true, successText: false,
              mutate: () => { ensurePendingBlacklist(gid, target).removes.push(u); scheduleGroupListRender(); },
            });
            return;
          }
          rerenderBlacklistChips(gid, target, serverUsers);
          refreshSheetSaveState();
        },
      }),
    ]);
  };
  const nodes = [
    ...serverUsers.map(u => chip(u, removes.has(u) ? "removing" : "normal")),
    ...adds.map(u => chip(u, "pending-add")),
  ];
  return h("div", { class: "chip-list", "data-blacklist-chips": "true" },
    nodes.length ? nodes : [h("span", { class: "hint-subtle", text: "黑名单为空" })]);
}

function rerenderBlacklistChips(gid, target, serverUsers) {
  scheduleGroupListRender();   // pending 变化影响卡片「未保存」徽标
  const container = els.sheetBody?.querySelector('[data-blacklist-chips="true"]');
  if (container) container.replaceWith(renderBlacklistChips({ group_id: gid }, target, serverUsers));
}

function renderTargetBlacklist(group, draft) {
  const gid = group.group_id;
  const targets = draft.push_targets || [];
  const rows = Array.isArray(state.targetBlacklists) ? state.targetBlacklists : [];
  if (!targets.includes(state.targetBlacklistTarget)) state.targetBlacklistTarget = targets[0] || "";
  const selected = state.targetBlacklistTarget;
  const serverUsers = [...((rows.find(r => r.target_umo === selected) || {}).blocked_users || [])];
  const box = h("div", { class: "subsection" }, [
    h("div", { class: "section-head" }, [
      iconEl("ban", 16), "目标作者黑名单",
      h("span", { class: "hint", text: "同一目标在所有分组中共用，仅影响后台推送。保存后生效。" }),
    ]),
  ]);
  if (!targets.length) {
    box.append(h("span", { class: "hint-subtle", text: "请先添加推送目标。" }));
    return box;
  }
  const select = createSelect({
    value: selected,
    options: targets.map(t => {
      const { label, id } = replayTargetParts(t);
      return { value: t, text: id ? `${label} · ${replayTargetShortId(id)}` : label };
    }),
  });
  select.onChange(v => { state.targetBlacklistTarget = v; rerenderTargetsSection(gid); });
  const errSpan = h("span", { class: "field-error", style: { display: "none" } });
  const input = h("input", {
    type: "text", placeholder: "用户名或 @用户名",
    onInput: () => { if (errSpan) errSpan.style.display = "none"; },
  });
  box.append(
    h("div", { class: "input-action-row" }, [
      select, input,
      h("button", { class: "btn btn-sm", html: svgIcon("plus", 14), text: "加入", onClick: () => {
        const v = input.value.trim();
        if (!v) return;
        const uname = v.replace(/^@+/, "");
        const removes = new Set(pendingBlacklistFor(gid, selected)?.removes || []);
        const known = new Set([...serverUsers, ...(pendingBlacklistFor(gid, selected)?.adds || [])]);
        if (known.has(uname) && !removes.has(uname)) {
          flashInputError(input, errSpan, "用户名已在黑名单");
          return;
        }
        ensurePendingBlacklist(gid, selected).adds.push(uname);
        input.value = "";
        rerenderBlacklistChips(gid, selected, serverUsers);
        refreshSheetSaveState();
      }}),
    ]),
    errSpan,
    renderBlacklistChips(group, selected, serverUsers),
  );
  return box;
}

/* 每个目标独立落库。成功后立即更新本地基线，失败时只留下未完成的目标。 */
async function flushPendingBlacklists(gid) {
  const rec = state.pendingBlacklists[gid];
  if (!rec) return;
  let saved = 0;
  for (const [target, p] of Object.entries(rec)) {
    if (!p.adds.length && !p.removes.length) { delete rec[target]; continue; }
    const serverUsers = [...((state.targetBlacklists.find(r => r.target_umo === target) || {}).blocked_users || [])];
    const removes = new Set(p.removes);
    const merged = [...serverUsers.filter(u => !removes.has(u)), ...p.adds];
    let result;
    try {
      result = await apiPost("web/target-blacklists/update", { target_umo: target, blocked_users: merged });
    } catch (err) {
      const progress = saved ? `已保存 ${saved} 个目标的黑名单。` : "";
      throw new Error(`${progress}目标 ${target} 的黑名单保存失败（${err.message || "请求失败"}）。再次保存只重试未完成的目标。`, { cause: err });
    }
    delete rec[target];
    saved++;
    const users = result?.blocked_users ?? merged;
    const rest = state.targetBlacklists.filter(r => r.target_umo !== target);
    if (users.length) rest.push({ target_umo: target, blocked_users: users });
    state.targetBlacklists = rest.sort((a, b) => a.target_umo.localeCompare(b.target_umo));
  }
  delete state.pendingBlacklists[gid];
}

function addWatchList(groupId) {
  const inp = document.getElementById("newWatchListInput");
  const err = document.getElementById("entityError");
  const showError = msg => {
    if (err) { err.textContent = msg; err.style.display = ""; }
    else showAlert(msg, "warn");
    if (inp) flashInputError(inp);
  };
  const val = inp?.value.trim(); if (!val) return;
  if (!/^\d{1,20}$/.test(val)) { showError("List ID 必须是 1-20 位正整数"); return; }
  const d = state.groupDrafts[groupId]; if (!d) return;
  if ((d.watch_lists || []).includes(val)) { showError("List ID 已存在"); return; }
  if (err) err.style.display = "none";
  // 纯增量操作：只写草稿，点页脚「保存」时统一提交
  updateDraft(groupId, "watch_lists", [...(d.watch_lists || []), val]);
  if (inp) inp.value = "";
  rerenderEntityChips(groupId);
}

/* --------------------------------------------------------------------------
   Group Actions
   -------------------------------------------------------------------------- */
/* 删除类操作（移除订阅源/推送目标/黑名单用户）走确认框，确认后只改草稿并就地
   刷新抽屉，真正落盘由页脚「保存」统一完成。 */
function confirmGroupMutation(gid, { title, desc, confirmText, danger = false, successText = false, mutate }) {
  openConfirm({
    title,
    desc,
    confirmText,
    danger,
    action: async () => {
      mutate();
      refreshGroupSheet(gid);
      if (successText) showAlert(successText);
    },
  });
}

function createGroup() {
  if (!els.createGroupModal) return;
  state.createGroupReturnFocus = document.activeElement;
  els.createGroupName.value = "新订阅分组";
  // 类型选项每次重建：弹窗关闭后旧节点已不可见，重建可确保默认选中项正确
  const options = [
    { value: "blogger", label: "博主分组" },
    { value: "tag", label: "搜索订阅分组" },
    { value: "list", label: "List 分组" },
  ];
  const radioBox = h("div", { class: "group-type-options" },
    options.map(opt => h("label", { class: "group-type-option" }, [
      h("input", { type: "radio", name: "createGroupType", value: opt.value, checked: opt.value === "blogger" }),
      h("span", { text: opt.label }),
    ]))
  );
  // 选中态由 JS 同步 .selected 类（不依赖 :has，兼容较旧内核）
  const syncTypeSelection = () => radioBox.querySelectorAll(".group-type-option").forEach(l => {
    l.classList.toggle("selected", l.querySelector("input").checked);
  });
  radioBox.addEventListener("change", syncTypeSelection);
  syncTypeSelection();
  els.createGroupType.replaceChildren(radioBox);
  els.createGroupModal.classList.add("open");
  els.createGroupName.focus();
  els.createGroupName.select();
}

function closeCreateGroupModal() {
  if (!els.createGroupModal) return;
  els.createGroupModal.classList.remove("open");
  if (state.createGroupReturnFocus?.focus) state.createGroupReturnFocus.focus();
  state.createGroupReturnFocus = null;
}

async function submitCreateGroup() {
  const sel = els.createGroupType?.querySelector('input[name="createGroupType"]:checked');
  const gType = sel?.value || "blogger";
  const name = (els.createGroupName?.value || "").trim() || "新订阅分组";
  await withAction(async () => {
    const res = await apiPost("web/groups/create", { name, group_type: gType });
    closeCreateGroupModal();
    if (res?.group) state.selectedGroupId = res.group.group_id;
    const warnMsg = partialSyncWarning(res, "分组已创建");
    if (warnMsg) return { message: warnMsg, alertKind: "warn" };
    return res;
  }, "分组创建成功");
}

async function saveGroup(gid, successText = "分组已保存") {
  const d = state.groupDrafts[gid]; if (!d || state.actionBusy) return;
  const interval = els.sheetBody?.querySelector("#groupInterval");
  if (interval && !interval.reportValidity()) return;
  if (!hasGroupDraftChanges(gid) && hasPendingBlacklist(gid)) successText = "黑名单已保存";
  await withAction(async () => {
    const editor = els.sheetBody?.querySelector(".group-editor");
    if (editor) editor.inert = true;
    refreshSheetSaveState();
    try {
      return await persistGroupDraft(gid, d);
    } finally {
      if (editor) editor.inert = false;
    }
  }, successText, { reload: false });
  // withAction 在异常时跳过 rerender，且必须等 actionBusy 复位后才能重新启用保存。
  markData("groups");
  refreshGroupSheet(gid);
}

async function persistGroupDraft(gid, d) {
  const serverGroup = state.groups.find(g => g.group_id === gid);
  const payload = buildGroupPayload(d, serverGroup);
  if (payload.daily_check_times) {
    const error = dailyTimesError(payload.daily_check_times);
    if (error) throw new Error(error);
  }
  const saveFields = Object.keys(payload).some(key => key !== "group_id");
  let needsReload = false;
  let syncWarning = "";
  if (saveFields) {
    const res = await apiPost("web/groups/update", payload);
    syncWarning = partialSyncWarning(res, "分组已保存");
    // 在黑名单请求之前确认分组。旧响应缺少 group 时先用已提交草稿，再拉取权威值。
    const saved = res?.group || { ...serverGroup, ...d };
    needsReload = !res?.group;
    state.groups = state.groups.map(g => g.group_id === gid ? saved : g);
    state.groupDrafts[gid] = snapshotGroup(saved);
    delete state.targetProbeResults[gid];
  }
  try {
    await flushPendingBlacklists(gid);
  } catch (err) {
    if (!saveFields) throw err;
    const prefix = syncWarning ? `${syncWarning}。` : "分组已保存。";
    throw new Error(`${prefix}${err.message}`, { cause: err });
  } finally {
    // 概览刷新失败不应掩盖逐目标保存结果。
    try {
      if (needsReload) await reloadGroupState();
      else await reloadOverviewData();
    } catch {
      showAlert("保存后的数据刷新失败，请稍后刷新。", "warn");
    }
  }
  if (syncWarning) return { message: syncWarning, alertKind: "warn" };
}

function confirmDeleteGroup(gid) {
  openConfirm({
    title: `删除分组 [${gid}]？`,
    desc: "此操作不可恢复，订阅规则与历史关联将被清理。",
    danger: true,
    action: () => withAction(async () => {
      // 抽屉开在被删分组上时，等删除真正成功再关：先关再问会让「取消」
      // 把用户留在编辑器外面（closeSheet 的未保存守卫也被绕过了）。
      const res = await apiPost("web/groups/delete", { group_id: gid, force: true, confirm: "DELETE" });
      delete state.targetProbeResults[gid];
      delete state.pendingBlacklists[gid];
      delete state.groupDrafts[gid];
      // 只在选中项仍指向被删分组时才清空并关抽屉：请求在途时用户可能已经
      // 切到另一个分组，无条件清空会让那个抽屉的保存态与脏守卫读错分组。
      if (state.selectedGroupId === gid) {
        state.selectedGroupId = "";
        if (sheetOpen) closeSheet({ force: true });
      }
      const warnMsg = partialSyncWarning(res, "分组已删除");
      if (warnMsg) return { message: warnMsg, alertKind: "warn" };
      return res;
    }, "分组已删除"),
  });
}

async function probeTargets(gid) {
  await withAction(async () => {
    const res = await apiPost("web/targets/probe", { group_id: gid });
    state.targetProbeResults[gid] = res; rerenderTargetsSection(gid);
  }, "探测完成", { reload: false });
}

