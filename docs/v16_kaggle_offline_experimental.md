# V16 Kaggle: experimental offline components

The four source files are currently stored as checked-in fragments. Reconstruct them from the repository root with `python scripts/restore_v16_experimental_sources.py`. The script verifies each expected SHA-256 before writing; it replaces `market_data_contract.py` and creates three files under `scripts/`.

Run the synthetic tests with `python -m unittest tests.test_v16_kaggle_producer tests.test_v16_kaggle_transport tests.test_v16_kaggle_receiver`.

This is an offline experiment, not a deployment or complete end-to-end integration. Source provenance, a safe live channel and execution with real market candles have not been established. Do not transmit real candles or place orders. No gateway or deployment is enabled by this branch.
