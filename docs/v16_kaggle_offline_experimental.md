# V16 Kaggle: experimental offline components

The four experimental source files are present in full on this branch. The checked-in fragments and restoration script remain as a backup; the script verifies SHA-256 before writing. The M1 collection buffer requests 1,001 candles to allow 1,000 closed candles when the latest one is open.

Run the synthetic tests with `python -m unittest tests.test_v16_kaggle_producer tests.test_v16_kaggle_transport tests.test_v16_kaggle_receiver`.

This is an offline experiment, not a deployment or complete end-to-end integration. Source provenance, a safe live channel and execution with real market candles have not been established. Do not transmit real candles or place orders. No gateway or deployment is enabled by this branch.
