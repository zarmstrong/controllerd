"""Bare-interpreter suite (stdlib unittest only, no third-party packages).

Run on a bare python3:  PYTHONPATH=src python3 -m unittest discover -s tests/bare -t .
pytest collects these TestCase classes too, so the normal suite runs them.
"""
