"""Local stdio MCP tool. The model never gets an unrestricted shell."""
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import night_company as company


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


def serve(work, receipt, role="", editable=True):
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
            response["result"] = {"tools": ([TOOL] if editable else []) + (company.TOOLS if role else [])}
        elif method == "tools/call" and role and params.get("name", "").startswith("team_"):
            try:
                value = company.call(
                    receipt.parent, work, role, params["name"][5:], params.get("arguments", {})
                )
                if isinstance(value, bytes):
                    content = dict(
                        type="image",
                        mimeType="image/png" if value.startswith(b"\x89PNG") else "image/jpeg",
                        data=base64.b64encode(value).decode(),
                    )
                else:
                    content = dict(type="text", text=json.dumps(value, ensure_ascii=False))
                response["result"] = dict(content=[content])
            except (ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
                response["error"] = dict(code=-32602, message=str(exc))
        elif method == "tools/call" and editable and params.get("name") == "bash":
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
    serve(
        Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "", sys.argv[4:] != ["ro"]
    )


def probe(root, role):
    """Exercise the exact stdio transport in a disposable directory, never a submission."""
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        path = Path(tmp)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        (path / "pixel.png").write_bytes(png)
        script = "test -r pixel.png && cp pixel.png proof.png && pwd && for c in cc cmake make python3 node; do command -v $c || :; done"
        if role == "pm":
            script = "test -r pixel.png && pwd"
        queries = [
            dict(id=1, method="tools/call", params=dict(name="team_list")),
            dict(id=2, method="tools/call", params=dict(name="bash", arguments=dict(command=script))),
        ]
        receipt = root / ("probe-" + role + ".commands")
        proc = subprocess.run(
            [sys.executable, __file__, tmp, str(receipt), role, "rw"],
            input="".join(json.dumps(x) + "\n" for x in queries),
            capture_output=True,
            text=True,
            timeout=20,
        )
        try:
            members, execution = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
            if role not in json.loads(members["content"][0]["text"]) or execution["isError"]:
                raise ValueError("MCP 或沙箱未通过")
            if role != "pm" and (path / "proof.png").read_bytes() != png:
                raise ValueError("图片读写异常")
            return execution["content"][0]["text"][:500]
        except (ValueError, KeyError, OSError) as exc:
            raise RuntimeError(f"{role} 能力检查未通过，见 {receipt.name}") from exc
