const $ = id => document.getElementById(id);
const labels = {
  ready: "待继续", running: "运行中", pausing: "正在暂停", stopping: "正在结束", paused: "已暂停",
  finished: "已结束", blocked: "遇到阻塞", budget: "达到运行限制",
  user_stop: "已按你的请求结束", user_pause: "已按你的请求暂停",
  researcher_stop: "研究者已收束这次研究", round_budget: "已达到设置的轮数",
  uncertain_attempt: "请检查中断轮次", review: "评审", research: "研究",
};
const usageFields = [
  ["input_tokens", "输入"], ["output_tokens", "输出"], ["reasoning_output_tokens", "推理"],
  ["cached_input_tokens", "缓存读"], ["cache_write_input_tokens", "缓存写"],
];
let catalogue, task, round, inFlight, operation, actionId;
const memo = new Map();

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function link(text, href, className, current = false) {
  const node = element("a", text, className);
  node.href = href;
  if (current) node.setAttribute("aria-current", "page");
  return node;
}

function button(text, action, className) {
  const node = element("button", text, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function update(id, value, build) {
  const key = JSON.stringify(value);
  if (memo.get(id) === key) return;
  memo.set(id, key);
  const target = $(id);
  const open = new Set([...target.querySelectorAll("details[open]")].map(node => node.dataset.key));
  const nodes = build();
  target.replaceChildren(...nodes);
  for (const section of target.querySelectorAll("details")) {
    section.open = open.has(section.dataset.key);
  }
}

function locationState() {
  const [, id, number] = location.hash.match(/^#run\/([0-9a-f]{32})(?:\/(\d+))?/u) || [];
  return { id, number: Number(number) || undefined };
}

function hash(id, number) {
  return "#run/" + id + (number ? "/" + number : "");
}

function stateOf(value) {
  if (value.stop_requested && ["running", "paused", "ready"].includes(value.status)) return "stopping";
  return value.status === "running" && value.pause_requested ? "pausing" : value.status;
}

function stateBadge(value) {
  const state = stateOf(value);
  return element("span", labels[state] || state, "badge " + state);
}

function time(value) {
  if (!value) return "";
  const date = new Date(typeof value === "number" ? value < 1e11 ? value * 1000 : value : value);
  return isNaN(date.valueOf()) ? "" : date.toLocaleString("zh-CN", { hour12: false });
}

function backend(value) {
  return value === "dsh" ? "DSH" : "Codex";
}

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || "操作未能完成。");
  return value;
}

function feedback(text, error = false) {
  $("feedback").hidden = !text;
  $("feedback").className = error ? "error" : "";
  $("feedback").textContent = text;
}

function workspaceLink(item, className) {
  const node = link("", item.open, className);
  node.target = "_blank";
  node.rel = "noopener";
  return node;
}

function runRow(item) {
  const row = item.open ? workspaceLink(item, "task-row") : link("", hash(item.run_id), "task-row");
  const title = element("span", item.goal || "开放研究接力", "task-title");
  title.append(element("small", [backend(item.backend), time(item.updated)].filter(Boolean).join(" · "), "muted"));
  row.append(title, stateBadge(item), element("span", `${item.completed_rounds} 轮`, "round-count"));
  return row;
}

function renderRunList() {
  const workspace = $("workspace-filter").value;
  const source = $("source-filter").value;
  const query = $("run-search").value.trim().toLocaleLowerCase();
  update("overview-runs", [catalogue.runs, workspace, source, query], () => {
    if (catalogue.scope !== "all") {
      return catalogue.runs.length ? catalogue.runs.map(runRow) : [element("p", "当前工作区还没有研究任务。", "empty")];
    }
    const matches = catalogue.runs.filter(run => (!workspace || run.workspace.key === workspace) &&
      (!source || run.workspace.source === source) &&
      [run.goal, run.workspace.name, run.workspace.path, run.workspace.source, backend(run.backend)]
        .some(value => String(value || "").toLocaleLowerCase().includes(query)));
    const groups = new Map();
    for (const run of matches) {
      if (!groups.has(run.workspace.key)) groups.set(run.workspace.key, []);
      groups.get(run.workspace.key).push(run);
    }
    if (!groups.size) return [element("p", workspace || source || query ? "没有匹配的研究任务。" : "已连接的工作区还没有研究任务。", "empty")];
    return [...groups].map(([key, runs]) => {
      const scope = catalogue.workspaces.find(item => item.key === key);
      const group = element("section", undefined, "workspace-group");
      const heading = element("header", undefined, "workspace-heading");
      const title = scope ? workspaceLink(scope, "workspace-title") : element("span");
      title.textContent = runs[0].workspace.name;
      const identity = element("div");
      identity.append(title, element("small", runs[0].workspace.path, "workspace-path"));
      heading.append(identity, element("span", runs[0].workspace.source, "source-label"));
      group.append(heading, ...runs.map(runRow));
      return group;
    });
  });
}

function renderCatalogue(active) {
  const global = catalogue.scope === "all";
  $("workspace-name").textContent = global ? "全部工作区" : catalogue.name;
  $("side-label").textContent = global ? "有研究任务的工作区" : "研究任务";
  $("run-count").textContent = String(global ? catalogue.workspaces.filter(item => item.count).length : catalogue.runs.length);
  $("connection").classList.add("online");
  $("connection-label").textContent = global ? `${catalogue.workspaces.length} 个工作区已连接` : "已连接本机工作区";
  $("backend").querySelector('[value="dsh"]').disabled = !catalogue.dsh;
  $("new-run").hidden = global;
  $("open-local").hidden = !global;
  if (global) $("open-local").href = catalogue.current;
  $("overview-title").textContent = global ? "研究总览" : catalogue.name;
  $("overview-filters").hidden = !global;
  const unavailable = (catalogue.unavailable || []).filter(item => typeof item === "object" && item?.path);
  $("source-warning").hidden = !unavailable.length;
  $("unavailable-summary").textContent = `${unavailable.length} 个已登记工作区暂不可读`;
  update("unavailable-paths", unavailable, () => unavailable.map(item => element("li", `${item.source} · ${item.path}`)));
  if (global) {
    const source = $("source-filter").value;
    const sources = [...new Set(catalogue.workspaces.map(item => item.source))].sort();
    update("source-filter", sources, () => [new Option("全部来源", ""), ...sources.map(name => new Option(name, name))]);
    $("source-filter").value = sources.includes(source) ? source : "";
    const selected = $("workspace-filter").value;
    const choices = catalogue.workspaces.filter(item => !source || item.source === source);
    update("workspace-filter", choices, () => [new Option("全部工作区", ""),
      ...choices.map(item => new Option(`${item.name} · ${item.source}`, item.key))]);
    $("workspace-filter").value = choices.some(item => item.key === selected) ? selected : "";
  }
  update("runs", [active, catalogue.runs, catalogue.workspaces], () => global
    ? catalogue.workspaces.filter(item => item.count).map(item => {
      const node = workspaceLink(item, "run-link");
      node.append(element("span", item.name, "name"), element("small", `${item.source} · ${item.count} 项`));
      return node;
    }) : catalogue.runs.map(item => {
    const node = link("", hash(item.run_id), "run-link", active === item.run_id);
    node.append(element("span", item.goal || "开放研究接力", "name"),
      element("small", backend(item.backend) + " · " + labels[item.status]));
    return node;
  }));
  if (active) return;
  update("overview-counts", catalogue.runs, () => {
    const running = catalogue.runs.filter(item => item.status === "running").length;
    const done = catalogue.runs.filter(item => item.status === "finished").length;
    return [["全部任务", catalogue.runs.length], ["运行中", running], ["已结束", done]].map(([label, count]) => {
      const card = element("div", undefined, "stat");
      card.append(element("div", label, "muted"), element("strong", count));
      return card;
    });
  });
  renderRunList();
}

function renderTask(data, selected) {
  const state = stateOf(data);
  const terminal = ["finished", "blocked", "budget"].includes(state);
  const working = data.activity;
  const header = [data.id, data.goal, data.status, data.reason, data.pause_requested, data.stop_requested,
    data.completed_rounds, data.needs_retry_confirmation, data.model, data.provider, data.reasoning_effort,
    catalogue.dsh, operation];
  update("task-header", header, () => {
    const wrap = element("div", undefined, "task-head");
    const tags = element("div", undefined, "tags");
    const route = [backend(data.backend), data.provider, data.model || "使用宿主模型", data.reasoning_effort].filter(Boolean);
    tags.append(stateBadge(data), element("span", route.join(" · "), "muted"));
    const actions = element("div", undefined, "actions");
    if (state === "running") actions.append(button("暂停", () => perform("pause"), "primary"));
    if (["paused", "ready"].includes(state)) {
      actions.append(button("继续", () => data.needs_retry_confirmation ? confirmAction("resume") : perform("resume"), "primary"));
    }
    if (!terminal && state !== "pausing") actions.append(button(state === "stopping" ? "确认结束" : "结束", () => confirmAction("stop"), "danger"));
    for (const node of actions.children) node.disabled = !!operation;
    const title = data.goal.length > 65 ? data.goal.split(/[。！？\n]/u)[0].slice(0, 65) : data.goal;
    wrap.append(tags, element("h1", title || "开放研究接力"), actions);
    if (title !== data.goal) wrap.append(detail("查看完整起始问题", data.goal, "full-goal"));
    if (data.reason && state !== "running") wrap.append(element("p", labels[data.reason] || data.reason, "muted"));
    return [wrap];
  });
  update("activity", [working, data.last_finding, data.updated, state, data.completed_rounds], () => {
    const box = element("div", undefined, "panel activity");
    const isActive = working && ["running", "pausing", "stopping"].includes(state);
    box.append(element("h2", isActive ? "当前活动" : "最近进展"));
    if (isActive) {
      box.append(element("p", "第 " + working.round + " 轮 · " + (labels[working.role] || working.role)));
      if (working.question && working.question !== data.goal) {
        box.append(element("p", [working.question_label, working.question].filter(Boolean).join(" · ")));
      }
      if (working.last_tool) box.append(element("code", working.last_tool));
      if (working.last_message && !working.last_message.trimStart().startsWith("{")) {
        box.append(element("p", working.last_message, "muted"));
      }
    } else if (data.last_finding) {
      box.append(element("p", data.last_finding));
    } else {
      box.append(element("p", "等待第一轮记录。", "muted"));
    }
    box.append(element("p", "已发布 " + data.completed_rounds + " 轮 · 最近记录 " + time(isActive ? working.updated || data.updated : data.updated), "muted"));
    return [box];
  });
  update("rounds", [data.id, data.rounds, selected], () => data.rounds.map(item => {
    const node = link("第 " + item.round + " 轮", hash(data.id, item.round), "round-link", item.round === selected);
    node.append(element("span", item.question || (item.published ? "已发布" : "当前轮次")));
    return node;
  }));
  $("note-form").hidden = terminal;
  update("notes", data.notes, () => data.notes.map(note => {
    const entry = element("div", undefined, "note-entry");
    const noteLabels = { queued: "待送达", dispatched: "已交给工作会话", settled: "已进入已发布轮次" };
    entry.append(element("small", noteLabels[note.state] + " · " + time(note.created_at), "muted"),
      element("p", note.text));
    return entry;
  }));
}

function detail(title, text, key) {
  const section = element("details");
  section.dataset.key = key;
  section.append(element("summary", title));
  if (text) section.append(element("pre", text));
  return section;
}

function renderMessage(item, index) {
  const key = String(index);
  if (item.role === "tool") {
    const files = item.file_changes;
    const count = files?.length ? " · " + files.length + " 个文件" : "";
    const state = files && item.state === "failed" ? " · 失败" :
      item.exit_code != null ? " · 退出码 " + item.exit_code : "";
    const section = detail((item.label || "工具") + count + state, item.input, key);
    section.className = "tool";
    if (files?.length) {
      const kinds = { add: "新增", update: "修改", delete: "删除" };
      const list = element("ul", undefined, "file-changes");
      for (const file of files) {
        const row = element("li");
        row.append(element("span", kinds[file.kind] || "变更", "muted"), element("code", file.path));
        list.append(row);
      }
      section.append(list);
    } else if (files) {
      section.append(element("p", "这条记录没有文件路径。", "empty"));
    }
    if (item.text) section.append(element("pre", item.text));
    return section;
  }
  const box = element("article", undefined, "message " + item.role);
  const title = item.label || (item.role === "user" ? "提交给研究者" : "研究者");
  box.append(element("strong", title, "muted"), element("p", item.text));
  if (item.input) box.append(detail("查看实际发送的完整内容", item.input, key));
  if (item.raw_message) box.append(detail("查看原始消息", item.raw_message, key));
  if (item.handoff) {
    const list = element("dl");
    for (const [field, label] of [["interpretation", "解释"], ["next_question", "建议检验的问题"], ["reason", "理由"]]) {
      if (item.handoff[field]) list.append(element("dt", label), element("dd", item.handoff[field]));
    }
    for (const itemEvidence of item.handoff.evidence || []) {
      if (!itemEvidence.path) continue;
      list.append(element("dt", "证据"), element("dd",
        [itemEvidence.observation, itemEvidence.path, itemEvidence.locator].filter(Boolean).join("\n")));
    }
    if (list.childElementCount) box.append(list);
  }
  return box;
}

function renderRound(value, selected) {
  $("conversation-title").textContent = selected ? "第 " + selected + " 轮对话" : "对话";
  const route = value?.route;
  $("conversation-meta").textContent = route ?
    [route.provider, route.model, route.reasoning_effort].filter(Boolean).join(" · ") : "";
  update("attempts", [selected, value?.attempt, value?.attempts, value?.native_url], () => {
    const controls = [];
    if ((value?.attempts?.length || 0) > 1) {
      const select = element("select");
      select.setAttribute("aria-label", "选择尝试");
      for (const attempt of value.attempts) {
        const option = element("option", "尝试 " + attempt);
        option.value = attempt;
        select.append(option);
      }
      select.value = value.attempt;
      select.addEventListener("change", () => {
        round = { task: task.id, number: selected, attempt: Number(select.value) };
        refresh();
      });
      controls.push(select);
    }
    if (value?.native_url?.startsWith("codex://threads/")) {
      controls.push(link("在 Codex 中打开", value.native_url));
    }
    return controls;
  });
  update("messages", [task.id, selected, value?.attempt, value?.messages], () =>
    value?.messages?.length ? value.messages.map(renderMessage) :
      [element("p", "此轮的对话记录尚未写入。", "empty")]);
  update("usage", [task.id, selected, value?.usage], () => {
    const usage = value?.usage;
    if (!usage) return [];
    const panel = detail("Token 用量", null, "usage");
    panel.className = "usage";
    const rows = usage.requests || [];
    const totals = usage.totals_observed || {};
    const format = count => Number.isFinite(count) ? count.toLocaleString("zh-CN") : "未上报";
    panel.append(element("p", usageFields.map(([field, label]) => label + " " + format(totals[field])).join(" · "), "muted"));
    if (usage.model_context_window) panel.append(element("p", "模型上下文窗口 " + format(usage.model_context_window), "muted"));
    if (rows.length) {
      const table = element("table");
      const header = table.createTHead().insertRow();
      for (const label of ["请求", ...usageFields.map(([, label]) => label)]) header.append(element("th", label));
      const body = table.createTBody();
      rows.forEach((row, index) => {
        const tr = body.insertRow();
        tr.append(element("td", index + 1), ...usageFields.map(([key]) => element("td", format(row[key]))));
      });
      panel.append(table);
    }
    return [panel];
  });
}

async function refresh() {
  if (inFlight) {
    await inFlight;
    return refresh();
  }
  const on = locationState();
  inFlight = (async () => {
    try {
      const received = await request("/api/runs");
      if (locationState().id !== on.id) return;
      catalogue = received;
      $("overview").hidden = !!on.id;
      $("task").hidden = !on.id;
      $("breadcrumb").textContent = catalogue.scope === "all" ? "全部工作区" : catalogue.name + (on.id ? " / 任务详情" : " / 研究任务");
      renderCatalogue(on.id);
      if (!on.id) return;
      const data = await request("/api/runs/" + on.id);
      if (locationState().id !== on.id) return;
      task = data;
      const selected = on.number || data.rounds.at(-1)?.round;
      renderTask(data, selected);
      if (!selected) return renderRound(null, selected);
      const attempt = round?.task === on.id && round.number === selected ? round.attempt : undefined;
      const value = await request("/api/runs/" + on.id + "/rounds/" + selected + (attempt ? "?attempt=" + attempt : ""));
      if (locationState().id === on.id && locationState().number === on.number) renderRound(value, selected);
    } catch (error) {
      $("connection").classList.remove("online");
      $("connection-label").textContent = "状态暂不可用";
      feedback(error.message, true);
    }
  })();
  try { await inFlight; } finally { inFlight = null; }
}

function confirmAction(action) {
  actionId = action;
  const terminal = action === "stop";
  $("action-title").textContent = terminal ? "结束这次研究？" : "检查中断后继续";
  $("action-description").textContent = terminal ?
    "当前工作会停止，之后的轮次不再派发。已保存的记录可以继续查看。" :
    "上一轮可能已经写过文件或运行过工具。继续前请核对研究轮次里的活动。";
  $("review-label").hidden = terminal;
  $("reviewed").checked = false;
  $("action-confirm").textContent = terminal ? "结束任务" : "确认继续";
  $("action-error").textContent = "";
  $("action-dialog").showModal();
}

async function perform(action, body = {}, errorNode) {
  if (operation) return;
  const id = task.id;
  operation = action;
  const confirmation = $("action-confirm");
  confirmation.disabled = true;
  const label = { pause: "已请求暂停，等待本轮停止。", resume: "已请求继续研究。", stop: "研究已结束。",
    note: "想法已保存，后续派发时会送达。" };
  feedback(action === "stop" ? "正在停止研究，等待控制器完成退出。" : "");
  try {
    const result = await request("/api/runs/" + id + "/" + action, body);
    feedback(result.stop_pending ? "仍在等待工作会话停止。暂停确认后可再次结束。" :
      action === "pause" && result.status === "paused" ? "研究已暂停。" : label[action]);
    if (action === "note") $("note-text").value = "";
    if ($("action-dialog").open) $("action-dialog").close();
  } catch (error) {
    if (errorNode) errorNode.textContent = error.message;
    else feedback(error.message, true);
  } finally {
    operation = null;
    confirmation.disabled = false;
    await refresh();
  }
}

function backendDescription() {
  const dsh = $("backend").value === "dsh";
  $("model-settings").hidden = dsh;
  $("backend-description").textContent = dsh ?
    [catalogue?.dsh?.provider, catalogue?.dsh?.model, catalogue?.dsh?.reasoningEffort].filter(Boolean).join(" · ") :
    "任务在当前工作区的 Codex 宿主中运行。";
}

$("new-run").addEventListener("click", () => {
  $("start-error").textContent = "";
  backendDescription();
  $("start-dialog").showModal();
});
$("backend").addEventListener("change", backendDescription);
$("refresh").addEventListener("click", refresh);
$("run-search").addEventListener("input", renderRunList);
$("source-filter").addEventListener("change", () => renderCatalogue());
$("workspace-filter").addEventListener("change", renderRunList);
for (const node of document.querySelectorAll("[data-close]")) {
  node.addEventListener("click", () => $(node.dataset.close).close());
}
$("start-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  $("start-error").textContent = "";
  try {
    const result = await request("/api/runs", Object.fromEntries(new FormData(form)));
    form.reset();
    $("start-dialog").close();
    location.hash = hash(result.id);
    feedback("研究控制器已启动。");
  } catch (error) {
    $("start-error").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});
$("note-form").addEventListener("submit", event => {
  event.preventDefault();
  perform("note", { text: $("note-text").value });
});
$("action-form").addEventListener("submit", event => {
  event.preventDefault();
  const confirm = $("reviewed").checked;
  if (actionId === "resume" && !confirm) {
    $("action-error").textContent = "请先查看上一轮，再确认继续。";
    return;
  }
  perform(actionId, { confirm }, $("action-error"));
});
window.addEventListener("hashchange", () => {
  if (task?.id !== locationState().id) $("note-text").value = "";
  refresh();
});
await refresh();
setInterval(() => { if (!document.hidden && !inFlight) refresh(); }, catalogue?.scope === "all" ? 8000 : 2400);
