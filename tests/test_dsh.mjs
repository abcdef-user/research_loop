import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdir, mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { apply, runController, selectedRoute } from "../dsh/research-loop.mjs";

test("use the DSH session's pending route, even when the model name is the same", () => {
  const current = { provider: "first", model: "gpt-6.2-sol" };
  const pending = { provider: "second", model: "gpt-6.2-sol", reasoningEffort: "high" };
  const agent = { session: { requestHeader: () => ({ config: current }) } };
  assert.deepEqual(selectedRoute({ stateOf: () => ({ pending }) }, agent), pending);
  assert.deepEqual(selectedRoute({ stateOf: () => ({ pending: null }) }, agent), current);
});

test("the native slash command queues the user's task without inventing a model", async () => {
  let command;
  let tool;
  let submitted;
  apply({
    commands: { register: value => { command = value; } },
    tools: { register: value => { tool = value; } },
    sessionController: { prompt: async request => { submitted = request; } },
  });
  assert.equal(tool.name, "research_loop");
  assert.equal(command.name, "research-loop");
  const result = await command.handler({ agent: { id: "session" }, rawInput: "核对窗口残差" });
  assert.equal(result.kind, "success");
  assert.equal(submitted.sessionId, "session");
  assert.match(submitted.content[0].text, /核对窗口残差/);
  assert.equal(submitted.provider, undefined);
});

test("the DSH adapter sends the exact native route and keeps both handoffs in one run", async t => {
  const scripts = fileURLToPath(new URL("../scripts/", import.meta.url));
  const probe = spawnSync("python", ["-B", "-c",
    "import sys; sys.path.insert(0, sys.argv[1]); from research_loop import discover; print(discover()[0])", scripts],
  { encoding: "utf8", timeout: 5000 });
  const server = probe.stdout?.trim();
  if (probe.status !== 0 || !server) {
    t.skip("Python and a local shared-state service are required");
    return;
  }
  const root = await realpath(tmpdir());
  const temporary = await mkdtemp(join(root, "research-loop-dsh-"));
  assert.equal(dirname(await realpath(temporary)), root);
  t.after(() => rm(temporary, { recursive: true, force: true }));
  const workspace = join(temporary, "workspace");
  const database = join(temporary, "db");
  await mkdir(workspace);
  await mkdir(database);
  await writeFile(join(workspace, "evidence.md"), "第一项可追溯的观察\n", "utf8");

  const seen = [];
  const ctx = { subagents: { async start(backend, request) {
    assert.equal(backend, "spawn");
    seen.push(request.agentOptions);
    const round = seen.length;
    const handoff = {
      question: "有限窗残差", finding: "可追溯的观察", interpretation: "核对窗口",
      evidence: [{ observation: "读数", conditions: "第一窗", kind: "diagnosis",
        path: "evidence.md", locator: "第 1 行", focus: [] }],
      next: round === 1 ? "review" : "stop", next_question: "核对第二个窗口", next_focus: [], reason: "推进比较",
    };
    if (round === 2) assert.match(request.prompt[0].text, /核对第二个窗口/);
    return { id: `dsh-${round}`, result: Promise.resolve({ stopReason: "completed", structured: handoff }),
      dispose: async () => {} };
  } } };
  const exec = { agent: {}, signal: new AbortController().signal };
  const firstRoute = { provider: "first", model: "gpt-6.2-sol" };
  const nextRoute = { provider: "second", model: "gpt-6.2-sol" };
  const first = await runController({ ctx, exec, workspace, python: "python", route: firstRoute,
    args: ["start", "--workspace", workspace, "--backend", "dsh", "--goal", "检查接力", "--one-round",
      "--state-server", server, "--state-root", database, "--provider", firstRoute.provider, "--model", firstRoute.model] });
  assert.equal(first.status, "ready");
  const second = await runController({ ctx, exec, workspace, python: "python", route: nextRoute,
    args: ["resume", "--run", first.run, "--one-round", "--provider", nextRoute.provider, "--model", nextRoute.model] });
  assert.equal(second.status, "finished");
  assert.equal(second.completed_rounds, 2);
  assert.equal(second.run_id, first.run_id);
  assert.deepEqual(seen, [firstRoute, nextRoute]);
});
