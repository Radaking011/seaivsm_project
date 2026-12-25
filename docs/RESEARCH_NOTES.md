# Research notes: what the paper can claim today

Date: 26 December 2026. Numbers come from runs on this code; re-run them before citing.

## Implemented and tested

| Contribution | What exists |
|---|---|
| Unified representation | Event logs (any separator, suggested column roles), process documents and flowcharts, readings files |
| Verified process intelligence | Validation with rejection reasons, unavailable values never filled, traceable user corrections |
| Evidence-driven statistical and explainable VSM | Per-operation confidence intervals, Pareto, Kruskal-Wallis with effect size, control charts, random forest with SHAP |
| Scenario-based future state | What-if on observed or typed times, labelled hypothetical |

## A result already obtained

Public production log (Levy, 4TU, DOI 10.4121/uuid:68726926-5ac5-4fab-b873-ee76ea412399),
4,521 accepted events, 225 orders. 5-fold cross-validation split by order, seed 42:

| Predictor of operation duration | MAE (min) | RMSE (min) | R2 |
|---|---|---|---|
| Random forest | 105.8 | 154.9 | 0.32 |
| Median of the same operation | 108.1 | 167.9 | 0.20 |

MAE improves by about 2%, which the app reports as not clearly better. This is a usable
finding (context available in an event log explains little of the duration variation here),
not a success claim. It is one dataset and has no significance test yet.

## Do not claim

- Any classification accuracy: there are no independently reviewed labels.
- Confirmed bottlenecks: no demand or capacity data is loaded.
- Causes: statistics and SHAP describe association.
- Real improvement: scenarios are hypothetical.
- Novelty over published work: no literature comparison has been done.

## Needed before submission

1. Expert labels for activities (see `data/research/benchmark/README.md`), ideally two
   reviewers so their agreement can be reported.
2. Data from at least one real factory, with permission to publish.
3. A second public log, and a paired significance test of model against baseline.
4. Extraction accuracy measured on several process documents, not one.
5. A related-work review to establish what is new.
