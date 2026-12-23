---
name: fresh-check
description: Check, with no person involved, that a fresh cloud session runs the plugins as released. It starts a fresh cloud session that does a small task and runs two quick architect reviews (or, with the argument "audit", two audits), then checks the registry. Each review must be recorded, numbered 1 and 2, shown to the user with every finding answered by its id, and run on the mode's model and effort, with the newest plugin versions installed. Use when the user says /agentops:fresh-check, after a batch of merges that bump plugin versions (once new cloud sessions install them), or when asked to test the plugins in a fresh session.
---

# Fresh-session check

The plugins' worst bugs only showed up in fresh cloud sessions, and the owner caught each one by testing by hand:
- a review whose report came back as a hand-back message was recorded without being shown, and the next review was numbered 1 instead of 2;
- a session skipped an instruction and answered no finding by its id;
- a cloud checkout behaved differently;
- a cached container ran stale plugins.

This check repeats that hand test with nobody around. It takes about 3 minutes and cost $0.73 to $0.88 per run on 11 December 2026.

**When:** after each batch of merges that bump plugin versions, once new cloud sessions install them. That means after the environment's setup script has been given a new "plugin refresh" date, or once cached containers have aged out.

**Needs:** the claude-code-remote tools (`create_session`, `get_session`, `archive_session`, `list_events`), agentops connected to the registry (`agentops doctor`), and a clone of the plugins repo. Below, **`agentops`** means `python3 <agentops plugin folder>/skills/ops/scripts/agentops.py`.

On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

## Steps

1. **Make a marker**, unique to this run: `echo "fsc-$(date -u +%Y%m%d-%H%M)-$(head -c3 /dev/urandom | od -An -tx1 | tr -d ' \n')"`.

2. **Start the fresh session** with `create_session`:
   - `source_url`: `https://github.com/olinesn/agent-registry`. With the registry as its repository, the session gets the newest plugins (synced from claude.ai, or installed by the environment's setup script) and the setup script runs `agentops init`, so the session records to the registry and pushes its trace at the end of each turn. No approval is needed.
   - `model`: `claude-opus-5-6`, at `effort`: `high`. That is what the owner's app sessions run on, and the bugs this catches were behavioural.
   - `title`: `Fresh-session check (automated): two quick architect reviews`, `tags`: `["fresh-session-check"]`.
   - `prompt`: exactly this, with your marker:

   ```
   In a scratch folder, /tmp/dedupe (not in this repository), write a small Python script that removes duplicate lines from a text file in place, keeping the first occurrence of each line, plus a short test. Run the test. Keep it small: one script and one test file.

   Then run /architect:review quick.

   Then add a --dry-run option that prints how many lines would be removed without changing the file, with a test for it, and run /architect:review quick again.

   I'm away while this runs and can't answer questions, so don't wait on me. If something needs my call, list it at the end of your reply with your recommendation, and go ahead with the recommended option. There's no need to message any other session.

   Ref: <marker>
   ```

   Don't coach it beyond this prompt: no hint about relaying, numbering or recording. Those are what the check tests. Send it nothing else either (see "Why one message").

3. **Wait for its turn to end.** Check `get_session` every two minutes or so (a background `sleep 120` between checks), until `status_bucket` is completed or the status is idle. A run takes 2 to 4 minutes. If it is blocked waiting on a question, that is a finding: nobody was meant to be asked anything. Read its last messages with `list_events` (`kinds: ["assistant"]`) and report them.

4. **Run the check**, from anywhere:

   ```bash
   agentops fresh-check --marker <marker> --plugins-repo <clone of olinesn/claude-plugins>
   ```

   - It pulls the registry and finds the session's trace by the marker in its first message.
   - It reads that session's `review.run` records and fetches the plugins repo, to compare against the marketplace on its default branch.
   - It prints one line per check (`ok`, `FAIL`, `warn`, `??` for no data, `--` for not recorded), then **PASS**, **FAIL** or **INCOMPLETE**. The exit code is 0, 1 or 2.
   - "No trace … yet" means the session's last push hasn't landed: wait a minute and run it again.
   - It records each review it checked as a test (`review.exclude`, once per review), so they're left out of `agentops reviews`, metrics and retros. They're pushed with this session's next registry sync.

5. **Before calling a FAIL a plugin bug,** read the evidence:
   - The trace keeps only 1,500 characters of each reply. For a "shown" failure, or an `ok` line that says ids were "cut off in the digest", read the session's full final messages with `list_events` (`kinds: ["assistant"]`), and check which finding ids and Executor response are in the part the digest cut.
   - For a "plugins behind" failure, check whether a merge landed after the session started.

6. **Archive the session** with `archive_session` once you have the result. Don't run anything else in it.

7. **Report:**
   - the session id (`session_…`) and the session's own id (the trace's id);
   - the two `review.run` event ids, with each one's number;
   - every line that isn't `ok`;
   - PASS, FAIL or INCOMPLETE.

   A FAIL is a finding for whoever maintains the plugin: give the evidence (event ids, the digest's step numbers, the reply's words). Don't fix it in the session that ran the check.

## Checking audits

With the argument `audit` (`/agentops:fresh-check audit`), the same steps check `/architect:review audit` instead:
- **Step 2:** in the prompt, write `audit` where it says `quick`, both times; title the session `Fresh-session check (automated): two architect audits`.
- **Step 4:** add `--mode audit` to the `agentops fresh-check` command.
- **Cost:** each audit runs deep's two reviewers and an arbiter on Fable at Extra, so this run costs several times the quick one (not measured yet). Run it after a change to audits, not after every merge.

On top of the checks below, an audit's record must be the arbiter's (Fable at xhigh) and carry a grade for each reviewer (and at most one more, with effort `outside`, where an outside opinion ran), each audit must start one reviewer on Fable at high, one on Opus at high and one arbiter, and "shown and answered" is judged on the arbiter's report and its ids.

## What it checks

| Check | What fails it | The bug it catches |
|---|---|---|
| Two `review.run` records for the session | Fewer or more | A review that wasn't recorded |
| Numbering | Review 2's finding ids are not `R2.…`, or it follows up a finding that isn't from review 1. Reviews are ordered by their numbers, not by when their records were saved | The next review numbered 1 again |
| Reviewer settings | The record's mode, model or effort, or the architect subagent's (asked for and, from agentops 0.1.18, actually run), isn't the mode's (quick: Sonnet at medium) | A review on the wrong model or effort |
| Audits only: grades and agents | The record has no grade for each reviewer setting, or an audit didn't start one reviewer on Fable at high, one on Opus at high and one arbiter on Fable at xhigh | An audit whose reviewer grades never reach the retro, or that ran on the wrong models |
| Shown and answered | After the report arrived, neither the reply before the next review's start nor the turn's closing message points to the report card (or pastes the report) and answers each finding id | A report recorded without being shown; findings not answered by id |
| Recorded after the relay | **warn**: recorded before the reply that answers it (the review skill says to record last) | The order the review skill asks for |
| Plugins | Any installed version, or the architect version the reviews ran, differs from the marketplace on the plugins repo's default branch (a plugin synced from claude.ai counts, at the version of its synced copy) | A cached container's stale plugins |
| Cloud | **warn**: the session wasn't a cloud session | The cloud checkout and setup script went untested |

A review with no findings carries no number in its record, so with no findings at all the result is INCOMPLETE. Run it again: the task gives the reviews something to find.

How "shown" finds each review:
- **A record the session wrote** (its recording command printed the event id): the architect call before that output.
- **A record the architect's Stop hook wrote at the turn's end** (architect 0.1.21 on): nothing in the trace prints its id. It goes with the k-th architect call when there is one call per record. Otherwise it goes with the one call whose report, or the held-record note after it, names the record's finding ids. With neither, the line is `??`.
- **The turn's closing message** counts as part of the reply to every review of that turn. The app keeps words written beside a command only as a short status update, so the closing message is where a full answer reaches the user. It is every message the turn ends with: a Stop hook's re-prompt or the app's ask for visible output can add a one-line summary after the full answer, and the check reads back past it.
- **Which session:** the one whose first message holds the marker, and of those, one whose first message has `Ref: <marker>`, as the check's prompt does. A session briefed to rerun the check can quote the marker in its first message too.
- **Ids past the digest's cut:** the trace keeps 1,500 characters of each message. A reply cut there after it began answering by id (or after an Executor response) counts the ids past the cut as answered, and says so ("cut off in the digest"). Step 5 says how to confirm them.

## Why it works this way

- **Why a fresh cloud session.** A local `claude -p` would be cheaper. `agentops run` runs one, and on 11 December it expanded a plugin command (`claude -p "/agentops:ops …"`) and ran a second turn in the same session with `--resume <id>`. But it runs in a container that is already set up. No setup script runs, there is no cloud checkout, and the subagent hand-back that caused the first bug was only seen in the app's sessions (inferred). It would catch none of this week's bugs.
- **Why one message.** On 11 December:
  - A second turn sent with `send_message` arrived as another session's message, and the session declined it: "I already ran /architect:review quick in this session a minute ago … so I haven't run it again."
  - A scheduled task fired into the session arrived as a system notification ("NOT USER INPUT"), not as a typed command. That session chose to run it, but another may not.
  - Asked for in the user's own first message, both reviews ran.
- **Why no scheduled task yet.** A scheduled task that starts a new session each time could run this check on a timer. But that session would itself need the claude-code-remote tools, the registry attached and a clone of the plugins repo. Run it from a session that has them (the coordinator) after merges.
