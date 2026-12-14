"""Single-turn, tool-free Codex transport for explicitly selected research."""

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path, PureWindowsPath

from . import local_model
from .research_model import ResearchModel, resolve

TIMEOUT = 90
MAX_OUTPUT_BYTES = 2_000_000
_DISABLED = (
    "shell_tool unified_exec unified_exec_tty shell_snapshot sleep_tool "
    "apps memories multi_agent multi_agent_v2 in_app_browser hooks plugins "
    "browser_use computer_use code_mode_host view_image image_generation "
    "skill_mcp_dependency_install goals"
).split()
_COUNTERS = {
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
}
_PRIVATE = re.compile(
    r"(?<![\w-])(?-i:/(?:Users|home|root|tmp|private/(?:tmp|var))/)"
    r"|[a-z]:[\\/]Users[\\/]"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?:sk-|github_pat_|gh[pousr]_|xox[baprs]-)[a-z0-9_-]{16,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|Bearer\s+[a-z0-9_.-]{12,}"
    r"""|(?:llm[_-]?key|api[_-]?key|access[_-]?token|secret[_-]?key|password)"""
    r"""["']?\s*[:=]\s*(?:["'][^"'\n]+["']|[^\s"'$(){},;]+(?=\s|[,;}]|$))""",
    re.IGNORECASE,
)


def _prompt_bytes(task, evidence) -> bytes:
    if task.get("mode") != "research" or not evidence:
        raise ValueError("Codex requires research evidence")
    for row in evidence:
        if row.get("fresh") is not True:
            raise ValueError("Codex requires fresh evidence")
        # Windows paths can appear in an index even when running on POSIX.
        path = row.get("path")
        if not isinstance(path, str):
            raise ValueError("Codex requires relative source paths")
        relative = PureWindowsPath(path)
        if (
            not relative.parts
            or relative.anchor
            or ".." in relative.parts
            or path.startswith("~")
            or "://" in path
            or not path.isprintable()
        ):
            raise ValueError("Codex requires relative source paths")
    messages = local_model._research_messages(task, evidence)
    prompt = "\n\n".join(message["content"] for message in messages)
    if _PRIVATE.search(prompt) or "\x00" in prompt:
        raise ValueError("Codex input contains a private path or possible secret")
    return prompt.encode("utf-8")


def _command(executable, cwd, selection):
    args = [
        executable,
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "-C",
        cwd,
        "-m",
        selection.model,
    ]
    for setting in (
        f'model_reasoning_effort="{selection.effort}"',
        'forced_login_method="chatgpt"',
        'web_search="disabled"',
        "project_doc_max_bytes=0",
        "mcp_servers={}",
        "skills.include_instructions=false",
        "skills.bundled.enabled=false",
    ):
        args.extend(["-c", setting])
    for feature in _DISABLED:
        args.extend(["--disable", feature])
    return [*args, "--json", "-"]


def _exchange(process, prompt, deadline):
    # Drain stdout while writing stdin. Either pipe may fill before a turn starts.
    output = bytearray()
    pending = memoryview(prompt)
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdin.fileno(), False)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Codex research timed out")
            for key, _ in selector.select(remaining):
                if key.fileobj is process.stdin:
                    pending = pending[os.write(key.fd, pending) :]
                    if not pending:
                        selector.unregister(key.fileobj)
                        process.stdin.close()
                else:
                    chunk = os.read(
                        key.fd, min(65536, MAX_OUTPUT_BYTES + 1 - len(output))
                    )
                    if not chunk:
                        selector.unregister(key.fileobj)
                    output.extend(chunk)
                    if len(output) > MAX_OUTPUT_BYTES:
                        raise ValueError("Codex output exceeds limit")
    if process.wait(timeout=max(0, deadline - time.monotonic())):
        raise ValueError("Codex research failed")
    return output


def _environment(home):
    # --ignore-user-config alone doesn't isolate global instructions. Let
    # the CLI open its own login file without reading or copying credentials.
    config = home / ".codex"
    config.mkdir(parents=True, mode=0o700)
    original = os.getenv("CODEX_HOME")
    if original or os.getenv("HOME"):
        source = Path(original) if original else Path(os.environ["HOME"]) / ".codex"
        login = source.absolute() / "auth.json"
        if login.is_file():
            (config / "auth.json").symlink_to(login)
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
    return dict(env, HOME=str(home), CODEX_HOME=str(config))


def _run(selection, prompt):
    executable = shutil.which("codex")
    if os.name != "posix" or not executable:
        raise ValueError("Codex research requires Codex CLI on POSIX")
    with tempfile.TemporaryDirectory(prefix="grephopper-") as directory:
        cwd = Path(directory) / "work"
        cwd.mkdir()
        env = _environment(Path(directory) / "home")
        deadline = time.monotonic() + TIMEOUT
        with subprocess.Popen(
            _command(os.path.abspath(executable), cwd, selection),
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            try:
                return _exchange(process, prompt, deadline)
            finally:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()


def _events(output):
    final = None
    usage = None
    started = False
    for line in output.split(b"\n"):
        event = json.loads(line.decode("utf-8"))
        if usage is not None or not isinstance(event, dict):
            raise ValueError("Invalid Codex event stream")
        kind = event.get("type")
        if kind == "turn.started" and not started:
            started = True
        elif kind == "thread.started" and not started:
            continue
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                raise ValueError("Invalid Codex item")
            # CLI 0.177.4 can report disabled features as a startup diagnostic.
            # It is not a turn result. Still require a subsequent complete turn.
            if not started and kind == "item.completed" and item.get("type") == "error":
                continue
            if not started or item.get("type") not in ("agent_message", "reasoning"):
                raise ValueError("Unexpected Codex tool or item")
            if item["type"] == "agent_message":
                final = None
                if kind == "item.completed" and item.get("phase") in (
                    None,
                    "final_answer",
                ):
                    final = item.get("text")
        elif kind == "turn.completed" and started:
            usage = event.get("usage", {})
            if not isinstance(usage, dict):
                raise ValueError("Invalid Codex usage")
        elif kind == "error":
            # A reconnect can emit errors before a successful final message.
            final = None
        else:
            raise ValueError("Failed or unsupported Codex event")
    if not isinstance(final, str) or not final.strip() or usage is None:
        raise ValueError("Incomplete Codex research response")
    counters = {
        key: value
        for key, value in usage.items()
        if key in _COUNTERS and type(value) is int and value >= 0
    }
    return local_model._cited(final), counters


def complete(selection: ResearchModel, task, evidence) -> tuple[str, dict]:
    if selection.provider != "codex" or selection != resolve(selection.profile):
        raise ValueError("Expected an explicit Codex research profile")
    try:
        output = _run(selection, _prompt_bytes(task, evidence))
        return _events(output.removesuffix(b"\n"))
    except subprocess.TimeoutExpired:
        raise ValueError("Codex research timed out") from None
    except OSError:
        raise ValueError("Could not run Codex research") from None
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Invalid Codex response") from None
