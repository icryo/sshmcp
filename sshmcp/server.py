#!/usr/bin/env python3
"""Stateful SSH MCP server - persistent shell sessions over SSH."""

import asyncio
import json
import logging
import os
import re
import time
import uuid

import paramiko

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

logger = logging.getLogger("sshmcp")
logging.basicConfig(level=logging.INFO, format="%(name)s - %(levelname)s - %(message)s")

# ---------------------------------------------------------------------------
# Session management
# ---------------------------------------------------------------------------

_sessions: dict[str, "SSHSession"] = {}
_active_session_id: str | None = None


class SSHSession:
    """A persistent, stateful SSH shell session using paramiko + tmux."""

    START_MARKER = "___SSH_CMD_START___"
    END_MARKER = "___SSH_CMD_END___"
    EXIT_MARKER = "___SSH_EXIT___"

    def __init__(
        self,
        session_id: str,
        host: str,
        username: str,
        password: str | None = None,
        key_path: str | None = None,
        port: int = 22,
    ):
        self.session_id = session_id
        self.host = host
        self.username = username
        self.port = port
        self.tmux_name = f"ssh_{session_id[:8]}"
        self.last_activity = time.time()
        self.command_count = 0

        # Connect
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        connect_kwargs: dict = {
            "hostname": host,
            "port": port,
            "username": username,
            "timeout": 15,
        }
        if key_path:
            connect_kwargs["key_filename"] = os.path.expanduser(key_path)
        elif password:
            connect_kwargs["password"] = password
        else:
            # Try default SSH agent / keys
            connect_kwargs["allow_agent"] = True
            connect_kwargs["look_for_keys"] = True

        self.client.connect(**connect_kwargs)
        self.client.get_transport().set_keepalive(30)
        self._setup_tmux()

    def _exec(self, cmd: str, timeout: int = 10) -> str:
        """Run a one-shot command and return stdout."""
        transport = self.client.get_transport()
        if not transport or not transport.is_active():
            raise ConnectionError(f"SSH connection to {self.host} is dead")
        _, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        return stdout.read().decode(errors="replace").strip()

    def _setup_tmux(self):
        """Create a tmux session on the remote host."""
        # Check tmux is available
        check = self._exec("which tmux 2>/dev/null")
        if not check:
            raise RuntimeError(
                f"tmux not found on {self.host}. Install it: apt install tmux"
            )
        # Kill existing session with same name (if reconnecting)
        self._exec(f"tmux kill-session -t {self.tmux_name} 2>/dev/null; true")
        self._exec(f"tmux new-session -d -s {self.tmux_name}")
        verify = self._exec(f"tmux has-session -t {self.tmux_name} 2>&1")
        if verify and "can't find session" in verify.lower():
            raise RuntimeError(f"Failed to create tmux session {self.tmux_name}")

    def execute(self, command: str, max_lines: int = 100, timeout: int = 60) -> dict:
        """Execute a command in the persistent tmux session."""
        self.last_activity = time.time()
        self.command_count += 1
        cmd_id = str(self.command_count)
        start_marker = f"{self.START_MARKER}_{cmd_id}"
        end_marker = f"{self.END_MARKER}_{cmd_id}"
        exit_marker = f"{self.EXIT_MARKER}_{cmd_id}"

        is_background = command.strip().endswith("&")
        escaped_cmd = command.replace("'", "'\\''")

        if is_background:
            wrapped = f"echo {start_marker}; {escaped_cmd}"
            self._exec(f"tmux send-keys -t {self.tmux_name} '{wrapped}' C-m")
            return {
                "command": command,
                "output": f"[Background process started: {command}]",
                "background": True,
                "truncated": False,
                "session_id": self.session_id,
            }

        wrapped = f"echo {start_marker}; {escaped_cmd}; echo {exit_marker}_$?; echo {end_marker}"
        self._exec(f"tmux send-keys -t {self.tmux_name} '{wrapped}' C-m")

        # Poll for completion
        start_time = time.time()
        poll_interval = 0.1
        output = ""

        while (time.time() - start_time) < timeout:
            time.sleep(poll_interval)
            raw = self._exec(
                f"tmux capture-pane -t {self.tmux_name} -p -S -{max_lines * 3}",
                timeout=5,
            )
            output = raw.strip()
            if end_marker in output:
                break
            poll_interval = min(poll_interval * 1.5, 0.5)

        # Extract output between markers
        exit_code = None
        complete = False

        if start_marker in output and end_marker in output:
            start_idx = output.rfind(start_marker) + len(start_marker)
            end_idx = output.rfind(end_marker)
            if end_idx > start_idx:
                extracted = output[start_idx:end_idx].strip()
                complete = True
                exit_match = re.search(rf"{re.escape(exit_marker)}_(\d+)", extracted)
                if exit_match:
                    exit_code = int(exit_match.group(1))
                    extracted = re.sub(
                        rf"\n?{re.escape(exit_marker)}_\d+\n?", "", extracted
                    ).strip()
                output = extracted
            else:
                output = output[start_idx:].strip()
        elif start_marker in output:
            start_idx = output.rfind(start_marker) + len(start_marker)
            output = output[start_idx:].strip()
        # else: no markers found, return raw

        if not output:
            return {
                "command": command,
                "output": "",
                "truncated": False,
                "lines_returned": 0,
                "complete": complete,
                "exit_code": exit_code,
                "session_id": self.session_id,
            }

        # Truncation
        lines = output.split("\n")
        total = len(lines)
        truncated = total > max_lines
        skipped = 0

        if truncated:
            head = min(20, max_lines // 3)
            tail = max_lines - head - 1
            skipped = total - max_lines
            lines = lines[:head] + [f"... [{skipped} lines truncated] ..."] + lines[-tail:]

        return {
            "command": command,
            "output": "\n".join(lines),
            "truncated": truncated,
            "lines_returned": len(lines),
            "skipped": skipped,
            "complete": complete,
            "exit_code": exit_code,
            "session_id": self.session_id,
        }

    def read_output(self, last_n: int = 50) -> dict:
        """Read last N lines from the pane without executing."""
        self.last_activity = time.time()
        raw = self._exec(f"tmux capture-pane -t {self.tmux_name} -p -S -{last_n}")
        output = raw.strip() if raw else ""
        lines = output.split("\n") if output else []
        return {"output": "\n".join(lines), "lines_returned": len(lines)}

    def close(self):
        """Kill tmux session and close SSH connection."""
        try:
            self._exec(f"tmux kill-session -t {self.tmux_name}")
        except Exception:
            pass
        try:
            self.client.close()
        except Exception:
            pass

    def is_stale(self, timeout_minutes: int = 30) -> bool:
        return (time.time() - self.last_activity) > (timeout_minutes * 60)


def _cleanup_stale():
    global _active_session_id
    stale = [sid for sid, s in _sessions.items() if s.is_stale()]
    for sid in stale:
        try:
            _sessions[sid].close()
        except Exception:
            pass
        del _sessions[sid]
        if _active_session_id == sid:
            _active_session_id = next(iter(_sessions), None)
    return len(stale)


def _get_session(session_id: str | None = None) -> SSHSession:
    """Get a session by ID or the active session."""
    _cleanup_stale()
    sid = session_id or _active_session_id
    if not sid or sid not in _sessions:
        raise ValueError(
            "No active SSH session. Use ssh_connect to create one."
        )
    return _sessions[sid]


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

app = Server("sshmcp")


@app.list_tools()
async def list_tools():
    return [
        Tool(
            name="ssh_connect",
            description="Connect to a remote host via SSH and create a persistent shell session",
            inputSchema={
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "Hostname or IP"},
                    "username": {"type": "string", "description": "SSH username"},
                    "password": {"type": "string", "description": "SSH password (optional if using key)"},
                    "key_path": {"type": "string", "description": "Path to SSH private key (optional)"},
                    "port": {"type": "integer", "description": "SSH port (default 22)", "default": 22},
                },
                "required": ["host", "username"],
            },
        ),
        Tool(
            name="ssh_exec",
            description="Execute a command in the active SSH shell session (stateful - preserves cwd, env, etc.)",
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command to execute"},
                    "max_lines": {
                        "type": "integer",
                        "description": "Max output lines (default 100)",
                        "default": 100,
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default 60)",
                        "default": 60,
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Target session ID (optional, uses active session)",
                    },
                },
                "required": ["command"],
            },
        ),
        Tool(
            name="ssh_read_output",
            description="Read recent output from the SSH session without executing a command",
            inputSchema={
                "type": "object",
                "properties": {
                    "last_n": {
                        "type": "integer",
                        "description": "Number of lines to read (default 50)",
                        "default": 50,
                    },
                    "session_id": {"type": "string", "description": "Target session ID (optional)"},
                },
            },
        ),
        Tool(
            name="ssh_upload",
            description="Upload a local file to the remote host via SFTP",
            inputSchema={
                "type": "object",
                "properties": {
                    "local_path": {"type": "string", "description": "Local file path"},
                    "remote_path": {"type": "string", "description": "Remote destination path"},
                    "session_id": {"type": "string", "description": "Target session ID (optional)"},
                },
                "required": ["local_path", "remote_path"],
            },
        ),
        Tool(
            name="ssh_download",
            description="Download a file from the remote host via SFTP",
            inputSchema={
                "type": "object",
                "properties": {
                    "remote_path": {"type": "string", "description": "Remote file path"},
                    "local_path": {"type": "string", "description": "Local destination path"},
                    "session_id": {"type": "string", "description": "Target session ID (optional)"},
                },
                "required": ["remote_path", "local_path"],
            },
        ),
        Tool(
            name="ssh_write_file",
            description="Write content directly to a file on the remote host",
            inputSchema={
                "type": "object",
                "properties": {
                    "remote_path": {"type": "string", "description": "Remote file path"},
                    "content": {"type": "string", "description": "File content to write"},
                    "mode": {"type": "string", "description": "File permissions (e.g. '0755')", "default": "0644"},
                    "session_id": {"type": "string", "description": "Target session ID (optional)"},
                },
                "required": ["remote_path", "content"],
            },
        ),
        Tool(
            name="ssh_list_sessions",
            description="List all active SSH sessions",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="ssh_switch_session",
            description="Switch the active session to a different one",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Session ID to switch to"},
                },
                "required": ["session_id"],
            },
        ),
        Tool(
            name="ssh_close",
            description="Close an SSH session",
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "Session ID to close (optional, closes active session)",
                    },
                },
            },
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict):
    global _active_session_id

    try:
        # --- ssh_connect ---
        if name == "ssh_connect":
            session_id = str(uuid.uuid4())[:12]
            session = SSHSession(
                session_id=session_id,
                host=arguments["host"],
                username=arguments["username"],
                password=arguments.get("password"),
                key_path=arguments.get("key_path"),
                port=arguments.get("port", 22),
            )
            _sessions[session_id] = session
            _active_session_id = session_id

            result = {
                "status": "connected",
                "session_id": session_id,
                "host": arguments["host"],
                "username": arguments["username"],
                "port": arguments.get("port", 22),
                "hint": "Session is now active. Use ssh_exec to run commands.",
            }

        # --- ssh_exec ---
        elif name == "ssh_exec":
            session = _get_session(arguments.get("session_id"))
            result = session.execute(
                command=arguments["command"],
                max_lines=arguments.get("max_lines", 100),
                timeout=arguments.get("timeout", 60),
            )

        # --- ssh_read_output ---
        elif name == "ssh_read_output":
            session = _get_session(arguments.get("session_id"))
            result = session.read_output(last_n=arguments.get("last_n", 50))

        # --- ssh_upload ---
        elif name == "ssh_upload":
            session = _get_session(arguments.get("session_id"))
            sftp = session.client.open_sftp()
            try:
                sftp.put(arguments["local_path"], arguments["remote_path"])
            finally:
                sftp.close()
            result = {
                "status": "uploaded",
                "local_path": arguments["local_path"],
                "remote_path": arguments["remote_path"],
            }

        # --- ssh_download ---
        elif name == "ssh_download":
            session = _get_session(arguments.get("session_id"))
            sftp = session.client.open_sftp()
            try:
                sftp.get(arguments["remote_path"], arguments["local_path"])
            finally:
                sftp.close()
            result = {
                "status": "downloaded",
                "remote_path": arguments["remote_path"],
                "local_path": arguments["local_path"],
            }

        # --- ssh_write_file ---
        elif name == "ssh_write_file":
            session = _get_session(arguments.get("session_id"))
            content = arguments["content"]
            remote_path = arguments["remote_path"]
            mode = arguments.get("mode", "0644")

            sftp = session.client.open_sftp()
            try:
                with sftp.file(remote_path, "w") as f:
                    f.write(content)
                sftp.chmod(remote_path, int(mode, 8))
            finally:
                sftp.close()

            result = {
                "status": "written",
                "remote_path": remote_path,
                "bytes": len(content.encode()),
                "mode": mode,
            }

        # --- ssh_list_sessions ---
        elif name == "ssh_list_sessions":
            _cleanup_stale()
            sessions = []
            for sid, s in _sessions.items():
                sessions.append({
                    "session_id": sid,
                    "host": s.host,
                    "username": s.username,
                    "port": s.port,
                    "active": sid == _active_session_id,
                    "idle_seconds": int(time.time() - s.last_activity),
                })
            result = {"sessions": sessions, "count": len(sessions)}

        # --- ssh_switch_session ---
        elif name == "ssh_switch_session":
            sid = arguments["session_id"]
            if sid not in _sessions:
                raise ValueError(f"Session {sid} not found")
            _active_session_id = sid
            result = {"status": "switched", "active_session": sid}

        # --- ssh_close ---
        elif name == "ssh_close":
            sid = arguments.get("session_id") or _active_session_id
            if not sid or sid not in _sessions:
                raise ValueError("No session to close")
            _sessions[sid].close()
            del _sessions[sid]
            if _active_session_id == sid:
                _active_session_id = next(iter(_sessions), None)
            result = {
                "status": "closed",
                "session_id": sid,
                "remaining_sessions": len(_sessions),
            }

        else:
            result = {"error": f"Unknown tool: {name}"}

        return [TextContent(type="text", text=json.dumps(result, indent=2))]

    except Exception as e:
        error_result = {"error": str(e), "type": type(e).__name__}
        return [TextContent(type="text", text=json.dumps(error_result, indent=2))]


async def _main():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def run():
    asyncio.run(_main())


if __name__ == "__main__":
    run()
