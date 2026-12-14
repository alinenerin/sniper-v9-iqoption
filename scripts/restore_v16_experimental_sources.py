#!/usr/bin/env python3
"""Restore exact experimental source files from the checked-in fragments."""
from pathlib import Path
import hashlib
ROOT = Path(__file__).resolve().parents[1]
FRAGMENTS = ROOT / "experimental/v16_source_fragments"
MANIFEST = [('market_data_contract.py', 5, '403ee5ca4c898b892f94fe5929c556b7d2ef47512d5f8f2f797310ce42394c9b'), ('scripts/v16_candle_adapter.py', 4, '6fc0e323ba0921ddcc1e29b2592916b88e3411120e1c0df66685eb92d831535b'), ('scripts/v16_analysis_contract.py', 3, '66eb0642b4123fbe98862c20339c9ba5a630eef29b0b84a7d5f04235a5bc9261'), ('scripts/v16_kaggle_transport.py', 4, 'add7dad2321abc78759543c36242bf8a248119be83288392fde110df7e59e6f1')]

def main():
    restored = []
    for i, (destination, count, expected) in enumerate(MANIFEST):
        data = b"".join((FRAGMENTS / f"{i:02d}_{j:02d}.txt").read_bytes() for j in range(count))
        if hashlib.sha256(data).hexdigest() != expected:
            raise SystemExit(f"Integrity check failed: {destination}")
        restored.append((ROOT / destination, data))
    for path, data in restored:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(f"Restored {path.relative_to(ROOT)}")

if __name__ == "__main__":
    main()
