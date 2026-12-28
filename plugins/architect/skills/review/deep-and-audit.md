# Deep and audit reviews: the steps they add

For `/architect:review deep` and `/architect:review audit` only. `SKILL.md`'s steps apply too; this file says what these two modes add to or change in steps 1, 3, 4, 5 and 7. If the conversation is compacted before the review is recorded, print this file again by itself, without `date`, and keep the id already in the reviewers' briefs.

`<skill>` below is the folder this file is in; quote it in commands, since it can hold spaces. On Windows, where `python3` can be the Microsoft Store's shortcut that runs no Python, use `python` in its place.

## Step 1: the header and the review's id

The command that printed this file also printed two things before it:
- **The header,** where the user has one: `~/.claude/architect-header-deep.txt` for a deep review, `architect-header-audit.txt` for an audit, and `architect-header.txt` for either without its own. Your first output is its contents, verbatim, in a plain code block (no language tag), so it keeps its alignment; then the one line saying the architect is reviewing the session, in which mode, and that its report follows when it finishes. Write no words before the command that printed this, and both of these in the message that starts the two reviewers, above the calls, so the user sees them while the review runs. Don't repeat the header later.
- **The review's id,** the number `date +%s` prints: a new one for each review. Every call of the review carries it: both reviewers, one you run again, the outside opinion, the arbiter, and `digest.py --arbiter` and `--audit-key`. It is how the digest knows which reports belong together.

## Step 3: the reviewers' brief

The whole brief, for each of the two reviewers, one you run again included:

   ```
   Working directory: <cwd>
   Digest script: <skill>/scripts/digest.py
   Mode: deep
   Review id: <the review's id>
   Focus: <the focus, or "general review">
   ```

In an audit, the two reviewers get exactly this brief, `Mode: deep` included, and both calls the same description, `Audit reviewer`, as does a reviewer you run again: a description that says which is which would reach the arbiter in each report's notification (the digest hides it too).

## Step 4: a second opinion

Start a second architect in the same message as the first, with the same brief, `model: "opus"`, `effort: "high"` and `run_in_background: false`, so the two run side by side on different models and neither sees the other.

- **In an audit,** that is all for now: wait until both reports are back (a report handed back as a message counts once its message arrives), say nothing about them, and go to step 4b.
- **In deep mode,** show the first report in full (step 5); after it, add a short **Second opinion** section: the ids of the first report's findings the second reviewer also raised ("agreed: R2.C1, R2.S2"), then each finding only the second reviewer raised, one line each, renumbered `R<n>.X1`, `R<n>.X2` and so on, with its severity and confidence. Findings both raised are the most reliable; say so where it matters.

**An outside opinion, only where this machine turned it on.** In the same message, also run `python3 <skill>/scripts/outside_opinion.py --mode <deep or audit> --review <id> --focus "<focus>"`, with the Bash call's `timeout` at `600000` (a local model can take minutes; the script stops itself at 570 s). It prints `off` unless the user has named an outside reviewer on this machine (see the README); then say nothing about it. Otherwise it prints that reviewer's report.
- **In deep mode,** add an **Outside opinion** section the same way as the second opinion (agreed ids, then its own findings as `R<n>.O1`, `R<n>.O2`…, all marked inferred unless the digest shows them).
- **In an audit,** say nothing about it yet: it is a third report, which the arbiter judges and grades with the other two, blind.
- If it fails, say so in one line (in an audit, after the arbiter's report). Never turn it on or name a reviewer yourself: unless it runs on the user's own machines, it sends the session's record to another company.

## Step 4b, audit only: the arbiter

Once both reports are back (and the outside opinion's, where it ran), and before you show, weigh or answer any of them:

1. Write the arbiter's digest: `python3 <skill>/scripts/digest.py --arbiter --review <id>`, from the working directory. It prints `wrote <file> (…)`: a temp file named `arbiter-digest-….md`, with the reports at the end as Reviewer A, B (and C) and who wrote which hidden. Don't open it: the arbiter has no shell, so this file is its view of the session, and the architect plugin's hook lets it read no other digest.
   - **It writes nothing, and says why, when it finds fewer than two reviewers' reports in the audit.** If a reviewer failed or was stopped, run it again (step 3) and write the digest once its report is back. If both reported and it still refuses (a call went out without the review's id, or with another review's), run it again with `--reports <id>,<id>`: the agent ids of the two reviewers whose reports the arbiter judges (an Agent result ends with its `agentId:`, a task notification gives it as its task id, and the refusal lists the reports it found by id). The outside opinion's report comes with them. Give `--audit-key` the same `--reports` in step 5.
   - **If it notes that the outside opinion's output was never read** (it ran in the background), read that task's output, then write the digest again: its report is judged only where it is in the transcript.
2. Start the arbiter with the Agent tool: `subagent_type: "architect:arbiter"` (or `"arbiter"`), `model: "fable"`, `effort: "xhigh"`, `run_in_background: false`. The whole brief is:

   ```
   Working directory: <cwd>
   Digest: <the file digest.py wrote>
   Digest script: <skill>/scripts/digest.py
   Mode: audit
   Review id: <the review's id>
   Focus: <the focus, or "general review">
   ```

- Add nothing: no view of the reports, and no word of which model wrote which. It reads the reports from its digest, in random order, with the models hidden, and checks the facts in contested and important findings against the record and the repository before it weighs any reviewer's reasoning. It has Read, Grep and Glob, no shell: what only a command could show (git history, a pull request's state on GitHub) it can check only where the digest shows that command's output.
- The arbiter runs before you answer any finding, so your answers are to its list, and the next review is what checks how you handled them.
- Its report is the one list: its own ids (`R<n>.C1`…), each citing the reviewers' findings it keeps (`A:C1`, `B:S2`, `C:C1`), the findings it overturned, and a grade for each reviewer.
- Hand-back messages, and an architect type missing from your agent list, work as in step 3.

## Step 5: relay and respond

- **In deep mode,** relay each of the two reports as step 5 says, and answer the second-opinion and outside-opinion findings by their ids too.
- **In an audit,** relay only the arbiter's report: say in one line that the two reviewers' reports are in their cards (or, if they came back in the Agent result, that you can show them on request) for reference; don't paste or answer them. Then run `python3 <skill>/scripts/digest.py --audit-key --review <id>` (with the same `--reports`, if you gave the arbiter's digest one) and say in one line which model was Reviewer A, which B and, where the outside opinion ran, which C (the outside opinion can have any of the three letters). The Executor response answers the arbiter's ids only.

## Step 7: the record

- **A deep review's record** adds `second_opinion`: `{"model", "agreed": [ids], "added": n}`; with an outside opinion also `"outside": {"command": "<its first word>", "agreed": [ids], "added": n}` in it. Its `findings` include the second opinion's.
- **An audit's record** has `mode: "audit"`, the arbiter as `reviewer` (`{"model": "fable", "effort": "xhigh"}`), the arbiter's findings and follow-ups only, no `second_opinion`, and `grades`: one per reviewer, from the arbiter's grade table, with the model and effort `--audit-key` printed: `{"reviewer": "A", "model": "opus", "effort": "high", "findings": n, "upheld": n, "overturned": n, "unique_upheld": n}`. An outside opinion's grade has the name `--audit-key` gives as its `model` and `"outside"` as its `effort`. When `--audit-key` says the audit was not blind (its arbiter ran after the key was printed), leave `grades` out. `/architect:retro` compares the grades across audits.
