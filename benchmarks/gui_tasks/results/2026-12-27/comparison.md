# GUI task benchmark — Savvy vs Base

| Metric | Savvy | Base | Delta |
|---|---:|---:|---:|
| Tasks passed | 18/40 | 14/40 | +4 |
| Success rate | 45.00% | 35.00% | +10.00 pp |
| Wilson 95% CI | [0.3071, 0.6017] | [0.2213, 0.5049] | |
| Mean steps per task | 6.2 | 6.55 | |
| Total actions | 248 | 262 | |
| Gate refusals | 1 | 5 | |
| Parse errors | 1 | 5 | |
| Lokahi receipts | 248 | 262 | |
| Ledger verified | True | True | |
| Wall time (s) | 255.4 | 264.9 | |

Paired: both pass 13, Savvy only 5, Base only 1, neither 21; exact McNemar p = 0.21875.

| App | n | Savvy | Base | Delta (pp) | Savvy steps | Base steps |
|---|---:|---:|---:|---:|---:|---:|
| chat | 10 | 8/10 (80.0%) | 7/10 (70.0%) | +10.0 | 4.3 | 4.4 |
| files | 10 | 1/10 (10.0%) | 1/10 (10.0%) | +0.0 | 7.8 | 7.9 |
| mail | 10 | 4/10 (40.0%) | 4/10 (40.0%) | +0.0 | 6.7 | 6.7 |
| settings | 10 | 5/10 (50.0%) | 2/10 (20.0%) | +30.0 | 6.0 | 7.2 |

Runs: `results/savvy` vs `results/base`.
