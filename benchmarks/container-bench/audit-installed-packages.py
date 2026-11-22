"""Offline provenance and installed-content hashes for the benchmark image."""
import hashlib
import importlib.metadata
import json
from pathlib import Path

ROOT = Path("/usr/local/lib/node_modules")

def digest_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def tree_hash(root):
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            rel = path.relative_to(root).as_posix()
            h.update(rel.encode()); h.update(b"\0"); h.update(bytes.fromhex(digest_file(path)))
    return h.hexdigest()

result = {"npm": [], "python": []}
for name in ("@earendil-works/pi-coding-agent", "@opencode/cli", "@openai/codex"):
    root = ROOT / name
    manifest_path = root / "package.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    result["npm"].append({"name": data.get("name"), "version": data.get("version"),
        "author": data.get("author"), "repository": data.get("repository"),
        "package_json_sha256": digest_file(manifest_path), "installed_tree_sha256": tree_hash(root)})

dist = importlib.metadata.distribution("aider-chat")
h = hashlib.sha256()
for item in sorted(dist.files or (), key=str):
    path = Path(dist.locate_file(item))
    if path.is_file():
        h.update(str(item).encode()); h.update(b"\0"); h.update(bytes.fromhex(digest_file(path)))
record_path = Path(dist._path) / "RECORD"
result["python"].append({"name": dist.metadata["Name"], "version": dist.version,
    "home_page": dist.metadata.get("Home-page"), "project_urls": dist.metadata.get_all("Project-URL"),
    "record_sha256": digest_file(record_path), "installed_distribution_tree_sha256": h.hexdigest()})
print(json.dumps(result, sort_keys=True, separators=(",", ":")))
