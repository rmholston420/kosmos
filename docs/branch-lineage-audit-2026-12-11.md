# Kosmos branch-lineage audit — 2026-12-11

Read-only audit (`git cherry <main> <branch>` patch-id equivalence) of all 21 local
branches vs `main`. Purpose: feed the stage-3-13 merge decision (top-10 item #7).

## Key structural fact

`stage-3-13-tektos-intention` is a **superset** of `stage-1-6-p3-code`: all 15
genuinely-missing commits of p3-code are present in stage-3-13 (identical SHAs
`cf7bc04..e416d57`, ADR-076 D1–D6.5). stage-3-13 then continues with 32 more
commits (Stage 3.13–3.14b: Tektos intention, APEX SqliteStorage, SandboxProvider
port, bwrap worktree executor, ColossusResourceGuard, executor loop, /execute+/diff
UI, TraceFeed wiring, goal-execution stack).

## Genuinely-missing commits per branch (patch-id absent from main)

| Branch | Missing | Notes |
|---|---|---|
| stage-3-13-tektos-intention | 47 | Superset of p3-code (15) + 32 Stage 3.13–3.14b. Tip 2026-12-11 (rebased fresh this session). |
| stage-1-gui-shell | 9 | Stage 1 GUI shell ADR-057+067 + 8 fixups |
| stage-1-6-p3-code | 15 | **100% subsumed by stage-3-13 → DELETED** |
| stage-1-6-p1-code | 5 | ADR-074 D1–D5 semantic memory + graph viz |
| stage-1-5-adr-072-ratify | 4 | ADR-072 ratification wave F |
| hotfix-gnosis-graph-visibility | 5 | gnosis 3D graph UI fixes + events-ws envelope unwrap |
| pr-7 | 4 | Stage 6.5.6 Tektos kernel mount + /api/tektos/turn |
| pr-8 | 4 | Stage 6.5.7 Gnosis retrieval surrogate |
| pr-3 | 3 | Stage 6.5.1+2 Phrouros wire + resource seed |
| pr-10 | 2 | Stage 6.5.9 GUI enablement kernel |
| pr-2 | 2 | Stage 6.5 Zetesis kernel mount |
| pr-6 | 2 | Stage 6.5.5 Approval resolve endpoints |
| pr-9 | 2 | Stage 6.5.8 Tektos UI kernel mount |
| stage-1-5-wave-e-polish | 2 | ADR-071 polish |
| hotfix-sidebar-zetesis-duplicate | 1 | sidebar de-dupe |
| hotfix-zetesis-ollama-api-key | *** sentinel seeds | |
| adr-073-embeddings-port | 1 | ADR-073 authored (Proposed) |

**Deleted this session (verified safe):** `pr-4`, `pr-5`, `stage-1-6-p1-hotfix-graph-limit`
(patch-ids present in main) and `stage-1-6-p3-code` (identical SHAs inside
stage-3-13). 21 → 18 local branches.

## Merge implication for stage-3-13

**OPERATOR JUDGMENT (2026-12-11): stage-3-13 and the forge-oh
coder-planner-rebench lineage are DEFUNCT / SUPERSEDED — do not merge, do not
revisit.** main has since advanced to Stage 14.11 (Tektos-Ultima GUI in the
shell sidebar, `f2d371a`), well past the Stage 3.13–3.14b executor work. The
merge analysis below is historical reference only.

- main is **158 commits ahead** of stage-3-13's fork point (lineages diverged
  early August; main carried the August-10+ work).
- stage-3-13's 47 genuinely-missing commits are **not** on any other surviving
  branch except the 15 shared with (now-deleted) p3-code → **stage-3-13 is the
  sole carrier of Stage 3.13–3.14b (executor loop, sandbox, resource guard)**.
  Losing it loses the Tektos-executor lineage.
- A direct `merge stage-3-13` will be a large 3-way merge (158 vs 47 divergence,
  August-era file states on both sides). Recommended: **branch-level rebase
  attempt first** (`git rebase main` on a throwaway branch of stage-3-13);
  expect conflicts concentrated in kernel/app.py, ui mount, ADR numbers.
  If rebase conflicts > ~15 files, fall back to cherry-pick of the 32
  Stage-3.13+ commits (the 15 ADR-076 commits may already be functionally
  superseded on main and can be dropped patch-by-patch).
- Other 17 surviving branches: small (1–9 commits each). Candidates for
  cherry-pick into main if the fixes still matter:
  - `hotfix-gnosis-graph-visibility` (5) — UI fix class, likely still relevant
  - `stage-1-6-p1-code` (5) — ADR-074 semantic memory; check if main's memory
    work covers it
  - `stage-1-gui-shell` (9) — may be fully superseded by main's UI; verify by
    content, not by patch-id (UI files churned heavily on main)
  - pr-2/3/6/7/8/9/10 + stage-1.5/1.6: Stage-6.5/1.5 lineage — superseded if
    main's kernel now ships the equivalent mounts (spot-check `kernel/app.py`)

## forge-oh companion audit (same session)

- 11 `agent/screenshots-*` branches deleted (tips verified 100% image files, 0
  non-image changes; 2026-08-03/06 visual-tour captures).
- Remote-only slices vs main: `slice/coder-planner-rebench` = **52 genuinely
  missing** (Path E/F bench harness, ADR-013 ratifications, F.3 SWE-bench
  harness) — the substantive one; `audit/frontend-backend-parity` = 1 (ADR-010
  audit doc); `slice/stage1-reconciliation-v1` = 2; `slice/dual-mode-routing-adr`
  = 0 (superseded).
- Decision needed: whether coder-planner-rebench's bench harness + ADR-013
  lineage should land on main or stay a reference branch.
  **RESOLVED (2026-12-11, operator): defunct/superseded — leave as frozen
  remote reference, do not merge.**

## Rigpa-LMS companion cleanup (same session)

- 31 merged local branches deleted via `git branch -d` (refused-unless-merged
  construction): 51 → 20 local branches.
- **Remote cleanup DONE (2026-12-11):** local remote-tracking refs were badly
  stale (76 cached vs 15 true). Authoritative `git ls-remote` = 15 branches;
  56 merged-into-main refs deleted via two `git push origin --delete` batches
  (56 + 11-remainder). Final remote = **4** branches (main + 3 genuinely
  unmerged: chore/governance-backend-validation +1, feat/spectacular-login-screen
  +1, slice-5.11-frontend +2). keep-set ∩ delete-lists = 0 (disjoint by
  construction, re-verified). 11 local unmerged branches preserved as the
  recovery safety net. LESSON: always re-derive the delete set from
  `git ls-remote` (authoritative), never from stale `git branch -r` tracking
  refs — `git fetch` does not auto-prune vanished remote refs.
