import itertools
import json
import queue
import subprocess
import sys
import threading
from pathlib import Path

wrapper, project = sys.argv[1:]
ids = itertools.count(1)
inbox = queue.Queue()
child = subprocess.Popen(
    [wrapper, "app-server"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    universal_newlines=True,
    bufsize=1,
    cwd=project,
)


def read_lines():
    for line in child.stdout:
        inbox.put(json.loads(line))
    inbox.put(None)


threading.Thread(target=read_lines, daemon=True).start()


def send(method, params=None, request_id=None):
    message = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    if request_id is not None:
        message["id"] = request_id
    child.stdin.write(json.dumps(message) + "\n")
    child.stdin.flush()


def request(method, params):
    request_id = next(ids)
    send(method, params, request_id)
    try:
        while True:
            reply = inbox.get(timeout=45)
            if reply is None:
                raise RuntimeError("Codex exited during " + method)
            if reply.get("id") == request_id and "method" not in reply:
                if "error" in reply:
                    raise RuntimeError("{} failed: {}".format(method, reply["error"]))
                return reply["result"]
    except queue.Empty as error:
        raise RuntimeError("Codex timed out during " + method) from error


try:
    request(
        "initialize",
        {
            "clientInfo": {
                "name": "image-editor-pilot",
                "title": "Image Editor pilot",
                "version": "1",
            },
            "capabilities": {"experimentalApi": True},
        },
    )
    send("initialized")
    inventory = request(
        "mcpServerStatus/list", {"serverName": "image-editor", "detail": "toolsAndAuthOnly"}
    )
    editor = next(
        (server for server in inventory["data"] if server["name"] == "image-editor"), None
    )
    assert editor and not editor.get("toolsError"), inventory
    assert editor["pluginId"] == "image-editor@image-editor-local", editor["pluginId"]
    tools = set(editor["tools"])
    assert len(tools) == 23 and {"workspace_register", "export_png", "export_psd"} <= tools, tools
    assert not any(name.startswith("ai_") or name == "image_search" for name in tools), tools
    print("PILOT_CLI_TOOLS=23", flush=True)

    results = request("skills/list", {"cwds": [project]})
    skill_names = {
        item["name"].rsplit(":", 1)[-1] for entry in results["data"] for item in entry["skills"]
    }
    assert {"poster-create", "image-deliver"} <= skill_names, skill_names
    print("PILOT_CLI_SKILLS=passed", flush=True)

    thread = request(
        "thread/start", {"cwd": project, "sandbox": "workspace-write", "ephemeral": True}
    )["thread"]

    def editor_call(tool, arguments):
        result = request(
            "mcpServer/tool/call",
            {
                "threadId": thread["id"],
                "server": "image-editor",
                "tool": tool,
                "arguments": arguments,
            },
        )
        assert not result.get("isError"), result
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])

    health = editor_call("system_preflight", {})
    assert health["ok"] and health["outputs"]["workspace_mode"] == "managed", health
    denied = editor_call("workspace_register", {"root": "/"})
    assert not denied["ok"] and denied["error"]["code"] == "WORKSPACE_OUTSIDE_SCOPE", denied
    workspace = editor_call("workspace_register", {"root": "/workspace"})
    assert workspace["ok"], workspace
    project_args = {
        "workspace_id": workspace["outputs"]["workspace_id"],
        "project_path": "codex-pilot.image-work",
    }
    created = editor_call(
        "project_create", dict(project_args, name="Codex pilot", width=120, height=120)
    )
    assert created["ok"], created
    rendered = editor_call(
        "export_png",
        dict(project_args, output_path="codex-pilot.png", expected_revision=created["revision"]),
    )
    assert rendered["ok"], rendered
    assert Path(project, "codex-pilot.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    print("PILOT_CLI_TOOL_CALL=passed", flush=True)
finally:
    child.stdin.close()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
