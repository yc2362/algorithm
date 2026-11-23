"""Offline regression cases. The service adapter is replaced before any I/O."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from contracts import AppError, Deletion, Revision, make_proof
from gemini_service import delete_path
from main import retry_deletion, revise


class BranchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = b"offline-test"
        self.model = "gemini-offline-test"
        self.req = SimpleNamespace(state=SimpleNamespace(secret=self.secret))
        self.a = self.proof("A", None)
        self.b = self.proof("B", "A")
        self.c = self.proof("C", "B")
        self.payload = Revision(message="edited", model=self.model, thinkingLevel="low",
                                parentInteractionId="A", parentProof=self.a,
                                obsoleteInteractionIds=["B", "C"], obsoleteProofs=[self.b, self.c])

    def proof(self, item, parent, purpose="turn"):
        return make_proof(self.secret, purpose, item, parent, self.model)

    async def test_failed_create_preserves_old_path(self):
        create = AsyncMock(side_effect=AppError(504, "TIMEOUT", "timeout"))
        with patch("main.create", create), patch("main.delete_path", new_callable=AsyncMock) as cleanup:
            with self.assertRaises(AppError):
                await revise(self.payload, self.req)
            cleanup.assert_not_awaited()

    async def test_reordered_path_and_shared_ancestor_rejected_before_create(self):
        with patch("main.create", new_callable=AsyncMock) as create:
            for ids, proofs in [(["C", "B"], [self.c, self.b]), (["A", "B"], [self.a, self.b])]:
                bad = self.payload.model_copy(update={"obsoleteInteractionIds": ids, "obsoleteProofs": proofs})
                with self.assertRaises(AppError):
                    await revise(bad, self.req)
            create.assert_not_awaited()

    async def test_partial_cleanup_keeps_new_branch_and_authorizes_only_failed_id(self):
        observed = []

        async def provider(client, method, item):
            observed.append((method, item))
            if method == "GET":
                return {"id": item, "previous_interaction_id": {"B": "A", "C": "B"}[item]}
            if item == "B":
                raise AppError(504, "TIMEOUT", "timeout")
            return {}

        with patch("main.create", new_callable=AsyncMock, return_value={"ok": True, "interactionId": "B2"}), \
                patch("gemini_service.request", side_effect=provider):
            result = await revise(self.payload, self.req)
        self.assertEqual(observed, [("GET", "C"), ("DELETE", "C"), ("GET", "B"), ("DELETE", "B")])
        self.assertEqual(result["interactionId"], "B2")
        self.assertEqual(result["deletedIds"], ["C"])
        self.assertEqual(result["failedDeleteIds"], ["B"])
        self.assertEqual(result["deleteProofs"], {"B": self.proof("B", "A", "delete").model_dump()})
        self.assertFalse(result["deletionComplete"])

    async def test_retry_rejects_turn_proof_and_never_deletes_mismatched_remote_parent(self):
        with patch("main.delete_path", new_callable=AsyncMock) as cleanup:
            with self.assertRaises(AppError):
                await retry_deletion(Deletion(ids=["B"], proofs=[self.b]), self.req)
            cleanup.assert_not_awaited()
        with patch("gemini_service.request", return_value={"id":"B", "previous_interaction_id":"X"}) as get:
            result = await delete_path(None, [("B", self.proof("B", "A", "delete"))])
        get.assert_awaited_once_with(None, "GET", "B")
        self.assertEqual(result["failedDeleteIds"], ["B"])
