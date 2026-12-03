"""Start the HexStrike AI server for the Atlas CTF dashboard.

    python atlas-rust-desktop/tools/hexstrike/hexstrike_serve.py --docker   (all tools, Kali)
    python atlas-rust-desktop/tools/hexstrike/hexstrike_serve.py            (this PC's tools only)

HexStrike is a separate third-party clone (`hexstrike-ai/`). Atlas does not edit it; this
launcher listens on this PC only, refuses web pages, and repairs what the dashboard needs.
With --docker, commands run inside a Kali container that sees none of your files. Without it,
they run with your own user rights and there is no sandbox.
"""
import argparse
import functools
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil


def main_checkout(folder):
    """The main repository folder, when `folder` is the top of a linked git worktree. Else None.
    A worktree's `.git` is a file: "gitdir: <main>/.git/worktrees/<name>"."""
    try:
        text = (folder / ".git").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):  # no .git here, or .git is a folder
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:"):].strip())
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        return None
    return gitdir.parent.parent.parent


def find_checkout(script=None):
    override = os.environ.get("HEXSTRIKE_DIR")
    if override:
        return Path(override)
    parents = list(Path(script or __file__).resolve().parents)
    # hexstrike-ai is a separate clone. A build folder made as a git worktree has only an empty
    # placeholder for it, so the main repository folder is searched after the folders above us.
    for folder in parents + [m for m in map(main_checkout, parents) if m]:
        if (folder / "hexstrike-ai" / "hexstrike_server.py").is_file():
            return folder / "hexstrike-ai"
    return None


def load(checkout):
    # The server creates folders under /tmp at import time and fails if /tmp is not there.
    os.makedirs("/tmp", exist_ok=True)
    # It writes hexstrike.log to the current folder. Keep that out of the checkout.
    work = Path(tempfile.gettempdir()) / "atlas-hexstrike"
    work.mkdir(exist_ok=True)
    os.chdir(work)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(checkout))
    import hexstrike_server
    return hexstrike_server


def refuse_web_pages(server, port):
    """HexStrike has no sign-in and runs shell commands. Only a local program may call it."""
    allowed = {"127.0.0.1:%d" % port, "localhost:%d" % port}

    @server.app.before_request
    def guard():
        # Browsers add Origin to cross-site requests. A foreign Host means DNS rebinding.
        # The Atlas Rust proxy sends no Origin and a loopback Host.
        if "Origin" in server.request.headers or server.request.host.lower() not in allowed:
            return server.jsonify({"error": "Refused: only local programs may use HexStrike."}), 403


@functools.lru_cache(maxsize=1)
def path_names(_period):
    """Every file name on PATH, without its extension on Windows."""
    names = set()
    for folder in os.get_exec_path():
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        if os.name == "nt":
            entries = [os.path.splitext(entry.lower())[0] for entry in entries]
        names.update(entries)
    return names


def installed(tool):
    # shutil.which for every missing tool costs seconds on a long Windows PATH, so list PATH
    # once (kept for 5 s) and confirm only the names that are there.
    name = tool.lower() if os.name == "nt" else tool
    return name in path_names(int(time.time() // 5)) and shutil.which(tool) is not None


def fix_tool_detection(server):
    """/health runs `which <tool>` 127 times. That is slow, and Windows has no `which`."""
    run = server.execute_command

    def execute_command(command, use_cache=True):
        if command.startswith("which "):
            return {"success": installed(command[len("which "):].strip())}
        return run(command, use_cache=use_cache)

    server.execute_command = execute_command


def fix_process_control(server):
    manager = server.ProcessManager
    list_all, terminate = manager.list_active_processes, manager.terminate_process

    def list_active_processes():
        # The registry holds the Popen object, which cannot be sent as JSON (HTTP 500).
        return {pid: {key: value for key, value in info.items() if key != "process"}
                for pid, info in list_all().items()}

    def terminate_process(pid):
        # The registered process is the shell. Stop its children too, or the command keeps
        # running (always on Windows) and the Run request never returns.
        try:
            children = psutil.Process(pid).children(recursive=True)
        except psutil.NoSuchProcess:
            children = []
        stopped = terminate(pid)
        if stopped:
            for child in children:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
        return stopped

    manager.list_active_processes = staticmethod(list_active_processes)
    manager.terminate_process = staticmethod(terminate_process)


IMAGE = "atlas-hexstrike"
SOURCE_LABEL = "atlas.source"


def source_hash(here, checkout):
    """One hash over every file the Dockerfile reads: this folder and the two HexStrike files."""
    # Each file goes in under its path, because moving a file changes the image too.
    files = {p.relative_to(here).as_posix(): p for p in here.rglob("*")
             if p.is_file() and "__pycache__" not in p.relative_to(here).parts}
    for name in ("hexstrike_server.py", "hexstrike_mcp.py"):
        files["hexstrike:" + name] = checkout / name  # ":" cannot be in a Windows file name
    digest = hashlib.sha256()
    for name, path in sorted(files.items()):
        # A NUL ends the name (no file name can hold one) and the content hash has a fixed length,
        # so one set of files cannot spell out the record of another.
        digest.update(name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def image_label():
    """The source hash on the built image: "" for an image without one, None for no image."""
    found = subprocess.run(["docker", "image", "inspect", "--format",
                            '{{index .Config.Labels "%s"}}' % SOURCE_LABEL, IMAGE],
                           capture_output=True, text=True)
    return None if found.returncode else found.stdout.strip()


def build_image(checkout, here):
    """Build only when the sources changed. Without Docker's build cache a build takes a long
    time and needs the Kali mirrors, so it must not run (or block the start) without a reason."""
    wanted, have = source_hash(here, checkout), image_label()
    if have == wanted:
        print("The HexStrike image is up to date.", flush=True)
        return
    print("Building the HexStrike image. The first build downloads several GB.", flush=True)
    if subprocess.run(["docker", "build", "--build-context", "hexstrike=%s" % checkout,
                       "--label", "%s=%s" % (SOURCE_LABEL, wanted),
                       "-t", IMAGE, str(here)]).returncode:
        if have is None:
            sys.exit("The image build failed. The error is above.")
        print("WARNING: the image build failed (the error is above). Starting the older image, "
              "which does not have the latest HexStrike changes.", flush=True)


def run_in_docker(checkout, port):
    """Build the image if needed and run it, reachable from this PC only."""
    if subprocess.run(["docker", "info"], capture_output=True).returncode:
        sys.exit("Docker is not running. Start Docker Desktop, then run this again.")
    build_image(checkout, Path(__file__).resolve().parent)
    # Its own network, so no other container can reach this unauthenticated server.
    subprocess.run(["docker", "network", "create", IMAGE], capture_output=True)
    command = ["docker", "run", "--rm", "--init", "--name", IMAGE, "--network", IMAGE,
               "-p", "127.0.0.1:%d:8888" % port, "-e", "ATLAS_PUBLIC_PORT=%d" % port, IMAGE]
    print("HexStrike for Atlas: http://127.0.0.1:%d  (this PC only). Ctrl+C stops it." % port,
          flush=True)
    try:
        sys.exit(subprocess.run(command).returncode)
    except KeyboardInterrupt:
        subprocess.run(["docker", "stop", IMAGE], capture_output=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("HEXSTRIKE_PORT", 8888)))
    parser.add_argument("--dir", type=Path, default=find_checkout(), help="hexstrike-ai folder")
    parser.add_argument("--docker", action="store_true", help="run in the Kali container")
    parser.add_argument("--host", default="127.0.0.1", help=argparse.SUPPRESS)
    args = parser.parse_args()
    # Only the container may listen wider: Docker then publishes it on this PC's loopback only.
    if args.host != "127.0.0.1" and os.environ.get("ATLAS_HEXSTRIKE_CONTAINER") != "1":
        sys.exit("--host is only for the container. HexStrike has no sign-in.")
    if args.dir is None or not (args.dir / "hexstrike_server.py").is_file():
        sys.exit("hexstrike_server.py not found. Pass --dir or set HEXSTRIKE_DIR.")
    if args.docker:
        return run_in_docker(args.dir.resolve(), args.port)
    port = int(os.environ.get("ATLAS_PUBLIC_PORT", args.port))
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import atlas_jobs
    server = load(args.dir.resolve())
    refuse_web_pages(server, port)
    fix_tool_detection(server)
    fix_process_control(server)
    import hexstrike_mcp
    atlas_jobs.install(server, hexstrike_mcp, port, installed)
    # Never run hexstrike_server.py itself: it listens on 0.0.0.0, so the whole network
    # could run commands on this PC.
    print("HexStrike for Atlas: http://127.0.0.1:%d  (this PC only). Ctrl+C stops it." % port,
          flush=True)
    server.app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
