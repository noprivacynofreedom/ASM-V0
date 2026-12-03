"""Public stand-in: plain memory and library snippets, no context management.

The real module is not part of the public build. Standard library only.
"""

import json
import os
import uuid

STUB = True
_props_cache = {}


def estimate_tokens(text):
    return (len(str(text or "")) + 3) // 4


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def retrieval_query(messages):
    for message in reversed(messages or []):
        if isinstance(message, dict) and message.get("role") == "user":
            return _text_of(message.get("content"))[:2000]
    return ""


def load_memory(data_dir):
    try:
        with open(os.path.join(data_dir, ".atlas", "memory.json"), encoding="utf-8") as f:
            data = json.load(f)
        return {"enabled": data.get("enabled", True) is not False,
                "items": [x for x in data.get("items", []) if isinstance(x, dict) and x.get("text")]}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"enabled": True, "items": []}


def memory_action(data_dir, payload):
    memory = load_memory(data_dir)
    action = str(payload.get("action") or "")
    text = str(payload.get("text") or "").strip()[:2000]
    items = memory["items"]
    if action == "add" and text:
        items.append({"id": uuid.uuid4().hex[:12], "text": text})
    elif action == "update" and text:
        for item in items:
            if item.get("id") == payload.get("id"):
                item["text"] = text
    elif action == "delete":
        memory["items"] = [x for x in items if x.get("id") != payload.get("id")]
    elif action == "forget" and text:
        memory["items"] = [x for x in items if text.lower() not in x["text"].lower()]
    elif action == "enable":
        memory["enabled"] = bool(payload.get("enabled"))
    else:
        raise ValueError("Unknown or empty memory action")
    os.makedirs(os.path.join(data_dir, ".atlas"), exist_ok=True)
    path = os.path.join(data_dir, ".atlas", "memory.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(memory, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)
    return memory


def memory_block(memory, query, budget):
    """Newest saved items that fit the token budget. The query is not used."""
    kept, used = [], 0
    if memory.get("enabled", True):
        for item in reversed(memory.get("items", [])):
            used += estimate_tokens(item["text"])
            if used > budget:
                break
            kept.append(item)
    if not kept:
        return "", []
    return "Saved memory:\n" + "\n".join("- " + x["text"] for x in reversed(kept)), kept


def select_hits(hits, budget):
    kept, used = [], 0
    for hit in hits:
        used += estimate_tokens(hit.get("text"))
        if kept and used > budget:
            break
        kept.append(hit)
    return kept


def knowledge_block(hits):
    if not hits:
        return ""
    return "Passages from the user's library:\n\n" + "\n\n".join(
        "[%s]\n%s" % (h.get("title", "Source"), h.get("text", "")) for h in hits)


def exact_prompt_tokens(host, port, model, messages, headers=None):
    return None


def running_models(host, port, headers=None):
    return None


def context_window(host, port, model, headers=None):
    return 0  # unknown


def compact(host, port, model, summary, messages, words, headers=None, max_chars=60000):
    raise RuntimeError("Chat compaction is not included in the public build")
