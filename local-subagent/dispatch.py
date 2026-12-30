#!/usr/bin/env python3
"""Hand sub-tasks to the user's local models and print their answers.

Used by the local-subagent skill. Each TASK is one self-contained prompt; several
run side by side on the server's "subagent" model, which gives each to the least
busy local machine.

    python dispatch.py "Summarize this module." --file src/module.py
    python dispatch.py "Review for bugs." "List missing tests." --file a.py
    python dispatch.py --batch tasks.json     # or - for standard input
    python dispatch.py --list

A batch is a JSON array of {"prompt": ..., "name": ..., "files": [...]}; only
the prompt is required, and paths are relative to the current directory. A path
may end in :START-END to attach only those lines, with their real numbers.

The models answer with text: they have no tools and see only the prompt and the
attached files. Before anything is sent, the router's inventory must list the
model on a local server, so a prompt does not go to a cloud model.

Address: --url, OSR_URL, ~/.config/osr/url or DEFAULT_URL below.
Key: --key-file, ROUTER_API_KEY, ~/.config/osr/router-key or KEY_FILE below, never from argv.
Exit status: 0 all answered, 1 a task failed, 2 nothing was sent.
"""
import argparse
import fnmatch
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

DEFAULT_URL = "http://192.0.1.15:8000"
CONFIG = pathlib.Path.home() / ".config" / "osr"
# Where the user keeps the key; only its path is recorded here.
KEY_FILE = pathlib.Path.home() ".claude" / "skills" / "LocalAI" / "router_api.key"
SYSTEM = ("You are a sub-agent doing one task for another agent. You have no tools and cannot ask "
          "questions: work only from the task and the attached files, and say so when they do not "
          "hold the answer. Reply with the result alone, concisely, citing file and line where useful.")
# Never attached, whatever the caller says: these usually hold secrets.
SECRET_NAMES = (".env", ".env.*", "*.pem", "*.key", "credentials*", "secrets.env", "id_rsa*",
                "id_ed25519*", "router-key", "router_api*")
LINES = re.compile(r"(.+):(\d+)-(\d+)")
THINKING = re.compile(r"\A\s*<think>.*?</think>\s*", re.S)


class DispatchError(Exception):
    """A task or the router could not be used; the message says why."""


def setting(value, variable, filename):
    if value or os.environ.get(variable):
        return (value or os.environ[variable]).strip()
    try:
        return (CONFIG / filename).read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return ""


def call(url, key, body=None, timeout=30):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    data = None if body is None else json.dumps(body).encode()
    try:
        return urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=timeout)
    except urllib.error.HTTPError as exc:
        with exc:
            detail = exc.read(500).decode("utf-8", "replace")
        hint = f" (the key is missing or wrong; expected in {KEY_FILE})" if exc.code == 401 else ""
        raise DispatchError(f"HTTP {exc.code}{hint}: {detail}") from exc


def local_models(url, key):
    """(models sub-tasks may use, every local model), from the router's inventory."""
    with call(url + "/routing/inventory", key) as response:
        inventory = json.load(response)
    try:
        if not inventory["enabled"]:
            return [], []
        names = sorted({m["name"] for m in inventory["models"] if not m.get("is_embedding")})
        subagents = inventory.get("subagents") or {}
        return (subagents.get("models") or [] if subagents.get("enabled") else []), names
    except (AttributeError, KeyError, TypeError) as exc:
        raise DispatchError("the server did not return an Open Smart Router inventory") from exc


def attach(prompt, files):
    parts = [prompt]
    for name in files:
        part = LINES.fullmatch(name)
        name, first, last = (part[1], int(part[2]), int(part[3])) if part else (name, 1, None)
        path = pathlib.Path(name)
        for candidate in (path.name, path.resolve().name):
            if any(fnmatch.fnmatch(candidate.lower(), pattern) for pattern in SECRET_NAMES):
                raise DispatchError(f"{name} may hold secrets and is not sent")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise DispatchError(f"cannot attach {name}: {exc}") from exc
        lines = list(enumerate(text.splitlines(), 1))[max(first, 1) - 1:last]
        if part and not lines:
            raise DispatchError(f"{name} has no lines {first}-{last}")
        numbered = "\n".join(f"{n}\t{line}" for n, line in lines)
        parts.append(f'<file path="{name}">\n{numbered}\n</file>')
    return "\n\n".join(parts)


def read_answer(response):
    """Text and finish reason of a streamed (or, from some servers, plain) reply."""
    if "text/event-stream" not in response.headers.get("Content-Type", ""):
        choice = json.load(response)["choices"][0]
        return choice["message"].get("content") or "", choice.get("finish_reason")
    text, finish, done = [], None, False
    for raw in response:
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        line = line[5:].strip()
        if line == "[DONE]":
            done = True
            break
        event = json.loads(line)
        if event.get("error"):
            raise DispatchError(f"the model server failed: {event['error']}")
        for choice in event.get("choices") or []:
            text.append((choice.get("delta") or {}).get("content") or "")
            finish = choice.get("finish_reason") or finish
    if not done and not finish:
        raise DispatchError("the reply broke off before its end")
    return "".join(text), finish


def run(task, url, key, model, max_tokens, timeout):
    started = time.monotonic()
    result = {"name": task["name"], "answer": "", "model": "", "server": "", "error": ""}
    # Streamed, so the router's limit on the gap between bytes does not end a long answer.
    body = {"model": model, "stream": True,
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": task["content"]}]}
    if max_tokens:
        body["max_tokens"] = max_tokens
    try:
        with call(url + "/v1/chat/completions", key, body, timeout) as response:
            result["model"] = response.headers.get("X-Router-Model") or ""
            result["server"] = response.headers.get("X-Router-Server") or ""
            mode = response.headers.get("X-Router-Mode") or "unknown"
            if mode != "discovery":
                raise DispatchError(f"not answered by a discovered local server (router mode: {mode})")
            answer, finish = read_answer(response)
        result["answer"] = THINKING.sub("", answer).strip()
        if finish == "length":
            result["error"] = "the answer was cut off at the token or context limit"
        elif not result["answer"]:
            result["error"] = "the model returned no text"
    except (DispatchError, OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
        result["error"] = str(exc) or type(exc).__name__
    result["seconds"] = round(time.monotonic() - started, 1)
    return result


def load_tasks(args):
    entries = [{"prompt": prompt} for prompt in args.task]
    if args.batch:
        try:
            text = sys.stdin.read() if args.batch == "-" else pathlib.Path(args.batch).read_text(encoding="utf-8-sig")
            batch = json.loads(text)
        except (OSError, ValueError) as exc:
            raise DispatchError(f"--batch: {exc}") from exc
        if not isinstance(batch, list):
            raise DispatchError("--batch: expected a JSON array of tasks")
        entries += batch
    tasks = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or not isinstance(entry.get("prompt"), str) or not entry["prompt"].strip():
            raise DispatchError(f"task {number} has no prompt")
        files = entry.get("files") or []
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise DispatchError(f"task {number}: files must be an array of paths")
        tasks.append({"name": str(entry.get("name") or f"task {number}"),
                      "content": attach(entry["prompt"], [*args.file, *files])})
    if not tasks:
        raise DispatchError("give a TASK or --batch")
    return tasks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("task", nargs="*", help="a self-contained prompt; each runs as its own sub-task")
    parser.add_argument("--file", action="append", default=[], help="attach this text file, or FILE:START-END, to every task (repeatable)")
    parser.add_argument("--batch", help="JSON file of tasks, or - for standard input")
    parser.add_argument("--model", default="subagent", help='"subagent" (default) or a local model\'s name')
    parser.add_argument("--list", action="store_true", help="show the local models and exit")
    parser.add_argument("--json", action="store_true", help="print the results as JSON")
    parser.add_argument("--parallel", type=int, default=4, help="tasks in flight at once (default: 4)")
    parser.add_argument("--max-tokens", type=int, default=0, help="longest reply (default: the server's)")
    parser.add_argument("--timeout", type=float, default=900, help="seconds to wait for data (default: 900)")
    parser.add_argument("--url", help="router base URL, without /v1")
    parser.add_argument("--key-file", help="file holding ROUTER_API_KEY")
    args = parser.parse_args(argv)
    if args.parallel < 1 or args.max_tokens < 0 or args.timeout <= 0:
        parser.error("--parallel and --timeout must be positive, --max-tokens not negative")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")       # a Windows console may default to cp1252
    try:
        url = (setting(args.url, "OSR_URL", "url") or DEFAULT_URL).rstrip("/").removesuffix("/v1")
        if not url.startswith(("http://", "https://")):
            raise DispatchError("the server address must start with http:// or https://")
        key = (pathlib.Path(args.key_file).read_text(encoding="utf-8-sig").strip() if args.key_file
               else setting("", "ROUTER_API_KEY", "router-key") or setting("", "ROUTER_API_KEY", KEY_FILE))
        tasks = [] if args.list else load_tasks(args)
        subagents, names = local_models(url, key)
        if args.list:
            for name in names:
                print(name + ("  (subagent)" if name in subagents else ""))
            return 0
        if args.model == "subagent" and not subagents:
            raise DispatchError("the router offers no local model for sub-tasks; nothing was sent")
        if args.model != "subagent" and args.model not in names:
            raise DispatchError(f"{args.model} is not a local model (see --list); nothing was sent")
    except (DispatchError, OSError, ValueError) as exc:
        print(f"local-subagent: {exc}", file=sys.stderr)
        return 2
    with ThreadPoolExecutor(args.parallel) as pool:
        results = list(pool.map(
            lambda task: run(task, url, key, args.model, args.max_tokens, args.timeout), tasks))
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for result in results:
            print(f"## {result['name']} ({result['model'] or '?'} @ {result['server'] or '?'}, {result['seconds']} s)")
            if result["error"]:
                print(f"FAILED: {result['error']}")
            print(result["answer"] + "\n")
    return 1 if any(result["error"] for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
