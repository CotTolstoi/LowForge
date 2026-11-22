"""Run one credential-isolated Luna tool + long-stream probe inside Docker."""
import base64
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmarks" / "container-bench"
RESULTS = ROOT / "benchmarks" / "results" / "lowforge-container-setup-20261022"
BASE_COMPOSE = BENCH / "compose.yaml"
AGENT_IMAGE = "lowforge-bench-agent:2026-10-22"
CPA_IMAGE = "docker.io/eceasy/cli-proxy-api:v8.0.35@sha256:114ea95cadc393f679016285d5f8dc0b735126a25a018307c033e8c3b1b801d2"


def random_key():
    return secrets.token_urlsafe(32)


def scan(text, secrets_to_scan):
    return any(value and value in text for value in secrets_to_scan)


def command(args, env, secrets_to_scan, timeout=900, check=True):
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout)
    combined = result.stdout + result.stderr
    if scan(combined, secrets_to_scan):
        raise RuntimeError("credential substring detected in Docker output")
    if check and result.returncode:
        safe_lines = [line.strip() for line in combined.splitlines()
                      if re.search(r"error|failed|invalid|not found|denied", line, re.I)]
        excerpt = " | ".join(safe_lines[-3:])[:500]
        raise RuntimeError("Docker command failed; " + (excerpt or "diagnostic output unavailable"))
    return combined


def make_session(auth_path, auth_dir, secrets_to_scan):
    auth = json.loads(auth_path.read_text(encoding="utf-8"))
    tokens = auth.get("tokens") or {}
    access = tokens.get("access_token", "")
    identity = tokens.get("id_token", "")
    if not access:
        raise RuntimeError("no saved Codex access session available")
    secrets_to_scan.extend(value for value in (access, identity) if value)
    pieces = access.split(".")
    expiry = None
    if len(pieces) == 3:
        payload = pieces[1] + "=" * (-len(pieces[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        expiry = claims.get("exp")
    if expiry and expiry <= time.time():
        raise RuntimeError("saved Luna access session is expired")
    session = {"access_token": access, "type": "codex"}
    if identity:
        session["id_token"] = identity
    if tokens.get("account_id"):
        session["account_id"] = tokens["account_id"]
    if expiry:
        from datetime import datetime, timezone
        session["expired"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
    (auth_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")


def main():
    run_id = (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4)).lower()
    private = Path(tempfile.mkdtemp(prefix="lowforge-luna-container-"))
    auth_dir = private / "auth"
    fixture_dir = private / "fixture"
    auth_dir.mkdir()
    fixture_dir.mkdir()
    compose_file = private / "compose.luna.yaml"
    caddy_file = private / "Caddyfile"
    secrets_to_scan = []
    phase = "initialization"
    keys = {name: random_key() for name in ("BENCH_KEY", "REAL_KEY", "LUNA_BENCH_KEY", "CLIPROXY_KEY")}
    secrets_to_scan.extend(keys.values())
    env = os.environ.copy()
    env.update(keys)
    # Caddy in this topology does not need the CLIProxyAPI client key.
    env["CLIPROXY_KEY"] = keys["BENCH_KEY"]
    env["AUDIT_KEY"] = keys["CLIPROXY_KEY"]
    env.update({
        "CLIPROXY_PORT": "8317",
        "WORK_DIR": str(fixture_dir),
    })
    try:
        phase = "temporary OAuth copy"
        make_session(Path.home() / ".codex" / "auth.json", auth_dir, secrets_to_scan)
        fixture = '''from decimal import Decimal, ROUND_HALF_UP

def unit_price(cents):
    """Return a dollar amount, rounded to cents using half-up rules."""
    return (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
'''
        (fixture_dir / "fixture.py").write_text(fixture, encoding="utf-8")
        caddy_file.write_text('''{
  auto_https off
  admin off
  log {
    output discard
  }
}
:8080 {
  @lunaPath path /luna/v1/*
  handle @lunaPath {
    @lunaAuth header Authorization "Bearer {$LUNA_BENCH_KEY}"
    handle @lunaAuth {
      uri strip_prefix /luna
      reverse_proxy luna-audit:8318 {
        header_up -Authorization
        flush_interval -1
        transport http {
          dial_timeout 5s
          response_header_timeout 10m
        }
      }
    }
    respond 401
  }
  handle {
    respond 401
  }
}
''', encoding="utf-8")
        phase = "validating isolated Caddy configuration"
        command(["docker", "run", "--rm", "--network", "none",
                 "-e", "LUNA_BENCH_KEY=" + keys["LUNA_BENCH_KEY"],
                 "--mount", "type=bind,source=" + str(caddy_file.resolve()).replace("\\", "/") + ",target=/etc/caddy/Caddyfile,readonly",
                 "--entrypoint", "caddy", "caddy:2.10.2-alpine", "validate", "--adapter", "caddyfile",
                 "--config", "/etc/caddy/Caddyfile"], env, secrets_to_scan)

        cpa_config = {
            "config-version": 8,
            "server": {"host": "0.0.0.0", "port": 8317, "max-request-body-bytes": 16777216,
                       "tls": {"enable": False}, "trusted-proxies": []},
            "access": {"api-keys": [keys["CLIPROXY_KEY"]]},
            "oauth": {"auth-dir": "/run/cliproxy-auth", "providers": {}},
            "management": {"secret-key": "", "allow-remote": False,
                            "disable-control-panel": True, "disable-auto-update-panel": True},
            "discovery": {"enabled": False},
            "routing": {"retry": {"request-retry": 0, "max-retry-interval": 0,
                                    "max-retry-credentials": 1}},
            "observability": {"logs": {"debug": False, "request-log": False, "logging-to-file": False},
                              "usage": {"usage-statistics-enabled": False}},
            "multimedia": {"disable-image-generation": "chat"},
        }
        cpa_config_path = private / "cliproxy.yaml"
        cpa_config_path.write_text(json.dumps(cpa_config), encoding="utf-8")
        def slash(path):
            return str(path.resolve()).replace("\\", "/")
        overlay = f'''services:
  proxy:
    volumes:
      - type: bind
        source: '{slash(caddy_file)}'
        target: /etc/caddy/Caddyfile
        read_only: true
    depends_on:
      luna-audit:
        condition: service_started
  cliproxy:
    image: {CPA_IMAGE}
    user: "1000:1000"
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    entrypoint: ["/CLIProxyAPI/CLIProxyAPI"]
    command: ["-config", "/run/cliproxy/config.yaml", "-local-model"]
    environment:
      HOME: /tmp/home
      TMPDIR: /tmp
      TZ: UTC
    volumes:
      - type: bind
        source: '{slash(cpa_config_path)}'
        target: /run/cliproxy/config.yaml
        read_only: true
      - type: bind
        source: '{slash(auth_dir)}'
        target: /run/cliproxy-auth
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=128m,uid=1000,gid=1000
    networks: [proxy_egress]
    mem_limit: 1g
    cpus: 1.0
    pids_limit: 128
    restart: "no"
  luna-audit:
    image: {AGENT_IMAGE}
    user: "1000:1000"
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    entrypoint: ["/opt/agent-python/bin/python", "/opt/bench/luna-audit.py"]
    environment:
      CLIPROXY_HOST: cliproxy
      CLIPROXY_PORT: "8317"
      CLIPROXY_KEY: ${{AUDIT_KEY}}
    volumes:
      - type: bind
        source: '{slash(BENCH / "luna-audit.py")}'
        target: /opt/bench/luna-audit.py
        read_only: true
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=32m,uid=1000,gid=1000
    networks: [proxy_egress]
    depends_on:
      cliproxy:
        condition: service_started
    mem_limit: 256m
    cpus: 0.5
    pids_limit: 64
    restart: "no"
  agent:
    image: {AGENT_IMAGE}
    entrypoint: ["/opt/agent-python/bin/python", "/opt/bench/luna-smoke.py"]
    environment:
      HOME: /tmp/home
      LUNA_BENCH_KEY: ${{LUNA_BENCH_KEY}}
      LUNA_BASE_URL: http://proxy:8080/luna/v1
      MODEL: gpt-6-luna
    volumes:
      - type: bind
        source: '{slash(fixture_dir)}'
        target: /work
      - type: bind
        source: '{slash(BENCH / "luna-smoke.py")}'
        target: /opt/bench/luna-smoke.py
        read_only: true
    networks: [bench_internal]
    mem_limit: 1g
    cpus: 1.0
    pids_limit: 128
'''
        compose_file.write_text(overlay, encoding="utf-8")
        compose = ["docker", "compose", "-p", "lf-luna-" + run_id,
                   "-f", str(BASE_COMPOSE), "-f", str(compose_file)]
        phase = "starting isolated CLIProxyAPI and audit containers"
        command(compose + ["up", "-d", "--no-build", "proxy", "cliproxy", "luna-audit"], env, secrets_to_scan)
        phase = "running Luna probe"
        output = command(compose + ["run", "--rm", "--no-deps", "agent"], env,
                         secrets_to_scan, timeout=700, check=False)
        (private / "agent-output.txt").write_text(output, encoding="utf-8")
        audit_output = command(compose + ["logs", "--no-color", "luna-audit"], env, secrets_to_scan)
        audit_rows = []
        for line in audit_output.splitlines():
            match = re.search(r'(\{"status".*|\{"relay_error_type".*)', line)
            if match:
                try:
                    audit_rows.append(json.loads(match.group(1)))
                except ValueError:
                    pass
        agent_line = next((line for line in reversed(output.splitlines()) if line.startswith("{")), None)
        if not agent_line:
            detail = " | ".join(line.strip() for line in output.splitlines())[-500:]
            raise RuntimeError("Luna probe emitted no structured result" + (": " + detail if detail else ""))
        probe = json.loads(agent_line)
        audit_file = RESULTS / "luna-container-audit.jsonl"
        result_file = RESULTS / "luna-container-smoke.json"
        audit_file.write_text("".join(json.dumps(row, separators=(",", ":")) + "\n" for row in audit_rows), encoding="utf-8")
        markers_absent = bool(audit_rows) and not any(row.get(k) for row in audit_rows for k in (
            "request_image_generation", "request_image_content",
            "response_image_generation", "response_image_content"))
        result = {
            "run_id": run_id,
            "model": "gpt-6-luna",
            "cliproxyapi_version": "v8.0.35",
            "cliproxyapi_image_digest": "sha256:114ea95cadc393f679016285d5f8dc0b735126a25a018307c033e8c3b1b801d2",
            "lowforge_agent_image": AGENT_IMAGE,
            "lowforge_source_tag": "v1.2.0-bench.20261022",
            "probe": probe,
            "audit_request_count": len(audit_rows),
            "audit_image_markers_absent": markers_absent,
            "audit": audit_rows,
            "temporary_cli_proxy_key_removed": True,
            "temporary_oauth_copy_removed": True,
        }
        result_file.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not markers_absent:
            raise RuntimeError("image marker audit failed")
        print(json.dumps({"status": probe.get("status"), "audit_request_count": len(audit_rows),
                          "image_markers_absent": True}, separators=(",", ":")))
        return 0 if probe.get("status") == "passed" else 1
    except Exception as error:
        # Only safe error type is printed. No request, response, OAuth, or key data.
        message = str(error)
        safe_message = (message if not scan(message, secrets_to_scan) and (
            message in {"no saved Codex access session available", "saved Luna access session is expired",
                        "image marker audit failed", "Luna probe emitted no structured result"} or
            message.startswith("Docker command failed;") or
            message.startswith("Luna probe emitted no structured result:")) else "sensitive diagnostics suppressed")
        print(json.dumps({"status": "failed", "error_type": type(error).__name__,
                          "phase": phase,
                          "detail": safe_message},
                         separators=(",", ":")))
        return 2
    finally:
        try:
            command(["docker", "compose", "-p", "lf-luna-" + run_id, "-f", str(BASE_COMPOSE),
                     "-f", str(compose_file), "down", "--volumes", "--remove-orphans"], env, secrets_to_scan)
        except Exception:
            pass
        shutil.rmtree(private, ignore_errors=True)
        for name in ("BENCH_KEY", "REAL_KEY", "LUNA_BENCH_KEY", "CLIPROXY_KEY", "AUDIT_KEY",
                     "CLIPROXY_PORT", "WORK_DIR"):
            env.pop(name, None)


if __name__ == "__main__":
    raise SystemExit(main())
