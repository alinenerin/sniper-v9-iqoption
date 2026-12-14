# V16 Kaggle: experimental offline components

This branch is incomplete until four source files are reconstructed from the checked-in fragments. From the repository root run `python scripts/restore_v16_experimental_sources.py`. This replaces `market_data_contract.py` and creates three files under `scripts/`; first save any local changes to these files. The script verifies SHA-256 hashes before writing.

Run the synthetic tests with `python -m unittest tests.test_v16_kaggle_producer tests.test_v16_kaggle_transport tests.test_v16_kaggle_receiver`.

This is an offline experiment, not a deployment or complete end-to-end integration. Source provenance, a safe live channel and execution with real market candles have not been established. Do not transmit real candles or place orders. No gateway or deployment is enabled by this branch.
