"""Item 21: a slow book catalog must end in a clear answer, and a repeat must not wait again.

The tested app showed `TimeoutError: The read operation timed out` after 8 s for book_search and
book_list, over and over. The catalog host (gutendex.com) accepted the connection and then sent
nothing, so the Atlas side was not the cause. These tests fake that stall (no network).
"""
import importlib.util
import socket
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas" / "src"
SPEC = importlib.util.spec_from_file_location("book_commander_timeout", SOURCE / "book_commander.py")
books = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(books)


class _Stall:
    """Stands in for the opener: the host connects, then never answers."""
    calls = 0

    def open(self, request, timeout=None):
        _Stall.calls += 1
        raise TimeoutError("The read operation timed out")


class BookCatalogStall(unittest.TestCase):
    def setUp(self):
        _Stall.calls = 0
        books._DOWN_UNTIL.clear()

    def test_stall_becomes_a_clear_value_error(self):
        with patch.object(books, "_OPENER", _Stall()):
            with self.assertRaises(ValueError) as caught:
                books.call_tool("book_search", {"query": "hello"}, ".")
        text = str(caught.exception)
        self.assertIn("gutendex.com", text)
        self.assertIn("did not answer", text)
        self.assertIn("Do not retry", text)

    def test_connect_timeout_is_clear_too(self):
        import urllib.error

        class ConnectStall:
            def open(self, request, timeout=None):
                raise urllib.error.URLError(socket.timeout("timed out"))

        with patch.object(books, "_OPENER", ConnectStall()):
            with self.assertRaisesRegex(ValueError, "did not answer"):
                books.call_tool("book_list", {"topic": "Python"}, ".")

    def test_repeat_inside_the_pause_fails_without_a_new_request(self):
        with patch.object(books, "_OPENER", _Stall()):
            with self.assertRaises(ValueError):
                books.call_tool("book_search", {"query": "hello"}, ".")
            self.assertEqual(_Stall.calls, 1)
            with self.assertRaisesRegex(ValueError, "did not answer"):
                books.call_tool("book_list", {"topic": "Python"}, ".")
            self.assertEqual(_Stall.calls, 1, "the second call must not wait 8 s again")

    def test_pause_ends_and_lookup_by_number_is_not_blocked(self):
        with patch.object(books, "_OPENER", _Stall()):
            with self.assertRaises(ValueError):
                books.call_tool("book_search", {"query": "hello"}, ".")
        # by-number lookups answered fast in the real test: they are not paused
        with patch.object(books, "_api", return_value={"results": []}) as api:
            with self.assertRaisesRegex(ValueError, "missing"):
                books.call_tool("book_view", {"book_id": "11"}, ".")
        api.assert_called_once()
        # after the pause a search is tried again
        books._DOWN_UNTIL["search"] = 0
        with patch.object(books, "_OPENER", _Stall()):
            with self.assertRaises(ValueError):
                books.call_tool("book_search", {"query": "hello"}, ".")
        self.assertEqual(_Stall.calls, 2)


if __name__ == "__main__":
    unittest.main()
