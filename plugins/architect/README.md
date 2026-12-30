# architect

An outside reviewer for agent sessions. Partway through a task, or at the end of one, the architect reads the session transcript cold. It has no stake in the work, and it reports two things:

1. **Amplify:** ways to reach the same result faster or with fewer steps. Examples are work done one step at a time that could run in parallel, repeated or wasted calls, existing tools that weren't used, and work the goal never needed.
2. **Expose:** blind spots, tradeoffs nobody named, assumptions nobody checked, scope that quietly shifted, claims that were never verified, and decisions that belonged to the user.

## Install

```
/plugin install architect --marketplace olinesn/claude-plugins
```

## Use

```
/architect:review
/architect:review the retry design
/architect:review quick
/architect:review approach how the readings get into the database
/architect:review deep the migration plan
/architect:review audit
/architect:retro
/architect:retro 30
```

**Modes:**

| Mode | For | Reviewer |
|---|---|---|
| quick | a routine checkpoint: a short digest, at most three findings | Sonnet 5.6 at Medium |
| standard | most reviews (no mode word) | Opus 5.6 at High |
| approach | a way just chosen for something new, before it is built on: is a better way already known? | Opus 5.6 at High, with the web |
| deep | a plan that is costly to undo, or work that went wrong | Fable 5.2 at High, with a second opinion from Opus 5.6 at High; findings both raise are the most reliable |
| audit | only when you ask for one: a check of the session's work and of both deep reviewers' | Deep's two reviewers (and the outside opinion, where it's on), then an arbiter on Fable 5.2 at Extra |

**Audits.** An audit is the review's top level, and runs only when you ask for it: sessions never offer one, and keep offering deep before plans that are costly to undo. Deep's two reviewers report first, each blind to the other (a reviewer that rebuilds its digest after the other has reported finds that report hidden, and so does an outside opinion that starts late). Then the arbiter reads the session's digest and both reports, as Reviewer A and Reviewer B in random order with the models hidden. It checks the facts behind contested and important findings against the record and the repository before it weighs either reviewer's reasoning. It marks each finding confirmed, refuted or unverifiable, settles disagreements, adds what both missed, and grades each reviewer: findings upheld, overturned for a wrong fact, and upheld that only it raised. Its report is the one list: its own ids, citing the reviewers' (`A:C1`), and the session answers only those. It runs before the session answers anything, so the next review checks how the findings were handled. The two reviewers' reports stay in their cards for reference. Where an outside opinion is on, its report is a third one, judged and graded the same way, under a letter drawn with the others' (A, B or C), so the arbiter can't tell which report is the outside one either.

**What an audit costs.** Three real audits on 19 December 2026 used, at API list prices, $7.47, $9.51 and $10.01 for their three agents: the Fable reviewer $2.79, $4.52 and $3.66, the Opus reviewer $1.03, $1.32 and $1.29, the arbiter $3.65, $3.67 and $5.06. They took 13.5 to 18 minutes. A fourth, on 23 December, of a session of over 900 steps, used $12.92 for its agents ($5.00, $2.27 and $5.65) and $17.58 with the session's own turns around it, in 23 minutes. On a subscription plan this comes out of the plan's usage limits, not a bill, so compare it with a standard review, one Opus reviewer: an audit uses about seven times as much, and nearly twice a deep review (its two reviewers). The record's length moves the cost less than you might expect: the third audit's arbiter read 1,059 steps (341,000 characters), five times the second's, and cost $1.39 more; the reviewers search the record more than they read it whole, and cost about the same. (The second audit's fork held only what came after a compaction, 66 steps; forks now bring in the record before it.) The session's own turns around it, relaying the report and answering its findings, come on top and grow with the session's length. `dev/live-audit.sh` prints these figures for a run.

The arbiter can only read, and only what keeps it blind: it has Read, Grep and Glob and no shell, and a hook (`blind_check.py`) refuses it the session's transcripts, the agents' outputs and any digest but the one the session wrote for it, so it can't find out which model wrote which report. It compares paths by the folders they are on disk, so another spelling of the config folder (`~/.CLAUDE`, `/System/Volumes/Data/…`) or a `projects/` that is a link to another disk is refused too, and from a session started in your home folder it can't search inside `projects/`. Every call of a deep review or an audit carries the review's id (`Review id:` in each brief, `--review` for the scripts), and the digest groups reports by it: a reviewer started again stays in its audit, and another review, before or after, stays out of it, whatever their descriptions or timing. Sessions from before 0.1.35 have no ids, so for them the digest still works out the groups from the order of the calls. `--arbiter` refuses an id it doesn't find, or one that more than two reviewers' reports carry. The digest keeps each report whole when it quotes `<usage>` or `</result>`, and hides a compaction's summary written while the reviewers worked. It hides every reviewer's call (model, effort, brief, description, agent id) and subagent line, in whichever review the digest counts it, so a miscounted rerun can't name a model; earlier reviews' reports stay, unattributed, to follow up. It hides what the session wrote, and any later review's report, from the audit's first reviewer call to the end of the record, so an arbiter run again, after one that failed or one that reported, doesn't read the session's words about the reports (the session knows which came from which call). `--arbiter` writes nothing when it finds fewer than two reviewers' reports, and `--reports <id>,<id>` names the two calls where it counted a reviewer run again as a review of its own; `--audit-key` names the reports the latest `--arbiter` run judged, by the same `--reports`, so the letters agree. The outside opinion's report comes between two lines that name the review's id, so one sent to the background is judged where the session read those lines, and a command that only looks at its output file (`ls`, `tail`) is no report; never read, it is left out, and `--arbiter` says so. Once the session has seen the answer key (`--audit-key`'s output, in any tool's result), the blindness is over: if the arbiter is run again after that, its digest says at the top that the audit is no longer blind, the arbiter says so in its report, and `--audit-key` tells the session to record the audit without grades, so `/architect:retro` doesn't compare the models on it. What that costs: it can't run `git` or `gh`, so a finding that rests on git history or on a pull request's state is marked unverifiable unless the digest shows it (the reviewers, who have a shell, usually quote what they ran). The record keeps each reviewer's grades, and `/architect:retro` compares the models across audits, to tell whether deep's second reviewer earns its cost.

**The approach review: early, when you ask for it.** The other modes look at work in progress or done. This one looks at a way of solving something new before much is built on it, because changing course is cheapest then. You type it, or take up a session's offer: sessions offer it when they ask you to choose between ways of solving something new, or propose one. They never start it by themselves.

**How good it is,** measured on 23 December 2026 on past decisions, each session's record cut at the moment a way was chosen:

| | Decisions it was designed on | Decisions it wasn't |
|---|---|---|
| Said "no change" where the way had held | 5 of 6 | 5 of 6 |
| Named the way that later worked, where the first one hadn't | 2 of 4 | 1 of 12 |

None of those 12 was a case where the better way was already known elsewhere: in a manual, another project or a published method. Of the 4 it was designed on, 3 were, and it got 2 of them. So finding what others already know is what it may be good at, and that is not shown yet on new decisions.

Take **No change to the approach.** as mild support, and **The one change:** as an idea worth a cheap test, not as the answer. Two scorers called the change it proposed plausible in 7 of the 11 it didn't get. A run cost about $1.35 and 3 minutes.

The reviewer writes down the need without the chosen way, then looks for a better way, nearest first: the session's own record, your earlier work on this machine (notes, memory, other checkouts; read locally, sent nowhere), the manuals of the tools the way leans on (the index first, then at most 30 pages), and at most 5 web searches. Its report opens with a section called Approach, whose first line is **The one change:** in one sentence, or **No change to the approach.** The session shows you that section word for word before it asks you to choose anything. `skills/review/approach-review.md` has all of it.

**What it may send out.** The search guard, a hook, refuses names on your lists; it is not a promise that nothing private leaves. It reads the reviewer's web searches, page addresses and shell commands that search or fetch (`curl`, `wget`, `gh search`), and refuses any that hold one of the names below, in every review. Web searches and pages are for approach reviews only; `curl` and `gh search` work in all of them, because reviewers check facts with them. The names:

- a name in `~/.claude/private-names.txt`, the list pr-standards uses;
- a name in `~/.claude/architect/search-names.txt`, a second list for names that are fine in a pull request and not in a search, such as your projects, machines and accounts: one per line, `#` for a comment, counted as whole words;
- the owner or the name of the repository the session is in;
- this machine's user or host name.

Only the text of a command can be read for names. So a search or a fetch (`curl`, `wget`, `gh search`, a search through `gh api`) may send only what is written in it: words and addresses typed out, also in a loop or a variable that the same command sets, and counts or times (`$(date +%s)`). Anything else is refused: a file (`curl -d @notes.md`), another command's output (`$(cat notes.md)`), what the shell fills in (`$HOME`, `*`), an option the guard doesn't know, and a script in the command that opens an address.

It can't catch a name on no list, a private project described in ordinary words, a name that is misspelt, encoded or split over two calls, or another way out than a search or a fetch: a script file, a program that connects by itself (`ssh`, `git push`), or `gh`'s other commands, `gh issue list --search` and `gh gist create` included. It keeps an honest reviewer from sending a name by mistake; it is no sandbox. A session in a fork of a public tool can't search for that tool by name. Each refusal is a line in `~/.claude/architect/web-guard.log`, without the name.

**An outside opinion (off by default).** Deep reviews and audits can also ask a model from outside Claude: an open-weight model on your own machine, or another provider's, through its command-line tool. It's off unless you turn it on, per machine: put one line in `~/.claude/architect-outside-reviewer`, or set `ARCHITECT_OUTSIDE_REVIEWER`, in one of three forms:

- `ollama:<model>`: a model that Ollama serves on this machine (`ollama:<model> http://<machine>:11434` for one on another machine; `OLLAMA_HOST` also works).
- `server:<url> [<model>]`: any server that speaks the OpenAI chat API, such as llama.cpp's `llama-server` (`server:http://127.0.0.1:8080/v1`).
- Anything else is a command that reads the prompt on standard input and prints its answer; check the tool's documentation for the flags that make it read standard input.

The model receives the architect's rubric and the session's digest: what you typed and what the tools printed, **not redacted**. A local model sends it nowhere. Another provider's tool sends it to that provider, so turn one on only on machines and for work where that's fine. `skills/review/scripts/outside_opinion.py` does the sending: it gives the model up to 9.5 minutes (`--timeout`), keeps only its answer (not a `<think>` block), and prints `off` when nothing is set, or one line starting `outside opinion:` that says what went wrong (server not running, no answer in time, a model that ran out of room). With Ollama it sets the context to fit the digest plus 32k tokens for the model's reasoning and answer, because Ollama's default is shorter than a digest and it silently cuts a prompt's middle to fit; it asks Ollama to refuse instead of cutting (its API's `truncate` and `shift` turned off; not yet seen against a real Ollama). A `server:` sets its context where it starts (`-c` for `llama-server`): give it 96k tokens or more.

**Which local model (untested on your machines).** Nothing here has run a real model: the tests use a stand-in server, and the times below are estimates from published speeds, not measurements. The tags are Ollama's library's as a web search showed them on 19 December 2026 (the library itself couldn't be reached from where this was written): check them at ollama.com/library before pulling. The recommendation is Qwen3.6-35B-A3B (Ollama `qwen3.6:35b`, about 24 GB at 4 bits, Apache-2.0, 262k context): a mixture-of-experts model that runs only 3B parameters per token, so it reads a long transcript quickly and leaves memory to spare on a Mac with 36 GB or more. Expect about 1 minute to read a full digest and 2 to 4 minutes to think and answer on an M-series Max, longer on a base or Pro chip. A long session's digest can run past its 150,000-character aim, to about 300,000 characters (near 130k tokens with room for the answer): that fits the model's context, but takes more memory and time than these estimates. On a Mac with 128 GB, Qwen3.5-122B-A10B (`qwen3.5:122b-a10b`) scores higher on long-context benchmarks, but may take 6 to 9 minutes, close to the time limit. To set up the recommended one on a Mac:

```bash
brew install ollama && brew services start ollama   # or the app from ollama.com, which runs the server itself
ollama pull qwen3.6:35b                              # about 24 GB
ollama run qwen3.6:35b "Say hello in five words."    # a first answer shows it runs
echo 'ollama:qwen3.6:35b' > ~/.claude/architect-outside-reviewer
```

The next deep review or audit then runs it too. To turn it off, delete that file. On a Linux machine with an NVIDIA GPU of 48 GB (an RTX 6000 Ada, say), the same model runs under Ollama the same way; for another machine to reach it, start the server with `OLLAMA_HOST=0.0.0.0`, and only on a network you trust, since the digest crosses it unencrypted.

Every finding has an id (`R2.C1`: the second review's first course correction), a severity (critical, important or minor) and a confidence (checked or inferred). Inferred minor findings are left out.

**Records and retro.** With the agentops plugin and a registry, each review is recorded as a `review.run` event: its findings, the executor's verdict on each, and, from the next review in the same session, what became of the last one's findings. `agentops reviews` shows the follow-through and answer rates. A hook holds the record until the session has answered each finding by id: an agentops command that records a `review.run` is refused while any of its finding ids is missing from the session's own messages since the review's report arrived, so the verdicts in the registry are answers the user saw. It reads each record the command names, one or several (a `for` loop over files, or `{1,2}`), and looks again for a few seconds before refusing, since the app can write the session's last words to the transcript a moment late. When it can't tell (no record it can read, no report in the transcript), it lets the command through. `/architect:retro [days]` reads a period's reviews, checks follow-through itself where no later review did (from the sessions' redacted digests), and reports what wasn't carried out, problems that recur across sessions, and where the reviewer is weak. With the loopguard plugin it also reports the loops loopguard recorded in the period (`loop.detected`, `loop.escalated`, `loop.cleared`): how many of each kind and in which repos, how many cleared or went to the user, which come back across sessions, and the review findings of the same session that saw them coming or missed them. It can run as a weekly scheduled task.

**Drafts waiting on you.** `/architect:retro` also lists your open draft pull requests whose description carries a question for you, the longest waiting first, in every repository your GitHub login can see. It knows a question by the heading, or the words that open a line, that say so: "For the owner to decide", "Question for you", "Decisions to review", "Decision needed", "Needs your call", "Your decision". One buried in a sentence is missed. One that says it was answered, there or in the text under it, is left out. The wait runs from the day the question entered the description; where GitHub doesn't give the description's history (a cloud session), it is "at most" the pull request's age. It needs `gh`, signed in.

**Headers.** A review can open with a picture of yours, one for each kind of review. The plugin ships none; it prints these files where they exist:

| Review | File in `~/.claude/` | Without it |
|---|---|---|
| quick | none, ever | |
| standard | `architect-header-standard.txt` | nothing |
| approach | `architect-header-approach.txt` | nothing |
| deep | `architect-header-deep.txt` | `architect-header.txt`, or nothing |
| audit | `architect-header-audit.txt` | `architect-header.txt`, or nothing |

Make a picture at least 1,000 characters, blanks included: the Claude app can cut a shorter one, leaving a one-sentence status update in its place. A narrow picture gets there with blanks (U+2800) at the end of its lines.

The working agent starts the architect with nothing but a focus. The architect builds a digest of the transcript and takes the goal word for word from the user's messages. That way the working agent's own summary of its work can't steer the review. A fork of a session made after a compaction has a transcript that starts at the compaction; the digest puts the record from before it first, from the session's own transcript. The working agent shows the report in full and answers each finding with *adopt*, *decline* (with a reason) or *needs your call*. It checks a finding's facts before adopting it, and applies adopted fixes that keep the scope the same. Anything that changes scope goes to the user as a question with choices (at most 3, recommended option first).

What the architect checks besides speed and blind spots:

- **Follow-through on the last review.** A second review in the same session starts with what became of the first one: adopted findings that were never done, user answers that weren't followed, and questions still unanswered. The digest keeps earlier reviews whole for this.
- **Pull requests and checks.** Every pull request the session opened: passing, up to date, watched.
- **The user's standing rules.** The user's and project's CLAUDE.md and memory, especially for pull requests and privacy.
- **Model and effort.** Which model and effort each phase and subagent ran on (from the digest), mismatches that mattered, and a recommendation for the next phase. The table it judges by is in `skills/review/model-guide.md` (dated; update it when models change): briefly, Fable 5.2 for brainstorming and hard debugging, Opus 5.6 at Extra for planning and building, Sonnet 5.6 or Haiku 5.5 for reading, CI and routine upkeep.
- **Cost, prompt size and context.** The digest gives each model and effort's tokens (input, cache writes, cache reads, output) and their cost at API list prices, the subagents' cost (the reviewers' share named), and the size of the first call's prompt and the median one. The architect compares a plan's money, token or call-count estimates with these measured numbers and flags each rate that was assumed; flags a session whose calls start above about 100k tokens, and what fills them (a long CLAUDE.md, say); and checks that each agent a plan hands work to can fit its instructions and working files in its model's context window with room to work. On 19 December 2026 a plan's costs assumed 400 calls per agent-day where its own session showed 124, about 3 times too high, and its first pilot agent, on Haiku with a limited context, was summarized 3 times reading a 17 KB manual and never wrote its design; neither of two deep reviews could catch either. The prices are a dated table in `digest.py` (`PRICES`), from Anthropic's pricing page; on a subscription the same tokens come out of the plan's usage limits instead.
- **Facts.** Each finding that rests on a checkable fact says whether the architect checked it or is inferring.
- **Lessons.** A lesson "for next time" counts only once it is written where a later session will read it.

The skill also tells the working agent to suggest a review at four points: as a choice when asking the user to approve a plan, an approach review when it asks the user to choose between ways of solving something new or proposes one, after going around the same problem two or three times (a note from the loopguard plugin saying the session is in a loop counts), and before marking a pull request ready or asking for a merge (not after it is merged).

In a cloud session the plugin must be installed by the environment's setup script. Without it, `/architect:review` says the plugin is missing rather than improvising a reviewer.

## Compare with a project that has the same goal

```
/architect:compare                              this project; GitHub is searched for others
/architect:compare ~/code/mine with owner/name  two projects you name
```

Another project often has your goal and chose differently somewhere. Setting the two side by side shows choices nobody questioned.

1. The session writes what your project is for in a few general words, and shows you.
2. A searcher looks for projects with the same goal, with GitHub's own search. You see what it searched for and pick one or two. It may also say that nothing is close enough.
3. Two agents each describe one project under the same headings, without seeing the other. A third compares them, and reads both projects' code for the claims that decide which way is better. These agents aren't told which project is yours, and they start without your instruction files (`CLAUDE.md`; from Claude Code 2.1.271 on). Names inside the files and the folder your session runs in can still give it away.
4. You get the differences that matter most to your project, each with its evidence and the cheapest test, which branch of the other project was read and which of its branches are newer, and the whole comparison as a file in `~/.claude/architect/comparisons/`. Nothing in your project is changed.

**How good the search is.** It reads the eight likeliest projects against the parts of your need, and shows those that come out equally close as a group. Tested on 25 December 2026 on four needs taken from retired public projects: of the eight projects that another model ranked first, its groups held six, and the version before it held five, which is no clear gain. In both, every miss was a project the search hadn't found. **One search finds only part of the field:** two on the same need shared 4 to 7 of the 12 to 16 projects each listed. Read the whole list, and search twice before you conclude that nobody else has built it.

**Price:** you see it before anything is compared: about $1 to $1.50 for the search and $7 for a comparison, at API list prices (one real run on 25 December 2026: $1.12 and $7.28, 3 and 7 minutes). Sessions may offer it; they never start it by themselves.

**What goes out:** only searches. The searcher can run one script and nothing else, and that script refuses the names on your two lists (below), your project's own names and this machine's, in a query, a language or a file's path. Your project's code goes to the same model provider as in any session, and nowhere else.

**What strangers' files can do:** the agents that read them have no shell, no web and can't write. Nothing of the other project is run or installed. It is copied without its links, and files that Claude Code would take as instructions (`CLAUDE.md`, `.claude/`) get other names.

## In-lab steps

The in-lab rule (list steps that need the owner in person under `In the lab:` before wrapping up) comes from the agentops plugin. The architect only checks for it when it reviews a session that is wrapping up.

## Contents

| Path | What it is |
|---|---|
| `hooks/session-start.md` | The rule every session is given at start: when to offer a review, and which kind |
| `skills/review/scripts/answer_check.py` | The hooks that hold a review's record until each finding has an answer by id in the session's own messages (its text and status updates, not its reasoning), naming any other commands the refusal stopped, and save a held record (a report counts only where one arrives, not in a file read; a command that only mentions a recording command, in a commit message, an `echo`, a grep pattern or a script it writes and doesn't run, isn't held); at the end of the turn, a Stop hook records held reviews in the order they were saved, once the session's messages answer every id, and commits the registry (and pushes it, in a cloud session); a saved copy goes only once the registry holds its review, whichever command recorded it and whatever was corrected in between; a record agentops refuses only because the machine has no registry stays saved, without a word, until a later turn's end finds one |
| `skills/review/scripts/compare_holds.py` | For changing `answer_check.py`: which past Bash commands that name the recording two versions of it would hold (`origin/main`'s against the checkout's, over `~/.claude/projects`), with each command whose hold changes |
| `skills/review/scripts/compare_digests.py` | For changing `digest.py`: how two versions of it (`origin/main`'s against the checkout's) number the reviews, write an audit arbiter's digest and give the audit's key, over every session under `~/.claude/projects` that started a reviewer. Prints counts and hashed ids, never a transcript's text |
| `agents/architect.md` | The reviewer's rubric: how it works, its modes, finding ids, what it must do, and the report format |
| `agents/arbiter.md` | The audit's arbiter: checks the reviewers' reports and the session's work, grades the reviewers, and gives the one list the session answers. It has Read, Grep and Glob, no shell |
| `skills/review/scripts/blind_check.py` | The hook that keeps the arbiter blind: it refuses the arbiter's reads of the session's transcripts, the agents' outputs and other digests |
| `skills/compare/SKILL.md` | The `/architect:compare` command |
| `skills/compare/scripts/compare.py` | Its steps that need no judgement: the names to keep out of searches, read-only copies under letters given at random, and saving the agents' reports |
| `skills/compare/scripts/github_search.py` | The only command its searcher can run: GitHub searches without listed names, within GitHub's rate and 45 calls |
| `agents/searcher.md`, `agents/profiler.md`, `agents/comparer.md` | Its three agents: one finds projects with the same goal, one describes a project, one compares two descriptions and checks the claims in the code |
| `agents/retro.md` | The retro's rubric: reading a period's reviews across sessions |
| `skills/retro/SKILL.md` | The `/architect:retro` command |
| `skills/retro/scripts/loops.py` | The retro's reader of loopguard's loop events in the registry |
| `skills/retro/scripts/drafts.py` | The retro's list of your open draft pull requests that wait on your answer, with how long each has waited |
| `skills/review/SKILL.md` | The `/architect:review` command: every step of a quick or standard review. It is loaded whole each time the skill is called, so what only deep reviews and audits need is in the next file |
| `skills/review/deep-and-audit.md` | The steps deep reviews and audits add: the header, the review's id, the second and outside opinions, the arbiter, the answer key and the grades. Sessions read it in those two modes only |
| `skills/review/approach-review.md` | The approach review: what the session does in it, the reviewer's order of work, and how its report opens. Read only in that mode |
| `skills/review/scripts/web_guard.py` | The hook on what the reviewer sends out: web tools in approach reviews only, shell commands that search or fetch in any, and never with a name on your lists |
| `skills/review/model-guide.md` | Starting points for model and effort in each phase of the work, and what a switch trades |
| `skills/review/scripts/outside_opinion.py` | The opt-in outside opinion for deep reviews and audits: a local Ollama or OpenAI-compatible server, or a command; prints `off` unless this machine names one |
| `skills/review/scripts/digest.py` | Condenses a `.jsonl` transcript into a numbered timeline. It adds timing gaps, repeated-call flags, error counts and optional subagent transcripts, keeps earlier architect reviews whole (`REVIEW` steps), counts an audit's reviewers and arbiter as one review, reports the model and effort of the session and each subagent, their tokens and list-price cost (a dated price table, `PRICES`) and prompt sizes, and caps the size. `--arbiter` writes the arbiter's blind view (`--reports` names the calls whose reports it judges); `--audit-key` says which model was Reviewer A and which B |

`digest.py` can also run on its own, as a quick look back at any session:

```bash
python3 skills/review/scripts/digest.py ~/.claude/projects/<slug>/<session>.jsonl --include-subagents
```

## Notes

- The transcript does not store the agent's private reasoning. The digest shows the agent's status updates (what the app shows the person while it works) as AGENT steps. The architect judges each decision by what the agent did and what it said, and it flags decisions with no stated reason as implicit.
- The architect has Bash so that it can inspect diffs and files. It is told to stay read-only, but nothing enforces that. Its web tools work in approach reviews only, and nothing it searches or fetches may hold a name on your lists (`web_guard.py`). The arbiter has no shell.
- It runs on `model: opus` at `effort: high`. Change these in `agents/architect.md` for cheaper, faster reviews.

## License

BSD 3-Clause. See [LICENSE](../../LICENSE) at the repository root.
