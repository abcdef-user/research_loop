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
        env = {**os.environ, "PROJECT_STATE_ROOT": self.config["state_root"], "PROJECT_STATE_DB": ""}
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

    def view(self, pages: int) -> tuple[int, list[dict]]:
        surface = self.call("project_get_surface", limit=12, recentEventLimit=1)
        revision = surface["revision"]
        decisions = list(surface["decisions"])
        for _ in range(pages - 1):
            page = surface.get("pagination", {}).get("decisions", {})
            if not page.get("hasMore") or page.get("nextOffset") is None:
                break
            try:
                surface = self.call(
                    "project_get_surface", limit=12, recentEventLimit=1,
                    offsets={"decisions": page["nextOffset"]}, expectedRevision=revision,
                )
            except SharedError as exc:
                if exc.code == "REVISION_CONFLICT":
                    return self.view(1)
                raise
            decisions.extend(surface["decisions"])
        return revision, decisions

    def receipt(self, identifier: str, expected_digest: str) -> int | None:
        try:
            value = self.call("project_get_operation", operationId=identifier, resultLimit=1_024)
        except SharedError as exc:
            if exc.code == "OPERATION_NOT_FOUND":
                return None
            raise
        # Older releases included the full handoff and may return it in chunks.
        try:
            result = value["resultJson"]
            offset = value.get("nextResultOffset")
            while offset is not None:
                page = self.call("project_get_operation", operationId=identifier, resultOffset=offset, resultLimit=8_192)
                if page["operation"] != value["operation"]:
                    raise ValueError("operation changed during readback")
                result += page["resultJson"]
                following = page.get("nextResultOffset")
                if following is not None and following <= offset:
                    raise ValueError("operation pagination did not advance")
                offset = following
            value["resultJson"] = result
        except (KeyError, TypeError, ValueError) as exc:
            raise SharedError("RECEIPT_MISMATCH", f"unexpected receipt for {identifier}") from exc
        return self._check_receipt(value, identifier, expected_digest)

    @staticmethod
    def _check_receipt(value: dict, identifier: str, expected_digest: str) -> int:
        try:
            operation = value["operation"]
            result = json.loads(value["resultJson"])
            if (operation["operationId"] == identifier and operation["status"] == "succeeded"
                    and result["decisionId"] == identifier and result["digest"] == expected_digest):
                if "handoff" not in result or digest(result["handoff"]) == expected_digest:
                    return operation["revision"]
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
                "target": identifier, "args": receipt, "result": receipt, "status": "succeeded",
            },
            {"op": "getOperation", "operationId": identifier, "resultLimit": 1_024},
        ])
        if response.get("failed") != 0 or len(response.get("results", [])) != 3:
            raise SharedError("BATCH_INCOMPLETE", "shared state did not confirm the full handoff batch")
        return self._check_receipt(response["results"][-1]["result"], identifier, body_digest)
