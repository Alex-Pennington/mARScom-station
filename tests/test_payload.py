"""Keep Appendix D payload handling independent of the station controller."""
import sys
from pathlib import Path
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from modem_payload import unescape_110d, write_bytes_private


class Payload(unittest.TestCase):
    def test_binary(self):
        self.assertEqual(unescape_110d(r"A\x00\xff\xzz"), b"A\x00\xff\\xzz")

    def test_replace(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "payload"
            write_bytes_private(path, b"old")
            write_bytes_private(path, b"new")
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual(path.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
