# Decision views for practice-headroom-20261130

Inputs for preregistering the next practice trial. These files add no new results.

- `decision-views.jsonl`: the service decision log from the run, 128 rows. Each row has the
  surface, the chosen `action_id`, whether it was kept or fell through, and a bounded
  `view` with the offered `action_space` (id, action, cost, role). Surfaces:
  `base.hurry` 74, `base.production` 39, `faction.se` 14, `faction.tech` 1.
- `arm01.txt` .. `arm06.txt`: per-arm turn statistics as printed by the arm driver
  (energy, labs, bases, population, military units per turn). `../results.json`
  remains the scored record.

No save files or game assets are included.
