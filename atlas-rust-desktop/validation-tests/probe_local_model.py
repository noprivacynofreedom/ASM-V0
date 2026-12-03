"""Health check for a local model server: ask questions with known answers and count broken replies.

    python probe_local_model.py [--url http://127.0.0.1:8080] [--model coder] [--rounds 4]

Not a unit test: it needs a running llama-server or llama-swap, and it makes real requests, so run it
when the model is free. It never starts, stops or reconfigures a server.

To compare two server setups (for example with and without --spec-type draft-mtp), restart the server
with one change, run this on each, and compare the scores.
"""
import argparse
import json
import sys
import urllib.request

CASES = [("What is 17 x 24? Reply with one short sentence.", "408"),
         ("Name the capital of Japan in one word.", "Tokyo"),
         ("What is 9 + 6? Reply with one short sentence.", "15")]
SETUPS = {"thinking on, temp 0.4": {"temperature": 0.4},
          "thinking on, temp 0": {"temperature": 0.0},
          "thinking off, temp 0.4": {"temperature": 0.4, "chat_template_kwargs": {"enable_thinking": False}}}
TIMEOUT = 300  # seconds for one reply


def ask(url, body):
    """One reply. A server error comes back as {"error": text}, so one bad request does not end the run.
    No reply at all also sets "stuck": the next requests would each wait just as long."""
    request = urllib.request.Request(url + "/v1/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        return {"error": f"HTTP {exc.code}: {exc.read(600).decode('utf-8', 'replace')}"}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:  # HTTP 200 but empty, non-JSON or bad encoding
        return {"error": f"bad response from server: {exc}"}
    except OSError as exc:  # timed out, or the connection dropped
        return {"error": str(exc), "stuck": True}


def server_answers(url):
    try:
        urllib.request.urlopen(url + "/v1/models", timeout=10).close()
    except urllib.error.HTTPError:
        return True  # it answered, only not for this path
    except OSError:
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--model", default="coder")
    parser.add_argument("--rounds", type=int, default=4)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not server_answers(args.url):
        print(f"No model server answers at {args.url}. Start Atlas first, then run this again.")
        return 2
    all_right = all_total = all_errors = 0
    for name, extra in SETUPS.items():
        right = total = tag_loops = errors = 0
        samples = []
        for _ in range(args.rounds):
            for question, expected in CASES:
                reply = ask(args.url, {"model": args.model, "max_tokens": 1500,
                                       "messages": [{"role": "user", "content": question}], **extra})
                total += 1
                if reply.get("stuck"):
                    print(f"The model server did not reply on {name!r}, {question!r}: {reply['error']}\n"
                          "Run stopped. Restart the model server, then run this again.")
                    print(f"TOTAL right {all_right + right}/{all_total + total}  "
                          f"server errors {all_errors + errors}")
                    return 2
                if "error" in reply:
                    errors += 1
                    print(f"  server error on {question!r}: {reply['error']}", flush=True)
                    continue
                message = reply["choices"][0]["message"]
                answer = message.get("content") or ""
                thinking = message.get("reasoning_content") or ""
                tag_loops += thinking.count("<think>") >= 3 or answer.count("</think>") >= 3
                if expected in answer:
                    right += 1
                elif len(samples) < 3:
                    samples.append(answer[:50])
        all_right, all_total, all_errors = all_right + right, all_total + total, all_errors + errors
        print(f"{name:24} right {right:2d}/{total}  server errors {errors}  think-tag loops {tag_loops}  "
              f"wrong samples {samples}", flush=True)
    print(f"TOTAL right {all_right}/{all_total}  server errors {all_errors}")
    return 0 if all_right == all_total else 1


if __name__ == "__main__":
    sys.exit(main())
