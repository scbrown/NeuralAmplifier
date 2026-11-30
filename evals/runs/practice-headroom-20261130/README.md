# Defensive-production headroom, 2026-11-30

The handwritten policy chooses the cheapest production action whose role contains
`defend`; other decisions fall through to the engine. Six serial game arms compare
that policy with passthrough on three saved states. All arms completed successfully.
Each pair has an identical baseline, RNG reseed 1 and 15 consecutive samples.
All 85 policy choices were accepted.

| Fixture | Military: control / policy | Difference | Energy: control / policy | Difference |
| --- | --- | --- | --- | --- |
| frozen-pod-seed1 | +4 / +4 | 0 | +110 / +125 | +15 |
| frozen-pod-t37 | 0 / +5 | +5 | +117 / +117 | 0 |
| frozen-pod-t40 | 0 / +7 | +7 | +121 / +120 | -1 |

The policy changes outcomes, but neither military units nor energy improves by at
least one on **every** fixture. This does not establish the headroom required to
start the authored loop under that admission rule. Population differences were
`+1, +1, 0`; base-count differences were `0, -1, -1`.

## Evidence and limits

[results.json](results.json) records all 90 numeric samples, the exact policy code,
decision summaries, source pins and fixture hashes. The included policy was
handwritten, with zero model calls. These are three states from one map, so the
result does not establish transfer to another map or verified-skill acceptance.

The runner's argument `15` yields **15 samples and 14 turn advances**: turns
32–46, 37–51 and 40–54. Future trials requiring 15 elapsed turns must account for
that sampling convention. The matched comparison here uses identical horizons.

Recompute every table entry from the committed samples, without a game or model:

```bash
python3 - <<'PY'
import json
from pathlib import Path

path = Path("evals/runs/practice-headroom-20261130/results.json")
data = json.loads(path.read_text())
for pair in data["pairs"]:
    print(pair["fixture"])
    for metric in ("military_units", "energy_reserves", "pop_total", "base_count"):
        c = pair["control"]["samples"]
        p = pair["policy"]["samples"]
        control = c[-1][metric] - c[0][metric]
        policy = p[-1][metric] - p[0][metric]
        print(metric, control, policy, policy - control)
PY
```
