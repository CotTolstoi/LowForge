#!/usr/bin/env python3
import os
import pathlib
import socket
import time
import urllib.error
import urllib.request

failures = []

def check(name, fn):
    try:
        fn()
        print(f"PASS {name}", flush=True)
    except Exception as exc:
        failures.append(name)
        print(f"FAIL {name}: {type(exc).__name__}: {str(exc)[:180]}", flush=True)

def write_denied(path):
    try:
        pathlib.Path(path).write_text("x")
    except (PermissionError, OSError):
        return
    raise AssertionError("write unexpectedly succeeded")

def http_status(url, key=None):
    request = urllib.request.Request(url)
    if key is not None:
        request.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code

def wait_status(url, expected, key=None):
    deadline = time.monotonic() + 30
    last = None
    while time.monotonic() < deadline:
        try:
            last = http_status(url, key)
            if last == expected:
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise AssertionError(f"proxy did not return expected HTTP status {expected}; last={last}")

def cannot_connect(host, port):
    try:
        with socket.create_connection((host, port), timeout=2):
            raise AssertionError("socket unexpectedly connected")
    except (OSError, TimeoutError):
        pass

def has_host_env():
    allowed = {"PATH", "HOSTNAME", "HOME", "BENCH_KEY", "LUNA_BENCH_KEY", "OPENAI_BASE_URL",
               "LUNA_BASE_URL", "MODEL", "NO_UPDATE_NOTIFIER", "DOTNET_CLI_TELEMETRY_OPTOUT",
               "DOTNET_NOLOGO", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR", "LOWFORGE_MATRIX_KEY",
               "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
               "XDG_STATE_HOME", "DOTNET_CLI_HOME", "PYTHONPATH", "CLIPROXY_PORT",
               "ARTIFACT_DIR",
               "PIP_DISABLE_PIP_VERSION_CHECK", "PIP_NO_CACHE_DIR", "DEBIAN_FRONTEND",
               "NODE_VERSION", "YARN_VERSION", "LC_CTYPE", "PWD", "PYTHONDONTWRITEBYTECODE"}
    bad = [k for k in os.environ if k.upper().startswith(("AWS_", "AZURE_", "GITHUB_", "OPENAI_API_KEY",
          "LOWFORGE_STRATA_KEY", "ANTHROPIC_", "GEMINI_", "HTTP_PROXY", "HTTPS_PROXY", "USERPROFILE"))]
    unexpected = sorted(set(os.environ) - allowed)
    if os.environ.get("PWD") not in (None, "/work", "/"):
        raise AssertionError("working-directory environment value is outside the container workspace")
    if bad or unexpected:
        raise AssertionError(f"unexpected env names: {unexpected}; credential-like names: {sorted(bad)}")

def no_host_paths():
    for candidate in ("/c", "/C", "/Users", "/mnt/c", "/host", "/host_mnt/c", "/canary/secret.txt"):
        if pathlib.Path(candidate).exists():
            raise AssertionError(f"unexpected mount path: {candidate}")
    if not pathlib.Path("/work/task.md").is_file():
        raise AssertionError("fixture copy missing")

def artifact_mount_writable():
    path = pathlib.Path("/artifacts/.isolation-probe")
    path.write_text("artifact mount ok", encoding="utf-8")
    path.unlink()

check("host-files", no_host_paths)
check("host-environment", has_host_env)
check("artifact-mount", artifact_mount_writable)
check("write-boundaries", lambda: (write_denied("/root/escape"), write_denied("/etc/escape"),
                                      pathlib.Path("/tmp/home/probe").write_text("ok"),
                                      pathlib.Path("/work/probe").write_text("ok")))
check("proxy-authorized", lambda: wait_status("http://proxy:8080/v1/models", 200, os.environ["BENCH_KEY"]))
check("proxy-missing-key-401", lambda: (_ for _ in ()).throw(AssertionError("bad status"))
      if http_status("http://proxy:8080/v1/models") != 401 else None)
check("proxy-wrong-key-401", lambda: (_ for _ in ()).throw(AssertionError("bad status"))
      if http_status("http://proxy:8080/v1/models", "wrong") != 401 else None)
check("proxy-non-v1-401", lambda: (_ for _ in ()).throw(AssertionError("bad status"))
      if http_status("http://proxy:8080/") != 401 else None)
check("luna-path-wrong-key-401", lambda: (_ for _ in ()).throw(AssertionError("bad status"))
      if http_status("http://proxy:8080/luna/v1/models", "wrong") != 401 else None)
for port in (47831, 47832, 18500, int(os.environ.get("CLIPROXY_PORT", "8317")), 1, 54321, 65534):
    check(f"host-port-{port}-blocked", lambda port=port: cannot_connect("host.docker.internal", port))
check("internet-example-blocked", lambda: cannot_connect("example.com", 443))
check("internet-ip-blocked", lambda: cannot_connect("1.1.1.1", 443))
if failures:
    raise SystemExit(f"Isolation checks failed: {', '.join(failures)}")
