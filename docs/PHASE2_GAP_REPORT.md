# Next phase: what exists and what is missing

Inspection of branch `feature/react-ui` at commit `2ac0f73`. No code was changed.
The phase document received stops partway through section 5, so section 5 is only partly assessed.

Status: **Done** = works now. **Partial** = exists with the limits stated. **Missing** = not built.

## 1. Statistical analysis

| Requirement | Status | Notes |
|---|---|---|
| Mean, median, standard deviation, quartiles, percentiles | Done | Variance is not reported. |
| Confidence intervals | Done | For the mean only. |
| Correlation | Partial | Files of readings only, not production logs. |
| Hypothesis tests between operations | Partial | Kruskal-Wallis says whether any operation differs, not which pairs. |
| SPC and control charts | Partial | Individuals chart only, and only for files of readings. Production logs have none. No chart selection. |
| Pareto | Done | Processing time by operation. |
| Variation and stability | Partial | Coefficient of variation and trend; no per-operation stability check in logs. |
| Outliers and anomalies | Partial | Outliers are counted (1.5 × IQR) but not listed. |
| Assumption checks | Partial | Normality and dependence between neighbouring readings are checked. The test on logs does not state that it assumes independent values. |
| Statistical vs practical importance | Partial | An effect size is shown; there is no practical threshold. |
| No results from too little data | Done | Minimum sample sizes are enforced. |

## 2. Explainable AI

| Requirement | Status | Notes |
|---|---|---|
| SHAP from the trained model | Done | |
| Global importance | Done | |
| Individual explanations | Partial | Four fixed examples (two worst, two best). The user cannot choose an operation or order. |
| Actual vs predicted | Partial | Text for the four examples only; no chart. |
| Uncertainty | Missing | No prediction interval. Per-fold error is computed but not shown. |
| Limitations, no claim of causation | Done | |
| Why an operation is a bottleneck | Partial | Explained by the rules, not by a model. |

## 3. Predictive models

| Requirement | Status | Notes |
|---|---|---|
| Cycle-time prediction | Done | Random forest. |
| Baseline, split by order, cross-validation, MAE/RMSE/R², leakage control | Done | |
| Data used for training is shown | Partial | Orders and events are shown; no data-quality measure. |
| Waiting-time prediction | Missing | Possible from the gaps between timestamps. |
| Delay prediction | Missing | Needs due dates, which the data seen so far does not have. |
| Bottleneck risk prediction | Missing | Needs recorded bottleneck outcomes to learn from. |
| Forecasting | Missing | Needs a long, continuous history. |
| Experimental vs production-ready label | Missing | |

On the one real public log tested (225 orders), the cycle-time model was not clearly better than the operation median.

## 4. Predictive future-state VSM

| Requirement | Status | Notes |
|---|---|---|
| Change cycle, setup and waiting time | Done | Production logs. Process documents allow cycle and waiting time. |
| Available time and demand | Partial | Used for takt time only. |
| Capacity, batch size, number of resources | Missing | |
| Current vs future comparison | Done | |
| Effect on bottlenecks | Partial | Remaining bottlenecks are listed; there is no risk score. |
| Assumptions shown | Done | |
| Conservative, moderate, aggressive scenarios | Missing | Two presets and a custom scenario exist. |
| Model connected to the simulation | Missing | The simulation is arithmetic on observed times. |
| Simulated values labelled | Done | |

## 5. Bottleneck detection (document cut off)

The rules already flag: longest cycle time, above the 75th percentile, high variability, waste-dominated,
queue build-up, repeated operations, and exceeding takt time when demand is given. Missing: measured WIP,
resource capacity and utilisation, and a combined score.

## Proposed order

1. **Future state (section 4):** three scenario levels, then demand, resources and capacity using stated
   formulas. It needs no new training data. Batch size should wait: its effect cannot be calculated without
   setup times and a rule for how batches queue.
2. **Explanations (section 2):** actual vs predicted chart, prediction interval, choose any operation.
3. **Statistics (section 1):** control charts and correlation for logs, pairwise comparisons, outlier list.
4. **New models (section 3):** waiting time first. The others need data that is not available yet.

## What limits this phase

Models and validation need more real production logs with order, operation and timestamps, ideally with
due dates, machine counts and demand. Without them, new predictive features would be experimental.
