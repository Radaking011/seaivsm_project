# SE-AI-VSM Research Evaluation Datasets & Provenance Documentation

## 1. Overview and Provenance Taxonomy

All datasets in this directory are structured for reproducible scientific evaluation of the SE-AI-VSM pipeline.
Every file explicitly documents its provenance according to the following research taxonomy:

- **`SYNTHETIC RESEARCH BENCHMARK`**: Controlled, mathematically verified synthetic test vectors created to benchmark algorithm accuracy under known boundary conditions.
- **`EXPERT-ANNOTATED BENCHMARK`**: Human manufacturing engineering reference annotations used as an independent evaluation ground truth.
- **`REAL INDUSTRIAL OBSERVATION`**: Actual field logs (e.g. `data/raw/` baseline files).

## 2. Directory Contents

| Filename | Purpose | Provenance | Ground-Truth Target |
| :--- | :--- | :--- | :--- |
| `01_sequential_manufacturing.csv` | 7-step discrete manufacturing order with known lead time (230m), active processing (160m), queues (70m), and PCE (32.61%). | SYNTHETIC RESEARCH BENCHMARK | Lead Time, 1D active processing, PCE |
| `02_multifamily_divergent_routes.csv` | Divergent routes across *Shafts* and *Brackets* product families. | SYNTHETIC RESEARCH BENCHMARK | Sequence discovery, routing divergence detection |
| `03_parallel_overlapping_operations.csv` | Overlapping parallel subassembly branches (Body and Actuator). | SYNTHETIC RESEARCH BENCHMARK | 1D interval union active processing math |
| `04_missing_timestamps.csv` | Missing start/end timestamps and missing duration values. | SYNTHETIC RESEARCH BENCHMARK | Graceful degradation and defensive imputation |
| `05_noisy_inconsistent_records.csv` | Deliberately corrupted records (negative durations, end < start, missing IDs). | SYNTHETIC RESEARCH BENCHMARK | 3-tier ingestion validation error rates |
| `06_small_sample_data.csv` | Single-order small-sample dataset ($N=1$). | SYNTHETIC RESEARCH BENCHMARK | Outlier suppression ($N < N_{\min}$), small-sample safety |
| `07_repeated_production_orders.csv` | Rework loops with repeated operations (*Intermediate Inspection*). | SYNTHETIC RESEARCH BENCHMARK | Repeat operation detection and chronological queue pairing |
| `08_known_bottleneck_scenario.csv` | Heavy CNC milling pace-maker (90m cycle vs 60m customer takt). | SYNTHETIC RESEARCH BENCHMARK | Bottleneck identification and takt demand gap |
| `expert_annotation_template.csv` | Standardized template for independent manufacturing expert review. | EXPERT-ANNOTATED BENCHMARK | Lean value classification ground truth |
| `ground_truth_reference.json` | Independently calculated mathematical reference answers. | MATHEMATICAL REFERENCE | MAE, RMSE, sequence accuracy |

## 3. Strict Safety and Scientific Boundaries

- These research benchmarks are isolated in `data/research/` and are never loaded into the production database `seaivsm_db`.
- Synthetic benchmarks are never represented as real industrial field observations.
- Machine availability/uptime is explicitly noted as unmeasured in standard shop floor timestamp logs.
