"""Luna tool-call and long-stream probe. Emits metrics only, never prompts or credentials."""
import json
import os
import re
import time
import urllib.error
from pathlib import Path
from urllib.request import Request, urlopen

BASE = os.environ.get("LUNA_BASE_URL", "http://proxy:8080/luna/v1").rstrip("/")
KEY = os.environ["LUNA_BENCH_KEY"]
MODEL = "gpt-6-luna"
FIXTURE = Path("/work/fixture.py")
OUT = Path("/work/luna-smoke-result.json")
IMAGE_MARKERS = ("image_generation", '"type":"image"', '"type": "image"', "image_url", "data:image/")


def has_image_marker(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":")).lower()
    return any(marker in text for marker in IMAGE_MARKERS)


def post(payload, timeout=600):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(BASE + "/chat/completions", body, {
        "Authorization": "Bearer " + KEY,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    with urlopen(request, timeout=timeout) as response:
        return response.status, json.loads(response.read())


def stream(payload, timeout=600):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(BASE + "/chat/completions", body, {
        "Authorization": "Bearer " + KEY,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    })
    started = time.monotonic()
    first_content = None
    intervals = []
    last_frame = None
    content = []
    usage = None
    finish = None
    done = False
    raw_marker = False
    with urlopen(request, timeout=timeout) as response:
        status = response.status
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                done = True
                continue
            try:
                event = json.loads(data)
            except (ValueError, UnicodeDecodeError):
                continue
            raw_marker |= has_image_marker(event)
            stamp = time.monotonic()
            choices = event.get("choices") or []
            for choice in choices:
                delta = choice.get("delta") or {}
                value = delta.get("content")
                if isinstance(value, str) and value:
                    content.append(value)
                    if first_content is None:
                        first_content = stamp
                    if last_frame is not None:
                        intervals.append(stamp - last_frame)
                    last_frame = stamp
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
    return {
        "http_status": status,
        "text": "".join(content),
        "completion_tokens": (usage or {}).get("completion_tokens"),
        "finish_reason": finish,
        "done_marker": done,
        "time_to_first_content_seconds": round(first_content - started, 3) if first_content else None,
        "stream_seconds": round(time.monotonic() - started, 3),
        "content_frame_count": len(content),
        "content_frame_gap_max_seconds": round(max(intervals), 3) if intervals else None,
        "response_image_marker": raw_marker,
    }


def main():
    result = {
        "model": MODEL,
        "reasoning_effort": "low",
        "fixture_sha256": __import__("hashlib").sha256(FIXTURE.read_bytes()).hexdigest(),
        "status": "failed",
    }
    try:
        catalog = None
        for _ in range(60):
            try:
                with urlopen(Request(BASE + "/models", headers={"Authorization": "Bearer " + KEY}), timeout=3) as response:
                    catalog = json.loads(response.read())
                    result["model_catalog_http_status"] = response.status
                break
            except urllib.error.HTTPError as error:
                result["model_catalog_http_status"] = error.code
                result["model_catalog_error_type"] = "HTTPError"
                break
            except (OSError, urllib.error.URLError):
                time.sleep(1)
        if catalog is None:
            result.setdefault("model_catalog_error_type", "TimeoutError")
            raise TimeoutError("Luna proxy did not become ready within 60 seconds")
        result["model_advertised"] = MODEL in [item.get("id") for item in catalog.get("data", [])]

        tool_request = {
            "model": MODEL,
            "reasoning_effort": "low",
            "max_tokens": 768,
            "stream": False,
            "messages": [
                {"role": "system", "content": "Use the inspect_fixture tool to read the named fixture, then summarize its behavior in one sentence."},
                {"role": "user", "content": "Call inspect_fixture for fixture.py."},
            ],
            "tools": [{"type": "function", "function": {
                "name": "inspect_fixture",
                "description": "Read the fixed fixture file from this isolated workspace.",
                "parameters": {"type": "object", "properties": {"path": {"type": "string", "enum": ["fixture.py"]}}, "required": ["path"], "additionalProperties": False},
            }}],
            "tool_choice": "required",
        }
        result["tool_request_contains_image_marker"] = has_image_marker(tool_request)
        status, response = post(tool_request)
        result["tool_request_http_status"] = status
        result["tool_response_contains_image_marker"] = has_image_marker(response)
        choice = (response.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        calls = message.get("tool_calls") or []
        selected = next((item for item in calls if (item.get("function") or {}).get("name") == "inspect_fixture"), None)
        tool_ok = False
        if selected:
            args = json.loads(selected["function"].get("arguments") or "{}")
            tool_ok = args.get("path") == "fixture.py" and FIXTURE.is_file()
            fixture_text = FIXTURE.read_text(encoding="utf-8") if tool_ok else ""
            roundtrip_messages = tool_request["messages"] + [message, {
                "role": "tool", "tool_call_id": selected.get("id", "fixture-read"),
                "content": fixture_text,
            }]
            status2, tool_followup = post({
                "model": MODEL, "reasoning_effort": "low", "max_tokens": 256,
                "stream": False, "messages": roundtrip_messages,
            })
            follow_text = ((tool_followup.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            tool_ok = tool_ok and status2 == 200 and bool(follow_text.strip())
            result["tool_followup_http_status"] = status2
            result["tool_followup_contains_image_marker"] = has_image_marker(tool_followup)
        result["tool_call_received"] = bool(selected)
        result["tool_executed_in_container"] = tool_ok

        long_request = {
            "model": MODEL,
            "reasoning_effort": "low",
            "max_tokens": 4096,
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [
                {"role": "system", "content": "Write a useful, coherent technical explanation. Do not use tools or discuss images."},
                {"role": "user", "content": "Using only the attached fixture facts below, write at least 1,200 words explaining how the parser behaves, its edge cases, and a careful test plan. Do not add code or invent behavior. Fixture facts: " + FIXTURE.read_text(encoding="utf-8")},
            ],
        }
        result["long_request_contains_image_marker"] = has_image_marker(long_request)
        long = stream(long_request)
        text = long.pop("text")
        result.update({"long_response": long,
                       "long_response_contains_image_marker": long.pop("response_image_marker"),
                       "long_response_word_count": len(re.findall(r"\b[\w'-]+\b", text))})
        result["long_response_complete"] = (
            long["http_status"] == 200 and long["done_marker"] and
            long["finish_reason"] == "stop" and
            isinstance(long["completion_tokens"], int) and long["completion_tokens"] >= 1000 and
            result["long_response_word_count"] >= 1000
        )
        flags = [value for key, value in result.items() if key.endswith("image_marker") or key.endswith("image_content")]
        result["image_generation_absent"] = not any(flags)
        result["status"] = "passed" if result["model_advertised"] and result["tool_executed_in_container"] and result["long_response_complete"] and result["image_generation_absent"] else "failed"
    except Exception as error:
        result["error_type"] = type(error).__name__
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")), flush=True)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
