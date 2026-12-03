"""Replay stored chat replies through output_guard, as if they streamed. Read-only.

    python replay_output_guard.py "<data folder>/app/data.json" [--show]

Prints how many replies the guard would stop, why, and how much output that would have saved.
--show also prints the text around each cut, so false positives can be checked by eye.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src-tauri", "resources", "atlas"))

import output_guard  # noqa: E402

PIECE = 24  # characters per fake stream chunk


def replay(messages_before, text, kind):
    guard = output_guard.Guard(messages_before)
    for start in range(0, len(text), PIECE):
        if guard.feed(kind, text[start:start + PIECE]):
            return guard, start + PIECE
    return guard, len(text)


def main(path, show):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    bots = {bot["id"]: bot for bot in data.get("bots", [])}
    total = total_chars = saved = 0
    stopped = []
    for chat in data.get("chats", []):
        messages = chat.get("messages", [])
        for index, message in enumerate(messages):
            if message.get("role") != "assistant":
                continue
            for field, kind in (("content", "content"), ("reasoningSummary", "reasoning")):
                text = message.get(field)
                if not isinstance(text, str) or not text:
                    continue
                total += 1
                total_chars += len(text)
                guard, seen = replay(messages[:index], text, kind)
                if guard.reason:
                    saved += len(text) - min(seen, len(text))
                    model = message.get("model") or bots.get(chat.get("botId"), {}).get("model")
                    stopped.append((guard.reason, str(model), field, len(text), seen,
                                    chat.get("title", "")[:40], index, text[max(0, seen - 260):seen]))
    reasons = {}
    for row in stopped:
        reasons[row[0]] = reasons.get(row[0], 0) + 1
    print(f"replies checked: {total} ({total_chars:,} characters)")
    print(f"stopped: {len(stopped)} {reasons}; output not generated: {saved:,} characters")
    for reason, model, field, size, seen, title, index, around in stopped:
        print(f"- {reason:7} {model[:24]:24} {field:16} stopped at {seen:,} of {size:,} | {title} #{index}")
        if show:
            print("    ..." + around.replace("\n", "\\n"))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1], "--show" in sys.argv)
