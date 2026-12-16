#!/usr/bin/env python3
"""Entrypoint do gateway somente leitura (market_gateway.py)."""
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    gateway = Path(__file__).resolve().parent / "market_gateway.py"
    os.execv(sys.executable, [sys.executable, str(gateway)])
