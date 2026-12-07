"""Run `trace-ci` as `python -m ci_truth_serum.trace_ci`."""

import sys

from .trace_cli import main

if __name__ == "__main__":
    sys.exit(main())
