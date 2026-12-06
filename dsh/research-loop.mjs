import { randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { readFile, realpath } from "node:fs/promises";
import { basename, join, relative } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

export const name = "research-loop";
export const inject = ["commands", "sessionPersistence", "sessionProjections", "subagents", "tools"];

const controllerPath = fileURLToPath(new URL("../scripts/research_loop.py", import.meta.url));
const schemaPath = new URL("../scripts/handoff.schema.json", import.meta.url);
const toolName = "research_loop";
const sharedStateTools = ["surface", "apply", "create_task", "claim_task", "release_task", "observe_artifact",
  "record_operation", "record_decision", "complete_task", "status"].map(name => `shared_state_${name}`);

export function selectedRoute(projections, agent) {
  const selection = projections.stateOf(agent.session, "modelSelection")?.pending
    ?? agent.session.requestHeader()?.config ?? agent.options;
  if (typeof selection?.provider !== "string" || !selection.provider
      || typeof selection?.model !== "string" || !selection.model) {
    throw new Error("请先在 DSH 的模型选择器里选定提供商和模型。");
  }
  const { provider, model, reasoningEffort } = selection;
  return reasoningEffort === undefined ? { provider, model } : { provider, model, reasoningEffort };
}

async function existingRun(workspace, id, { readOnly = false } = {}) {
  if (!/^[0-9a-f]{32}$/.test(id ?? "")) throw new Error("需要本次接力返回的任务 ID。");
  const root = join(workspace, ".research-loop");
  const run = await realpath(join(root, id));
  const location = relative(workspace, run);
  if (location !== join(".research-loop", id)) {
    throw new Error("任务目录必须在当前工作区的 .research-loop 下。");
  }
  const state = JSON.parse(await readFile(join(run, "state.json"), "utf8"));
  if (!readOnly && (state.config.backend !== "dsh" || await realpath(state.config.workspace) !== workspace)) {
    throw new Error("这是一个其他运行环境或工作区的任务。");
  }
  return run;
}

async function runRound({ ctx, agent, signal, prompt, route, send }) {
  let run;
  try {
    run = await ctx.subagents.start("spawn", {
      label: "研究接力",
      parent: agent,
      prompt: [{ type: "text", text: prompt }],
      signal,
      agentOptions: route,
      outputSchema: JSON.parse(await readFile(schemaPath, "utf8")),
    });
    send({ type: "event", event: { type: "thread.started", thread_id: run.id } });
    send({ type: "event", event: { type: "item.started", item: { type: "dsh_subagent" } } });
    const result = await run.result;
    if (result.stopReason === "completed" && result.structured) {
      return { type: "result", handoff: result.structured };
    }
    return {
      type: "result", outcome: signal.aborted ? "user_pause" : "worker_may_have_acted",
      diagnostic: result.diagnostic,
    };
  } catch (error) {
    return { type: "result", outcome: signal.aborted ? "user_pause" : "worker_failed", diagnostic: String(error?.message ?? error) };
  } finally {
    await run?.dispose();
  }
}

const usageFields = {
  outputTokens: "output_tokens", totalTokens: "total_tokens",
  cacheReadTokens: "cached_input_tokens", cacheWriteTokens: "cache_write_input_tokens",
  reasoningTokens: "reasoning_output_tokens",
};

function safeMessage(message) {
  const content = message.content.filter(block => block.type !== "reasoning");
  return { id: message.id, role: message.role, content };
}

function normalizeUsage(reported) {
  const count = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  const usage = Object.fromEntries(Object.entries(usageFields).map(([key, field]) => [field, count(reported?.[key])]));
  const adapterInput = count(reported?.inputTokens);
  const { total_tokens: total, output_tokens: output, cached_input_tokens: read,
    cache_write_input_tokens: write } = usage;
  let basis = null;
  let input = null;
  if (total !== null && output !== null && total >= output) {
    input = total - output;
    basis = "exact_total_minus_output";
  } else if (adapterInput !== null && read !== null && write !== null) {
    input = count(adapterInput + read + write);
    if (input !== null) basis = "disjoint_adapter_counts";
  }
  return { ...usage, input_tokens: input, adapter_input_tokens: adapterInput, input_token_basis: basis };
}

function recordSessionEvent(event, send, contextWindow) {
  const { type, seq, time, data } = event;
  if (type === "compaction/start" || type === "compaction/end") {
    send({ type: "event", event: { type: "dsh.context_compacted" } });
  } else if (type === "assistant/message" || type === "assistant/attempt") {
    const reported = data.usage ?? data.stream?.findLast(record => record.chunk?.type === "usage")?.chunk.usage;
    const usage = normalizeUsage(reported);
    send({ type: "event", event: { type: "dsh.request", session_seq: seq, timestamp: time,
      turn: data.turn, step: data.step, outcome: type === "assistant/attempt" ? "without_message" :
        data.interrupted ? "interrupted" : "message", context_window: contextWindow, usage } });
    if (data.message) {
      const message = safeMessage(data.message);
      send({ type: "session_event", event: { type, seq, time, data: { turn: data.turn, step: data.step, message } } });
      for (const block of message.content.filter(block => block.type === "text")) {
        send({ type: "event", event: { type: "item.completed", item: { type: "agent_message", text: block.text } } });
      }
    }
  } else if (["user/message", "system/message", "tool/call", "tool/result", "turn/start", "turn/end"].includes(type)) {
    const saved = type === "tool/result" ? { turn: data.turn, step: data.step, message: safeMessage(data.message) } : data;
    send({ type: "session_event", event: { type, seq, time, data: saved } });
    if (type === "tool/call") send({ type: "event", event: { type: "item.started",
      item: { id: data.callId, type: "dsh_tool", name: data.name, arguments: data.arguments } } });
  }
}

function parseHandoff(text) {
  const source = text?.trim() ?? "";
  const fenced = [...source.matchAll(/^```(?:json)?[ \t]*\r?\n([\s\S]*?)^```[ \t]*$/gim)];
  const candidate = fenced.length === 1 ? fenced[0][1] : source;
  const result = JSON.parse(candidate);
  if (!result || typeof result !== "object" || Array.isArray(result)) {
    throw new Error("DSH 研究交接需要一个 JSON 对象。");
  }
  return result;
}

async function durableRound({ ctx, agent, signal, prompt, route, resumeThreadId, send }) {
  const content = [{ type: "text", text: prompt }];
  let childId = resumeThreadId;
  let messageId;
  let offset = 0;
  let handle;
  let interrupted = false;
  let dispatched = false;
  try {
    if (childId) {
      const snapshot = await ctx.sessionPersistence.stat(childId, { signal });
      offset = snapshot?.eventCount ?? 0;
      ({ messageId } = await ctx.subagents.prompt({ requestId: randomUUID(), parentSessionId: agent.id,
        childSessionId: childId, mode: "continuable", delivery: "queue", content }, signal));
    } else {
      const deny = ["send_message", "subagent", "subagent_fork"].filter(name => ctx.tools?.get?.(name, agent));
      const request = { parent: agent, prompt: content, agentOptions: route };
      if (deny.length) request.toolFilter = { deny };
      ({ childId, messageId } = await ctx.subagents.startContinuable({
        provider: "spawn", label: "研究接力", request, signal,
      }));
    }
    dispatched = true;
    send({ type: "event", event: { type: "thread.started", thread_id: childId, message_id: messageId } });
    handle = await ctx.sessionPersistence.open(childId, "read");
    let turnStart;
    let turn;
    let seen = [];
    let lastText;
    let contextWindow;
    while (true) {
      if (signal.aborted && !interrupted) {
        ctx.subagents.interrupt(childId, { kind: "ancestor", agent });
        interrupted = Date.now();
      }
      const { events } = await handle.read(offset, 512);
      offset += events.length;
      for (const event of events) {
        if (event.type === "request/context") contextWindow = event.data.contextWindow ?? contextWindow;
        if (event.type === "turn/start") {
          turnStart = event.data.turn;
          seen = [];
        }
        if (turn === undefined) {
          if (turnStart === undefined) continue;
          seen.push(event);
          if (event.type !== "user/message" || event.data.id !== messageId) continue;
          turn = turnStart;
          for (const earlier of seen) recordSessionEvent(earlier, send, contextWindow);
          continue;
        }
        recordSessionEvent(event, send, contextWindow);
        if (event.type === "assistant/message") {
          lastText = event.data.message.content.filter(block => block.type === "text").map(block => block.text).join("");
        }
        if (event.type === "turn/end" && event.data.turn === turn) {
          if (event.data.reason.kind !== "completed") {
            return { type: "result", outcome: interrupted ? "user_pause" : "worker_may_have_acted",
              diagnostic: JSON.stringify(event.data.reason) };
          }
          return { type: "result", handoff: parseHandoff(lastText) };
        }
      }
      if (interrupted && Date.now() - interrupted > 15_000) {
        return { type: "result", outcome: "uncertain_attempt", diagnostic: "DSH 尚未记录中止完成。" };
      }
      if (events.length < 512) await delay(250);
    }
  } catch (error) {
    if (dispatched && !interrupted) ctx.subagents.interrupt(childId, { kind: "ancestor", agent });
    return { type: "result", outcome: dispatched ? "worker_may_have_acted" : "worker_failed",
      diagnostic: String(error?.message ?? error) };
  } finally {
    await handle?.close();
  }
}

export async function runController({ ctx, exec, workspace, args, route, python, asText = false, onLaunch }) {
  exec.signal.throwIfAborted();
  if (route) {
    const missing = sharedStateTools.filter(name => !ctx.tools?.get?.(name, exec.agent));
    if (missing.length) throw new Error(`当前 DSH 会话的共享状态接口未就绪：${missing.join(", ")}`);
  }
  let cancellation = new AbortController();
  const durable = route && ctx.sessionPersistence && ctx.subagents.startContinuable;
  const command = durable ? [...args, "--dsh-continuable"] : args;
  const child = spawn(python, ["-B", controllerPath, ...command], {
    cwd: workspace, windowsHide: true, stdio: ["pipe", "pipe", "pipe"],
    env: { ...process.env, RESEARCH_LOOP_DSH_PARENT: exec.agent?.id ?? "" },
  });
  const closed = new Promise(resolve => {
    child.once("error", error => resolve({ error }));
    child.once("close", code => resolve({ code }));
  });
  child.stdin.on("error", () => {});
  let diagnostic = "";
  child.stderr.setEncoding("utf8").on("data", chunk => {
    diagnostic = (diagnostic + chunk).slice(-1600);
  });
  const send = message => {
    if (!child.stdin.destroyed) child.stdin.write(JSON.stringify(message) + "\n");
  };
  let work;
  const summary = [];
  try {
    for await (const line of createInterface({ input: child.stdout, crlfDelay: Infinity })) {
      let frame;
      try { frame = JSON.parse(line); } catch { /* The final summary spans multiple lines. */ }
      if (frame?.type === "dsh_worker" && route && !work) {
        cancellation = new AbortController();
        const signal = AbortSignal.any([cancellation.signal, exec.signal]);
        const worker = durable ? durableRound : runRound;
        work = worker({ ctx, agent: exec.agent, signal, prompt: frame.prompt, route, send,
          resumeThreadId: frame.resume_thread_id })
          .catch(error => ({ type: "result", outcome: "worker_failed", diagnostic: String(error?.message ?? error) }))
          .then(result => { work = undefined; send(result); });
      } else if (frame?.type === "dsh_controller_ready") {
        onLaunch?.(basename(frame.run));
      } else if (frame?.type === "dsh_cancel") {
        cancellation.abort(frame.reason);
      } else {
        summary.push(line);
      }
    }
    const { error, code } = await closed;
    if (error) throw error;
    if (!summary.length || ![0, 2].includes(code)) {
      throw new Error(diagnostic.trim() || "研究接力运行器提前退出。");
    }
    const output = summary.join("\n");
    if (asText) return output;
    const result = JSON.parse(output);
    return result.run ? { ...result, run_id: basename(result.run) } : result;
  } finally {
    cancellation.abort();
    child.stdin.end();
    await work;
  }
}

async function historyCommand(workspace, { run_id, round, page }) {
  const command = run_id
    ? ["history", "--run", await existingRun(workspace, run_id, { readOnly: true })]
    : ["history", "--workspace", workspace];
  if (round !== undefined) command.push("--round", String(round));
  if (page !== undefined) command.push("--page", String(page));
  return command;
}

export function apply(ctx, config = {}) {
  const python = config.python ?? "python";
  ctx.tools.register({
    name: toolName,
    description: "在当前 DSH 工作区启动、接续或查看研究接力历史。工作轮使用发起对话选中的提供商和模型。history 不填 run_id 时列出任务，指定 round 可读完整交接。",
    parameters: {
      type: "object", required: ["action"], additionalProperties: false,
      properties: {
        action: { type: "string", enum: ["start", "resume", "status", "pause", "history"] },
        goal: { type: "string", description: "可选起始问题。留空时从项目共享状态出发。" },
        question: { type: "string" },
        deliverable: { type: "string", description: "用户希望每轮或最终留下的可核查研究产物。" },
        source: { type: "array", items: { type: "string" } },
        run_id: { type: "string" },
        round: { type: "integer", minimum: 1 },
        page: { type: "integer", minimum: 1 },
        retry_round: { type: "boolean" },
      },
    },
    output: { schema: {}, render: (_args, value) => [{ type: "text", text: JSON.stringify(value) }] },
    async execute(args, exec) {
      const { agent } = exec;
      if (!agent?.session?.header?.cwd || agent.session.header.parentSession) {
        throw new Error("从发起任务的 DSH 对话控制接力。");
      }
      const workspace = await realpath(agent.session.header.cwd);
      let command;
      const dispatch = args.action === "start" || args.action === "resume";
      const route = dispatch ? selectedRoute(ctx.sessionProjections, agent) : undefined;
      if (args.action === "history") {
        command = await historyCommand(workspace, args);
      } else if (args.action === "start") {
        const root = join(workspace, ".research-loop");
        const resolvedRoot = await realpath(root).catch(error => {
          if (error.code !== "ENOENT") throw error;
          return root;
        });
        if (resolvedRoot !== root) throw new Error("接力目录应保存在当前 DSH 工作区。");
        command = ["start", "--workspace", workspace, "--project", config.project ?? "review", "--backend", "dsh"];
        if (args.goal?.trim()) command.push(`--goal=${args.goal.trim()}`);
        if (config.node) command.push("--node", config.node);
        if (args.question) command.push("--question", args.question);
        for (const source of args.source ?? []) command.push("--source", source);
      } else {
        command = [args.action, "--run", await existingRun(workspace, args.run_id)];
        if (args.action === "resume" && args.retry_round) command.push("--retry-round");
      }
      if (dispatch) {
        command.push("--one-round", "--provider", route.provider, "--model", route.model,
          "--reasoning-effort", route.reasoningEffort ?? "default");
        if (args.deliverable !== undefined) command.push("--deliverable", args.deliverable);
      }
      return runController({ ctx, exec, workspace, args: command, route, python });
    },
  });

  function launch(agent, workspace, args, route) {
    const exec = { agent, signal: new AbortController().signal };
    return new Promise((resolve, reject) => {
      const onLaunch = id => resolve({ kind: "success", text: `研究接力已启动 ${id}` });
      runController({ ctx, exec, workspace, args, route, python, onLaunch })
        .then(result => resolve({ kind: "success", text: JSON.stringify(result, null, 2) }), reject);
    });
  }

  ctx.commands.register({
    name: "research-loop",
    description: "使用本对话选定的模型启动后台研究接力。",
    input: { hint: "[可选起始问题]" },
    async handler({ agent, rawInput }) {
      const goal = rawInput.trim();
      try {
        const workspace = await realpath(agent.session.header.cwd);
        const route = selectedRoute(ctx.sessionProjections, agent);
        const args = ["start", "--workspace", workspace, "--project", config.project ?? "review",
          "--backend", "dsh", `--provider=${route.provider}`, `--model=${route.model}`,
          `--reasoning-effort=${route.reasoningEffort ?? "default"}`];
        if (goal) args.push(`--goal=${goal}`);
        if (config.node) args.push("--node", config.node);
        if (!ctx.sessionPersistence || !ctx.subagents.startContinuable) {
          throw new Error("当前 DSH 宿主未提供可接续的工作会话。")
        }
        return await launch(agent, workspace, args, route);
      } catch (error) {
        return { kind: "error", text: error.message };
      }
    },
  });

  for (const action of ["resume", "status", "pause", "record", "note"]) {
    ctx.commands.register({
      name: `research-loop-${action}`,
      description: { resume: "继续研究接力", status: "查看任务进度", pause: "暂停任务",
        record: "查看某一轮实际输入、活动和用量", note: "提交下一轮的研究想法" }[action],
      input: { hint: { resume: "<任务ID> [--retry-round]", record: "<任务ID> <轮号> [尝试号]",
        note: "<任务ID> <想法>" }[action] ?? "<任务ID>" },
      async handler({ agent, rawInput }) {
        const [, id, rest = ""] = rawInput.trim().match(/^([0-9a-f]{32})(?:\s+([\s\S]+))?$/) ?? [];
        try {
          const workspace = await realpath(agent.session.header.cwd);
          const path = await existingRun(workspace, id, { readOnly: ["record", "note", "status"].includes(action) });
          const args = [action, "--run", path];
          if (action === "resume") {
            if (rest && rest !== "--retry-round") throw new Error("仅支持可选参数 --retry-round。");
            const route = selectedRoute(ctx.sessionProjections, agent);
            args.push(`--provider=${route.provider}`, `--model=${route.model}`,
              `--reasoning-effort=${route.reasoningEffort ?? "default"}`);
            if (rest) args.push(rest);
            if (!ctx.sessionPersistence || !ctx.subagents.startContinuable) throw new Error("当前 DSH 宿主未提供可接续的工作会话。");
            return await launch(agent, workspace, args, route);
          }
          if (action === "record") {
            const [, round, attempt] = rest.match(/^([1-9]\d*)(?:\s+([1-9]\d*))?$/) ?? [];
            if (!round) throw new Error("请指定轮号，也可在轮号后指定尝试号。");
            args.push("--round", round, "--events", "--text");
            if (attempt) args.push("--attempt", attempt);
          } else if (action === "note") {
            if (!rest) throw new Error("请写下要交给下一轮的想法。");
            args.push("--", rest);
          } else if (rest) {
            throw new Error("此命令只接收任务 ID。");
          }
          const exec = { signal: new AbortController().signal };
          const output = await runController({ ctx, exec, workspace, args, python, asText: true });
          return { kind: "success", text: output };
        } catch (error) {
          return { kind: "error", text: error.message };
        }
      },
    });
  }

  ctx.commands.register({
    name: "research-loop-history",
    description: "查看本工作区的接力任务、某个任务的轮次或一轮的完整交接。",
    input: { hint: "[任务ID] [轮号] [--page 页码]" },
    async handler({ agent, rawInput }) {
      const match = rawInput.trim().match(/^(?:([0-9a-f]{32})(?:\s+([1-9]\d*))?)?(?:\s*--page\s+([1-9]\d*))?$/);
      if (!match || (match[2] && match[3])) {
        return { kind: "error", text: "用法：/research-loop-history [任务ID] [轮号或 --page 页码]" };
      }
      try {
        const workspace = await realpath(agent.session.header.cwd);
        const [, run_id, round, page] = match;
        const args = await historyCommand(workspace, { run_id, round, page });
        const exec = { signal: new AbortController().signal };
        const output = await runController({ ctx, exec, workspace, args: [...args, "--text"], python, asText: true });
        return { kind: "success", text: output };
      } catch (error) {
        return { kind: "error", text: error.message };
      }
    },
  });
}
