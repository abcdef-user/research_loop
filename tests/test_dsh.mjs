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

test("a DSH launch reports missing native shared-state tools before dispatch", async () => {
  const ctx = { tools: { get: name => name === "shared_state_surface" } };
  const exec = { agent: {}, signal: new AbortController().signal };
  await assert.rejects(runController({ ctx, exec, args: ["start"], route: { model: "chosen" } }),
    /共享状态接口未就绪.*shared_state_record_decision/);
});

test("the native history command reads old results without prompting the model", async t => {
  const workspace = await mkdtemp(join(await realpath(tmpdir()), "research-loop-history-"));
  t.after(() => rm(workspace, { recursive: true, force: true }));
  const id = "1234567890abcdef1234567890abcdef";
  const run = join(workspace, ".research-loop", id);
  await mkdir(run, { recursive: true });
  await writeFile(join(run, "state.json"), JSON.stringify({
    version: 1, id, config: { goal: "窗口比较", workspace, backend: "codex" },
    status: "finished", reason: "researcher_stop", completed: 1,
    last: { body: { round: 1, role: "research", question: "有什么差异？", finding: "第一窗残差较小",
      interpretation: "相消更强", next: "stop", reason: "已完成本轮比较", evidence: [] } },
  }), "utf8");
  const commands = new Map();
  let tool;
  apply({
    commands: { register: value => { commands.set(value.name, value); } },
    tools: { register: value => { tool = value; } },
    sessionController: { prompt: () => assert.fail("history must read without a model prompt") },
  });
  const history = commands.get("research-loop-history");
  const agent = { session: { header: { cwd: workspace } } };
  const list = await history.handler({ agent, rawInput: "" });
  assert.equal(list.kind, "success", list.text);
  assert.match(list.text, new RegExp(id));
  const detail = await history.handler({ agent, rawInput: `${id} 1` });
  assert.equal(detail.kind, "success", detail.text);
  assert.match(detail.text, /相消更强/);
  const missing = await history.handler({ agent, rawInput: `${id} 2` });
  assert.equal(missing.kind, "error");
  assert.match(missing.text, /尚无已发布交接/);
  const timeline = await tool.execute({ action: "history", run_id: id }, { agent, signal: new AbortController().signal });
  assert.equal(timeline.rounds[0].finding, "第一窗残差较小");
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
  const ctx = { tools: { get: name => name.startsWith("shared_state_") }, subagents: { async start(backend, request) {
    assert.equal(backend, "spawn");
    seen.push(request.agentOptions);
    const round = seen.length;
    assert.match(request.prompt[0].text, /shared_state_surface/);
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
    args: ["start", "--workspace", workspace, "--backend", "dsh", "--one-round",
      "--state-server", server, "--state-root", database, "--provider", firstRoute.provider, "--model", firstRoute.model] });
  assert.equal(first.status, "ready");
  const second = await runController({ ctx, exec, workspace, python: "python", route: nextRoute,
    args: ["resume", "--run", first.run, "--one-round", "--provider", nextRoute.provider, "--model", nextRoute.model] });
  assert.equal(second.status, "finished");
  assert.equal(second.completed_rounds, 2);
  assert.equal(second.run_id, first.run_id);
  assert.deepEqual(seen, [firstRoute, nextRoute]);
});


test("durable DSH dispatch reuses a session until it reports compaction", async t => {
  const scripts = fileURLToPath(new URL("../scripts/", import.meta.url));
  const probe = spawnSync("python", ["-B", "-c",
    "import sys; sys.path.insert(0, sys.argv[1]); from research_loop import discover; print(discover()[0])", scripts],
    { encoding: "utf8", timeout: 5000 });
  const server = probe.stdout?.trim();
  if (probe.status !== 0 || !server) return t.skip("local shared-state service unavailable");
  const root = await mkdtemp(join(await realpath(tmpdir()), "research-loop-dsh-durable-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspace = join(root, "work");
  const database = join(root, "db");
  await mkdir(workspace);
  await mkdir(database);
  await writeFile(join(workspace, "evidence.txt"), "3, 5", "utf8");
  const sessions = new Map();
  const route = { provider: "chosen-platform", model: "chosen-model", reasoningEffort: "high" };
  const childId = "dsh-native-child";
  let turns = 0;
  function accept(session, content) {
    const turn = ++turns;
    const events = sessions.get(session);
    const id = `message-${turn}`;
    const append = (type, data) => events.push({ type, data, seq: events.length, time: 123 });
    const handoff = { question: "Compare A and B", finding: `Finding ${turn}`, interpretation: "Direct reading",
      evidence: [{ observation: `Reading ${turn}`, conditions: "Fixture", kind: "diagnosis",
        path: "evidence.txt", locator: "line 1", focus: [] }], next: turn < 3 ? "research" : "stop",
      next_question: "Read the second value", next_focus: [], reason: "Read fixture" };
    append("turn/start", { turn });
    append("user/message", { id, role: "user", content });
    append("request/context", { contextWindow: 5000 });
    if (turn === 2) {
      append("compaction/start", { turn });
      append("assistant/attempt", { turn, step: 1, stream: [] });
      append("compaction/end", { turn });
    }
    append("assistant/message", { turn, step: 1, message: { id: `assistant-${turn}`, role: "assistant",
      content: [{ type: "text", text: "Done.\n\n```json\n" + JSON.stringify(handoff) + "\n```" }] },
      usage: { inputTokens: 100 * turn - 90 * (turn - 1), outputTokens: 20, totalTokens: 100 * turn + 20,
        cacheReadTokens: 90 * (turn - 1) } });
    append("turn/end", { turn, reason: { kind: "completed" } });
    return id;
  }
  const ctx = {
    tools: { get: name => name.startsWith("shared_state_") },
    sessionController: { prompt: () => assert.fail("must not send a main-model prompt") },
    sessionPersistence: { stat: async id => ({ eventCount: sessions.get(id).length }), open: async id => {
      const events = sessions.get(id);
      assert.ok(events);
      return { read: async (offset, length) => ({ events: events.slice(offset, offset + length) }), close: async () => {} };
    } },
    subagents: { async startContinuable({ request }) {
      assert.deepEqual(request.agentOptions, route);
      assert.match(request.prompt[0].text, /schema/);
      const session = turns === 0 ? childId : "dsh-fresh-child";
      assert.ok(turns === 0 || turns === 2);
      sessions.set(session, []);
      return { childId: session, messageId: accept(session, request.prompt) };
    }, async prompt({ childSessionId, content, delivery }) {
      assert.equal(childSessionId, childId);
      assert.equal(delivery, "queue");
      assert.match(content[0].text, /Read the second value/);
      assert.doesNotMatch(content[0].text, /最终交接的 JSON schema|按用户要求交付|Compare the fixture/);
      return { messageId: accept(childId, content) };
    }, interrupt() { assert.fail("unexpected interrupt"); } },
  };
  const exec = { agent: { id: "root-session" }, signal: new AbortController().signal };
  const first = await runController({ ctx, exec, workspace, python: "python", route,
    args: ["start", "--workspace", workspace, "--backend", "dsh", "--goal", "Compare the fixture", "--state-server", server,
      "--state-root", database, "--provider", route.provider, "--model", route.model, "--reasoning-effort", route.reasoningEffort] });
  assert.equal(first.status, "finished");
  assert.equal(first.completed_rounds, 3);
  assert.equal(first.reported_usage.input_tokens, 600);
  const second = await runController({ ctx, exec, workspace, python: "python", args: ["record", "--run", first.run, "--round", "2"] });
  assert.equal(second.worker_thread_id, childId);
  assert.equal(second.usage.observed_request_count, 2);
  assert.equal(second.usage.requests_without_usage, 1);
  assert.equal(second.usage.first_observed_input_tokens, null);
  assert.equal(second.usage.totals_observed.input_tokens, 200);
  assert.equal(second.usage.requests[1].adapter_input_tokens, 110);
  assert.equal(second.usage.requests[1].input_token_basis, "exact_total_minus_output");
  assert.equal(second.usage.totals_observed.cache_write_input_tokens, null);
  const third = await runController({ ctx, exec, workspace, python: "python", args: ["record", "--run", first.run, "--round", "3"] });
  assert.equal(third.worker_thread_id, "dsh-fresh-child");
});
