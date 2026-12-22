"""kagent's KAGENT_SEND_NOT_ACCEPTED (issue #113): resent, not reported as "Hermes offline"."""
import unittest
from unittest.mock import patch

import hermes

NOT_ACCEPTED = {"code": -32004, "message": "input was not accepted; retry after the session becomes available",
                "data": [{"reason": "KAGENT_SEND_NOT_ACCEPTED", "metadata": {"retryAfterMs": "100"}}]}
RECOVERING = {"code": -32004, "message": "input was not accepted; the runtime is recovering from a crash",
              "data": [{"reason": "KAGENT_SEND_NOT_ACCEPTED", "metadata": {"state": "RECOVERING", "retryAfterMs": "1000"}}]}


class BusyDetection(unittest.TestCase):
    def test_not_accepted_is_busy(self):
        self.assertIsInstance(hermes._not_accepted(NOT_ACCEPTED), hermes.HermesBusy)
        self.assertEqual(hermes._not_accepted(RECOVERING).retry, 1.0)
        self.assertGreaterEqual(hermes._not_accepted(NOT_ACCEPTED).retry, 0.5)    # never hammer kagent

    def test_other_errors_are_not(self):
        self.assertIsNone(hermes._not_accepted({"code": -32601, "message": "method not found"}))
        self.assertIsNone(hermes._not_accepted({"code": -32004, "message": "conflict",
                                        "data": [{"reason": "KAGENT_TURN_ACTIVE"}]}))


class Resend(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(hermes.time, "sleep"))

    def test_resent_until_accepted(self):
        calls = [hermes._not_accepted(NOT_ACCEPTED), hermes._not_accepted(NOT_ACCEPTED), {"id": "t1", "status": {"state": "completed"}}]

        def once(*_a, **_k):
            r = calls.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with patch.object(hermes, "_turn_once", side_effect=once) as t:
            self.assertEqual(hermes._turn({"parts": []}, 30, None)["id"], "t1")
        self.assertEqual(t.call_count, 3)

    def test_gives_up_with_a_clear_message(self):
        clock = iter(range(0, 10_000, 20))
        with patch.object(hermes, "_turn_once", side_effect=lambda *a, **k: (_ for _ in ()).throw(hermes._not_accepted(NOT_ACCEPTED))), \
                patch.object(hermes.time, "time", side_effect=lambda: next(clock)), \
                patch.object(hermes, "BUSY_WAIT", 60):
            with self.assertRaises(hermes.HermesUnavailable) as cm:
                hermes._turn({"parts": []}, 30, None)
        self.assertNotIsInstance(cm.exception, hermes.HermesBusy)
        self.assertIn("didn't take the message", str(cm.exception))

    def test_other_failures_are_not_retried(self):
        with patch.object(hermes, "_turn_once", side_effect=hermes.HermesUnavailable("can't reach")) as t:
            with self.assertRaises(hermes.HermesUnavailable):
                hermes._turn({"parts": []}, 30, None)
        self.assertEqual(t.call_count, 1)


if __name__ == "__main__":
    unittest.main()
