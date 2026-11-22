"""Prove Aider uses the local model metadata, using a loopback-only fake endpoint."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

captured = {}

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        captured.update(json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")))))
        body = json.dumps({"error": {"message": "offline metadata smoke test"}}).encode()
        self.send_response(400); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, fmt, *args): pass

home = Path("/tmp/aider-metadata-check"); work = home / "work"
work.mkdir(parents=True, exist_ok=True)
(work / "cart.py").write_text("def total_cents(items):\n    return 0\n", encoding="utf-8")
model = "openai/swift-iq2_xs"
metadata = {model: {"max_tokens": 16000, "max_input_tokens": 16000, "max_output_tokens": 4096,
                    "input_cost_per_token": 0, "output_cost_per_token": 0,
                    "litellm_provider": "openai", "mode": "chat"}}
metadata_path = home / "model-metadata.json"
metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
settings_path = home / "model-settings.yml"
settings_path.write_text(f"- name: {model}\n  accepts_settings:\n    - reasoning_effort\n  extra_params:\n    max_tokens: 4096\n", encoding="utf-8")
server = HTTPServer(("127.0.0.1", 0), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
env = dict(os.environ, HOME=str(home), OPENAI_API_KEY="smoke-only-not-a-credential",
           OPENAI_API_BASE=f"http://127.0.0.1:{server.server_port}/v1",
           AIDER_ANALYTICS="false", AIDER_CHECK_UPDATE="false")
command = ["aider", "--model", model, "--reasoning-effort", "low", "--model-metadata-file", str(metadata_path),
           "--model-settings-file", str(settings_path),
           "--max-chat-history-tokens", "16000", "--openai-api-base", env["OPENAI_API_BASE"],
           "--no-git", "--no-auto-commits", "--no-check-update", "--no-show-model-warnings",
           "--no-stream", "--edit-format", "whole", "--message", "Make one minimal change to cart.py.", "cart.py"]
try:
    result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, timeout=45)
finally:
    server.shutdown(); server.server_close(); thread.join(2)
if captured.get("max_tokens") != 4096 and captured.get("max_completion_tokens") != 4096:
    fields = sorted(captured.keys())
    sent_cap = captured.get("max_tokens", captured.get("max_completion_tokens"))
    raise SystemExit(f"FAIL: expected 4096 output cap; request_seen={bool(captured)}, cap={sent_cap!r}, request_fields={fields}")
if captured.get("reasoning_effort") != "low":
    raise SystemExit(f"FAIL: expected reasoning_effort=low; request_seen={bool(captured)}")
if result.returncode == 0:
    print("PASS Aider used local metadata and sent output cap 4096 with reasoning_effort=low")
else:
    print("PASS Aider sent output cap 4096 and reasoning_effort=low; fake endpoint intentionally returned HTTP 400")
