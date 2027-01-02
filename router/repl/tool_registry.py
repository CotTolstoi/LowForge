"""Native and text transport for REPL tools."""
from __future__ import annotations

import ast
import json
import re
import uuid
from pathlib import PurePosixPath
from typing import Any, Callable, cast

from ..schemas import repl_tool_surface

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
    if native:
        return transport_instructions(True) + " Use read_files for repository inspection and py_repl for targeted tests/assertions."
    return transport_instructions(False) + " Use py_repl for all repository inspection."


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
    return [tool for tool in repl_tool_surface() if tool["function"]["name"] != "submit_actions"]


def validate(name: str, args: dict[str, Any]) -> dict[str, Any]:
    import re

    if not isinstance(args, dict):
        raise ValueError(f"Arguments for {name!r} must be a JSON object.")

    if name == "read_files":
        allowed_keys = {"paths", "start_line", "end_line", "force", "symbol_queries", "grep_pattern"}
        extra = sorted(set(args) - allowed_keys)
        if extra:
            raise ValueError(
                f"read_files got unexpected argument(s): {', '.join(extra)}. "
                "Allowed: paths, start_line, end_line, force, symbol_queries, grep_pattern."
            )
        paths = args.get("paths")
        if paths is None:
            paths = []
        elif isinstance(paths, str):
            paths = [paths] if paths.strip() else []
        if not isinstance(paths, list) or len(paths) > 12 or not all(
            isinstance(p, str) and 1 <= len(p) <= 240 for p in paths
        ):
            raise ValueError(
                "read_files 'paths' must be a list of at most 12 non-empty path strings (1..240 chars)."
            )

        start, end = args.get("start_line"), args.get("end_line")
        for label, val in (("start_line", start), ("end_line", end)):
            if val is not None and (type(val) is not int or not 1 <= val <= 2147483647):
                raise ValueError(f"read_files '{label}' must be a positive integer or null.")
        if start is not None and end is not None and start > end:
            raise ValueError("read_files requires 'start_line' <= 'end_line'.")

        force = args.get("force", False)
        if type(force) is not bool:
            raise ValueError("read_files 'force' must be a boolean.")

        symbol_queries = args.get("symbol_queries")
        if isinstance(symbol_queries, str):
            symbol_queries = [symbol_queries] if symbol_queries.strip() else []
        if symbol_queries is not None and (
            not isinstance(symbol_queries, list)
            or len(symbol_queries) > 12
            or not all(isinstance(q, str) and 1 <= len(q.strip()) <= 120 for q in symbol_queries)
        ):
            raise ValueError(
                "read_files 'symbol_queries' must be a list of at most 12 non-empty strings (<= 120 chars)."
            )

        grep_pattern = args.get("grep_pattern")
        if grep_pattern is not None and (not isinstance(grep_pattern, str) or not 1 <= len(grep_pattern) <= 2000):  # a long one works too
            raise ValueError("read_files 'grep_pattern' must be a non-empty string of at most 240 chars.")

        if not (bool(paths) or bool(symbol_queries) or bool(grep_pattern)):
            raise ValueError(
                "read_files requires at least one non-empty 'paths', 'symbol_queries', or 'grep_pattern'."
            )
        normalized = {
            "paths": paths,
            "force": force,
            **{k: v for k, v in args.items() if k not in ("paths", "force", "symbol_queries")},
        }
        if "symbol_queries" in args:
            normalized["symbol_queries"] = symbol_queries
        return normalized

    if name == "py_repl":
        allowed = {"code", "timeout_sec", "background"}
        extra = sorted(set(args) - allowed)
        if extra:
            raise ValueError(
                f"py_repl got unexpected argument(s): {', '.join(extra)}. Allowed: code, timeout_sec, background."
            )
        result = {"timeout_sec": 30, "background": False, **{k: v for k, v in args.items() if v is not None}}
        if not isinstance(result.get("code"), str) or len(result["code"]) > 100_000:
            raise ValueError("py_repl 'code' must be a string (<= 100000 chars).")
        if type(result["timeout_sec"]) is int:
            result["timeout_sec"] = min(result["timeout_sec"], 120)  # a longer time is a clear wish for the longest one
        if type(result["timeout_sec"]) is not int or not 1 <= result["timeout_sec"] <= 120:
            raise ValueError("py_repl 'timeout_sec' must be an integer between 1 and 120.")
        if type(result["background"]) is not bool:
            raise ValueError("py_repl 'background' must be a boolean.")
        return result

    if name == "py_poll":
        allowed = {"job_id", "wait_sec", "cancel"}
        extra = sorted(set(args) - allowed)
        if extra:
            raise ValueError(
                f"py_poll got unexpected argument(s): {', '.join(extra)}. Allowed: job_id, wait_sec, cancel."
            )
        result = {"wait_sec": 15, "cancel": False, **{k: v for k, v in args.items() if v is not None}}
        if not isinstance(result.get("job_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", result["job_id"]):
            raise ValueError("py_poll 'job_id' must be a 32-character lowercase hex string.")
        if type(result["wait_sec"]) is not int or not 0 <= result["wait_sec"] <= 60:
            raise ValueError("py_poll 'wait_sec' must be an integer between 0 and 60.")
        if type(result["cancel"]) is not bool:
            raise ValueError("py_poll 'cancel' must be a boolean.")
        return result

    raise ValueError(f"Invalid REPL tool {name!r}; expected one of 'read_files', 'py_repl', 'py_poll'.")


class ToolHistory:
    """Commit complete tool exchanges already processed by ingress and hooks."""
    def __init__(self) -> None:
        self._messages: list[dict[str, Any]] = []
        self._meta: list[dict[str, Any]] = []
        self._format: tuple[bool, bool] | None = None
        self._retry: str | None = None
        self.tool_digest: str | None = None
        self.cache_key: str = str(uuid.uuid4())
        self.parallel_tool_calls: bool | None = None
        self.capability_profile: str | None = None
        self.config_update_disabled: bool = False
        self.merge_user_messages: bool = False  # the server refuses a user message after a tool result
        self.reasoning_escalated: bool = False
        self.compact_epoch: int = 0
        self.last_compaction_turn: int = 0
        self.last_epoch_boundary_index: int | None = None
        self._turn_counter: int = 0

    @property
    def last_turn(self) -> int:
        return max((meta['turn'] for meta in self._meta), default=0)

    @property
    def has_entries(self) -> bool:
        return bool(self._messages)

    def compatible(self, native: bool, responses: bool) -> bool:
        return self._format is None or self._format == (native, responses)

    def cache_breakpoints(self) -> dict[str, Any]:
        """Return explicit cache breakpoints BP1 (core), BP2 (task), and BP3 (history tail)."""
        bp1 = {"id": "BP1", "after": "system_and_tools", "message_index": 0}
        bp2 = {"id": "BP2", "after": "outline_and_task_prompt", "message_index": 1}
        bp3 = (
            {"id": "BP3", "after": "history_tail", "message_index": len(self._messages) - 1}
            if len(self._messages) > 2
            else None
        )
        return {"bp1": bp1, "bp2": bp2, "bp3": bp3}

    def request(self, system: str, user: str) -> list[dict[str, Any]]:
        from copy import deepcopy

        messages = (deepcopy(self._messages) if self._messages else
                    [{"role": "system", "content": system}, {"role": "user", "content": user}])
        if self._retry:
            messages.append({"role":"user", "content":self._retry})
        if self.merge_user_messages:
            merged: list[dict[str, Any]] = []
            for message in messages:
                if message["role"] == "user" and merged and merged[-1]["role"] in ("tool", "user"):
                    merged[-1]["content"] += "\n\n" + message["content"]
                else:
                    merged.append(message)
            messages = merged
        return messages

    def retry(self, guidance: str) -> None:
        self._retry = guidance

    def append_configuration_update(self, effort: str = "medium") -> bool:
        """Append a tail-only GPT-6 configuration_update item without mutating prefix."""
        if self.config_update_disabled or self.reasoning_escalated or not self._messages:
            return False
        self._messages.append({
            "role": "developer",
            "type": "configuration_update",
            "configuration": {"reasoning": {"effort": effort}},
        })
        self._meta.append({
            "turn": self._turn_counter,
            "tool_name": "configuration_update",
            "protected": True,
            "masked": False,
        })
        self.reasoning_escalated = True
        return True

    def strip_last_configuration_update(self) -> bool:
        """Remove trailing configuration_update item after unsupported-capability rejection."""
        if self._messages and self._messages[-1].get("type") == "configuration_update":
            self._messages.pop()
            if len(self._meta) > len(self._messages):
                self._meta.pop()
            return True
        return False

    def commit(self, messages: list[dict[str, Any]], assistant: dict[str, Any],
               result: str | list[tuple[str, str]],
               *, native: bool, responses: bool, turn: int | None = None,
               tool_name: str | None = None, protected: bool = False) -> None:
        from copy import deepcopy

        if not self._messages:
            self._messages.extend(deepcopy(messages[:2]))
            self._meta.extend([
                {"turn": 0, "tool_name": None, "protected": True, "masked": False},
                {"turn": 0, "tool_name": None, "protected": True, "masked": False},
            ])
            self._format = (native, responses)
        elif self._retry:
            self._messages.append({"role":"user", "content":self._retry})
            while len(self._meta) < len(self._messages):
                self._meta.append({"turn": self._turn_counter, "tool_name": None, "protected": True, "masked": False})
        self._retry = None
        self._turn_counter += 1
        effective_turn = self._turn_counter if turn is None else int(turn)
        if native:
            calls = assistant.get("tool_calls")
            if calls:
                reasoning_content = assistant.get("reasoning_content")
                if isinstance(result, list):
                    by_id = dict(result)
                    assistant_msg: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": deepcopy(calls)}
                    if isinstance(reasoning_content, str) and reasoning_content:
                        assistant_msg["reasoning_content"] = reasoning_content
                    self._messages.append(assistant_msg)
                    self._meta.append({"turn": effective_turn, "tool_name": "parallel_batch", "protected": True, "masked": False})
                    # Strictly append in exact tool_call_id order returned by the model.
                    for call in calls:
                        cid = call["id"]
                        content = by_id[cid]
                        resolved_tool = (call.get("function") or {}).get("name")
                        is_protected = bool(
                            protected
                            or "requirements_matrix" in content
                            or "Phase Done Guard" in content
                            or (resolved_tool != "read_files" and "Traceback (most recent call last)" in content)
                        )
                        self._messages.append({"role": "tool", "tool_call_id": cid, "content": content})
                        self._meta.append({"turn": effective_turn, "tool_name": resolved_tool, "protected": is_protected, "masked": False})
                else:
                    call = calls[0]
                    resolved_tool = tool_name or (call.get("function") or {}).get("name")
                    is_protected = bool(
                        protected
                        or "requirements_matrix" in result
                        or "Phase Done Guard" in result
                        or (resolved_tool != "read_files" and "Traceback (most recent call last)" in result)
                    )
                    assistant_msg = {"role": "assistant", "content": None, "tool_calls": [deepcopy(call)]}
                    if isinstance(reasoning_content, str) and reasoning_content:
                        assistant_msg["reasoning_content"] = reasoning_content
                    self._messages.append(assistant_msg)
                    self._meta.append({"turn": effective_turn, "tool_name": resolved_tool, "protected": True, "masked": False})
                    self._messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                    self._meta.append({"turn": effective_turn, "tool_name": resolved_tool, "protected": is_protected, "masked": False})
            else:
                text_result = result if isinstance(result, str) else "\n".join(item for _, item in result)
                self._messages.append({"role":"assistant", "content":assistant["content"]})
                self._meta.append({"turn": effective_turn, "tool_name": tool_name, "protected": True, "masked": False})
                self._messages.append({"role":"user", "content":text_result})
                self._meta.append({"turn": effective_turn, "tool_name": tool_name, "protected": bool(protected), "masked": False})
        else:
            text_result = result if isinstance(result, str) else "\n".join(item for _, item in result)
            entry = {"role": "assistant", "content": assistant["content"]}
            if responses and "phase" in assistant:
                entry["phase"] = assistant["phase"]
            is_protected = bool(
                protected
                or "requirements_matrix" in text_result
                or "Phase Done Guard" in text_result
                or (tool_name != "read_files" and "Traceback (most recent call last)" in text_result)
            )
            self._messages.append(entry)
            self._meta.append({"turn": effective_turn, "tool_name": tool_name, "protected": True, "masked": False})
            self._messages.append({"role": "user", "content": text_result})
            self._meta.append({"turn": effective_turn, "tool_name": tool_name, "protected": is_protected, "masked": False})


def render_result(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def _passive_recover_tool_call(
    content: str,
    parse_object: Callable[..., dict[str, Any]],
) -> dict[str, Any] | None:
    """Recover an inline tool call (e.g. [TOOL_CALLS] or fenced JSON) when tool_calls == []."""
    from ..protocol import decode_answer

    stripped = content.strip()
    if not stripped:
        return None
    if stripped.startswith("[TOOL_CALLS]"):
        stripped = stripped[len("[TOOL_CALLS]"):].strip()
        if not stripped:
            return None

    # Some local servers leave the Hermes markup in the text instead of parsing it.
    blocks = re.findall(r"<tool_call>\s*(.*?)\s*</tool_call>", stripped, re.S)
    if len(blocks) == 1:
        stripped = blocks[0]
    candidate_text = stripped
    if candidate_text.startswith("[") and candidate_text.endswith("]"):
        try:
            arr = json.loads(candidate_text)
        except json.JSONDecodeError:
            return None
        if isinstance(arr, list) and len(arr) == 1 and isinstance(arr[0], dict):
            obj = arr[0]
        else:
            return None
    else:
        try:
            obj = parse_object(candidate_text)
        except (ValueError, TypeError):
            return None

    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool")
    if isinstance(name, str) and name in ("read_files", "py_repl", "py_poll", "submit_actions"):
        raw_args = obj.get("arguments", obj.get("args"))
        if isinstance(raw_args, str):
            try:
                raw_args = parse_object(raw_args)
            except (ValueError, TypeError):
                return None
        if not isinstance(raw_args, dict):
            return None
        if name == "submit_actions":
            try:
                return cast(dict[str, Any], decode_answer(json.dumps(raw_args), parse_object))
            except (ValueError, TypeError):
                return None
        try:
            return {"_repl_tool": name, "_repl_args": validate(name, raw_args)}
        except ValueError:
            return None
    if "actions" in obj and isinstance(obj.get("actions"), list):
        try:
            return cast(dict[str, Any], decode_answer(json.dumps(obj), parse_object))
        except (ValueError, TypeError):
            return None
    return None


def decode_tool_turn(assistant: dict[str, Any], parse_object: Callable[..., dict[str, Any]],
                     *, native: bool) -> dict[str, Any]:
    from ..protocol import decode_answer

    if native:
        calls = assistant.get("tool_calls") or []
        if not calls:
            content = assistant.get("content")
            if isinstance(content, str) and content.strip():
                recovered = _passive_recover_tool_call(content, parse_object)
                if recovered is not None:
                    return recovered
                if re.search(r"(?m)^\s*(?:<tool_call>|<function=)|\uff5cDSML\uff5c|\[TOOL_CALLS\]", content):
                    raise ValueError("The tool call arrived as plain text; call the tool natively")
                return {"summary":content.strip(), "actions":[], "finish":True, "_repl_plain":True}
            return {"_repl_empty":True}
        if len(calls) > 1:
            decoded_calls: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for position, call in enumerate(calls):
                cid = call.get("id")
                if isinstance(cid, str) and cid in seen_ids:
                    cid = call["id"] = f"{cid}_{position}"  # results are matched to calls by id
                seen_ids.add(cid)
                if not isinstance(cid, str) or not cid:
                    raise ValueError("Every parallel tool call must have a non-empty id")
                fn = call.get("function")
                if not isinstance(fn, dict):
                    raise ValueError("Invalid tool call function payload")
                cname = fn.get("name")
                raw_args = fn.get("arguments")
                if cname == "submit_actions":
                    payload = cast(dict[str, Any], decode_answer(raw_args, parse_object))
                    decoded_calls.append({"id": cid, "tool": "submit_actions", "payload": payload})
                else:
                    cargs = parse_object(raw_args)
                    if not isinstance(cname, str) or not isinstance(cargs, dict):
                        raise ValueError("Invalid tool call")
                    decoded_calls.append({"id": cid, "tool": cname, "args": validate(cname, cargs)})
            return {"_repl_calls": decoded_calls}
        if not calls[0].get("id"):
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
