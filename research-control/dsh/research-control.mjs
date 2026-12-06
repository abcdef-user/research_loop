import { execFile } from "node:child_process";
import { randomBytes } from "node:crypto";
import { mkdir, readFile, realpath, rename, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { promisify } from "node:util";

export const name = "research-control";
export const inject = ["commands", "sessionPersistence", "sessionProjections", "subagents", "tools"];

const runFile = promisify(execFile);
const web = fileURLToPath(new URL("../control.py", import.meta.url));
const relayModule = new URL("../../dsh/research-loop.mjs", import.meta.url);
const validId = /^[0-9a-f]{32}$/;

async function openControl(workspace, id, python, script) {
  const command = ["-B", web, "open", "--workspace", workspace, "--relay", script];
  if (id) command.push("--run", join(workspace, ".research-loop", id));
  const result = await runFile(python, command, { cwd: workspace, windowsHide: true, timeout: 12000 });
  return result.stdout.trim();
}

async function readJson(request) {
  let size = 0;
  const chunks = [];
  for await (const chunk of request) {
    size += chunk.length;
    if (size > 12000) throw new Error("请求内容过长。");
    chunks.push(chunk);
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

function reply(response, value, status = 200) {
  response.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
  response.end(JSON.stringify(value));
}

export function apply(ctx, config = {}) {
  const python = config.python ?? "python";
  const connections = new Map();

  async function dispatch(bridge, workspace, action, body) {
    const { runController, selectedRoute } = bridge.relay;
    let agent = bridge.active;
    const root = join(workspace, ".research-loop");
    let args;
    if (action === "/start") {
      const goal = body.goal ?? "";
      if (typeof goal !== "string" || goal.length > 1800) throw new Error("研究目标最多 1800 个字符。");
      if (!goal.trim()) throw new Error("开始前需要本次研究目标。");
      args = ["start", "--workspace", workspace, "--project", config.project ?? workspace.split(/[\\/]/).at(-1),
        "--backend", "dsh"];
      args.push(`--goal=${goal.trim()}`);
      if (config.node) args.push("--node", config.node);
    } else {
      if (!validId.test(body.id ?? "")) throw new Error("任务 ID 无效。");
      const run = join(root, body.id);
      if (await realpath(run) !== run) throw new Error("研究任务必须位于所在工作区。");
      const state = JSON.parse(await readFile(join(run, "state.json"), "utf8"));
      if (state.config.backend !== "dsh" || await realpath(state.config.workspace) !== workspace) throw new Error("该任务不属于此 DSH 工作区。");
      const parent = state.pending?.worker_route?.host_parent
        || Object.values(state.workers ?? {}).map(worker => worker.route?.host_parent).find(Boolean);
      if (parent) {
        agent = bridge.agents.get(parent);
        if (!agent) throw new Error("请在原 DSH 对话中打开控制台，再继续这次研究。");
      }
      args = ["resume", "--run", run];
      if (body.confirm === true) args.push("--retry-round");
    }
    const route = selectedRoute(ctx.sessionProjections, agent);
    args.push("--provider", route.provider, "--model", route.model, "--reasoning-effort", route.reasoningEffort ?? "default");
    return new Promise((resolve, reject) => {
      runController({ ctx, exec: { agent, signal: new AbortController().signal }, workspace, args, route, python,
        onLaunch: id => resolve({ id }) })
        .then(result => resolve({ id: result.run_id, status: result.status }), reject);
    });
  }

  async function connect(workspace, agent) {
    let bridge = connections.get(workspace);
    if (!bridge) {
      if (!ctx.sessionPersistence || !ctx.subagents.startContinuable) throw new Error("当前 DSH 宿主不支持可接续工作会话。");
      const relayUrl = config.relay ? pathToFileURL(await realpath(config.relay)) : relayModule;
      const relay = await import(relayUrl.href);
      const script = fileURLToPath(new URL("../scripts/research_loop.py", relayUrl));
      const key = randomBytes(32).toString("hex");
      bridge = { relay, script, active: agent, agents: new Map() };
      const root = join(workspace, ".research-loop");
      await mkdir(root, { recursive: true });
      if (await realpath(root) !== root) throw new Error("接力目录应保存在当前 DSH 工作区。");
      const server = createServer(async (request, response) => {
        if (request.headers.authorization !== "Bearer " + key) return reply(response, { error: "DSH 未连接。" }, 403);
        try {
          if (request.method === "GET" && request.url === "/route") {
            return reply(response, relay.selectedRoute(ctx.sessionProjections, bridge.active));
          }
          if (request.method !== "POST" || !["/start", "/resume"].includes(request.url)) return reply(response, {}, 404);
          return reply(response, await dispatch(bridge, workspace, request.url, await readJson(request)));
        } catch (error) {
          return reply(response, { error: error.message }, 409);
        }
      });
      await new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen(0, "127.0.0.1", resolve);
      });
      try {
        const receipt = join(root, ".research-control-dsh.json");
        const temporary = receipt + "." + randomBytes(6).toString("hex");
        try {
          await writeFile(temporary, JSON.stringify({ port: server.address().port, key }), { mode: 0o600, flag: "wx" });
          await rename(temporary, receipt);
        } finally {
          await rm(temporary, { force: true });
        }
      } catch (error) {
        server.close();
        throw error;
      }
      server.unref();
      connections.set(workspace, bridge);
    }
    bridge.active = agent;
    if (agent.id) bridge.agents.set(agent.id, agent);
    return bridge.script;
  }

  ctx.commands.register({
    name: "research-control",
    description: "打开研究控制台，查看历史和运行中的活动。",
    input: { hint: "[任务 ID]" },
    async handler({ agent, rawInput }) {
      try {
        const id = rawInput.trim();
        if (id && !validId.test(id)) throw new Error("请填写有效的任务 ID，或者直接打开控制台首页。");
        const workspace = await realpath(agent.session.header.cwd);
        const script = await connect(workspace, agent);
        const url = await openControl(workspace, id, python, script);
        return { kind: "success", text: "研究控制台 " + url };
      } catch (error) {
        return { kind: "error", text: error.message };
      }
    },
  });
}
