# SE-AI-VSM gap report

Date: 26 December 2026
Compared against: the novelty statement and the Final Project Wishlist v1.0 (24 December 2026)
Code state: branch `feature/react-ui` (uncommitted), based on `7bc020a`

## Summary

The structured-data path works: CSV log, validation, classification, KPIs, current-state map, what-if simulation and export. A flowchart image path with human review also works. The new process check compares the two, and map values can be traced to their source rows.

Two things in the proposed novelty are not there:

1. **No AI or machine learning.** Classification and bottleneck text are fixed rules. OCR (a pretrained model) is the only model used.
2. **No text, PDF or Word input.**

## Status by requirement

Status meanings: **Verified** = exercised by a test or a run. **Present** = code exists, not exercised for this report. **Partial**, **Missing**, **Conflict**.

| Area (wishlist section) | Status | Detail |
|---|---|---|
| Login, roles, no self-registration (4) | Verified | Portable mode only in the React app |
| Users change their own password (4.1) | Missing | Only administrator reset is exposed |
| Windows service mode (4, 12) | Partial | Old app only; not installed or checked on this machine |
| One integrated UI (5) | Partial | React has all screens; no project workspace, old app still exists |
| CSV event log (6) | Verified | Column mapping and validation |
| Excel (6) | Partial | Reads the first sheet only; no sheet selection |
| Flowchart image (6) | Verified | On the sample, one box had no readable label and needed review |
| BPMN and process-table importers (6) | Partial | Code exists, not connected to any screen |
| Text narrative (6) | Missing | |
| PDF, Word (6) | Missing | |
| Manual parameters (6) | Partial | Demand and shift time in simulation only; no inventory, uptime or changeover entry |
| Multiple files with conflict handling (6) | Missing | |
| Missing values stay unknown (7) | Present | Design rule in the engines |
| Source location per extracted item (7) | Verified | Flowchart extraction keeps image regions; map steps, gaps and totals trace to source rows |
| Domain classification (8) | Partial | Recognises nine fixed activity names; others become Unknown |
| Rework is NVA (8) | Conflict | Rework is Unknown unless marked as validated; wishlist says NVA by default |
| Current-state map (9.1) | Partial | Drill-down works; no information flow, inventory or changeover boxes |
| Variation and bottlenecks (9.2) | Verified | Heuristic candidates with limitations shown |
| Throughput, WIP (9.2) | Missing | |
| Filters (9.2) | Partial | Product family and order only |
| Process discovery (10) | Partial | One representative linear sequence; variants are not listed |
| Conformance (10) | Verified | Missing, extra, wrong-order and repeated steps; names are matched by the user; React app only |
| Plain-language explanations (11.1) | Partial | Fixed templates for bottlenecks only |
| Future-state scenarios (11.2) | Verified | Time and waiting reductions only; no re-sequencing or workload balancing |
| Offline operation (12) | Verified | React app walked through with all non-local connections blocked; installation still needs internet |
| PostgreSQL (13) | Present | Loader and schema exist; the app analyses files in memory and does not use it |
| Excel and CSV export (14) | Verified | |
| Map as image or PDF, analysis report (14) | Missing | |
| Tests (15) | Partial | 10 new tests pass. Last full run, before the React work: 481 passed, 8 failed, 8 skipped (7 need PostgreSQL or are a launcher test issue; 1 because app data now sits inside the project folder) |

## Items to fix before sharing (wishlist section 21)

- A hardcoded test-database password is still in `scripts/setup_test_db.py` and `sql/setup_test_db.sql`.
- `tests/specification/test_analytics.py` contains a path under another person's user folder.
- `pyproject.toml` asks for Python 3.14; the README says 3.11.

## Points the owner should know

- **The UI has been replaced on a branch.** Wishlist section 22 asks for owner approval first. Nothing is committed or pushed, and the old app is unchanged and still runs.
- **A second administrator exists locally.** `setup` created a portable account stored inside this project folder. Any earlier authentication database was not opened, moved or changed. It should not be treated as the project's preserved administrator.
- **Research scores are not evidence yet.** The perfect classification score comes from 10 synthetic events, with expert review pending.
- **The novelty document's maturity table is out of date.** Statistics, rule-based process discovery and what-if simulation exist in code, although they are not validated.

## Proposed plan

Ordered around the four central contributions.

| Step | Work | Contribution | Main risk |
|---|---|---|---|
| 1 | Done: conformance check | Verified process intelligence | Needs trying on real data |
| 2 | Done: trace map values to source rows. Still to do: "User-provided" and "Inferred" labels | Evidence-driven VSM | Low |
| 3 | Explanations: every statement tied to a metric, sample size and record, with observation, hypothesis and recommendation separated | Explainable VSM | Template text is explainable but is not AI; a local language model is a later option |
| 4 | Editable activity mappings, replacing the nine fixed names | Manufacturing-aware classification | Needs the owner's rule on rework |
| 5 | Inputs: connect the existing importers, then text, Word and PDF | Unified representation | Narrative extraction is error-prone and needs review screens |
| 6 | PDF report and map image | Demonstration | Low |
| 7 | Evaluation against baselines with annotated data | Publication | Needs real or expert-annotated data, which code cannot supply |

Steps 3 and 4 are the next ones.

## Decisions needed from the owner

1. Is the React interface approved as the application's UI?
2. Should explanations stay rule-based, or use a local offline language model?
3. Should rework count as NVA by default?
4. Which steps belong in the M.Tech demonstration?
