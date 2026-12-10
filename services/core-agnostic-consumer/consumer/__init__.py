"""Core-agnostic consumer of the analytics-service observation contract (services/README.md).

A small, deterministic library + CLI that reads ONLY analytics-service /v1/observations/* and interprets the
answers with one set of rules for every core: the core is a parameter passed to the API, never a branch here.
"""
__version__ = "1.1.0"
