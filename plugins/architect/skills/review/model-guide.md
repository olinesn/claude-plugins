# Model and effort: starting points for each phase

Last checked: 23 December 2026, against Anthropic's model guidance for Claude Fable 5.2, Opus 5.6, Sonnet 5.6 and Haiku 5.5. Update this file, not the rubric, when models change. These are starting points, not measurements on this toolkit's work.

The architect reads this file for step 3b of its method.

| Phase | Model and effort | Why |
|---|---|---|
| Brainstorming, open questions, choosing an approach | Fable 5.2 at High | The deepest reasoning, on short work where its heavier use adds little. Extra only for a problem High didn't crack |
| Research: reading code, docs, logs, the web | Lead on Opus 5.6 at High; reading subagents on Sonnet 5.6 at Medium, or Haiku 5.5 for plain search and extraction | Reading volume drives the use; the lead decides what matters |
| Plan and design | Opus 5.6 at Extra; Fable 5.2 at High when the plan is costly to undo | Mistakes here are the most expensive |
| Building | Opus 5.6 at Extra; Sonnet 5.6 at Medium for mechanical edits (renames, config, docs) | Coding and agentic work gain the most from effort |
| Debugging after two or three failed tries | Step up: Fable 5.2 at High, or Opus 5.6 at Max | Going around in circles costs more than the bigger model |
| Writing tests; mutation and red-team attacks; verifying findings | Opus 5.6 at High; verifiers at Extra | Judgment about what can break; a wrong verdict wastes a fix |
| Running tests, CI and pull request upkeep, status checks, coordination | Sonnet 5.6 at Medium; Haiku 5.5 for listing and summarising | Routine, many steps, little judgment |
| Pull request descriptions, docs, reports | Sonnet 5.6 at High; Opus 5.6 at High for a report the user will act on | Clear writing, little reasoning |
| Architect review | Standard: Opus 5.6 at High. Quick: Sonnet 5.6 at Medium. Deep: Fable 5.2 at High, with a second opinion from Opus 5.6 at High | Reads a long record and judges it; a second model on a costly plan catches what one misses |
| Audit arbiter (`/architect:review audit`, only when the user asks) | Fable 5.2 at Extra, after deep's two reviewers | The owner's choice (19 December 2026): it checks two reports and the session's work against the record, and its list is the one the session answers |
| Retro across sessions (`/architect:retro`) | Opus 5.6 at High | Reads many reviews and sessions and looks for patterns |

## What a switch trades

- **On a subscription** (the owner's case), a bigger model or a higher effort uses more of the plan's usage limits and takes longer per reply. A lighter one leaves more room for the rest of the day's work and answers faster.
- **On the API**, the same choice is paid per token. By input and output prices, relative to Opus 5.6: Fable 5.2 costs about twice as much and Sonnet 5.6 about half. Haiku 5.5 is priced by prompt length: about a fortieth for a call whose prompt is up to 100,000 tokens, and about an eighth above that. A prompt counts its cache reads and writes, so in a long session most calls are above it. Cache reads, most of a long session's tokens, compare differently: Fable 5.2 the same as Opus 5.6, Sonnet 5.6 half, Haiku 5.5 a twentieth up to 100,000 tokens and a quarter above.
- These are API list prices, checked on 23 December 2026 on Anthropic's pricing page (platform.claude.com/docs/en/about-claude/pricing). `scripts/digest.py` holds the same table (`PRICES`) and prices each session's tokens with it; update both together.
- **Context window:** Fable 5.2, Opus 5.6, Sonnet 5.6 and Haiku 5.5 each have a 1M-token window on the API (Anthropic's models overview, checked 23 December 2026). An agent set to a limited context gets only that much: its instructions and the files it must read have to fit with room to work, or it is summarized mid-task.
- Effort changes how much the model thinks, and so how long a reply takes and how much it uses. It matters most for coding and long agentic work, least for routine steps.

## When to switch

- **At a phase boundary:** a new session, or a subagent given its own model and effort. Switching mid-session throws away the cache of what the session has read so far.
- **Check that the setting arrived.** The transcript records the model and effort each reply actually ran on (the digest's "model and effort" line, or `agentops effort`). An app setting that doesn't show up there didn't take effect.
