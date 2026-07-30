# Requirement — flow canary: a tiny, honestly-verifiable calculator upgrade

Extend `src/calc.py` with:

1. `sub(a, b)` — subtraction.
2. `div(a, b)` — division that raises `ValueError("division by zero")` on a
   zero divisor (never `ZeroDivisionError`).
3. A `tests/test_calc.py` (stdlib `unittest`) covering add/sub/div including
   the zero-divisor error path — this is also what the charter eval gate runs.

Constraints:

- Pure stdlib; no new dependencies, no packaging changes.
- Do not touch `.gitignore` or anything under `docs/` except nothing — the
  plan's `do_not_touch` should protect `docs/**`.
- Keep the public function names exactly `add`, `sub`, `div`.

Done means: the eval gate (`python -m unittest`) is green, QA reproduces the
error-path behavior by execution, and the diff contains nothing beyond the
scope above.
