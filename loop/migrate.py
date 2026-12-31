"""Migrate a 1.1.1 state and preserve its initialization and progress bindings."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from controller import main
sys.path.pop(0)


if __name__ == "__main__":
    main("loop-convert")
