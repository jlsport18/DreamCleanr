# Bi-monthly refactor sweep — 2026-12-15

**Result:** no actionable items found.

## Patterns surveyed

| Pattern | Finding |
|---|---|
| Duplicated boilerplate across small classes/modules | None found — no `*_scrapers/`, `connectors/`, `providers/`, or `engines/` directories; `models.py` uses a clean `_Dictable` base |
| Silent exception swallowing | Covered by Dec-02 sweep (cb778de) — all remaining narrow handlers are intentional |
| Long if/elif cascades (5+) | `summarize_family` policy chain (core.py:876–920) is a candidate but was skipped — see PR body |
| Pydantic models without Field descriptions | No FastAPI/Pydantic surface in the codebase |
| New modules without tests (last 2 weeks) | No new modules added — both recent commits touched existing files only |

## Test count

- 114 passed, 1 skipped (baseline; no changes made)

## Why the policy chain was skipped

`summarize_family` (core.py:876–920) has 7 branches + a fallback, making it a nominal candidate for
tuple-driven conversion. It was skipped because:

1. PR #48 tried a dict-based extraction and introduced a silent regression — `test_policy_tables.py`
   was added specifically to catch that class of regression.
2. Two branches are dynamically computed at call time (docker-active `recommended_action` depends on
   `daemon_state`; claude-inactive `allowed_actions` conditionally appends `prune_vm`), so a pure
   tuple-driven conversion would still need a two-stage lookup and would not be simpler.
3. The if/elif ordering is load-bearing (docker `residual_data_only` must precede the docker
   family catch-all); a dict or namedtuple table doesn't enforce this.
