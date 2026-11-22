"""Offline check for the harness-only HTTP exception; no API keys or requests."""
import importlib.util
from pathlib import Path
from router.providers import normalize_base
from benchmarks.run_opencode import provider_config

spec = importlib.util.spec_from_file_location("bench_agent_runner", "/opt/bench/agent-runner.py")
runner = importlib.util.module_from_spec(spec); spec.loader.exec_module(runner)
internal = "http://proxy:8080/v1"
try:
    normalize_base(internal)
except ValueError:
    print("PASS default blocks non-loopback HTTP")
else:
    raise SystemExit("FAIL default HTTP behavior changed")
assert normalize_base(internal, allow_insecure_http=True) == internal
print("PASS explicit LowForge provider opt-in accepts the internal proxy URL")
try:
    provider_config("matrix/model", internal)
except ValueError:
    print("PASS OpenCode default blocks non-loopback HTTP")
else:
    raise SystemExit("FAIL OpenCode default HTTP behavior changed")
assert provider_config("matrix/model", internal, allow_insecure_http=True)["provider"]["matrix"]["options"]["baseURL"] == internal
print("PASS explicit OpenCode opt-in accepts the internal proxy URL")
for address in ("http://example.com:8080/v1", "http://proxy:8317/v1", "https://proxy:8080/v1", "http://127.0.0.1:8080/v1"):
    try:
        runner.checked_internal_proxy_url(address)
    except ValueError:
        pass
    else:
        raise SystemExit("FAIL internal proxy guard accepted an alternate address")
print("PASS harness guard rejects every address except proxy:8080/v1 over HTTP")
