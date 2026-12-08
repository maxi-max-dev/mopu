import time
import unittest
from unittest.mock import AsyncMock

import test_chat_resume
from mopu.contracts import Observations


class DailyRunOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_chat_resume.ChatResumeTests.asyncSetUp(self)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_handback_issues_new_lease_without_resetting_attempts(self):
        request = test_chat_resume.ChatResumeTests.request(
            self, run_options={"resume_after_handback": True, "defer_unconfirmed": True})
        await self.c.agent_request(request)
        first = self.q.claim("a")
        self.q.begin_delivery(self.t, "pending-job")
        limits = dict(self.t["task_limits"])
        await self.c.control({"action": "takeover"})
        self.assertEqual(self.q.owner, "human")
        self.assertIsNone(self.q.claim("a"))
        with self.assertRaises(PermissionError):
            self.q.check("a", first["lease"])
        await self.c.control({"action": "release"})
        second = self.q.claim("a")
        self.assertEqual(second["task"]["id"], first["task"]["id"])
        self.assertNotEqual(second["lease"], first["lease"])
        self.assertGreater(second["generation"], first["generation"])
        self.assertEqual(self.t["task_limits"]["expires_at"], limits["expires_at"])
        self.assertEqual(self.t["task_limits"]["delivery_ceiling"], limits["delivery_ceiling"])
        self.assertEqual(self.q.total(self.t), 4112)
        self.assertEqual(self.t["pending_delivery"], "pending-job")
        self.q.defer_delivery(self.t, "pending-job", "readback inconclusive")
        self.assertEqual(self.q.delivery_summary(self.t)["deferred"], 1)
        with self.assertRaises(PermissionError):
            self.q.begin_delivery(self.t, "pending-job")
        self.q.begin_delivery(self.t, "different-job")
        observed = self.c.observations.record(self.t["id"], self.q.generation, "mobile_list_elements_on_screen")
        result = await self.c.agent_request({
            "agent": "a", "agent_token": "secret", "lease": second["lease"],
            "action": "delivery_reconcile", "key": "pending-job", "outcome": "delivered",
            "checks": [{"criterion": "synthetic target", "observed": "synthetic delivered",
                        "observation_id": observed["id"], "passed": True}],
        })
        self.assertEqual(result["outcome"], "delivered")
        self.assertEqual(self.t["pending_delivery"], "different-job")
        self.assertEqual(self.q.delivery_summary(self.t)["deferred"], 0)

    async def test_non_opted_task_is_still_revoked_on_takeover(self):
        await self.c.agent_request(test_chat_resume.ChatResumeTests.request(self))
        self.q.claim("a")
        await self.c.control({"action": "takeover"})
        await self.c.control({"action": "release"})
        self.assertIsNone(self.q.claim("a"))
        self.assertEqual(self.t["status"], "blocked")

    async def test_expired_handoff_does_not_activate(self):
        await self.c.agent_request(test_chat_resume.ChatResumeTests.request(
            self, run_options={"resume_after_handback": True}))
        self.q.claim("a")
        await self.c.control({"action": "takeover"})
        self.t["task_limits"]["expires_at"] = time.time() - 1
        await self.c.control({"action": "release"})
        self.assertIsNone(self.q.claim("a"))


    async def _closed_console_then_reopen(self, run_options):
        await self.c.agent_request(test_chat_resume.ChatResumeTests.request(self, run_options=run_options))
        first = self.q.claim("a")
        limits = dict(self.t["task_limits"])
        self.c.device.close = AsyncMock(side_effect=lambda: setattr(self.c.device, "connected", False))
        await self.c.pause_for_closed_console()
        self.assertEqual(self.q.owner, "paused")
        self.assertIsNone(self.q.claim("a"))
        # User reopens the window, reconnects (control returns to the human), then hands back.
        self.c.device.connected = True
        self.q.owner = "human"
        await self.c.control({"action": "release"})
        return first, limits

    async def test_console_close_resumes_same_task_on_handback(self):
        first, limits = await self._closed_console_then_reopen({"resume_after_handback": True})
        second = self.q.claim("a")
        self.assertEqual(second["task"]["id"], first["task"]["id"])
        self.assertEqual(self.t["task_limits"]["expires_at"], limits["expires_at"])
        self.assertEqual(self.t["task_limits"]["call_ceiling"], limits["call_ceiling"])
        self.assertEqual(self.t["task_limits"]["delivery_ceiling"], limits["delivery_ceiling"])

    async def test_console_close_without_opt_in_still_needs_review(self):
        await self._closed_console_then_reopen({})
        self.assertIsNone(self.q.claim("a"))
        self.assertEqual(self.t["status"], "blocked")

    async def test_disconnect_resumes_same_task_on_handback(self):
        await self.c.agent_request(test_chat_resume.ChatResumeTests.request(
            self, run_options={"resume_after_handback": True}))
        first = self.q.claim("a")
        self.c.device.close = AsyncMock()
        await self.c.control({"action": "disconnect"})
        self.q.owner = "human"
        await self.c.control({"action": "release"})
        self.assertEqual(self.q.claim("a")["task"]["id"], first["task"]["id"])

    async def test_console_close_handback_after_expiry_does_not_activate(self):
        await self.c.agent_request(test_chat_resume.ChatResumeTests.request(
            self, run_options={"resume_after_handback": True}))
        self.q.claim("a")
        self.c.device.close = AsyncMock()
        await self.c.pause_for_closed_console()
        self.t["task_limits"]["expires_at"] = time.time() - 1
        self.q.owner = "human"
        await self.c.control({"action": "release"})
        self.assertIsNone(self.q.claim("a"))

class DisplayObservationTests(unittest.TestCase):
    def test_other_display_input_keeps_first_display_observation(self):
        observations = Observations()
        obs = observations.record("task", 1, "mobile_list_elements_on_screen")
        observations.records[obs["id"]]["display"] = 5
        check = [{"criterion": "target", "observed": "job", "observation_id": obs["id"], "passed": True}]
        observations.invalidate("task", 6)
        self.assertEqual(observations.receipt("task", 1, check, [])["verification"], "assistant_verified")
        observations.invalidate("task", 5)
        with self.assertRaises(ValueError):
            observations.receipt("task", 1, check, [])
