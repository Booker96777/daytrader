"""Keep the virtual books file out of the repo while the suite runs."""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="daytrader-books-")
os.environ.setdefault("VIRTUAL_BOOKS_FILE", os.path.join(_TMP, "virtual_books.json"))
