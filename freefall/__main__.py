"""Entry point for `python -m freefall`."""

from __future__ import annotations

import sys

from freefall.cli import main

if __name__ == "__main__":
    sys.exit(main())
