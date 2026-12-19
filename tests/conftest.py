"""Keep the virtual books file out of the repo while the suite runs."""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="daytrader-books-")
os.environ.setdefault("VIRTUAL_BOOKS_FILE", os.path.join(_TMP, "virtual_books.json"))
# Learning reads the ledger and the books. Keep it off for the older suites so
# their fixtures are not re-ranked by whatever trades the repo ledger holds;
# tests/test_learning.py turns it on explicitly.
os.environ.setdefault("LEARNING_ENABLED", "0")
os.environ.setdefault("LESSONS_FILE", os.path.join(_TMP, "lessons.json"))
os.environ.setdefault("LEARNING_FILE", os.path.join(_TMP, "learning.json"))
# Research brief and its action log stay in the temp dir too.
os.environ.setdefault("RESEARCH_BRIEF_FILE", os.path.join(_TMP, "research_brief.json"))
os.environ.setdefault("RESEARCH_ACTIONS_FILE", os.path.join(_TMP, "research_actions.jsonl"))
# Earnings lookups hit a public website. Keep the suite offline: the earnings
# blackout still honors EARNINGS_BLACKOUT_OVERRIDES, and tests/test_event_blackout.py
# exercises the lookup with a fake fetcher.
os.environ.setdefault("EARNINGS_LOOKUP_ENABLED", "false")
