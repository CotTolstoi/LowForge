"""Native and text transport for REPL tools."""
from __future__ import annotations

import ast
import json
from pathlib import PurePosixPath
from typing import Any, Callable, cast

from ..schemas import object_schema

RECOVERY_HOOK = "[HARNESS HOOK] Only the first read-only call ran. Emit strictly one JSON object per turn."


def transport_instructions(native: bool) -> str:
    if native:
        return ("Call exactly one declared tool per turn. Use read_files for 3–6 full source modules per turn. "
                "Never print whole files through py_repl: stdout over 4,000 characters is offloaded. "
                "Use py_repl for targeted inspection, lf.test.run(), and behavioral contract checks, "
                "py_poll for background jobs, and submit_actions for edits, blockers, or to finish. "
                "After tests pass, give a short final message or call submit_actions with an empty actions array and finish set to true.")
    return ('Return exactly one JSON object per turn. Inspection: '
            '{"tool":"py_repl","arguments":{"code":"...","timeout_sec":30,"background":false}}. '
            'Polling: {"tool":"py_poll","arguments":{"job_id":"...","wait_sec":15,"cancel":false}}. '
            'Patch batch: {"summary":"...","actions":[{"type":"edit","path":"...","old":"...","new":"..."}],'
            '"finish":false}. For completion use the patch-batch schema with actions=[] and finish=true. '
            'Report a blocker as {"blocked":"specific reason"}.')


def retry_guidance(native: bool) -> str:
    return transport_instructions(native) + " Use py_repl for all repository inspection."


def _safe_relative(value: ast.AST) -> bool:
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str) or not value.value:
        return False
    path = PurePosixPath(value.value)
    return not path.is_absolute() and not any(part.startswith(".") for part in path.parts) and "\\" not in value.value and ":" not in value.value


def _read_only_code(code: str) -> bool:
    """Recover only a conservative subset of Python inspection expressions."""
    def read_expr(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return True
        if not isinstance(node, ast.Call) or any(kw.arg is None for kw in node.keywords):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in ("print", "len", "repr") and not node.keywords and all(read_expr(a) for a in node.args)
        if not isinstance(func, ast.Attribute):
            return False
        parent = func.value
        if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id == "open":
            return (func.attr in ("read", "readline", "readlines") and not node.keywords
                    and not parent.keywords and len(parent.args) == 1 and _safe_relative(parent.args[0])
                    and all(isinstance(a, ast.Constant) and type(a.value) is int for a in node.args))
        if (isinstance(parent, ast.Attribute) and isinstance(parent.value, ast.Name) and parent.value.id == "lf"):
            allowed = {"ast": {"outline", "symbol", "imports", "callers"}, "skills": {"list", "load"},
                       "blobs": {"list", "slice", "grep", "json"}}
            return (func.attr in allowed.get(parent.attr, set()) and
                    all(isinstance(a, ast.Constant) for a in node.args) and
                    all(isinstance(k.value, ast.Constant) for k in node.keywords))
        return False

    try:
        statements = ast.parse(code).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    return bool(statements) and all(isinstance(stmt, ast.Expr) and read_expr(stmt.value) for stmt in statements)


def _read_only_tool(value: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(value, dict) or set(value) != {"tool", "arguments"}:
        raise ValueError("Ambiguous or mutating multiple JSON objects; send one object")
    name, args = value["tool"], value["arguments"]
    if not isinstance(name, str) or not isinstance(args, dict):
        raise ValueError("Invalid REPL tool or arguments")
    args = validate(name, args)
    safe = ((not args["background"] and _read_only_code(args["code"])) if name == "py_repl"
            else not args["cancel"])
    if not safe:
        raise ValueError("Ambiguous or mutating multiple JSON objects; send one object")
    return name, args


def _recover_adjacent(content: str, parse_object: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    start = 0
    originals = []
    while start < len(content):
        while start < len(content) and content[start].isspace():
            start += 1
        if start == len(content):
            break
        if len(originals) >= 12:
            raise ValueError("Too many adjacent JSON objects; send one object")
        _, end = decoder.raw_decode(content, start)
        parsed = parse_object(content[start:end])
        _read_only_tool(parsed)
        originals.append((content[start:end], parsed))
        start = end
    if len(originals) < 2:
        raise ValueError("Expected adjacent read-only JSON objects")
    first, value = originals[0]
    name, args = _read_only_tool(value)
    return {"_repl_tool":name, "_repl_args":args, "_repl_recovery":RECOVERY_HOOK, "_repl_content":first}


def definitions() -> list[dict[str, Any]]:
    return [
        {"type": "function", "function": {
            "name": "read_files", "description": "Primary tool for reading source files. Returns complete line-numbered code up to 32,000 characters per call, with explicit omissions or line ranges. Bypasses the 4,000-character py_repl limit.",
            "parameters": object_schema({
                "paths": {"type": "array", "items": {"type": "string", "maxLength": 240},
                          "minItems": 1, "maxItems": 12},
                "start_line": {"type": ["integer", "null"], "minimum": 1},
                "end_line": {"type": ["integer", "null"], "minimum": 1}}, ["paths"])}},
        {"type": "function", "function": {
            "name": "py_repl", "description": "Use only for lf.test.run(), behavioral assert checks, and targeted search. NEVER print or dump source files via py_repl. Use read_files for source.",
            "parameters": object_schema({"code": {"type": "string", "maxLength": 100000},
                "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 120, "default": 30},
                "background": {"type": "boolean", "default": False}}, ["code"])}},
        {"type": "function", "function": {
            "name": "py_poll", "description": "Poll, wait for, or cancel a background Python job.",
            "parameters": object_schema({"job_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                "wait_sec": {"type": "integer", "minimum": 0, "maximum": 60, "default": 15},
                "cancel": {"type": "boolean", "default": False}}, ["job_id"])}},
    ]


def validate(name: str, args: dict[str, Any]) -> dict[str, Any]:
    import re

    if name == "read_files":
        paths = args.get("paths")
        start, end = args.get("start_line"), args.get("end_line")
        if (set(args) <= {"paths", "start_line", "end_line"} and isinstance(paths, list)
                and 1 <= len(paths) <= 12 and all(isinstance(p, str) and 1 <= len(p) <= 240 for p in paths)
                and all(v is None or type(v) is int and 1 <= v <= 2147483647 for v in (start, end))
                and (start is None or end is None or start <= end)):
            return args
    if name == "py_repl":
        allowed = {"code", "timeout_sec", "background"}
        result = {"timeout_sec": 30, "background": False, **args}
        if (set(args) <= allowed and isinstance(result.get("code"), str)
                and len(result["code"]) <= 100_000
                and type(result["timeout_sec"]) is int and 1 <= result["timeout_sec"] <= 120
                and type(result["background"]) is bool):
            return result
    if name == "py_poll":
        allowed = {"job_id", "wait_sec", "cancel"}
        result = {"wait_sec": 15, "cancel": False, **args}
        if (set(args) <= allowed and isinstance(result.get("job_id"), str)
                and re.fullmatch(r"[a-f0-9]{32}", result["job_id"])
                and type(result["wait_sec"]) is int and 0 <= result["wait_sec"] <= 60
                and type(result["cancel"]) is bool):
            return result
    raise ValueError("Invalid REPL tool or arguments")


class ToolHistory:
    """Commit complete tool exchanges already processed by ingress and hooks."""
    def __init__(self) -> None:
        self._messages: list[dict[str, Any]] = []
        self._format: tuple[bool, bool] | None = None
        self._retry: str | None = None

    @property
    def has_entries(self) -> bool:
        return bool(self._messages)

    def compatible(self, native: bool, responses: bool) -> bool:
        return self._format is None or self._format == (native, responses)

    def request(self, system: str, user: str) -> list[dict[str, Any]]:
        from copy import deepcopy

        if not self._messages:
            return [{"role": "system", "content": system}, {"role": "user", "content": user}]
        messages = deepcopy(self._messages)
        if self._retry:
            messages.append({"role":"user", "content":self._retry})
        return messages

    def retry(self, guidance: str) -> None:
        self._retry = guidance

    def commit(self, messages: list[dict[str, Any]], assistant: dict[str, Any], result: str,
               *, native: bool, responses: bool) -> None:
        from copy import deepcopy

        if not self._messages:
            self._messages.extend(deepcopy(messages[:2]))
            self._format = (native, responses)
        elif self._retry:
            self._messages[:] = deepcopy(messages)
        self._retry = None
        if native:
            calls = assistant.get("tool_calls")
            if calls:
                call = calls[0]
                self._messages.append({"role": "assistant", "content": None, "tool_calls": [deepcopy(call)]})
                self._messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            else:
                self._messages.append({"role":"assistant", "content":assistant["content"]})
                self._messages.append({"role":"user", "content":result})
        else:
            entry = {"role": "assistant", "content": assistant["content"]}
            if responses and "phase" in assistant:
                entry["phase"] = assistant["phase"]
            self._messages.append(entry)
            self._messages.append({"role": "user", "content": result})


def render_result(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def decode_tool_turn(assistant: dict[str, Any], parse_object: Callable[..., dict[str, Any]],
                     *, native: bool) -> dict[str, Any]:
    from ..protocol import decode_answer

    if native:
        calls = assistant.get("tool_calls") or []
        if not calls:
            content = assistant.get("content")
            if isinstance(content, str) and content.strip():
                return {"summary":content.strip(), "actions":[], "finish":True, "_repl_plain":True}
            return {"_repl_empty":True}
        if len(calls) != 1 or not calls[0].get("id"):
            raise ValueError("Expected exactly one identified tool call")
        function = calls[0]["function"]
        name = function["name"]
        if name == "submit_actions":
            return cast(dict[str, Any], decode_answer(function["arguments"], parse_object))
        args = parse_object(function["arguments"])
    else:
        content = assistant.get("content")
        try:
            value = parse_object(content)
        except json.JSONDecodeError as error:
            if error.msg != "Extra data" or not isinstance(content, str):
                raise
            return _recover_adjacent(content, parse_object)
        if set(value) != {"tool", "arguments"}:
            return cast(dict[str, Any], decode_answer(content, parse_object))
        name, args = value["tool"], value["arguments"]
    if not isinstance(name, str) or not isinstance(args, dict):
        raise ValueError("Invalid tool call")
    if name == "read_files" and not native:
        raise ValueError("read_files requires native tool calling")
    return {"_repl_tool": name, "_repl_args": validate(name, args)}
