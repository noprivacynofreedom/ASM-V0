"""Repo map and task scope for Atlas Commander (stdlib only).

The map sorts the files of the project, or of one folder in it, into categories and lists entry points and
top-level symbols with their line numbers, in at most MAP_CHARS characters. The task scope is the list of
folders and files the current goal covers.

Both are kept in <Atlas data folder>/repo-maps/<hash of the project root>/, never inside the project.
The caller (mcp_commander) passes the files to map, so the map sees exactly what search sees.
"""
import hashlib
import json
import os
import re
import time
import uuid
from collections import Counter
from pathlib import Path

MAP_CHARS = 4000            # about 1,000 tokens
MAP_MAX_FILES = 6000
PARSE_MAX_BYTES = 2 * 1024 * 1024
MAX_FOLDER_LINES = 25
MAX_NOTES = 20
NOTE_CHARS = 300

CATEGORIES = ("code", "test", "docs", "config", "generated", "other")
_CODE = {".py", ".rs", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".hpp",
         ".cs", ".rb", ".php", ".swift", ".sh", ".ps1", ".bat", ".cmd", ".html", ".css", ".scss", ".vue", ".svelte",
         ".sql", ".lua", ".nsh", ".nsi"}
_DOCS = {".md", ".mdx", ".rst", ".txt", ".adoc"}
_CONFIG = {".json", ".jsonc", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".xml", ".plist", ".properties"}
_CONFIG_NAMES = {"dockerfile", "makefile", ".gitignore", ".gitattributes", ".editorconfig", "requirements.txt"}
_GENERATED_DIRS = {"dist", "build", "generated", "gen", "vendor", "third_party", "coverage", ".next"}
_GENERATED_NAMES = {"package-lock.json", "cargo.lock", "yarn.lock", "pnpm-lock.yaml", "poetry.lock"}
_TEST_DIRS = {"test", "tests", "__tests__", "validation-tests", "spec", "e2e"}
_ENTRY_STEMS = {"main", "index", "app", "server", "cli", "__main__", "lib"}
_JS = (r"^(?:export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|interface|type)"
       r"|(?:async\s+)?function\*?|class)\s+([A-Za-z_$][\w$]*)")
_SYMBOLS = {
    ".py": r"^(?:async[ \t]+)?(?:def|class)[ \t]+(\w+)",
    ".rs": r"^(?:pub(?:\([\w:]+\))?[ \t]+)?(?:async[ \t]+)?(?:fn|struct|enum|trait|mod)[ \t]+(\w+)",
    ".go": r"^(?:func(?:[ \t]*\([^)]*\))?|type)[ \t]+(\w+)",
    ".ps1": r"^function[ \t]+([\w-]+)",
    **{ext: _JS for ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")},
}
_SYMBOLS = {ext: re.compile(pattern, re.M) for ext, pattern in _SYMBOLS.items()}
_MAIN = re.compile(r"^(?:if __name__ == .__main__.|(?:pub )?(?:async )?fn main\(|func main\()", re.M)


def category(relative):
    parts = relative.lower().split("/")
    name, folders = parts[-1], set(parts[:-1])
    stem, ext = os.path.splitext(name)
    if name in _GENERATED_NAMES or folders & _GENERATED_DIRS or ".min." in name or ext == ".map":
        return "generated"
    if ext in _CODE and (folders & _TEST_DIRS or stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec"))):
        return "test"
    if name in _CONFIG_NAMES:
        return "config"
    if ext in _CODE:
        return "code"
    if ext in _DOCS:
        return "docs"
    if ext in _CONFIG:
        return "config"
    return "other"


def _parse(relative, data):
    """Line count, top-level symbols with line numbers, and whether the file starts a program."""
    stem, ext = os.path.splitext(relative.rsplit("/", 1)[-1].lower())
    text = data.decode("utf-8-sig", errors="replace")
    symbols, line, seen = [], 1, 0
    if ext in _SYMBOLS:
        for hit in _SYMBOLS[ext].finditer(text):
            line += text.count("\n", seen, hit.start())
            seen = hit.start()
            symbols.append([hit.group(1), line])
    return {"lines": len(text.splitlines()), "count": len(symbols), "symbols": symbols[:12],
            "entry": (stem in _ENTRY_STEMS and ext in _SYMBOLS) or bool(_MAIN.search(text))}


# ---------- State in the Atlas data folder ----------

def state_base():
    base = os.environ.get("ATLAS_DATA_DIR", "").strip()
    return Path(base or Path(__file__).resolve().parents[1]) / "repo-maps"


def _state_file(root, name):
    key = os.path.normcase(str(root)).encode("utf-8")
    return state_base() / hashlib.sha256(key).hexdigest()[:16] / name


def _load(path):
    """The saved JSON, None when there is no file. A file that cannot be read raises ValueError."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(str(exc)) from exc


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def _within(relative, folder):
    a, b = os.path.normcase(relative).replace("\\", "/"), os.path.normcase(folder).replace("\\", "/")
    return b == "." or a == b or a.startswith(b + "/")


# ---------- Task scope ----------

def scope(root):
    """{"paths": [...], "goal": str} or None. A damaged scope file allows no write (fail closed)."""
    try:
        saved = _load(_state_file(root, "scope.json"))
    except ValueError:
        return {"paths": [], "goal": "(the saved scope is damaged)"}
    return saved if saved is None else {"paths": list(saved.get("paths") or []), "goal": str(saved.get("goal") or "")}


def in_scope(relative, current):
    return current is None or any(_within(relative, folder) for folder in current["paths"])


def describe(current):
    return f"{', '.join(current['paths']) or '(nothing)'}" + (f" (goal: {current['goal']})" if current["goal"] else "")


def set_scope(root, paths, goal):
    """Set or narrow the scope. Widening is refused: only clear_task_scope (which asks the user) removes it."""
    current = scope(root)
    outside = [p for p in paths if not in_scope(p, current)]
    if outside:
        raise ValueError(f"A task scope is already set: {describe(current)}. {', '.join(outside)} would widen it, so "
                         "nothing changed. To change the scope, call clear_task_scope (the user must approve), "
                         "then set_task_scope.")
    new = {"paths": paths, "goal": " ".join(str(goal or "").split())[:200]}
    _save(_state_file(root, "scope.json"), new)
    return new


def clear_scope(root):
    previous = scope(root)
    _state_file(root, "scope.json").unlink(missing_ok=True)
    return previous


# ---------- Notes ----------

def _notes(root):
    try:
        return list(_load(_state_file(root, "notes.json")) or [])
    except ValueError:
        return []


def add_note(root, section, text):
    text = " ".join(str(text or "").split())[:NOTE_CHARS]
    if not text:
        raise ValueError('No note given. Pass {"path": "src", "note": "login is handled in auth.py"}.')
    notes = [n for n in _notes(root) if not (n.get("path") == section and n.get("note") == text)]
    notes.append({"path": section, "note": text, "at": time.strftime("%Y-%m-%d")})
    _save(_state_file(root, "notes.json"), notes[-MAX_NOTES:])
    return len(notes[-MAX_NOTES:])


# ---------- Map ----------

def _fit(lines, budget):
    """The first lines that fit in budget characters, and what was left out."""
    out, used = [], 0
    for line in lines:
        if used + len(line) + 1 > budget:
            out.append(f"  (+{len(lines) - len(out)} more)")
            break
        out.append(line)
        used += len(line) + 1
    return out


def _folder_lines(files, section):
    prefix = "" if section == "." else section + "/"
    inner = {path: path[len(prefix):].split("/")[:-1] for path in files}
    depth = max((len(parts) for parts in inner.values()), default=0)
    while True:  # group deeper folders under their parent until the list is short
        groups = {}
        for path, parts in inner.items():
            groups.setdefault(prefix + "/".join(parts[:depth]), Counter())[files[path]["cat"]] += 1
        if len(groups) <= MAX_FOLDER_LINES or depth <= 1:
            break
        depth -= 1
    ranked = sorted(groups.items(), key=lambda g: (-sum(g[1].values()), g[0]))
    return [f"- {name.rstrip('/') or '.'}/: " + ", ".join(f"{counts[c]} {c}" for c in CATEGORIES if counts[c])
            for name, counts in ranked]


def _render(root, section, files, changes, partial):
    total = Counter(info["cat"] for info in files.values())
    out = [f"MAP of {section} ({len(files)} files: " + ", ".join(f"{c} {total[c]}" for c in CATEGORIES if total[c]) + ")",
           changes]
    if partial:
        out.append("NOT COMPLETE: the project is too big or slow to map in one call. Map one folder with path.")
    current = scope(root)
    if current:
        out.append("TASK SCOPE: " + describe(current))
    notes = [n for n in _notes(root)
             if section == "." or _within(n["path"], section) or _within(section, n["path"])]
    if notes:
        out.append("NOTES from earlier work:")
        out += _fit([f"- {n['path']} ({n['at']}): {n['note']}" for n in notes[::-1]], 900)
    out.append("FOLDERS:")
    out += _fit(_folder_lines(files, section), 1200)
    code = [(path, info) for path, info in files.items() if info["cat"] == "code"]
    entries = sorted((p for p, info in code if info.get("entry")),
                     key=lambda p: (os.path.splitext(p.rsplit("/", 1)[-1])[0].lower() not in _ENTRY_STEMS, p.count("/"), p))
    if entries:
        out.append("ENTRY POINTS:")
        out += _fit([f"- {p}" for p in entries[:10]], 500)
    key = [f"- {path} ({info['lines']} lines): " + ", ".join(f"{n}:{line}" for n, line in info["symbols"][:6])
           + (f" +{info['count'] - 6} more" if info["count"] > 6 else "")
           for path, info in sorted(code, key=lambda item: (-item[1].get("count", 0), item[0])) if info.get("count")]
    if key:
        out.append("KEY FILES (symbol:line, read with start_line):")
        out += _fit(key, MAP_CHARS - sum(len(line) + 1 for line in out) - 40)
    return "\n".join(out)[:MAP_CHARS]


def build(root, section, walk, read, deadline):
    """Map text of one section. walk yields Path objects (None = out of time), read(path, limit) gives bytes.

    A file whose size and time did not change is not read again."""
    cache_file = _state_file(root, "map-" + hashlib.sha256(os.path.normcase(section).encode()).hexdigest()[:12] + ".json")
    try:
        old = (_load(cache_file) or {}).get("files") or {}
    except ValueError:
        old = {}
    files, new, changed, partial = {}, [], [], False
    for item in walk:
        if item is None or time.monotonic() > deadline or len(files) >= MAP_MAX_FILES:
            partial = True
            break
        try:
            info = item.stat()
        except OSError:
            continue
        path = str(item.relative_to(root)).replace("\\", "/")
        stamp = [info.st_size, info.st_mtime_ns]
        saved = old.get(path)
        if saved and saved.get("stamp") == stamp:
            files[path] = saved
            continue
        (changed if saved else new).append(path)
        row = {"stamp": stamp, "cat": category(path)}
        if row["cat"] == "code":
            data = read(item, PARSE_MAX_BYTES)
            if data is not None and b"\0" not in data[:4096]:
                row.update(_parse(path, data))
        files[path] = row
    removed = [] if partial else [path for path in old if path not in files]
    if not old:
        changes = "New map. It is saved and reused next time."
    elif not (new or changed or removed):
        changes = "No file changed since the last map."
    else:
        shown = ", ".join((new + changed + removed)[:8])
        changes = f"Since the last map: {len(new)} new, {len(changed)} changed, {len(removed)} removed: {shown}"[:600]
    _save(cache_file, {"section": section, "files": {**old, **files} if partial else files})
    return _render(root, section, files, changes, partial)
