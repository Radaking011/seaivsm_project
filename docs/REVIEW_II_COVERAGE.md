# Review II slides compared with the application

## Architecture layers (slide 10)

| Layer | Status | Where, and limits |
|---|---|---|
| 1. Multi-source input | Built | Data upload: CSV, Excel, PDF, Word, images, typed process text, steps added by hand. |
| 2. Processing and extraction | Built | OCR and flowchart recognition, data cleaning, suggestions the user confirms. Text is read by rules, not by a language model. |
| 3. Manufacturing domain intelligence | Built | Insights: keyword ontology (category and resource type). Unrecognised names stay "Unmapped". |
| 4. Process discovery and verification | Built | Process discovery: Alpha, Heuristic and Inductive miners (PM4Py) with fitness and precision. Process check: conformance with a flowchart. Mining uses the 15 most frequent operations and at most 500 orders. |
| 5. Automated VSM | Built | Value stream. |
| 6. Statistics and process intelligence | Built | Descriptive statistics, control charts per operation, hypothesis test, VA/NNVA/NVA, bottleneck ranking with bootstrap intervals. |
| 7. AI interpretation | Built | Insights: summary and recommendations written from the figures by fixed rules. SHAP for the cycle-time model. |
| 8. Future-state optimisation | Built | Future state: conservative, moderate and aggressive scenarios, future-state map, SimPy capacity simulation. It compares plans; it does not search for an optimum. |
| 9. Output | Built | Screens, bottleneck ranking, recommendations, PDF report, Excel and CSV. |
| Data management | Differs | The web application keeps files in memory and history in local files and SQLite. PostgreSQL is used only by the earlier loader. |
| Cross-cutting | Partial | Sign-in, roles, audit trail (file fingerprints). No monitoring service. |

## Software listed (slide 9)

| Item | Status |
|---|---|
| Python, FastAPI, React, PM4Py, scikit-learn, SimPy, Git | Used |
| PostgreSQL | Not used by the web application |
| Plotly | Not used; charts are drawn by the application itself |
| Docker | Not done |

PM4Py is licensed AGPL-3.0. Software that includes it and is distributed or offered over a network
must make its source available under the same terms.

## Not yet demonstrated (slide 11, step 9)

Comparison with a manual reference (extraction, map and explanation quality) needs reference maps and
ratings prepared by people. None exist yet, so no accuracy figure should be claimed.
