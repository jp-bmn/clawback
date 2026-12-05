# Task: README (README agent)

**Start:** 2:00 PM; rerun after Joel's clean-workspace test at 3:30. **Writes:** `README.md` only. **Reviewer:** Joel.

Read `AGENTS.md`, then `docs/PRD.md` section "README specification" and follow its prompt and its 18 required sections, in order.

## Rules that matter most

- Take every command, environment variable, port and file path from the code, not the PRD. If they disagree, follow the code and list the mismatch in your final reply.
- Run every setup and test command you document in a clean shell. Fix the README if a command fails.
- Report test counts only from a run you performed, with the date and time.
- Leave "Results" as "not yet measured" until real numbers exist.
- Placeholders only for secrets and connection strings.
- List only sponsor tools that actually run in the code.

## Done when

`README.md` has all 18 sections, every documented command was run, and `python -m scripts.check_agent_paths` passes.
