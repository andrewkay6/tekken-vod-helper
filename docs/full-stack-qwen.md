# Qwen execution handoff

This change is a plan. Start with packet 00 in [the backlog](full-stack-packets.md).
Do not ask Qwen to implement the whole migration or load the whole controller.

## Per-packet workflow

1. A supervising agent selects one packet and reads only its relevant sources.
   Freeze concrete inputs, outputs, error cases and file allowlist before coding.
2. Write the behavioral tests first in a separate test-only change. Review them
   against legacy fixtures and the packet contract. A red run must fail for the
   intended missing behavior; unrelated import/syntax failures are not evidence.
   For extraction, characterization tests pass against the old behavior before
   adding equivalent tests for the proposed service interface.
3. Give Qwen only the packet brief, reviewed tests, compact contract, and necessary
   source slices. Target at most 8k input tokens (including tests), one behavior,
   and at most three production files. Split a packet if it exceeds this budget.
4. Implement without modifying the reviewed tests. Execute the targeted tests,
   then affected regressions, typecheck/build if frontend changed. Review the diff
   for copied GUI dependencies, changed output contracts and broadened scope.
5. Commit the green implementation and update a small ledger. If it fails, send
   only the failing assertion/trace and relevant files in a fresh context. Stop
   after two failed attempts and split or escalate the design decision.

Do not use skipped/xfail additions or rewritten expectations to make a migration
pass. Unexpected legacy behavior must be recorded and decided separately.
Use fake clocks, fake clients, temp directories and tiny generated media. CI must
not need credentials, a local LLM, OBS, YouTube access or a multi-hour recording.
Keep real native-window, codec and clean-machine acceptance results alongside tests.

## Packet brief template

```text
Packet: <ID and subpacket>
Goal: <one observable outcome>
Dependencies completed: <IDs and commits>
Frozen contract: <types, exact errors, state effects, timing/cancellation rules>
Read: <test files, small dependencies, explicitly extracted controller methods>
May modify: <exact production file allowlist>
Must preserve: <fixture names and behavior>
Must not modify: <reviewed tests, cutting policy, unrelated integrations>
Run: <exact targeted test command and affected regressions>
Done: <observable result and required manual check, if any>
Return: <diff/structured edits, brief assumptions, no new architecture>
```

The supervising agent owns architecture decisions and tests. Qwen implements the
bounded contract. Ask it to identify a missing contract rather than invent one.

## Existing local-model runner

`scripts/qwen_work_packet.py` already accepts a task, explicit context and write
allowlist, saves responses under ignored `build/work/qwen/`, and rejects
non-allowlisted writes. It is useful for small Python packets, but currently hard
codes Python 3.8/stdlib guidance in its system prompt. Do not send modern backend
or TypeScript packets through it unchanged. Update that guidance as a separate
reviewed tooling change once runtime versions are selected; do not remove its path
checks, allowlist or syntax validation. It does not validate TypeScript, execute
tests or substitute for diff review. Prefer small exact edits to complete rewrites.

For model connection instructions read `/var/home/andy/AI/LOCAL-LLMS.md` before
actually calling a local model. This planning pass does not require model calls.

## Progress ledger template

Keep this in `docs/full-stack-progress.md` when implementation begins:

```text
Current architecture revision:
Current runtime/library versions:
Packet/subpacket:
Prerequisites and input commits:
Test-contract commit and expected red result:
Implementation commit:
Targeted/affected checks and results:
Manual platform evidence:
Baseline exceptions (unchanged/resolved/new):
Decisions or blockers:
Next packet and its exact read/write scope:
```

At every handoff include this ledger plus only the current packet. Completed
packets are represented by their public interfaces and passing tests, not their
entire implementation history.
