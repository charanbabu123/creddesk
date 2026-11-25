---
name: phase-done
description: Close out a CredDesk build phase once its acceptance criteria are met - run verify, update PROGRESS.md and docs/DECISIONS.md, record lessons in CLAUDE.md, and commit.
---

1. Run the `verify` skill. If anything fails, stop and report instead of continuing.
2. Update `PROGRESS.md`:
   - Set "Current phase" to the next phase.
   - Add an entry for the finished phase: what was built (at most 8 bullets), each acceptance criterion
     with pass/fail, metrics produced (label simulated or assumed numbers), known issues, and the first
     step of the next phase.
   - Keep the file under 150 lines by compressing older phase entries to 3 bullets each.
3. Append any architectural decision made in this phase to `docs/DECISIONS.md` as an ADR: context,
   decision, alternatives considered, consequences.
4. If a mistake happened that future sessions must avoid, add one line to "Rules learned" in `CLAUDE.md`.
5. Commit with a conventional message, e.g. `feat(phase-3): JSM intake and triage`. Don't push.
6. Show me the commit summary and remind me to run `/clear` before starting the next phase.
