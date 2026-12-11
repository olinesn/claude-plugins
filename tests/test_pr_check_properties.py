"""Property tests for pr-standards' private-name check (plugins/pr-standards/skills/write/scripts/pr_check.py).

The owner's rule: a private name is held whatever surrounds it, in any capitals or spacing. Hypothesis writes each
name in many capitals and spacings, puts it in the places a session writes text (markdown, code spans, paths, URLs,
host names, possessives, plurals, punctuation, line breaks), and compares the hook with ref_holds below, a
deliberately plain matcher of the same rule. Then it sends such text through check() in the tool calls that publish
it: gh api pulls POSTs, git commit -m and -F, gh pr comment, heredocs, files given with -F and --body-file, the
GitHub MCP tools.

Made-up names only (this repo is public): the hook reads NAMES_FILE below, never the owner's own list.

    python -m pytest -q -p no:cacheprovider tests/test_pr_check_properties.py
    HYPOTHESIS_PROFILE=explore python -m pytest -q -p no:cacheprovider tests/test_pr_check_properties.py
"""
import itertools, json, os, re, shlex, string, sys, tempfile, unicodedata

import pytest
from hypothesis import assume, example, given, strategies as st

TMP = tempfile.mkdtemp(prefix="pr-check-properties-")
NAMES_FILE = os.path.join(TMP, "made-up-names.txt")
# The hook reads $PR_STANDARDS_PRIVATE_NAMES; set before it is imported, and kept set by the fixture below
os.environ["PR_STANDARDS_PRIVATE_NAMES"] = NAMES_FILE
os.environ["PR_STANDARDS_HOME"] = os.path.join(TMP, "home")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugins", "pr-standards",
                                "skills", "write", "scripts"))
import pr_check  # noqa: E402

# Invented names, written the ways the private file allows: words split by a space, a hyphen or an underscore
NAMES = ["Zorblax rig", "Quillfeather", "host-vexil", "Murkwater bench", "Pell Tarrow", "nimbrel_03"]
with open(NAMES_FILE, "w", encoding="utf-8") as f:
    f.write("# made-up names for the property tests\n")
    f.write("".join(f"{n} => a made-up stand-in\n" for n in NAMES))


@pytest.fixture(autouse=True, scope="module")
def made_up_names_only():
    """Every test in this module reads NAMES_FILE, never the owner's list, and writes its log in TMP."""
    saved = {k: os.environ.get(k) for k in ("PR_STANDARDS_PRIVATE_NAMES", "CLAUDE_PROJECT_DIR")}
    os.environ["PR_STANDARDS_PRIVATE_NAMES"] = NAMES_FILE
    os.environ.pop("CLAUDE_PROJECT_DIR", None)  # the session's folder is the event's cwd, not this checkout
    home, pr_check.HOME = pr_check.HOME, os.path.join(TMP, "home")
    remote, pr_check.remote_template = pr_check.remote_template, lambda repo: None  # no gh calls to GitHub
    yield
    pr_check.HOME, pr_check.remote_template = home, remote
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def hook_patterns():
    found = {name: rx for rx, name, _ in pr_check.private_names()}
    assert sorted(found) == sorted(NAMES), "the hook didn't read the made-up names file"
    return found


# ---------------------------------------------------------------- the reference

def separator(c):
    """Spacing between a name's words: any whitespace, any dash, an underscore, an invisible format character
    (zero-width space, soft hyphen), and markdown's emphasis and code marks, which GitHub doesn't show."""
    return c.isspace() or c in "_*`~\u2212" or unicodedata.category(c) in ("Pd", "Cf")


def camel(before, after):
    """A small letter, then a capital: where CamelCase starts a word (MyZorblaxRig, QuillfeatherNotes)."""
    return before in string.ascii_lowercase and after in string.ascii_uppercase


def starts(text, i):
    """Whether a name may start at text[i]: at the text's start, after anything but a letter (a digit,
    punctuation, a space), or where CamelCase starts a word. After a small letter it is part of another word."""
    return i == 0 or not text[i - 1].isalpha() or camel(text[i - 1], text[i])


def ends(text, e):
    """Whether a name may end before text[e]: likewise, at the text's end, before anything but a letter, or where
    CamelCase starts the next word (ZorblaxRigLogs)."""
    return e >= len(text) or not text[e].isalpha() or camel(text[e - 1], text[e])


def ref_holds(name, text):
    """The owner's rule, plainly: drop the spacing, compare in small letters, and look for the name's words in
    order with spacing (or none) only between them, as a whole name, a plural `s` allowed."""
    words = [w.lower() for w in re.split(r"[\s_-]+", name) if w]
    cuts = set(itertools.accumulate(len(w) for w in words[:-1]))  # where spacing may go in the joined name
    target = "".join(words)
    kept = [(c.lower() if len(c.lower()) == 1 else c, k) for k, c in enumerate(text) if not separator(c)]
    letters = "".join(c for c, _ in kept)
    start = letters.find(target)
    while start >= 0:
        at = [k for _, k in kept[start:start + len(target)]]
        spaced_between_words_only = all(at[p + 1] == at[p] + 1 or p + 1 in cuts for p in range(len(at) - 1))
        i, j = at[0], at[-1] + 1
        plural = [j + 1] if text[j:j + 1] in ("s", "S") else []
        if spaced_between_words_only and starts(text, i) and any(ends(text, e) for e in [j] + plural):
            return True
        start = letters.find(target, start + 1)
    return False


# ---------------------------------------------------------------- generators

def written(word, how):
    return {"lower": word.lower(), "upper": word.upper(), "title": word[:1].upper() + word[1:].lower(),
            "as is": word}[how]


SPACINGS = [" ", "  ", "-", "_", "", "\t", "\n", "\r\n", "-\n", " - ",
            "\u00a0", "\u2009", "\u202f", "\u3000",  # no-break, thin, narrow no-break, ideographic spaces
            "\u2010", "\u2011", "\u2013", "\u2014", "\u2212", " \u2013 ",  # hyphen, no-break hyphen, en, em, minus
            "\u200b", "\u00ad",  # zero-width space, soft hyphen: invisible on GitHub
            "** ", "`-`", "* *"]  # markdown around one word: **Zorblax** rig, `zorblax`-`rig`


@st.composite
def spelled(draw, name):
    """name in some capitals and spacing, maybe a plural or possessive: `ZORBLAX–rig`, `quillfeathers`,
    `Host Vexil's`."""
    words = [w for w in re.split(r"[\s_-]+", name) if w]
    cases = st.sampled_from(["lower", "upper", "title", "as is"])
    out = written(words[0], draw(cases))
    for w in words[1:]:
        out += draw(st.sampled_from(SPACINGS)) + written(w, draw(cases))
    if draw(st.integers(0, 9)) == 0:  # any capitals at all: rAnDoM case
        flips = draw(st.lists(st.booleans(), min_size=len(out), max_size=len(out)))
        out = "".join(c.swapcase() if f else c for c, f in zip(out, flips))
    return out + draw(st.sampled_from(["", "", "", "s", "'s", "\u2019s", "s'"]))


# Where a session writes a name: {} is the name. Each is realistic text for a PR, a comment or a commit message.
SURROUNDINGS = [
    "{}", "Measured on the {} today.", "Ran on {}, then again.", "**{}**", "_{}_", "*{}*", "`{}`", "~~{}~~",
    "[{}](https://example.com/docs)", "## {}", "- {}: 3 runs", "> {} was slow", "| {} | 12 ms |", "<{}>",
    "(see {})", '"{}"', "'{}'", "{}!", "{}?", "{},", "{};", "{}...", "{}\u2014and more", "\u201c{}\u201d",
    "/home/u/{}/data", "~/{}-notes.md", "./{}/run.sh", "C:\\Users\\{}\\out", "logs/{}_2026-12-01.csv",
    "https://{}.example.com/x", "http://example.com/{}/", "ssh://{}:22", "{}.local", "{}.lab.example.org",
    "user@{}", "{}:8080", "{}2", "{}01", "{}-01", "{}_v2", "2{}", "My{}", "{}Logs", "the{}", "{}ian",
    "{}\n", "\n{}\n", "line one\n{}\nline three", "```\n{}\n```", "<!-- {} -->", "{}\u00a0rack",
]


@st.composite
def name_in_text(draw, names=NAMES):
    name = draw(st.sampled_from(names))
    text = draw(st.sampled_from(SURROUNDINGS)).format(draw(spelled(name)))
    return name, text


# ---------------------------------------------------------------- the matcher

# Misses found by fuzzing, each pinned below with its finding id. The fix (pr-standards 0.1.8) removes these marks.
MISSES = ("fuzz-1..6: a name split by a Unicode dash or an invisible character, written with no spacing, glued to a "
          "number or a CamelCase word, or with markdown around one of its words is not held")


@pytest.mark.xfail(strict=True, reason=MISSES)
@given(name_in_text())
@example(("Zorblax rig", "measured on the zorblax rig")).via("the plain case")
@example(("Quillfeather", "QuillFeathers' logs")).via("any capitals, a plural")
@example(("host-vexil", "https://host_vexil.example.com/x")).via("a host name")
@example(("Zorblax rig", "Measured on the Zorblax\u2013rig today.")).via("fuzz-1: an en dash")
@example(("Zorblax rig", "zorblax\u00adrig")).via("fuzz-2: a soft hyphen")
@example(("host-vexil", "ssh hostvexil.local")).via("fuzz-3: no spacing")
@example(("Zorblax rig", "ZorblaxRig")).via("fuzz-3: CamelCase")
@example(("host-vexil", "ran on host-vexil01 overnight")).via("fuzz-4: a number after it")
@example(("Quillfeather", "see QuillfeatherNotes.md")).via("fuzz-5: the start of a CamelCase word")
@example(("Zorblax rig", "the **Zorblax** rig")).via("fuzz-6: markdown around one word")
def test_the_hook_holds_a_name_exactly_when_the_rule_does(case):
    """In any capitals or spacing, whatever surrounds it: the hook's pattern for a name matches text exactly when
    the plain reference does."""
    name, text = case
    assert bool(hook_patterns()[name].search(text)) == ref_holds(name, text), (name, text)


@given(st.sampled_from(NAMES), st.sampled_from(["", "x", "s", "ing", "ian", "ed"]),
       st.sampled_from(["", "x", "s", "un", "re"]))
def test_a_name_inside_a_longer_small_letter_word_is_not_held(name, after, before):
    """Glued to small letters on both sides it is another word (squillfeather, zorblaxian), not the name; a
    plural `s` alone still is the name."""
    words = [w.lower() for w in re.split(r"[\s_-]+", name) if w]
    text = f"see {before}{' '.join(words)}{after} here"
    expected = before == "" and after in ("", "s")
    assert ref_holds(name, text) == expected
    assert bool(hook_patterns()[name].search(text)) == expected, text


# ---------------------------------------------------------------- end to end, through check()

def _file(text):
    fd, path = tempfile.mkstemp(dir=TMP, suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def bash(command):
    return {"session_id": "fuzz", "cwd": TMP, "tool_name": "Bash", "tool_input": {"command": command}}


def ansi_c(text):
    """text as bash's $'...' writes it: a line break as \\n."""
    return re.sub(r"[\\'\n\t\r]", lambda m: {"\n": "\\n", "\t": "\\t", "\r": "\\r"}.get(m[0], "\\" + m[0]), text)


def mcp(tool, **args):
    return {"session_id": "fuzz", "cwd": TMP, "tool_name": f"mcp__github__{tool}", "tool_input": args}


# The tool calls that publish text, as hook events: how a session opens a pull request, comments or commits
CALLS = {
    "gh api pulls -f body": lambda t: bash(f"gh api repos/o/r/pulls -f title=T -f head=x -f base=main "
                                           f"-f body={shlex.quote(t)}"),
    "gh api pulls -f title": lambda t: bash(f"gh api repos/o/r/pulls -f title={shlex.quote(t)} -f head=x -f body=ok"),
    "gh api pulls -F body=@file": lambda t: bash(f"gh api repos/o/r/pulls -f title=T -f head=x -F body=@{_file(t)}"),
    "gh api pulls --input": lambda t: bash("gh api -X POST repos/o/r/pulls --input "
                                           + _file(json.dumps({"title": "T", "head": "x", "body": t}))),
    "git commit -m": lambda t: bash(f"git add -A && git commit -m {shlex.quote(t)}"),
    "git commit -m $'...'": lambda t: bash(f"git commit -m $'{ansi_c(t)}'"),
    "git commit -F file": lambda t: bash(f"git commit -F {_file(t)}"),
    "git commit heredoc": lambda t: bash(f"git commit -F - <<'EOF'\n{t}\nEOF"),
    "git commit -m $(cat heredoc)": lambda t: bash(f"git commit -m \"$(cat <<'EOF'\n{t}\nEOF\n)\""),
    "gh pr create -F": lambda t: bash(f"gh pr create -t T -F {_file(t)}"),
    "gh pr comment --body": lambda t: bash(f"gh pr comment 3 --body {shlex.quote(t)}"),
    "gh pr comment --body-file": lambda t: bash(f"gh pr comment 3 --body-file {_file(t)}"),
    "gh pr comment heredoc": lambda t: bash(f"gh pr comment 3 --body-file - <<'EOF'\n{t}\nEOF"),
    "gh issue comment < file": lambda t: bash(f"gh issue comment 3 --body-file - < {_file(t)}"),
    "mcp create_pull_request": lambda t: mcp("create_pull_request", owner="o", repo="r", head="x", title="T", body=t),
    "mcp add_issue_comment": lambda t: mcp("add_issue_comment", owner="o", repo="r", issue_number=3, body=t),
}


def call(form, text):
    assume("heredoc" not in form or not re.search(r"^EOF$", text, re.M))  # a heredoc ends at its delimiter's line
    return CALLS[form](text)


def held_for_a_name(event):
    answer = pr_check.check(event)
    return bool(answer) and "private name" in answer["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.xfail(strict=True, reason=MISSES + "; fuzz-7: in JSON (MCP tools' arguments, gh api --input files) "
                   "a name after a line break or a non-ASCII character is not held; fuzz-8: nor after \\n in $'...'")
@given(name_in_text(), st.sampled_from(sorted(CALLS)))
@example(("Zorblax rig", "Ran on:\nZorblax rig"), "mcp create_pull_request").via("fuzz-7: JSON's \\n")
@example(("Zorblax rig", "\u201cZorblax rig\u201d"), "gh api pulls --input").via("fuzz-7: JSON's \\u201c")
@example(("Zorblax rig", "Ran on:\nZorblax rig"), "git commit -m $'...'").via("fuzz-8: bash's $'...\\n...'")
@example(("host-vexil", "ran on host-vexil01 overnight"), "gh api pulls -f body").via("fuzz-4, end to end")
def test_a_name_the_rule_holds_is_held_in_every_call_that_publishes_it(case, form):
    """Wherever a session publishes text with a name in it, the call is denied for that name."""
    name, text = case
    assume(ref_holds(name, text))
    assert held_for_a_name(call(form, text)), (form, text)


@given(st.sampled_from(["Measured on the bench today.", "Ran on the rig, then again.", "see the feather docs",
                        "host vexing issue", "the zorblaxian era", "a quillfeathered pen", "tarrowing",
                        "Pell's notes on the\nrig"]),
       st.sampled_from(sorted(CALLS)))
def test_text_without_a_name_is_not_held_for_one(text, form):
    """No call is denied for a name that isn't there: its words apart, or inside a longer word."""
    assert not any(ref_holds(n, text) for n in NAMES)
    assert not held_for_a_name(call(form, text)), (form, text)
