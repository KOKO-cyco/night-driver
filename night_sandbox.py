"""Local stdio MCP tool. The model never gets an unrestricted shell."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


def command(work, script):
    work = Path(work).resolve(strict=True)
    home = Path.home()
    args = ["bwrap", "--die-with-parent", "--unshare-all", "--cap-drop", "ALL",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for folder in ("/usr", "/bin", "/lib", "/lib64", "/etc/alternatives",
                   "/etc/fonts", "/etc/ld.so.cache", "/etc/localtime", "/etc/ssl/certs"):
        args.extend(["--ro-bind-try", folder, folder])
    # Toolchains use absolute paths in their manifests and virtual environments.
    for part in ("environment.json", "python", "toolchains"):
        path = str(home / ".cache/mino" / part)
        args.extend(["--ro-bind-try", path, path])
    python = home / ".local/bin/python3"
    if python.is_file():
        args.extend(["--ro-bind", str(python.resolve()), str(python)])
    path = "/usr/local/bin:/usr/bin:/bin"
    node = shutil.which("node")
    if node and Path(node).resolve().is_relative_to(home / ".nvm/versions/node"):
        args.extend(["--ro-bind", str(Path(node).resolve().parent.parent), "/opt/node"])
        path = "/opt/node/bin:" + path
    args.extend(["--dir", str(home), "--setenv", "HOME", str(home),
                 "--setenv", "PATH", path, "--setenv", "LANG", "C.UTF-8",
                 "--setenv", "XDG_CACHE_HOME", "/tmp/cache", "--setenv", "TMPDIR", "/tmp",
                 "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--setenv", "SDL_VIDEODRIVER", "dummy",
                 "--bind", str(work), "/workspace", "--chdir", "/workspace",
                 "/usr/bin/prlimit", "--core=0", "--fsize=268435456", "--nofile=1024",
                 "--", "/bin/bash", "-o", "pipefail", "-c", script])
    return args


def run(work, receipt, script, seconds):
    if not isinstance(script, str) or not script.strip() or len(script) > 16384:
        raise ValueError("需要 1-16384 字符的命令")
    start = time.time()
    with tempfile.TemporaryFile() as log:
        try:
            rc = subprocess.run(command(work, script), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, timeout=max(1, min(600, int(seconds)))).returncode
        except subprocess.TimeoutExpired:
            rc = 124
        log.seek(max(0, log.tell() - 16000))
        text = log.read().decode(errors="replace")
    with receipt.open("a") as f:
        print(json.dumps(dict(command=script, started=start, at=time.time(), rc=rc,
                              tail=text[-2000:]), ensure_ascii=False), file=f)
    return {"isError": rc != 0, "content": [{"type": "text", "text": f"exit={rc}\n{text}"}]}


TOOL = dict(name="bash", description="Run Bash in an offline disposable Linux sandbox at the project root. "
            "Relative paths only. Files in /workspace persist. Use Read for generated screenshots.",
            inputSchema={"type": "object", "required": ["command"], "properties": {
                "command": {"type": "string"}, "timeout": {"type": "integer", "maximum": 600}}})


def serve(work, receipt):
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        response = dict(jsonrpc="2.0", id=request["id"])
        method = request.get("method")
        params = request.get("params", {})
        if method == "initialize":
            response["result"] = dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                                      serverInfo={"name": "night", "version": "1.0"})
        elif method == "tools/list":
            response["result"] = {"tools": [TOOL]}
        elif method == "tools/call" and params.get("name") == "bash":
            args = params.get("arguments", {})
            try:
                response["result"] = run(work, receipt, args.get("command"), args.get("timeout", 180))
            except (OSError, TypeError, ValueError) as exc:
                response["error"] = {"code": -32602, "message": str(exc)}
        elif method == "ping":
            response["result"] = {}
        else:
            response["error"] = {"code": -32601, "message": "Unknown method"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]))
