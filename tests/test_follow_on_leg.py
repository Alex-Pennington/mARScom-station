"""tools/follow_on_leg.py: the one read of it that needs no station. The step itself is judged by a run on a real core;
no test here answers in place of one."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import follow_on_leg as leg


class AirMiss(unittest.TestCase):
    def test_only_arrival_timeout_can_be_link_quality(self):
        step = {"name": "B's inbox shows it", "error": "B: the core has id in: not within 100 ms", "end_ms": 999}
        with patch.object(leg.lq, "judge_send", return_value=("miss", None)) as judge:
            result = {"steps": [step]}
            self.assertEqual(leg.air_miss(result, leg.PAIR), "miss")
            step["error"] = "B: MSG-INBOX row id shows the core's state: not within 100 ms"
            self.assertIsNone(leg.air_miss(result, leg.PAIR))
            judge.assert_called_once()


if __name__ == "__main__":
    unittest.main()
