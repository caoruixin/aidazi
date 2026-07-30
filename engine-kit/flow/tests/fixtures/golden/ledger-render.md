### Round history (engine round-ledger — authoritative)

| Round | Findings (id [sev] status) | Dispositions this round | Open blocking after |
|---|---|---|---|
| 1 | PR-1 [P0] open; PR-2 [P2] open | PR-1 new; PR-2 new | 1 |
| 2 | PR-1 [P0] open; PR-2 [P2] fixed; PR-3 [P1] open | PR-2 open→fixed; PR-3 new | 2 |

Open findings (address each one, or respond to it explicitly):
- PR-1 [P0] first seen R1
- PR-3 [P1] first seen R2

Scope manifest (engine-enforced envelope):
- plan sha256: `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`
- locked decisions:
  - use sqlite
- do_not_touch:
  - src/**
- deliberately not delivered:
  - dark mode

Environment fixtures / known pitfalls:
- db: use the seeded sqlite file
