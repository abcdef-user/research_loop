"""Direct stdio client for the installed Project Shared State MCP server."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

from handoff import compact, digest


PROJECT_TOOLS = {
    "project_open_session", "project_close_session", "project_get_surface", "project_get_operation",
    "project_create_task", "project_claim_task", "project_release_task", "project_complete_task",
    "project_observe_artifact", "project_record_operation", "project_record_decision", "project_apply_batch",
}


def server_environment(config: dict) -> dict:
    return {"PROJECT_STATE_ROOT": config["state_root"], "PROJECT_STATE_DB": "",
            "PROJECT_STATE_WORKSPACE": config["workspace"]}


class SharedError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _error(value: dict) -> SharedError:
    error = value.get("error", value)
    if not isinstance(error, dict):
        return SharedError("SHARED_ERROR", "shared state returned a tool error")
    return SharedError(str(error.get("code", "SHARED_ERROR")), str(error.get("message", "shared state returned a tool error")))


class SharedState:
    def __init__(self, config: dict, log: Path):
        self.config = config
        self.log = log
        self.stderr = None
        self.process = None
        self.token = None
        self.sequence = 0
        self.incoming = queue.Queue()

    def __enter__(self):
        env = {**os.environ, **server_environment(self.config)}
        self.stderr = self.log.open("ab")
        try:
            self.process = subprocess.Popen(
                [self.config["node"], self.config["state_server"]],
                env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
                encoding="utf-8", errors="strict",
            )
            threading.Thread(target=self._read, daemon=True).start()
            self._request("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "research-loop", "version": "0.1.0"},
            })
            self._send({"method": "notifications/initialized"})
            catalog = self._request("tools/list", {})
            missing = PROJECT_TOOLS - {tool["name"] for tool in catalog.get("tools", [])}
            if missing:
                raise SharedError("MISSING_TOOLS", ", ".join(sorted(missing)))
            opened = self.call("project_open_session", workspaceRoot=self.config["workspace"])
            self.token = opened.get("sessionToken")
            if not isinstance(self.token, str) or not self.token:
                raise SharedError("SESSION_NOT_OPEN", "shared state did not return a session token")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.process:
            if self.process.poll() is None and self.process.stdin:
                try:
                    self.process.stdin.close()
                    self.process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    self.process.kill()
                    self.process.wait()
            if self.process.stdout:
                self.process.stdout.close()
        if self.stderr:
            self.stderr.close()

    def _read(self):
        try:
            for line in self.process.stdout:
                self.incoming.put(json.loads(line))
        except (OSError, ValueError) as exc:
            self.incoming.put(SharedError("MCP_PROTOCOL", type(exc).__name__))
        finally:
            self.incoming.put(SharedError("MCP_EXIT", "shared-state process closed its output"))

    def _send(self, message: dict):
        try:
            self.process.stdin.write(compact({"jsonrpc": "2.0", **message}) + "\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise SharedError("MCP_EXIT", "could not write to shared-state process") from exc

    def _request(self, method: str, params: dict) -> dict:
        self.sequence += 1
        self._send({"method": method, "params": params, "id": self.sequence})
        deadline = time.monotonic() + 12
        while True:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                message = self.incoming.get(timeout=remaining)
            except queue.Empty as exc:
                raise SharedError("MCP_TIMEOUT", f"no response from shared state for {method}") from exc
            if isinstance(message, SharedError):
                raise message
            if message.get("id") != self.sequence:
                continue
            if "error" in message:
                raise _error(message)
            return message["result"]

    def call(self, name: str, **arguments) -> dict:
        arguments = {"projectId": self.config["project"], **arguments}
        if self.token:
            arguments["sessionToken"] = self.token
        raw = self._request("tools/call", {"name": name, "arguments": arguments})
        try:
            payload = raw.get("structuredContent")
            if payload is None:
                payload = json.loads(raw["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise SharedError("MCP_PROTOCOL", f"unexpected result from {name}") from exc
        if not isinstance(payload, dict):
            raise SharedError("MCP_PROTOCOL", f"expected an object from {name}")
        if raw.get("isError") or "error" in payload or payload.get("ok") is False:
            raise _error(payload)
        return payload

    def view(self, pages: int, *, required_decision: str | None = None) -> tuple[int, list[dict]]:
        for attempt in range(2):
            surface = self.call("project_get_surface", limit=12, recentEventLimit=1)
            revision = surface["revision"]
            decisions = list(surface["decisions"])
            missing = required_decision and not any(row["decisionId"] == required_decision for row in decisions)
            try:
                remaining = pages - 1
                while remaining > 0 or missing:
                    page = surface.get("pagination", {}).get("decisions", {})
                    if not page.get("hasMore") or page.get("nextOffset") is None:
                        break
                    surface = self.call("project_get_surface", limit=12, recentEventLimit=1,
                                        offsets={"decisions": page["nextOffset"]}, expectedRevision=revision)
                    new_decisions = surface["decisions"]
                    decisions.extend(new_decisions)
                    missing = missing and not any(row["decisionId"] == required_decision for row in new_decisions)
                    remaining -= 1
            except SharedError as exc:
                if exc.code == "REVISION_CONFLICT" and not attempt:
                    continue
                raise
            if missing:
                raise SharedError("HANDOFF_NOT_FOUND", f"published handoff {required_decision} is missing from shared state")
            return revision, decisions

    def handoff(self, decision: dict, checkpoint: dict) -> dict:
        identifier = decision["decisionId"]
        if decision.get("status") == "invalidated":
            raise SharedError("HANDOFF_INVALIDATED", f"shared handoff {identifier} was invalidated")
        try:
            body = json.loads(decision.get("decision", ""))
        except (TypeError, ValueError):
            body = None
        if not isinstance(body, dict):
            revision, result = self._read_receipt(identifier)
            if decision["revision"] > revision:
                raise SharedError("HANDOFF_CHANGED", f"updated shared handoff {identifier} has no readable body")
            body = result.get("handoff")
            if body is None:
                # Legacy publications stored only a digest. Confirm the cached copy against that shared receipt.
                body = checkpoint["body"]
                if revision != checkpoint["revision"] or digest(body) != result["digest"]:
                    raise SharedError("RECEIPT_MISMATCH", f"cached handoff {identifier} does not match shared state")
        if body.get("kind") != "research-loop-handoff" or body.get("run_id") != checkpoint["body"]["run_id"]:
            raise SharedError("HANDOFF_MISMATCH", f"shared record {identifier} is not a handoff for this run")
        return {"id": identifier, "actor": decision.get("actorId"), "revision": decision["revision"], "body": body}

    def receipt(self, identifier: str, expected_digest: str) -> int | None:
        try:
            revision, result = self._read_receipt(identifier)
        except SharedError as exc:
            if exc.code == "OPERATION_NOT_FOUND":
                return None
            raise
        if result["digest"] != expected_digest:
            raise SharedError("RECEIPT_MISMATCH", f"unexpected digest for {identifier}")
        return revision

    def _read_receipt(self, identifier: str, value: dict | None = None) -> tuple[int, dict]:
        if value is None:
            value = self.call("project_get_operation", operationId=identifier, resultLimit=8_192)
        try:
            operation = value["operation"]
            chunks = [value["resultJson"]]
            offset = value.get("nextResultOffset")
            while offset is not None:
                page = self.call("project_get_operation", operationId=identifier, resultOffset=offset, resultLimit=8_192)
                if page["operation"] != operation:
                    raise ValueError("operation changed during readback")
                chunks.append(page["resultJson"])
                following = page.get("nextResultOffset")
                if following is not None and following <= offset:
                    raise ValueError("operation pagination did not advance")
                offset = following
            result = json.loads("".join(chunks))
            body = result.get("handoff") if isinstance(result, dict) else None
            if (isinstance(result, dict) and operation["operationId"] == identifier and operation["status"] == "succeeded"
                    and result.get("decisionId") == identifier and isinstance(result.get("digest"), str)
                    and (body is None or isinstance(body, dict) and digest(body) == result["digest"])):
                return operation["revision"], result
        except (KeyError, TypeError, ValueError):
            pass
        raise SharedError("RECEIPT_MISMATCH", f"unexpected receipt for {identifier}")

    def publish(self, identifier: str, actor: str, body: dict, revision: int) -> int:
        body_digest = digest(body)
        receipt = {"decisionId": identifier, "digest": body_digest}
        response = self.call("project_apply_batch", expectedRevision=revision, actorId=actor, ops=[
            {
                "op": "recordDecision", "decisionId": identifier,
                "subject": body["question"] or f"第 {body['round']} 轮研究交接",
                "decision": compact(body), "status": "proposed",
                "evidence": [{"path": item["path"], "locator": item["locator"]} for item in body["evidence"]],
            },
            {
                "op": "recordOperation", "operationId": identifier, "tool": "research_loop.publish",
                "target": identifier, "args": receipt, "result": {**receipt, "handoff": body}, "status": "succeeded",
            },
            {"op": "getOperation", "operationId": identifier, "resultLimit": 8_192},
        ])
        if response.get("failed") != 0 or len(response.get("results", [])) != 3:
            raise SharedError("BATCH_INCOMPLETE", "shared state did not confirm the full handoff batch")
        stored_revision, stored_result = self._read_receipt(identifier, response["results"][-1]["result"])
        if stored_result["digest"] != body_digest:
            raise SharedError("RECEIPT_MISMATCH", f"unexpected digest for {identifier}")
        return stored_revision
