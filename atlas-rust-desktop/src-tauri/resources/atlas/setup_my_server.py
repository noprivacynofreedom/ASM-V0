"""Walk a new user through setting up their own model server for Atlas Chat.

Run it from this folder:  python setup_my_server.py
For the installed desktop app, add --desktop.

Everything stays on this PC. The script only talks to 127.0.0.1, and only writes
files into the data folder you choose. Standard library only.
"""
import json
import os
import shutil
import socket
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def ask(question, default=""):
    answer = input("%s%s: " % (question, " [%s]" % default if default else "")).strip().strip('"')
    return answer or default


def yes(question, default="n"):
    return ask(question + " (y/n)", default).lower().startswith("y")


def ask_port(question, default):
    while True:
        value = ask(question, str(default))
        if value.isdigit() and 0 < int(value) < 65536:
            return int(value)
        print("  Type a number from 1 to 65535.")


def ask_file(question, default=""):
    while True:
        value = ask(question, default)
        if os.path.isfile(value):
            return os.path.abspath(value)
        print("  No file there. Give the full path, or press Ctrl+C to stop and get the file first.")


def local_models(port):
    """Model names from a model server on this PC, or None when nothing answers."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:%d/v1/models" % port, timeout=5) as reply:
            return [str(m.get("id")) for m in json.load(reply).get("data", [])]
    except (OSError, ValueError, AttributeError, urllib.error.URLError):
        return None


def busy(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def quoted(path):
    return '"%s"' % path.replace("\\", "/")


def llama_swap_config(models):
    """llama-swap YAML for [(name, llama-server path, model file)]."""
    lines = ["models:"]
    for name, server, model in models:
        lines += ["  %s:" % json.dumps(name),
                  "    cmd: |",
                  "      %s --port ${PORT} --model %s" % (quoted(server), quoted(model))]
    return "\n".join(lines) + "\n"


def powershell_text(value):
    return "'%s'" % value.replace("'", "''")


def write(path, text, encoding="utf-8"):
    if os.path.exists(path) and not yes("  %s already exists. Replace it?" % path):
        print("  Kept the old file.")
        return False
    with open(path, "w", encoding=encoding, newline="\n") as f:
        f.write(text)
    print("  Wrote " + path)
    return True


def main():
    desktop = "--desktop" in sys.argv[1:]
    print("Atlas Chat setup. Press Ctrl+C at any time to stop.\n")
    print("Step 1 of 4: where to keep your chats and settings.")
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    if desktop:
        # The desktop app always reads this folder.
        data = os.path.abspath(os.environ.get("ATLAS_DATA_DIR") or os.path.join(base, "atlas-chat", "data", "app"))
        print("The desktop app keeps them in " + data)
    else:
        data = os.path.abspath(os.environ.get("ATLAS_DATA_DIR")
                               or ask("Data folder", os.path.join(base, "atlas-chat-data")))
    os.makedirs(data, exist_ok=True)

    print("\nStep 2 of 4: your model server. Atlas needs one on this PC.")
    port = ask_port("Port for the model server", 8080)
    found = local_models(port)
    swap_command = ""
    swap_settings = {}
    if found is not None and yes("A model server already answers on port %d (%d models). Use it?" % (port, len(found)), "y"):
        pass
    else:
        if found is not None:
            port = ask_port("Port for your new model server", port + 1)
        print("You need two programs and one model file:")
        print("  llama-swap   https://github.com/mostlygeek/llama-swap/releases")
        print("  llama.cpp    https://github.com/ggml-org/llama.cpp/releases  (llama-server.exe)")
        print("  a model      any .gguf file, for example from https://huggingface.co/models?library=gguf")
        swap = ask_file("Path to llama-swap.exe", shutil.which("llama-swap") or "")
        server = ask_file("Path to llama-server.exe", shutil.which("llama-server") or "")
        models = []
        while True:
            model = ask_file("Path to a .gguf model file")
            default = os.path.splitext(os.path.basename(model))[0].lower()
            name = ask("Short name for this model", default)
            models.append((name, server, model))
            if not yes("Add another model?"):
                break
        config = os.path.join(data, "llama-swap.yaml")
        write(config, llama_swap_config(models))
        swap_settings = {"llama_swap_exe": swap, "llama_swap_config": config}
        swap_command = "& %s --config %s --listen 127.0.0.1:%d" % (
            powershell_text(swap), powershell_text(config), port)

    print("\nStep 3 of 4: the chat app.")
    if desktop:
        app_port = 8090  # the desktop window is built for this port
        if port == app_port:
            sys.exit("Port 8090 belongs to the chat app. Run setup again with another model server port.")
        print("The desktop app uses port 8090.")
    else:
        app_port = ask_port("Port for the chat page", 8090)
        while app_port == port or busy(app_port):
            app_port = ask_port("Port %d is taken. Another port" % app_port, app_port + 1)
    settings_path = os.path.join(data, "settings.json")
    settings = {}
    try:
        with open(settings_path, encoding="utf-8-sig") as f:
            settings = json.load(f)
    except FileNotFoundError:
        pass
    except ValueError:
        sys.exit("%s is not valid JSON. Fix or delete it, then run setup again." % settings_path)
    settings.update(swap_settings, upstream_host="127.0.0.1", upstream_port=port, server_port=app_port)
    with open(settings_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
    print("  Saved " + settings_path)

    if desktop:
        print("\nStep 4 of 4: done. Close Atlas Chat if it is open, then start it again.")
        if swap_command:
            print("The app starts your model server for you.")
        else:
            print("Start your model server before you open the app.")
        return

    print("\nStep 4 of 4: start scripts.")
    # utf-8-sig: Windows PowerShell 5.1 reads a file without a BOM in the old code page.
    if swap_command:
        write(os.path.join(data, "start-model-server.ps1"), swap_command + "\n", "utf-8-sig")
    start = os.path.join(data, "start-atlas.ps1")
    write(start, "$env:ATLAS_DATA_DIR = %s\nSet-Location -LiteralPath %s\n& %s server.py\n" % (
        powershell_text(data), powershell_text(HERE), powershell_text(sys.executable)), "utf-8-sig")

    print("\nDone. To use Atlas Chat:")
    step = 1
    if swap_command:
        print("  %d. In one PowerShell window, start your model server and leave it open:" % step)
        print("     " + swap_command)
        step += 1
    print("  %d. In another PowerShell window, start the chat app:" % step)
    print("     Set-Location -LiteralPath " + powershell_text(HERE))
    print("     $env:ATLAS_DATA_DIR = " + powershell_text(data))
    print("     python server.py")
    print("  %d. Open http://127.0.0.1:%d and pick your model in the MODEL box." % (step + 1, app_port))


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped. Nothing else was changed.")
