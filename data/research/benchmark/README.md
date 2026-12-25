# Value classification benchmark

No score exists yet, because no item has been labelled by an independent reviewer.

## How to add reference data

1. `events_evidence.csv`: one row per activity. Someone records, from routing sheets,
   quality records and the like, which facts are true (`1`) and names the document in
   `evidence_document`. This file must not contain any class.
2. `reference_labels.csv`: a manufacturing expert who has **not** seen the rules or their
   output gives each `item_id` a class (VA, NNVA, NVA or UNKNOWN), with `reviewer`,
   `review_date` and `review_status` = `REVIEWED`. Rows without these are ignored.
3. Open Research in the app and press Re-run.

The rules never see the label file. They are the identified baseline
(`rules-baseline-<version>`), to be compared with any later model on the same items.

`../synthetic_reference_labels.csv` is **not** used for scoring: its evidence column
states why each label was chosen, so predictions made from it repeat the labels.
