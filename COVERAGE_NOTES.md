# Kosmos Coverage Notes — Status Brief (2026-08-13)

## Current Objective
Execute four parallel tasks from stage handoff:
1. **s313**: RealExecutor (LLMPort + MemoryPort + repo_root) replacing NopExecutor
2. **s314**: POST /api/tektos/apply/{approval_id} + Apply button on /tektos/detail
3. **adr056**: ADR-056 §D3 no-op guard fix (empty query_vector → short-circuit smoke query)
4. **ui-flakes**: Investigate spec flakes 01/16/24 (scoped out per KNOWN_ISSUES)
5. **verify**: Full test suite run + coverage report

## Completed Work (this session)
- Read COVERAGE_NOTES.md (found at Neurolink-v2, created empty one for Kosmos)
- Read PROJECT_NOTES.md (not found), SESSION_HANDOFF.md, SESSION_HANDOFF_TEKTOS.md
- Read core Tektos modules: executor/loop.py (20.3k chars), goal_executor.py (19.5k), scaffolder.py (8.8k), ui/server.py (10.8k), ui/executor.py (NopExecutor), openspec/plan.py, openspec/parser.py, plugin.py, agent.py, intention/policy.py, goal_ledger.py
- Collected 350 tests across plugins/tektos/ (no pytest-cov installed)

## Key Technical Decisions
- RealExecutor must consume LLMPort, MemoryPort, and repo_root to replace NopExecutor
- New endpoint: POST /api/tektos/apply/{approval_id} with Apply button on /tektos/detail
- ADR-056 §D3 fix: short-circuit smoke query to honor empty query_vector
- UI spec flakes scoped out of immediate implementation per KNOWN_ISSUES

## File Paths
- Source: /home/rmholston/dev/kosmos/
- Tests: plugins/tektos/tests/
- Venv: /home/rmholston/dev/kosmos/.venv/bin/python -m pytest
- Backend: /home/rmholston/dev/kosmos/.venv/bin/python -m pytest plugins/tektos/ -v --tb=short
- Frontend: cd ui && npx playwright test --project=chromium

## Commands to Continue
```bash
cd ~/dev/kosmos
# Backend tests
/home/rmholston/dev/kosmos/.venv/bin/python -m pytest plugins/tektos/ -v --tb=short
# Install coverage
/home/rmholston/dev/kosmos/.venv/bin/python -m pip install pytest-cov
# Coverage report
/home/rmholston/dev/kosmos/.venv/bin/python -m pytest plugins/tektos/ -v --tb=short --cov=plugins.tektos --cov-report=term-missing

# Frontend tests
cd ~/dev/kosmos/ui && npx playwright test --project=chromium
```

## Branch: stage-3-13-tektos-intention
## HEAD: 14c7410 — stage 3.14b step 4 (TraceFeedPort emission)
