"""Standalone entry point for the pipeline-optimize skill."""

import sys
from pathlib import Path

sibling = Path(__file__).resolve().parents[2] / "bio-gates" / "scripts"
if sibling.is_dir():
    sys.path.append(str(sibling))

from bioopt_pipeline.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
