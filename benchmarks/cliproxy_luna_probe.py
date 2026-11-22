"""One short authenticated CLIProxyAPI Luna readiness request; no tokens are logged."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from benchmarks.run_luna_pair import coding_gateway_config
from benchmarks.safe_environment import environment as safe_environment
from router.providers import request


def run():
    temp_root = (ROOT / ".test-temp").resolve()
    private = temp_root / ("luna-probe-private-" + secrets.token_hex(6))
    auth_dir = private / "auth"
    auth_dir.mkdir(parents=True, exist_ok=False)
    output = ROOT / "benchmarks/results/lowforge-container-setup-20261022/luna-probe.json"
    gateway = None
    result = {"model": "gpt-6-luna", "reasoning_effort": "low", "status": "failed"}
    try:
        auth_path = Path.home() / ".codex/auth.json"
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
        tokens = auth.get("tokens") or {}
        access = tokens.get("access_token", "")
        if not access:
            result["error"] = "No saved Codex access session is available."
            return result
        parts = access.split(".")
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))) if len(parts) == 3 else {}
        expiry = claims.get("exp")
        if expiry and expiry <= time.time():
            result["error"] = "Saved Codex access session is expired."
            return result
        session = {key: tokens[key] for key in ("access_token", "id_token", "account_id") if tokens.get(key)}
        session["type"] = "codex"
        if expiry:
            session["expired"] = datetime.fromtimestamp(expiry, timezone.utc).isoformat()
        (auth_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.close()
        gateway_key = secrets.token_urlsafe(32)
        config = coding_gateway_config(port, auth_dir, gateway_key, disable_images=True)
        config_path = private / "config.yaml"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        binary = ROOT / ".test-temp/cliproxyapi-runtime/cli-proxy-api.exe"
        gateway = subprocess.Popen([str(binary), "-config", str(config_path), "-local-model"],
            cwd=private, env=safe_environment(private), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        url = f"http://127.0.0.1:{port}/v1"
        catalog = None
        for _ in range(60):
            if gateway.poll() is not None:
                result["error"] = "CLIProxyAPI exited during startup; its output was suppressed."
                return result
            try:
                catalog = request(url, "/models", gateway_key, timeout=2)
                break
            except Exception:
                time.sleep(0.25)
        if catalog is None:
            result["error"] = "CLIProxyAPI did not become ready within 15 seconds."
            return result
        model_ids = [item.get("id") for item in catalog.get("data", [])]
        result["model_advertised"] = "gpt-6-luna" in model_ids
        response = request(url, "/chat/completions", gateway_key, {
            "model": "gpt-6-luna", "reasoning_effort": "low", "max_tokens": 64,
            "stream": False, "messages": [{"role": "user", "content": "Reply with exactly READY."}],
        }, timeout=120)
        choice = (response.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(item.get("text", "") for item in content if isinstance(item, dict))
        result.update(status="passed" if str(content).strip() == "READY" and choice.get("finish_reason") == "stop" else "failed",
            server_model=response.get("model"), finish_reason=choice.get("finish_reason"),
            completion_tokens=(response.get("usage") or {}).get("completion_tokens"),
            exact_ready_response=(str(content).strip() == "READY"))
        return result
    except Exception as error:
        result["error"] = f"{type(error).__name__}; details suppressed."
        return result
    finally:
        if gateway:
            gateway.terminate()
            try:
                gateway.wait(timeout=10)
            except subprocess.TimeoutExpired:
                gateway.kill()
                gateway.wait(timeout=10)
        if private.resolve().is_relative_to(temp_root) and private.name.startswith("luna-probe-private-"):
            shutil.rmtree(private.resolve(), ignore_errors=True)
        result["temporary_credentials_removed"] = not private.exists()
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=True))
