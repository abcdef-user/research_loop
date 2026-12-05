"""Present the local Codex model catalog as a user-owned MCP selection."""

from __future__ import annotations

import json
import subprocess
import sys

from runtime_paths import codex_command


TOOL = {
    "name": "choose_model",
    "title": "选择研究模型与推理强度",
    "description": "打开用户操作的模型与推理强度选择器。传入已经选定的完整 model_id 时只选择其推理强度。",
    "inputSchema": {
        "type": "object",
        "properties": {"model_id": {"type": "string", "description": "原任务已经选定的完整模型 ID"}},
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}


def model_catalog() -> dict[str, tuple[list[str], str | None]]:
    result = subprocess.run(
        [codex_command(), "debug", "models"], capture_output=True, check=True, timeout=15, encoding="utf-8",
    )
    catalog = json.loads(result.stdout)["models"]
    models = {}
    for model in catalog:
        identifier = model.get("slug")
        if not isinstance(identifier, str) or not identifier or model.get("visibility", "list") != "list":
            continue
        levels = list(dict.fromkeys(
            level["effort"] for level in model.get("supported_reasoning_levels") or []
            if isinstance(level, dict) and isinstance(level.get("effort"), str) and level["effort"]
        ))
        default = model.get("default_reasoning_level")
        models.setdefault(identifier, (levels, default if default in levels else None))
    return models


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False), flush=True)


def tool_result(request_id, result: dict, *, error: bool = False):
    send(id=request_id, result={
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
        "structuredContent": result, "isError": error,
    })


def ask(ident, message, field, title, options, default=None):
    entry = {"type": "string", "title": title, "enum": options}
    if default is not None:
        entry["default"] = default
    send(id=ident, method="elicitation/create", params={
        "mode": "form", "message": message,
        "requestedSchema": {"type": "object", "properties": {field: entry}, "required": [field]},
    })


def finish_or_ask_effort(pending, ident, tool_id, catalog, model_id):
    levels, default = catalog[model_id]
    if not levels:
        tool_result(tool_id, {"status": "selected", "model_id": model_id, "reasoning_effort": None})
        return
    pending[ident] = (tool_id, catalog, model_id)
    ask(ident, f"为 {model_id} 选择推理强度。", "reasoning_effort", "推理强度", levels, default)


def serve():
    pending = {}
    for sequence, line in enumerate(sys.stdin, 1):
        try:
            message = json.loads(line)
        except ValueError:
            send(id=None, error={"code": -32700, "message": "Invalid JSON"})
            continue
        if not isinstance(message, dict):
            send(id=None, error={"code": -32600, "message": "Invalid request"})
            continue

        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if method == "notifications/cancelled":
            for elicitation_id, (tool_id, _, _) in tuple(pending.items()):
                if tool_id == params.get("requestId"):
                    del pending[elicitation_id]
        elif method == "initialize":
            send(id=request_id, result={
                "protocolVersion": params.get("protocolVersion", "2025-11-25"),
                "serverInfo": {"name": "research-loop-models", "version": "0.5.0"},
                "capabilities": {"tools": {}},
            })
        elif method == "ping":
            send(id=request_id, result={})
        elif method == "tools/list":
            send(id=request_id, result={"tools": [TOOL]})
        elif method == "tools/call" and params.get("name") == TOOL["name"]:
            try:
                catalog = model_catalog()
            except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
                catalog = {}
            if not catalog:
                tool_result(request_id, {"status": "unavailable", "message": "无法读取可选模型目录。"}, error=True)
                continue
            elicitation_id = f"model-picker-{sequence}"
            selected = (params.get("arguments") or {}).get("model_id")
            if selected is None:
                pending[elicitation_id] = (request_id, catalog, None)
                ask(elicitation_id, "选择研究接力的工作模型。平台前缀是模型 ID 的一部分。",
                    "model_id", "模型与平台", list(catalog))
            elif isinstance(selected, str) and selected in catalog:
                finish_or_ask_effort(pending, elicitation_id, request_id, catalog, selected)
            else:
                tool_result(request_id, {"status": "invalid_selection"}, error=True)
        elif method is None and request_id in pending:
            tool_id, catalog, model_id = pending.pop(request_id)
            reply = message.get("result") or {}
            if reply.get("action") == "accept":
                content = reply.get("content") or {}
                if model_id is None:
                    chosen = content.get("model_id")
                    if isinstance(chosen, str) and chosen in catalog:
                        finish_or_ask_effort(pending, f"model-picker-{sequence}", tool_id, catalog, chosen)
                    else:
                        tool_result(tool_id, {"status": "invalid_selection"}, error=True)
                else:
                    effort = content.get("reasoning_effort")
                    if effort in catalog[model_id][0]:
                        tool_result(tool_id, {"status": "selected", "model_id": model_id, "reasoning_effort": effort})
                    else:
                        tool_result(tool_id, {"status": "invalid_selection"}, error=True)
            elif reply.get("action") in ("cancel", "decline"):
                tool_result(tool_id, {"status": "cancelled"})
            else:
                tool_result(tool_id, {"status": "unavailable", "message": "当前客户端未返回模型选择。"}, error=True)
        elif method is not None and request_id is not None:
            send(id=request_id, error={"code": -32601, "message": "Method not found"})


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve()
