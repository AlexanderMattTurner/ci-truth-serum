"""ci-truth-serum: fast, offline pre-commit lints that make a CI pipeline confess
what it's hiding.

Each lint is a module ``ci_truth_serum.check_*``. Run it as
``python -m ci_truth_serum.check_foo`` or as
``python3 ci_truth_serum/check_foo.py <files...>``. The ``ci_truth_serum._cts_*``
modules hold the machinery that the lints share."""
