# GUI task benchmark — Savvy GRPO + state loop vs Savvy GRPO single-action

| Metric | Savvy GRPO + state loop | Savvy GRPO single-action | Delta |
|---|---:|---:|---:|
| Tasks passed | 35/40 | 18/40 | +17 |
| Success rate | 87.50% | 45.00% | +42.50 pp |
| Wilson 95% CI | [0.7389, 0.9454] | [0.3071, 0.6017] | |
| Mean steps per task | 3.9 | 6.2 | |
| Total actions | 156 | 248 | |
| Gate refusals | 3 | 1 | |
| Parse errors | 3 | 1 | |
| Lokahi receipts | 172 | 248 | |
| Ledger verified | True | True | |
| Wall time (s) | 254.3 | 255.4 | |

Paired: both pass 18, Savvy GRPO + state loop only 17, Savvy GRPO single-action only 0, neither 5; exact McNemar p = 1.5e-05.

| App | n | Savvy GRPO + state loop | Savvy GRPO single-action | Delta (pp) | Savvy GRPO + state loop steps | Savvy GRPO single-action steps |
|---|---:|---:|---:|---:|---:|---:|
| chat | 10 | 10/10 (100.0%) | 8/10 (80.0%) | +20.0 | 2.1 | 4.3 |
| files | 10 | 8/10 (80.0%) | 1/10 (10.0%) | +70.0 | 5.2 | 7.8 |
| mail | 10 | 8/10 (80.0%) | 4/10 (40.0%) | +40.0 | 4.3 | 6.7 |
| settings | 10 | 9/10 (90.0%) | 5/10 (50.0%) | +40.0 | 4.0 | 6.0 |

Runs: `benchmarks/gui_tasks/results/2026-12-27/state-loop` vs `benchmarks/gui_tasks/results/2026-12-27/savvy`.
