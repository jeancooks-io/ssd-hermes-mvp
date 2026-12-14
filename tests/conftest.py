"""Shared test setup.

Loaded by pytest before any test module is imported, so every test uses a
throwaway in-memory database and never touches a real shiftstudio.db,
whatever order the test files run in.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")
