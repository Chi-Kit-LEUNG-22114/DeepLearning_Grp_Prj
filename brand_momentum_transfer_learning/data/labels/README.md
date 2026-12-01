# Legacy label table (not used by the pipeline)

Labels no longer live in a separate file. They are stored next to the inputs, one row per
brand-week, in the encoder's joint dataset:

    ../../../brand_momentum_encoder/output/dataset/brand_week_dataset.parquet
    columns: [brand_id, week_start, target_period | bmi, bmi_raw | x features ...]

`bmi_labels.csv` and `unlabelled_periods_audit.csv` here were produced by the legacy
`build_labels.py` and can be deleted. They are kept only for auditing which JSON periods carry labels.
