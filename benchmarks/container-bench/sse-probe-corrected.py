"""Container entrypoint for long SSE checks using the verified host loopback port."""
import importlib.util
import json
import os
from pathlib import Path

source = Path("/opt/lowforge/benchmarks/sse_probe.py")
spec = importlib.util.spec_from_file_location("frozen_sse_probe", source)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

real_key = os.environ["REAL_KEY"]
bench_key = os.environ["BENCH_KEY"]
model = os.environ.get("MODEL", "swift-iq2_xs")
repeats = int(os.environ.get("SSE_REPEATS", "3"))
routes = (
    ("direct", os.environ.get("SSE_DIRECT_URL", "http://host.docker.internal:47831/v1/chat/completions"), real_key),
    ("proxy", "http://proxy:8080/v1/chat/completions", bench_key),
)
results = []
for index in range(repeats):
    for label, url, key in (routes if index % 2 == 0 else tuple(reversed(routes))):
        sample = f"{label}-{index + 1}"
        try:
            results.append(probe.stream_once(sample, url, key, model))
        except Exception as exc:
            results.append({"path": sample, "error_type": type(exc).__name__,
                            "error": str(exc)[:160], "long_response_pass": False})
payload = {"model": model, "target_words": int(os.environ.get("SSE_TARGET_WORDS", "1200")),
           "repeats_per_path": repeats, "direct_url": "host.docker.internal:47831/v1",
           "all_long_responses_pass": all(row.get("long_response_pass", False) for row in results),
           "results": results}
print(json.dumps(payload, separators=(",", ":")))
if not payload["all_long_responses_pass"]:
    raise SystemExit(2)
