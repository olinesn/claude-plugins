#!/usr/bin/env python3
"""An outside opinion for deep reviews and audits: a model outside Claude reads the same session record. Off unless
this machine turns it on.

Turn it on with one line, either in ~/.claude/architect-outside-reviewer (lines starting with # are ignored) or in
the ARCHITECT_OUTSIDE_REVIEWER environment variable. The line is one of:
- ollama:<model> [<server>]: an open-weight model served by Ollama, by default on this machine
  (http://127.0.0.1:11434, or $OLLAMA_HOST). This sets the model's context window to fit the prompt, which Ollama's
  own default would cut short. Example: ollama:gpt-oss:120b
- server:<url> [<model>]: any server that speaks the OpenAI chat API, such as llama.cpp's llama-server, LM Studio or
  mlx_lm.server. Its context size is set where the server starts (llama-server -c 65536). Example:
  server:http://127.0.0.1:8080/v1
- any other command that reads a prompt on standard input and prints its answer: another provider's command-line
  tool. Check the tool's own documentation for the flags that make it read standard input.

A model on this machine, or on one of your own, keeps the record private. Any other turns it over: it sends the
architect's rubric and this session's digest - what the person typed and what the tools printed, not redacted - to
whoever runs that model. Turn that on only on machines and for work where that is fine.

In an audit (--mode audit), the report is a third one for the arbiter, which judges and grades it blind with the
two architects': the prompt asks for the architects' own finding ids and sections, and includes the model guide.

Usage: outside_opinion.py [--mode deep|audit] [--review ID] [--focus TEXT] [--timeout SECONDS] [--name]
Prints "off" when not turned on (exit 0); otherwise the outside reviewer's report (exit 0), or why it failed, as a
line starting "outside opinion:" (exit 1). --review, the review's id, puts a line before and after the report, by
which digest.py knows it wherever the session reads it, and says which review's reports to keep from the reviewer.
--name prints the reviewer's name (the model, or the command's name). The default time limit, 570 s, ends it before the
Bash tool's own 10-minute limit.
"""
import argparse, json, os, re, shlex, subprocess, sys, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
RUBRIC = os.path.join(HERE, "..", "..", "..", "agents", "architect.md")
GUIDE = os.path.join(HERE, "..", "model-guide.md")
OLLAMA = "http://127.0.0.1:11434"
OUTSIDE = """## This review
Mode: {mode}
Focus: {focus}

You are an outside reviewer, not the architect agent. You can't run commands or open files: the digest below is all
you have. Mark every finding inferred unless the digest itself shows it. {ids}

"""
DEEP_IDS = ("Number your findings R<n>.O1, R<n>.O2 and so on, where <n> is the review number the digest's header "
            "gives. Leave out \"Model and effort\".")
AUDIT_IDS = ("Number your findings as the rubric says (R<n>.C1, R<n>.S1 and so on), where <n> is the review number "
             "the digest's header gives, and write every section the rubric asks for. The model guide the rubric "
             "names follows the rubric.")


def setting():
    cmd = os.environ.get("ARCHITECT_OUTSIDE_REVIEWER", "").strip()
    path = os.path.expanduser("~/.claude/architect-outside-reviewer")
    if not cmd and os.path.exists(path):
        with open(path) as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
        cmd = lines[0] if lines else ""
    return cmd


def backend(cmd):
    """("ollama", server, model), ("server", url, model) or ("command", argv, None)."""
    words = cmd.split()
    if words and words[0].startswith("ollama:") and len(words[0]) > len("ollama:"):
        server = words[1] if len(words) > 1 else os.environ.get("OLLAMA_HOST") or OLLAMA
        if not server.startswith(("http://", "https://")):
            server = "http://" + server  # OLLAMA_HOST is often host:port
        return "ollama", server.rstrip("/"), words[0][len("ollama:"):]
    if words and words[0].startswith("server:") and len(words[0]) > len("server:"):
        return "server", words[0][len("server:"):].rstrip("/"), words[1] if len(words) > 1 else None
    return "command", shlex.split(cmd), None


def reviewer_name(cmd=None):
    """What the audit's key and grade call this reviewer: the model, or the command's name."""
    cmd = setting() if cmd is None else cmd
    if not cmd:
        return ""
    kind, where, model = backend(cmd)
    if kind == "command":
        return os.path.basename(where[0]) if where else ""
    return model or "local server"


def rubric():
    with open(RUBRIC) as f:
        text = f.read()
    if text.startswith("---"):  # drop the agent's frontmatter
        text = text.split("---", 2)[2]
    return text.strip()


def guide():
    with open(GUIDE) as f:
        return "## The model guide\n\n" + f.read().strip()


ROOM = 32768  # for the answer and, before it, a thinking model's reasoning, which can run to tens of thousands


def context_for(prompt):
    """A context window that holds the prompt, the model's reasoning and its answer: about 3 characters a token for a
    digest's mix of prose, code and paths, plus ROOM, rounded up to 8k steps. A digest aims at 150,000 characters,
    near 90k tokens here, but a long session's stays over it (requests, reviews and the latest summary are kept
    whole, and each other step keeps 200 characters): the third real audit's fork digested to about 280,000, near
    125k tokens, still inside the 262k context of the model the README suggests."""
    need = len(prompt) // 3 + ROOM
    return -(-need // 8192) * 8192


def without_thinking(text, cut=False):
    """The answer without the reasoning that a model served this way can put before it, in <think> tags. A block that is
    never closed is reasoning to its end: the model ran out of room (cut), or stopped, while it was still thinking. In
    an answer that wasn't cut off, only one at its start is: a report can quote the tag. Some models' reasoning comes
    without the opening tag, which their server puts in the prompt: a text that was cut off before the Verdict, the
    heading every report starts with, is taken for that."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    unclosed = re.search(r"(?m)^[ \t]*<think>" if cut else r"\A<think>", text)
    text = (text[:unclosed.start()] if unclosed else text).strip()
    return "" if cut and not re.search(r"(?m)^[ \t]*[#*]+[ \t]*Verdict\b", text) else text


def post(url, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def ask_server(kind, where, model, prompt, timeout):
    """The report from a local model server, or raise RuntimeError with what went wrong."""
    messages = [{"role": "user", "content": prompt}]
    try:
        if kind == "ollama":
            # Ollama's default context is 4k to 256k, by the machine's memory, and it cuts a longer prompt's middle
            # with only a line in its own log: set the context to fit, and ask it to refuse what still doesn't
            r = post(where + "/api/chat", {"model": model, "messages": messages, "stream": False,
                                           "options": {"num_ctx": context_for(prompt)},
                                           "truncate": False, "shift": False}, timeout)
            text = (r.get("message") or {}).get("content")
            cut = r.get("done_reason") == "length"
        else:
            body = {"messages": messages}
            if model:
                body["model"] = model
            r = post(where + "/chat/completions", body, timeout)
            choice = (r.get("choices") or [{}])[0]
            text, cut = (choice.get("message") or {}).get("content"), choice.get("finish_reason") == "length"
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"the server at {where} said {e.code}: " + e.read().decode("utf-8", "replace")[-300:]) from None
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        if "timed out" in str(reason).lower():
            raise RuntimeError(f"no answer within {timeout} s") from None
        raise RuntimeError(f"can't reach the server at {where} ({reason}); is it running?") from None
    except ValueError:
        raise RuntimeError(f"the server at {where} didn't answer in JSON") from None
    text = without_thinking(text, cut)
    if cut and not text:
        raise RuntimeError("the model ran out of room before it answered (its reasoning filled the context); "
                           "give it a larger context or a lower thinking level")
    if not text:
        raise RuntimeError(f"the server at {where} gave an empty answer")
    if cut:
        text += "\n\n(the outside opinion's answer was cut off here: the model reached its context limit)"
    return text


def run_command(argv, prompt, timeout):
    try:
        r = subprocess.run(argv, input=prompt, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError(f"command not found: {argv[0]}") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"no answer within {timeout} s") from None
    if r.returncode or not r.stdout.strip():
        raise RuntimeError(f"the command failed (exit {r.returncode}): " + (r.stderr.strip()[-300:] or "no output"))
    return r.stdout.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="deep", choices=("deep", "audit"))
    ap.add_argument("--focus", default="general review")
    ap.add_argument("--review", help="the review's id, as the reviewers' briefs give it")
    ap.add_argument("--timeout", type=int, default=570)
    ap.add_argument("--name", action="store_true", help="print the outside reviewer's name, and stop")
    a = ap.parse_args()
    cmd = setting()
    if a.name:
        print(reviewer_name(cmd) or "off")
        return 0
    if not cmd:
        print("off")
        return 0
    # part of its review, also when it starts after the reviewers reported: it gets that review's number, not the next,
    # and doesn't see their reports
    review = ["--review", a.review] if a.review else []
    d = subprocess.run([sys.executable, os.path.join(HERE, "digest.py"), "--outside", *review], capture_output=True,
                       text=True)
    if d.returncode:
        print("outside opinion: the digest failed: " + d.stderr.strip()[-300:])
        return 1
    ids = AUDIT_IDS if a.mode == "audit" else DEEP_IDS
    prompt = rubric() + "\n\n" + (guide() + "\n\n" if a.mode == "audit" else "") + \
        OUTSIDE.format(mode=a.mode, focus=a.focus, ids=ids) + d.stdout
    kind, where, model = backend(cmd)
    try:
        report = run_command(where, prompt, a.timeout) if kind == "command" else \
            ask_server(kind, where, model, prompt, a.timeout)
    except RuntimeError as e:
        print(f"outside opinion: {e}")
        return 1
    if a.review:
        report = (f"[outside opinion for review {a.review}]\n{report}\n"
                  f"[end of the outside opinion for review {a.review}]")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
