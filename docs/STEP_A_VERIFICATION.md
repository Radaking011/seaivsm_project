# Step A verification report

Date: 26 December 2026. Branch `feature/react-ui`. Nothing committed or pushed; no database touched.
The code before Step A is saved in `.local/baseline_stepA/` for comparison.

## 1. What was fixed

| Defect | Before | After |
|---|---|---|
| Invented times and classes | Wheel hub PDF: 10 min per step, 5 min waits, classes guessed from names, giving lead 2h40m, processing 1h50m, waiting 50m, efficiency 31.3% | All 11 cycle times, 10 waits and 11 classes unavailable; no totals |
| Typed cycle times | Placeholder waits stayed, warning disappeared, lead and efficiency shown | 11 x 10 min typed: processing 1h50m only. Waiting, lead, value-added and efficiency say what is missing |
| Warning | Depended on the file name; absent from exports | Built by the server; on every analysis screen, a `Data Quality` sheet in Excel and a column in CSV exports |
| Changed classification | New class kept the old rule id and reason; no history | Rule id `USER-DECLARED`, new reason, rule result kept in `baseline_*` columns, history with user and time |
| Classification score | 10 synthetic items, weighted F1 1.000 (predictions built from the column that justified the label) | `NOT_EVALUATED`: there are no independently reviewed labels |

A document with no log now goes to its own "process definition" path. It is no longer turned
into a timestamped log.

## 2. Rules applied to documents

- Processing time: every operation has a cycle time.
- Waiting time: every transition has a waiting time (a typed 0 counts).
- Lead time: both of the above. Assumes one unit passing through in order, without overlap.
- Value-added time: every cycle time and every class. Efficiency: all of the above.
- A scenario only reduces times that exist. It cannot create a missing one.

## 3. Independent benchmark methodology

- `data/research/benchmark/events_evidence.csv`: facts recorded per activity, with the source
  document. A file containing a class column is refused.
- `data/research/benchmark/reference_labels.csv`: class, reviewer, date, `REVIEWED`.
  Rows without a reviewer or that status are ignored.
- Predictions are made from the evidence file before labels are joined.
- The unchanged rule engine is the identified baseline (`rules-baseline-<rule version>`).

**Result: no score.** Both files contain headers only. A qualified reviewer who has not seen
the rules must supply the labels. The old synthetic file is kept but not used for scoring.

## 4. Wheel hub extraction

| Item | Before | After |
|---|---|---|
| Operations in order, with codes | 11 names, codes dropped | 11 with codes |
| Description, inputs, outputs, equipment, control method | Not linked | 11 of 11, with page numbers |
| Responsible role | Not linked | 11 of 11 (last two pages have no table lines; read from page text) |
| Department | Not linked | Unavailable: the PDF has none |
| Safety critical | Not recognised | SC-001 (step 4); SC-002, SC-003 (step 6); SC-001/002/003-IPI (step 8); SC-001-FI, SC-002-FI (step 10) |

- KC and SC types are copied from the document. Nothing is inferred from wording or symbols.
- Matching is by row position across page ranges, used only when a column group has exactly
  11 rows. Each value records this and its page. **An engineer should check the matching.**
- **The final inspection list (page 27) is cut off in the PDF itself.** Complete entries are
  kept and the list is marked incomplete. An SC-003-FI, if the original sheet has one, is not
  in the readable part. Please check the original Excel.
- Equipment, inputs and similar are kept as the document's text, not split into items.
- Linking was tested on this PDF and a small spreadsheet, not on other layouts.

## 5. Tests

New: `tests/test_reliability.py`, 17 tests.

| Requirement | Tests |
|---|---|
| Missing cycle and waiting times | `test_no_times_means_no_totals`, `..._typed_cycle_times_...`, `..._one_missing_waiting_time_...`, `..._efficiency_needs_every_class`, `..._complete_inputs_...`, `..._scenario_cannot_fill_...` |
| Manual corrections | `..._manual_class_replaces_the_rule_explanation_...`, `..._document_class_corrections_...` |
| Warnings in Excel | `..._document_without_times_...`, `..._document_scenario_...`, `..._log_warnings_reach_...` |
| Benchmark independence | `..._predictions_do_not_depend_...`, `..._only_reviewed_labels_...`, `..._shipped_benchmark_reports_no_score` |
| Linking and wheel hub | `..._columns_beside_...`, `..._cut_off_characteristic_list_...`, `test_wheel_hub_regression` |

The wheel hub test reads `.local/fixtures/` (or `WHEEL_HUB_PDF`) and is skipped elsewhere,
because the PDF is not stored in the repository.

**Full suite: 523 passed, 8 failed, 8 skipped.** Before Step A: 506 passed, same 8 failed.
No existing test was changed or removed. `tests/conftest.py` is new: it stops tests writing
history into the project.

| Failing test | Error | Cause |
|---|---|---|
| 5 in `test_guard_test_db.py`, 1 in `test_ingestion_test_db.py` | `.env.test` not found | No PostgreSQL test database here |
| `test_portable.py` launcher test | No module named `pwd` | Failed before this work; not investigated further |
| `test_auth.py::test_08_...outside_repository...` | Auth folder is inside the repository | This machine keeps app data in the project folder (no-C:-drive rule) |

The 8 skips are database tests in `test_value_classification.py`.

## 6. Performance

| Check | Before Step A | After |
|---|---|---|
| 80,000 rows: analysis, export (API) | 9.2 s, 16.8 s | 8.4 s, 15.8 s |
| 400,000 rows: analysis, map, export (API) | 44.6 s, 21.6 s, 84.3 s | 42.7 s, 22.6 s, 84.3 s |
| 400,000 rows: click to map (browser) | 67 s | 68 s |

Order totals match the independent calculation (0 wrong at 50,000 orders). Engine results on
the comparison datasets are identical. Browser run with outside connections blocked: none attempted.

## 7. Files changed in Step A

New:
`src/process_definition.py`, `src/step_details.py`, `src/correction_log.py`,
`src/classification_benchmark.py`, `frontend/src/pages/ProcessPages.tsx`,
`data/research/benchmark/` (README and two header-only CSVs), `tests/test_reliability.py`,
`tests/conftest.py`, this report.

Changed:
`src/research_evaluation.py`, `api/main.py`, `api/extra.py`, `frontend/src/App.tsx`,
`frontend/src/api.ts`, `frontend/src/components/FlowSteps.tsx`, `frontend/src/pages/Upload.tsx`,
`frontend/src/pages/Research.tsx`, `frontend/src/styles.css`, and `frontend/dist` (rebuilt).

The rule engine, ingestion and KPI engines were not changed in Step A.

## 8. Behaviour changes and limits

- A flowchart or process sheet no longer fills KPIs or a future state until real times are entered.
  This replaces the earlier example-value behaviour.
- Process check, value tracing and the what-if simulator need a production log.
- Classification history is a local file, `.local/history/classification_history.jsonl`. It is
  not in a database and is not tamper-proof. Back it up if it matters.
- History is matched by file name, so a renamed file starts a new history.
- There is no screen for changing classes on a production log; the API supports it.
- A stated class is marked `pending_review`. There is no approval step yet.
- The old Streamlit app was not changed, apart from showing "Unavailable" for the classification score.
