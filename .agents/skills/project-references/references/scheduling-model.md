# Cron Schedule Proposal Model

Details for `scripts/cron-schedule-proposal.py`. The script is read-only: it
collects metadata, measures workloads, optimizes a proposal and writes a
Markdown report — it never edits workflow files.

## Load weighting

Each scheduled workflow is scored from 0 to 100 from four factors, each
normalized to 0–10:

| Weight | Factor                       | Measurement / points (0–10)                                                                                                      |
| -----: | ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
|   30 % | Docker pulls (Helm + images) | `pulls = compose images + local subcharts + OCI dependencies + app chart (1 if deploy)`; `min(10, pulls * 10 / 15)`              |
|   30 % | Integration tests            | Testcontainers in `pom.xml` = 4; compose file present = 3; `*IT.java` classes `min(3, n / 3)`; sum capped at 10                  |
|   20 % | GitHub cache                 | master Maven cache size from `actions/caches` in MB / 40; fallback 200 MB for Maven projects without a Maven cache; capped at 10 |
|   20 % | Runner load                  | `min(8, job minutes / 5) + min(2, peak parallel jobs / 6)`                                                                       |

- **Job minutes:** median sum of job durations from the last up to 3 successful
  `schedule` runs of the workflow (GitHub Actions Jobs API). If the workflow
  triggers `deploy-and-test-cluster.yml` (`Trigger-Deploy`), the median job
  minutes and peak parallel jobs of the last 3 successful deploy runs are added.
- **Peak parallel jobs:** maximum overlap of job `started_at`..`completed_at`
  intervals (matrix jobs count as parallel jobs).
- **Score:** `10 * (0.30 * pulls + 0.30 * it + 0.20 * cache + 0.20 * runner)`.
- **Categories:** A – Schwer ≥ 55, B – Mittel 35–54.9, C – Leicht < 35.
- **Matrix/high-parallel override:** workflows with peak ≥ 6 parallel jobs or
  ≥ 40 job minutes are treated as category A even if the weighted score is
  lower (e.g. a weekly multi-scenario e2e matrix).

Repo metadata is derived from the repository tree and selected files:
`helm-charts/charts/*/Chart.yaml` (local subcharts), `helm-charts/dependencies-Chart.yaml`
(OCI dependencies), `compose.yaml`/`docker-compose*.yml` images, `pom.xml`
(Testcontainers), and `*IT.java` files. Deploy chart pulls are only counted for
workflows that reference `deploy-and-test-cluster.yml`/`Trigger-Deploy`; Maven
build factors are not applied to unrelated meta workflows.

## GitHub capacity windows

GitHub-hosted runners are shared globally; contention peaks during US business
hours overlapping the European afternoon. Scheduled runs can also be delayed
significantly or dropped by GitHub under load, so exact minutes are unreliable.

| UTC window  | Window                                | Scheduling rule                            |
| ----------- | ------------------------------------- | ------------------------------------------ |
| 22:00–06:59 | **Off-Peak** (highest availability)   | preferred for A jobs and weekly/fixed jobs |
| 07:00–12:59 | **Transition**                        | A jobs allowed; B/C preferred              |
| 13:00–21:59 | **Peak** (US business + EU afternoon) | **no A jobs**; B/C only                    |

The optimizer penalizes non-off-peak placements by category weight and rejects
A jobs in the peak window as a hard constraint.

## Slot rules and optimization

- At most 3 scheduled runs per UTC hour and day group.
- A jobs run only alone or with C (never with B or a second A); at most 2 B per
  hour.
- Daily coverage: when enough daily entries exist, each hour gets at least
  `floor(daily entries / (cadence * 24))` daily jobs (no empty hours for daily
  schedules on cadence 1 or 2).
- Minutes are staggered within an hour (evenly spaced slots, ≥ 20 minutes apart
  where multiple jobs share a slot) to avoid top-of-hour/minutes stacking.
- Weekly/custom day fields are preserved; those jobs keep their day-of-week and
  are placed in off-peak hours with low load across day groups.
- Balancing uses weighted load (`job minutes × category factor` A 1.3 / B 1.0 /
  C 0.8), while the report displays plain job minutes.

## Cadence

`--cadence <days>` (or `--cadence daily`) applies to **daily** schedules
(`dom=*`, `dow=*`). Daily entries are assigned to `N` day groups and get a
day-of-month step pattern:

| Cadence   | Day group patterns           |
| --------- | ---------------------------- |
| 1 (daily) | unchanged `*`                |
| 2         | `1-31/2`, `2-31/2`           |
| 3         | `1-31/3`, `2-31/3`, `3-31/3` |
| N         | `1-31/N` … `N-31/N`          |

Cron semantics:

- Cron day-of-month step expressions reset at month boundaries (for example a
  `2-31/2` schedule runs on day 30 and then day 2 of the next month), so
  multi-day intervals are approximate, not calendar-exact.
- Weekly and custom day fields are not converted to a cadence; review their
  overlap with the day groups after applying.
- Cron is always UTC; the report displays local times in `--tz` (DST shifts the
  local time by one hour).

## Data sources and limits

- Owner/repo scope uses `gh` (workflows via Contents API, tree, selected files,
  `actions/caches`, Jobs API). `--local <dir>` reads workflows from local
  checkouts and still uses `gh` for repo metadata when the origin remote points
  to GitHub.
- Missing Maven cache (or no Maven project) uses the documented fallback/zero;
  cache sizes depend on CI configuration and can differ from dependency size.
- Compose image counts are declared images, not dynamically pulled Testcontainers
  images; Testcontainers presence is a binary flag.
- `--no-jobs` skips Jobs API measurements; missing job measurements fall back to
  a conservative 1 job-minute placeholder for scheduling.
- The optimizer is heuristic (greedy construction plus simulated annealing). It
  balances load and category/capacity constraints; it does not model GitHub's
  internal runner pool or other users' schedules.
