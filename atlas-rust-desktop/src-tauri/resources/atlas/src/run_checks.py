"""run_command for Atlas Commander: a fixed list of test, build and install commands. No shell, ever.

The tool is "consequential" in mcp_chat.TOOL_TIERS, so the user approves every call. The list below keeps the
call to checks and installs; it is not a sandbox: a test run executes the project's own code.
pip installs only into the project's own .venv or venv, never into Atlas's or the system Python.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_SECONDS = 90
MAX_SECONDS = 110          # under the 120 s the chat loop waits for this tool
OUTPUT_CHARS = 6000        # the end of the output: that is where test failures are
MAX_COMMAND_CHARS = 300    # so the approval card shows the whole command

ALLOWED = ("python -m unittest|pytest|py_compile ...", "python -m venv .venv",
           "python -m pip install -r <requirements file> | <package names>", "node --test [files]", "npm test",
           "tsc [options]", "cargo check|test [options]")
_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?"
                      r"((==|>=|<=|~=|!=|<|>)[A-Za-z0-9.*+]+(,(==|>=|<=|~=|!=|<|>)[A-Za-z0-9.*+]+)*)?")
_PIP_FLAGS = {"-q", "--quiet", "-U", "--upgrade"}
_BATCH_UNSAFE = set('&|<>^%!"\r\n')  # cmd.exe reads these even inside an argument list (.cmd and .bat files)
_SECRET_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")


def tool_definition(schema):
    return {"name": "run_command",
            "description": "Run a test, build or install command and get the end of its output. The user must approve "
                           "each call. Only: " + "; ".join(ALLOWED) + ". No shell: no pipes, && or redirects.",
            "inputSchema": schema({
                "argv": {"type": "array", "items": {"type": "string"},
                         "description": "One word per item, e.g. [\"python\", \"-m\", \"pytest\", \"tests\"]."},
                "cwd": {"type": "string", "description": "Folder to run in. Default: the project root."},
                "timeout": {"type": "integer", "description": f"Seconds, default {DEFAULT_SECONDS}, at most {MAX_SECONDS}."},
            }, ["argv"])}


def _refuse(why):
    raise ValueError(f"{why} Nothing ran. Allowed: " + "; ".join(ALLOWED) + ".")


def _check_paths(args, root, cwd):
    """No argument (or the value after "=") may point outside the project root."""
    for arg in args:
        value = arg.split("=", 1)[-1].split("::", 1)[0]
        if value.startswith("-"):
            value = value[2:] if not value.startswith("--") else ""
        if not value or not (os.path.isabs(value) or ".." in re.split(r"[\\/]", value) or value.startswith("~")):
            continue
        full = Path(os.path.expanduser(value))
        full = (full if full.is_absolute() else cwd / full).resolve()
        if full != root and root not in full.parents:
            _refuse(f"'{arg}' points outside the project root.")


def _venv_python(root, cwd):
    for folder in dict.fromkeys((cwd, root)):
        for name in (".venv", "venv"):
            python = folder / name / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if python.is_file():
                return str(python)
    return None


def _on_path(name, root):
    """A program from PATH. A file inside the project is never taken: Windows would also search the current folder."""
    folders = [f for f in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(f) and "WindowsApps" not in f]
    found = shutil.which(name, path=os.pathsep.join(folders))
    if found and os.path.isabs(found) and root not in Path(found).resolve().parents:
        return found
    return None


def plan(argv, root, cwd):
    """The argv that will really run, or ValueError when the command is not on the list."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a and "\0" not in a for a in argv):
        _refuse('Pass argv as a list of words, e.g. {"argv": ["python", "-m", "pytest"]}.')
    if len(str(argv)) > MAX_COMMAND_CHARS:
        _refuse(f"The command is longer than {MAX_COMMAND_CHARS} characters, too long to show for approval.")
    program, rest = argv[0].lower(), argv[1:]
    if program in ("pytest", "pip"):
        program, rest = "python", ["-m", program, *rest]
    _check_paths(rest, root, cwd)
    if program in ("python", "python3", "py"):
        if len(rest) < 2 or rest[0] != "-m" or rest[1] not in ("unittest", "pytest", "py_compile", "pip", "venv"):
            _refuse("Python runs only with -m unittest, pytest, py_compile, pip install or venv.")
        module, args = rest[1], rest[2:]
        venv = _venv_python(root, cwd)
        if module == "venv" and args not in ([".venv"], ["venv"]):
            _refuse("The only venv command is: python -m venv .venv")
        if module == "pip":
            _check_pip(args)
            if not venv:
                _refuse("pip installs only into the project's own environment. Run [\"python\", \"-m\", \"venv\", "
                        "\".venv\"] first, then install.")
        python = venv if venv and module != "venv" else _on_path("python", root) or _on_path("python3", root) or sys.executable
        return [python, *rest]
    if program == "node":
        if not rest or rest[0] != "--test" or any(a.startswith("-") and not a.startswith("--test-") for a in rest[1:]):
            _refuse("Node runs only as: node --test [test files].")
    elif program == "npm":
        if rest != ["test"]:
            _refuse("npm runs only as: npm test")
    elif program == "tsc":
        if any(a.lower() in ("-b", "--build", "-w", "--watch") or a.startswith("@") for a in rest):
            _refuse("tsc does not run with --build, --watch or an @ file.")
        rest = rest if "--noEmit" in rest else [*rest, "--noEmit"]  # a type check writes no files
    elif program == "cargo":
        if not rest or rest[0] not in ("check", "test"):
            _refuse("Cargo runs only check and test.")
        if any(a.startswith(("--config", "-Z")) for a in rest):  # a config value can name any program to run
            _refuse("Cargo does not run with --config or -Z.")
    else:
        _refuse(f"'{argv[0]}' is not an allowed program.")
    local = cwd / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
    found = str(local) if program == "tsc" and local.is_file() else _on_path(program, root)
    if not found:
        raise ValueError(f"{program} is not installed on this computer (not found on PATH). Nothing ran.")
    if found.lower().endswith((".cmd", ".bat")) and any(_BATCH_UNSAFE & set(a) for a in rest):
        _refuse('These characters are not allowed here: & | < > ^ % ! "')
    return [found, *rest]


def _check_pip(args):
    if not args or args[0] != "install" or len(args) < 2:
        _refuse("pip only installs: pip install -r requirements.txt, or pip install <package>.")
    wanted = iter(args[1:])
    for arg in wanted:
        if arg in ("-r", "--requirement"):
            name = next(wanted, "")
            if not name or "://" in name:
                _refuse("-r needs a requirements file inside the project.")
        elif arg not in _PIP_FLAGS and not _PACKAGE.fullmatch(arg):
            _refuse(f"'{arg}' is not a package name (no URLs, paths or other options).")


def _kill_tree(process):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=15,
                           stdin=subprocess.DEVNULL)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    process.kill()


def run(argv, root, cwd, seconds=None):
    command = plan(argv, root, cwd)
    seconds = max(1, min(int(seconds or DEFAULT_SECONDS), MAX_SECONDS))
    # Tests must not reach the user's Atlas data or server, and need no keys.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("ATLAS_") and not any(h in k.upper() for h in _SECRET_ENV)}
    env.update(CI="1", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    started, timed_out = time.monotonic(), False
    with tempfile.TemporaryFile() as output:  # a file, not a pipe: a left-over child cannot keep the call open
        try:
            process = subprocess.Popen(command, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=output,
                                       stderr=subprocess.STDOUT, shell=False, start_new_session=os.name != "nt",
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise ValueError(f"Could not start {command[0]}: {exc}") from exc
        try:
            process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(process)
            process.wait(timeout=10)
        size = output.seek(0, os.SEEK_END)
        output.seek(max(0, size - OUTPUT_CHARS * 4))
        text = output.read().decode("utf-8", errors="replace").replace("\r\n", "\n")
    result = {"command": " ".join(argv), "program": command[0], "exit_code": process.returncode,
              "passed": process.returncode == 0 and not timed_out, "seconds": round(time.monotonic() - started, 1),
              "output": text[-OUTPUT_CHARS:], "truncated": len(text) > OUTPUT_CHARS or size > OUTPUT_CHARS * 4}
    if not result["passed"] and "No module named" in text:
        result["note"] = ("A module is missing. Run [\"python\",\"-m\",\"venv\",\".venv\"] once, then "
                          "[\"python\",\"-m\",\"pip\",\"install\",\"<module>\"], then this command again.")
    if timed_out:
        result["note"] = f"Stopped after {seconds} s. Run fewer tests, or pass a longer timeout (at most {MAX_SECONDS})."
    return result
