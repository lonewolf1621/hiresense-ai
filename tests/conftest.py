"""Shared test setup.

The suite runs hundreds of match requests from one test client within seconds,
so the public-endpoint rate limits are raised here; tests/test_rate_limit.py
checks the real limits explicitly.
"""
import os

os.environ.setdefault("RATE_LIMIT_MATCH_PER_MINUTE", "100000")
os.environ.setdefault("RATE_LIMIT_MATCH_PER_HOUR", "100000")
os.environ.setdefault("RATE_LIMIT_FEEDBACK_PER_MINUTE", "100000")
os.environ.setdefault("RATE_LIMIT_FEEDBACK_PER_HOUR", "100000")
