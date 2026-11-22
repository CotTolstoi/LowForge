"""Compare Strata SSE streaming directly and through the isolated Caddy proxy."""
import hashlib
import json
import os
import statistics
import time
import urllib.error
import urllib.request


def stream_once(label, url, key, model):
    started = time.monotonic()
    target_words = int(os.environ.get("SSE_TARGET_WORDS", "1200"))
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": f"Write one self-contained response of about {target_words} space-separated English words about designing a public botanical garden. Use complete, varied sentences and no numbered list. Aim for at least 1,000 model-generated tokens, then stop. Do not add a recap, appendix, or continuation."}],
        "temperature": 0,
        "max_tokens": 8192,
        "reasoning_effort": "none",
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    raw_bytes = 0
    first_body = None
    first_token = None
    decoded_parts = []
    finish_reason = None
    got_done = False
    usage = None
    data_frame_arrivals = []
    text_frame_arrivals = []
    frame_time = None
    pending = b""
    try:
        response = urllib.request.urlopen(request, timeout=600)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{label}: HTTP {exc.code}") from None
    with response:
        status = response.status
        if status != 200:
            raise RuntimeError(f"{label}: HTTP {status}")
        if "text/event-stream" not in (response.headers.get("Content-Type") or ""):
            raise RuntimeError(f"{label}: response was not event-stream")
        while True:
            chunk = response.read1(65536)
            if not chunk:
                break
            if first_body is None:
                first_body = round(time.monotonic() - started, 6)
            frame_time = time.monotonic() - started
            raw_bytes += len(chunk)
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].lstrip(b" ")
                if raw == b"[DONE]":
                    got_done = True
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeError):
                    raise RuntimeError(f"{label}: invalid SSE JSON frame") from None
                data_frame_arrivals.append(frame_time)
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                text_in_frame = False
                for choice in event.get("choices") or []:
                    if choice.get("index", 0) != 0:
                        continue
                    delta = choice.get("delta") or {}
                    for field in ("content", "reasoning_content", "refusal"):
                        text = delta.get(field)
                        if isinstance(text, str) and text:
                            decoded_parts.append(text)
                            text_in_frame = True
                            if first_token is None:
                                first_token = round(time.monotonic() - started, 6)
                    if choice.get("finish_reason") is not None:
                        finish_reason = choice["finish_reason"]
                if text_in_frame:
                    text_frame_arrivals.append(frame_time)
    if pending.strip() or not got_done or finish_reason is None:
        raise RuntimeError(f"{label}: incomplete/truncated SSE (done={got_done}, finish={finish_reason is not None})")
    if first_token is None:
        raise RuntimeError(f"{label}: no decoded token delta observed")
    decoded = "".join(decoded_parts)
    text_gaps = [round(b - a, 6) for a, b in zip(text_frame_arrivals, text_frame_arrivals[1:])]
    completion_tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
    minimum_tokens = int(os.environ.get("SSE_MIN_COMPLETION_TOKENS", "1000"))
    complete_text = isinstance(completion_tokens, int) and completion_tokens >= minimum_tokens
    stream_seconds = round(time.monotonic() - started, 6)
    return {
        "path": label,
        "http_status": status,
        "first_body_seconds": first_body,
        "time_to_first_token_seconds": first_token,
        "stream_seconds": stream_seconds,
        "sse_raw_bytes": raw_bytes,
        "decoded_text_bytes": len(decoded.encode("utf-8")),
        "text_delta_frames": len(text_frame_arrivals),
        "text_frame_gap_median_seconds": round(statistics.median(text_gaps), 6) if text_gaps else None,
        "text_frame_gap_p95_seconds": round(sorted(text_gaps)[min(len(text_gaps)-1, int(0.95 * len(text_gaps)))], 6) if text_gaps else None,
        "text_frame_gap_max_seconds": max(text_gaps) if text_gaps else None,
        "usage_completion_tokens": completion_tokens,
        "minimum_token_threshold": minimum_tokens,
        "long_response_pass": complete_text and finish_reason == "stop",
        "stream_done": got_done,
        "finish_reason": finish_reason,
        "decoded_text_sha256": hashlib.sha256(decoded.encode("utf-8")).hexdigest(),
    }


def main():
    real_key = os.environ["REAL_KEY"]
    bench_key = os.environ["BENCH_KEY"]
    model = os.environ.get("MODEL", "swift-iq2_xs")
    repeats = int(os.environ.get("SSE_REPEATS", "3"))
    routes = (
        ("direct", "http://host.docker.internal:47832/v1/chat/completions", real_key),
        ("proxy", "http://proxy:8080/v1/chat/completions", bench_key),
    )
    results = []
    any_failed = False
    for index in range(repeats):
        order = routes if index % 2 == 0 else tuple(reversed(routes))
        for label, url, key in order:
            sample_label = f"{label}-{index + 1}"
            try:
                result = stream_once(sample_label, url, key, model)
            except Exception as exc:
                result = {"path": sample_label, "error_type": type(exc).__name__,
                          "error": str(exc)[:160], "long_response_pass": False}
            results.append(result)
            any_failed = any_failed or not result["long_response_pass"]
    print(json.dumps({"model": model, "target_words": int(os.environ.get("SSE_TARGET_WORDS", "1200")),
                      "repeats_per_path": repeats, "all_long_responses_pass": not any_failed,
                      "results": results}, separators=(",", ":")))
    if any_failed:
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"error": str(exc)[:200]}, separators=(",", ":")))
        raise SystemExit(1)
