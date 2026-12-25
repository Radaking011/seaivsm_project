# SE-AI-VSM technical inspection (Phase 1)

Date: 26 December 2026. Branch `feature/react-ui` (uncommitted, based on `7bc020a`).
Compared against the Master Development Specification. Supersedes the status table in
`GAP_REPORT.md`, which predates PDF and Word input.

## 1. Summary

The structured-data path works end to end and has been tested up to 400,000 rows: upload,
validation, rule-based classification, KPIs, current-state map, what-if simulation and export.

Against the specification there are four large gaps: **no AI/ML model, no explainable AI,
no inferential statistics and no PDF report**. There are also four defects that affect whether
results can be trusted. Those should be fixed before anything is added.

## 2. Defects to fix first

| # | Defect | Evidence | Effect |
|---|---|---|---|
| D1 | For a file without times, the React app fills in 10 min per step, 5 min waiting, and **guesses VA/NNVA/NVA from the step name**. The guesses are sent as if the user had declared them. | `frontend/src/components/FlowSteps.tsx:14-27`; reproduces the 2h40m, 1h50m, 50m and 31.3% in specification section 14 | A made-up efficiency figure. The rules engine itself returns UNKNOWN for all 11 wheel hub steps. |
| D2 | The "Example times" warning comes from the file name. It is missing from exports, and disappears once step times are typed in even though the 5 min waits are still placeholders. | `FlowSteps.tsx:43`, `App.tsx:124`, `api/extra.py` `export_frames` | Placeholder results can leave the app unmarked. |
| D3 | A user's VA/NNVA/NVA choice replaces the class but keeps the old rule id and reason. | `api/main.py` `declared` | The audit trail contradicts the result, and nothing records who decided. |
| D4 | The research benchmark derives the classifier's evidence flags from the same text column that justifies the expected label, on 10 synthetic rows. | `src/research_evaluation.py`, step 2 of `run_complete_research_benchmark` | The classification score is circular and **must not be published**. |

D1 and D2 were introduced during the React work.

## 3. Model inventory

| Model or engine | Type | Purpose | Training data | Status |
|---|---|---|---|---|
| RapidOCR (ONNX) | Pretrained neural OCR | Read text in flowchart pictures | Pretrained by its authors; not trained here | Implemented and used. Not evaluated on this project's documents |
| Shape extractor (OpenCV) | Hand-written image processing | Find boxes and arrows | None | Implemented and used |
| `ValueClassificationEngine` | Fixed if/else rules on 9 exact activity names | VA/NNVA/NVA/UNKNOWN | None | Implemented and used. Other names are always UNKNOWN |
| `detect_bottlenecks` | Fixed thresholds | Flag candidate steps | None | Implemented and used |
| `calculate_activity_statistics` | Descriptive statistics and IQR outliers | Per-activity summary | None | Implemented and used |
| `FutureStateSimulator` | Deterministic arithmetic | What-if times | None | Implemented and used |
| Specification analytics (`src/specification/analytics.py`) | Graph calculations | Routes, parallel and rework paths | None | Implemented and tested; reached only through the diagram path |

**There is no trained predictive model**, so there is no training pipeline, stored model,
model evaluation, feature importance or SHAP. scikit-learn, SciPy and SHAP are not installed.

## 4. Gap analysis

| Area | Existing | Missing | Recommended |
|---|---|---|---|
| React frontend | 12 screens, themed to the owner's reference, offline | URL routing, projects, multiple-file upload, upload progress, duplicate detection, charting library, frontend tests | Add as each feature needs it; keep the design |
| Statistics | Mean, median, standard deviation, min, max, quartiles, CV, IQR outliers | Mode, percentiles, correlation, regression, hypothesis tests, control charts, confidence intervals, capability, Pareto, time series | SciPy and statsmodels, each with sample-size and assumption checks |
| AI/ML | OCR only | Every predictive task in section 5 | See section 6 |
| Explainable AI | Rule id and reason per event; bottleneck reason and limitation | SHAP, importance, calibration, review and approval records | Extend the existing reasons; SHAP only on a real trained model |
| Document intelligence | CSV, Excel, PDF tables, Word tables, images, flowcharts | Scanned-PDF table OCR, text files as narrative, multi-file merge, page and cell references for table values, corrections kept apart from source | Section 5 |
| Data quality | Row validation, rejections with reasons, UNKNOWN class | The eight value states of section 8, unit and conflict checks | One status field carried with every value (fixes D1-D3) |
| Current-state VSM | Linear process map, waiting, timeline, filters, source tracing | Information flow, WIP, inventory, setup, availability, operators, zoom and pan, variants | Show a field only when the source has it |
| Bottlenecks | Candidates with reasons. "Confirmed" exists in code but no screen supplies takt or capacity | "Potential constraint" and "Unknown" categories, demand input | Add the inputs and two categories |
| Simulation | Time and waiting reductions, takt input, comparison | Batch, WIP, operators, availability, capacity, sequence, saved scenarios, predictive scenarios | Scenarios are lost on restart; save them first |
| KPIs | Lead, processing, waiting, PCE, rework count | Takt on the map, throughput, availability, OEE, WIP, first pass yield, defect and scrap rates; formula and inputs per KPI | Add only where inputs exist |
| Recommendations | Fixed investigation text on bottlenecks | Evidence, benefit, difficulty, risk, KPI and measurement method | Template engine over verified findings |
| Exports | Excel and CSV | PDF report, map image, most of the 17 worksheets | After the values carry status |
| Security | Login, roles, lockout, password hashing, sign-in audit, host and content-security rules | Self password change, audit of corrections and analyses; test database password written in `scripts/setup_test_db.py` and `sql/setup_test_db.sql` | Remove the password before sharing |
| Testing | 506 pass, 8 fail, 8 skip | Extraction accuracy tests, frontend tests | Keep every existing test |

The 8 failures existed before this round: 6 need a PostgreSQL test database, 1 is the portable
launcher test and 1 expects app data outside the project folder.

Other items: `pyproject.toml` asks for Python 3.14 while the app runs on 3.11, and
`tests/specification/test_analytics.py` contains a path in another person's user folder.

## 5. Wheel hub baseline (section 14)

`Process-Flow-EML2322L-020-R1.pdf`, 35 pages.

| Required | Result today |
|---|---|
| 11 operations in order, with codes | **Pass** |
| No cycle or waiting times invented by the extractor | **Pass** (all empty) |
| No real KPI from this document alone | **Fail** (D1, D2) |
| Descriptions, inputs, outputs, equipment | Read as tables, **not linked to operations** |
| Control method, KC and SC characteristics, tolerances | Read as tables, **not linked or interpreted** |
| Centre bore and bolt holes marked safety-critical | **Not recognised**, although the PDF has SC-001 and SC-002 |
| Department | The PDF has no department column. It has "Responsible", so department should show as unavailable |

The descriptive columns are split across page ranges (pages 8-14, 15-21, 22-28, 29 onward),
so they must be joined back to the 11 operations by row order, with page references kept.

## 6. What AI can honestly be built

| Task | Data available | Verdict |
|---|---|---|
| VA/NNVA/NVA classification | 10 synthetic labelled rows | Not trainable. Keep rules until an expert labels real activities (a few hundred as a working target) |
| Cycle-time prediction | Public 4TU production log, 4,543 events, 225 orders | Feasible as a research experiment, labelled as public data and not this factory. SHAP applies here |
| Anomaly detection | Any timed log | Feasible with statistical methods first |
| Bottleneck prediction, delay risk | No confirmed reference labels | Not yet |

## 7. Plan

| Step | Work | Specification phase |
|---|---|---|
| A | Fix D1-D4. Give every value a status (measured, user-provided, example, unavailable) | Before Phase 3 |
| B | Join the wheel hub details to operations, with page references and review screen | 3 |
| C | Statistics: percentiles, confidence intervals, control charts, Pareto, correlation, tests | 4 |
| D | Cycle-time model with train/test split by order, then SHAP | 4 and 5 |
| E | Bottleneck categories, KPI formulas and inputs, recommendations | 6 |
| F | Saved and predictive scenarios | 7 |
| G | PDF report, Excel worksheets, evaluation records | 8 |
| H | Full regression and offline check | 9 |

New libraries (SciPy, statsmodels, scikit-learn, SHAP, ReportLab) need one internet download
into `.venv`; the app stays offline afterwards.

## 8. Needed from the owner

1. Approval to start step A.
2. Whether to use the public log for the prediction experiment.
3. Real operation times, demand and shift hours for the wheel hub, if they exist.
4. An expert to label activities, if machine-learned classification is required.
