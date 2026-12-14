# -*- coding: utf-8 -*-
"""AC restore waits for always-on. It does not send power on."""
import time
import unittest

from stress.reboottest.power import (
    _ac_wait_after_pdu_on,
    _ensure_power_on_with_retry,
    _iter_power_subcmd_candidates,
    _policy_text_is_always_on,
    _power_target,
)


class _Log:
    def info(self, *args, **kwargs):
        return None

    def warning(self, *args, **kwargs):
        return None
from stress.reboottest.result_model import IterationFailure


class AcPolicyTest(unittest.TestCase):
    def test_power_on_is_not_sent_as_two_commands(self):
        self.assertEqual(list(_iter_power_subcmd_candidates("power on")), ["power on"])
        self.assertEqual(list(_iter_power_subcmd_candidates("power off")), ["power off"])

    def test_off_status_does_not_send_power_on_again(self):
        import stress.reboottest.power as power

        calls = []
        orig = power.ipmi_cmd

        def fake(_bmc, _user, _pw, subcmd, timeout=120):
            calls.append(subcmd)
            return True, "Chassis Power is off"

        power.ipmi_cmd = fake
        try:
            with self.assertRaises(IterationFailure):
                power.check_power_status(
                    "bmc", "user", "pass",
                    timeout=0.2, cmd_timeout=1, poll_interval=0.05, retry_actions=True,
                )
        finally:
            power.ipmi_cmd = orig
        self.assertGreaterEqual(sum(1 for c in calls if "status" in c), 2)
        self.assertFalse(any(c.strip() == "power on" for c in calls))

    def test_readable_off_stops_power_on_retries(self):
        import stress.reboottest.power as power

        calls = []
        orig = power.ipmi_cmd

        def fake(_bmc, _user, _pw, subcmd, timeout=120):
            calls.append(" ".join(str(subcmd).split()))
            if calls[-1] == "power on":
                return False, "Error: Unable to establish IPMI v2 / RMCP+ session"
            return True, "Chassis Power is off"

        power.ipmi_cmd = fake
        try:
            with self.assertRaises(IterationFailure):
                power.ipmi_cmd_retry(
                    "bmc", "user", "pass", "power on",
                    retries=3, delay=0.01, timeout=1,
                )
        finally:
            power.ipmi_cmd = orig
        self.assertEqual(calls.count("power on"), 1)

    def test_power_on_retries_three_times_after_several_off_checks(self):
        import stress.reboottest.power as power

        calls = []
        orig_cmd = power.ipmi_cmd
        orig_sleep = power.time.sleep

        def fake(_bmc, _user, _pw, subcmd, timeout=120):
            calls.append(" ".join(str(subcmd).split()))
            if calls[-1] == "power on":
                return True, "Chassis Power Control: Up/On"
            return True, "Chassis Power is off"

        power.ipmi_cmd = fake
        power.time.sleep = lambda _secs: None
        try:
            with self.assertRaises(IterationFailure):
                _ensure_power_on_with_retry(
                    _Log(), "bmc", "user", "pass", 1, 3, 1,
                    ipmi_status_timeout=0.05, precheck_skip=False,
                    power_on_attempts=3, polls_before_retry=3, poll_interval=10,
                )
        finally:
            power.ipmi_cmd = orig_cmd
            power.time.sleep = orig_sleep
        self.assertEqual(calls.count("power on"), 3)
        first = calls.index("power on")
        second = calls.index("power on", first + 1)
        status_between = [c for c in calls[first + 1:second] if c == "power status"]
        self.assertGreaterEqual(len(status_between), 3)

    def test_power_on_stops_retrying_once_status_is_on(self):
        import stress.reboottest.power as power

        calls = []
        orig_cmd = power.ipmi_cmd
        orig_sleep = power.time.sleep
        polls = {"n": 0}

        def fake(_bmc, _user, _pw, subcmd, timeout=120):
            calls.append(" ".join(str(subcmd).split()))
            if calls[-1] == "power on":
                return True, "ok"
            polls["n"] += 1
            if polls["n"] >= 2:
                return True, "Chassis Power is on"
            return True, "Chassis Power is off"

        power.ipmi_cmd = fake
        power.time.sleep = lambda _secs: None
        try:
            try:
                _ensure_power_on_with_retry(
                    _Log(), "bmc", "user", "pass", 1, 3, 1,
                    ipmi_status_timeout=0.05, precheck_skip=False,
                    power_on_attempts=3, polls_before_retry=4, poll_interval=10,
                )
            except IterationFailure:
                pass
        finally:
            power.ipmi_cmd = orig_cmd
            power.time.sleep = orig_sleep
        self.assertEqual(calls.count("power on"), 1)

    def test_policy_command_is_not_a_power_on(self):
        self.assertIsNone(_power_target("chassis policy always-on"))
        self.assertIsNone(_power_target("raw 0x00 0x06 0x02"))

    def test_readback_accepts_always_on_only(self):
        self.assertTrue(_policy_text_is_always_on("Power Restore Policy : always-on"))
        self.assertFalse(_policy_text_is_always_on("Power Restore Policy : always-off"))
        self.assertFalse(_policy_text_is_always_on(""))

    def test_staying_off_after_pdu_on_fails_without_power_on(self):
        import stress.reboottest.power as power

        orig = power.ipmi_try_power_state
        power.ipmi_try_power_state = lambda *args, **kwargs: ("off", "Chassis Power is off")
        try:
            with self.assertRaises(IterationFailure) as caught:
                _ac_wait_after_pdu_on(
                    "bmc", "user", "pass", 1,
                    max_wait=0.15, min_wait=5, poll_interval=0.05, logger=None,
                )
        finally:
            power.ipmi_try_power_state = orig
        self.assertIn("no manual power on", str(caught.exception))
        self.assertFalse(caught.exception.detail.get("power_on_sent"))

    def test_late_on_is_allowed_to_finish_its_stable_hold(self):
        import stress.reboottest.power as power

        started = time.time()
        orig = power.ipmi_try_power_state

        def state(*args, **kwargs):
            if time.time() - started < 0.12:
                return "off", "Chassis Power is off"
            return "on", "Chassis Power is on"

        power.ipmi_try_power_state = state
        try:
            current, _states = _ac_wait_after_pdu_on(
                "bmc", "user", "pass", 1,
                max_wait=0.2, min_wait=0.08, poll_interval=0.02, logger=None,
            )
        finally:
            power.ipmi_try_power_state = orig
        self.assertEqual(current, "on")


if __name__ == "__main__":
    unittest.main()
