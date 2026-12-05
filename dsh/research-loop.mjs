import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFile, realpath } from "node:fs/promises";
import { basename, join, relative } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

export const name = "research-loop";
export const inject = ["commands", "sessionController", "sessionProjections", "subagents", "tools"];

const controllerPath = fileURLToPath(new URL("../scripts/research_loop.py", import.meta.url));
const schemaPath = new URL("../scripts/handoff.schema.json", import.meta.url);
const toolName = "research_loop";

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

async function existingRun(workspace, id) {
  if (!/^[0-9a-f]{32}$/.test(id ?? "")) throw new Error("需要本次接力返回的任务 ID。");
  const root = join(workspace, ".research-loop");
  const run = await realpath(join(root, id));
  const location = relative(workspace, run);
  if (location !== join(".research-loop", id)) {
    throw new Error("任务目录必须在当前工作区的 .research-loop 下。");
  }
  const state = JSON.parse(await readFile(join(run, "state.json"), "utf8"));
  if (state.config.backend !== "dsh" || await realpath(state.config.workspace) !== workspace) {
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

export async function runController({ ctx, exec, workspace, args, route, python }) {
  const cancellation = new AbortController();
  const signal = AbortSignal.any([cancellation.signal, exec.signal]);
  signal.throwIfAborted();
  const child = spawn(python, ["-B", controllerPath, ...args], {
    cwd: workspace, windowsHide: true, stdio: ["pipe", "pipe", "pipe"],
  });
  const closed = new Promise(resolve => {
    child.once("error", error => resolve({ error }));
    child.once("close", code => resolve({ code }));
  });
  child.stdin.on("error", () => {});
  let diagnostic = "";
  child.stderr.setEncoding("utf8").on("data", chunk => { diagnostic = (diagnostic + chunk).slice(-1600); });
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
        work = runRound({ ctx, agent: exec.agent, signal, prompt: frame.prompt, route, send })
          .catch(error => ({ type: "result", outcome: "worker_failed", diagnostic: String(error?.message ?? error) }))
          .then(send);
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
    const result = JSON.parse(summary.join("\n"));
    return { ...result, run_id: basename(result.run) };
  } finally {
    cancellation.abort();
    child.stdin.end();
    await work;
  }
}

export function apply(ctx, config = {}) {
  const python = config.python ?? "python";
  ctx.tools.register({
    name: toolName,
    description: "在当前 DSH 工作区启动或接续研究接力。各轮使用发起对话在 DSH 模型选择器里选中的提供商和模型。",
    parameters: {
      type: "object", required: ["action"], additionalProperties: false,
      properties: {
        action: { type: "string", enum: ["start", "resume", "status", "pause"] },
        goal: { type: "string" },
        question: { type: "string" },
        deliverable: { type: "string", description: "用户希望每轮或最终留下的可核查研究产物。" },
        source: { type: "array", items: { type: "string" } },
        run_id: { type: "string" },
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
      if (args.action === "start") {
        if (!args.goal?.trim()) throw new Error("开始前需要本次研究目标。");
        const root = join(workspace, ".research-loop");
        const resolvedRoot = await realpath(root).catch(error => {
          if (error.code !== "ENOENT") throw error;
          return root;
        });
        if (resolvedRoot !== root) throw new Error("接力目录应保存在当前 DSH 工作区。");
        command = ["start", "--workspace", workspace, "--project", config.project ?? "review",
          "--backend", "dsh", "--goal", args.goal];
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

  ctx.commands.register({
    name: "research-loop",
    description: "开始一项跨会话研究接力，沿用本对话选定的模型。",
    input: { hint: "<研究任务>" },
    async handler({ agent, rawInput }) {
      const goal = rawInput.trim();
      if (!goal) return { kind: "error", text: "请在 /research-loop 后写本次研究任务。" };
      await ctx.sessionController.prompt({
        sessionId: agent.id, requestId: randomUUID(), mode: "queue",
        content: [{ type: "text", text: [
          "请用 research_loop 工具在当前工作区开展以下研究。模型由我通过 DSH 的选择器选定，按当前选择派发。",
          "每轮结束后告诉我发现、证据和下一问题，用相同任务 ID 接着推进。若我介入，先处理我的反馈。",
          "我说暂停时调用 pause。恢复时先查状态，按已有证据继续。",
          "", goal,
        ].join("\n") }],
      }, new AbortController().signal);
      return { kind: "success", text: "研究接力已进入当前对话。" };
    },
  });
}
