"""
Unit tests for on-chain buyer payouts that the lightning node refuses to send.

Covers:
 - LNDNode.pay_onchain / CLNNode.pay_onchain: a payout is queued again only if
   the error proves that nothing was sent. Any other error leaves it in MEMPO,
   as the transaction may exist and a second one would pay the buyer twice.
 - follow_invoices.send_onchain_payments: a refused payout is retried after
   RETRY_TIME, does not hold up the other queued payouts and is sent only once.

The gRPC stubs are mocked. No live Lightning node or network is required.
"""

import sys
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import grpc
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.lightning.lnd import LNDNode
from api.management.commands.follow_invoices import Command
from api.models import LNPayment, OnchainPayment, Order
from api.tests.test_lightning_node import _make_cln_import_patches

INSUFFICIENT_FUNDS = "insufficient funds available to construct transaction"
RESERVED_BALANCE = "reserved wallet balance invalidated: transaction would leave insufficient funds for fee bumping anchor channel closings (see debug log for details)"


class FakeRpcError(grpc.RpcError):
    def __init__(self, details):
        self._details = details

    def details(self):
        return self._details


class OnchainPayoutBase(TestCase):
    def setUp(self):
        patches = [
            patch.dict("os.environ", {"DISABLE_ORDER_LOGS": "False"}),
            patch("api.lightning.lnd.DISABLE_ONCHAIN", False),
            patch("time.sleep"),
            patch.object(OnchainPayment._meta.get_field("balance"), "default", None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _make_payout(self):
        now = timezone.now()
        maker, taker = (
            User.objects.create_user(username=f"robot_{uuid.uuid4().hex[:8]}")
            for _ in range(2)
        )
        escrow = LNPayment.objects.create(
            type=LNPayment.Types.HOLD,
            concept=LNPayment.Concepts.TRESCROW,
            status=LNPayment.Status.SETLED,
            payment_hash=uuid.uuid4().hex,
            preimage=uuid.uuid4().hex,
            num_satoshis=100_000,
            created_at=now,
            expires_at=now + timedelta(hours=1),
            sender=taker,
        )
        payout = OnchainPayment.objects.create(
            status=OnchainPayment.Status.QUEUE,
            address="bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080",
            num_satoshis=99_000,
            sent_satoshis=95_000,
            receiver=maker,
        )
        Order.objects.create(
            type=Order.Types.BUY,
            status=Order.Status.SUC,
            expires_at=now + timedelta(hours=1),
            amount=100,
            maker=maker,
            taker=taker,
            trade_escrow=escrow,
            payout_tx=payout,
            is_swap=True,
        )
        return payout

    def assertQueued(self, payout):
        payout.refresh_from_db()
        self.assertEqual(payout.status, OnchainPayment.Status.QUEUE)
        self.assertFalse(payout.broadcasted)
        self.assertIsNone(payout.txid)

    def assertNotQueued(self, payout):
        payout.refresh_from_db()
        self.assertEqual(payout.status, OnchainPayment.Status.MEMPO)
        self.assertFalse(payout.broadcasted)

    def assertSent(self, payout):
        payout.refresh_from_db()
        self.assertEqual(payout.status, OnchainPayment.Status.MEMPO)
        self.assertTrue(payout.broadcasted)
        self.assertIsNotNone(payout.txid)


class LNDPayOnchainTest(OnchainPayoutBase):
    def _pay(self, payout, details):
        with patch("api.lightning.lnd.lightning_pb2_grpc.LightningStub") as stub:
            stub.return_value.SendCoins.side_effect = FakeRpcError(details)
            return LNDNode.pay_onchain(payout)

    def test_queued_again_if_not_sent(self):
        for details in [
            INSUFFICIENT_FUNDS,
            RESERVED_BALANCE,
            "wallet locked, unlock it to enable full RPC access",
            "the RPC server is in the process of starting up, but not yet ready to accept calls",
            "failed to connect to all addresses; last error: UNKNOWN: ipv4:127.0.0.1:10009: Failed to connect to remote host: Connection refused",
            "mempool min fee not met",
            "bad txns inputs missingorspent",
            "txn mempool conflict",
            "transaction rejected: output already spent",
        ]:
            with self.subTest(details=details):
                payout = self._make_payout()
                self.assertFalse(self._pay(payout, details))
                self.assertQueued(payout)
                self.assertIn("**not sent**", payout.order_paid_TX.logs)

    def test_not_queued_again_if_it_may_have_been_sent(self):
        for details in ["Socket closed", "Deadline Exceeded", "EOF", ""]:
            with self.subTest(details=details):
                payout = self._make_payout()
                self.assertFalse(self._pay(payout, details))
                self.assertNotQueued(payout)
                self.assertIn("**may not have been sent**", payout.order_paid_TX.logs)


class CLNPayOnchainTest(OnchainPayoutBase):
    def _pay(self, payout, details):
        import_patches = _make_cln_import_patches()
        original_cln = sys.modules.pop("api.lightning.cln", None)
        try:
            with import_patches[0], import_patches[1], import_patches[2]:
                from api.lightning import cln
            with (
                patch.object(cln, "DISABLE_ONCHAIN", False),
                patch.object(cln.node_pb2_grpc, "NodeStub") as stub,
            ):
                stub.return_value.Withdraw.side_effect = FakeRpcError(details)
                return cln.CLNNode.pay_onchain(payout)
        finally:
            sys.modules.pop("api.lightning.cln", None)
            if original_cln is not None:
                sys.modules["api.lightning.cln"] = original_cln

    def test_queued_again_if_not_sent(self):
        payout = self._make_payout()
        details = 'Error calling method Withdraw: RpcError { code: Some(301), message: "Could not afford 95000sat", data: None }'
        self.assertFalse(self._pay(payout, details))
        self.assertQueued(payout)

    def test_not_queued_again_if_it_may_have_been_sent(self):
        for code in ["Some(303)", "Some(-1)", "None"]:
            with self.subTest(code=code):
                payout = self._make_payout()
                details = f'Error calling method Withdraw: RpcError {{ code: {code}, message: "sendpsbt failed", data: None }}'
                self.assertFalse(self._pay(payout, details))
                self.assertNotQueued(payout)


@patch.dict("os.environ", {"RETRY_TIME": "1"})
@patch("api.management.commands.follow_invoices.LNNode", LNDNode)
@patch("api.lightning.lnd.lightning_pb2_grpc.LightningStub")
class SendOnchainPaymentsTest(OnchainPayoutBase):
    def test_refused_payout_is_retried_and_sent_once(self, stub):
        payout = self._make_payout()
        send_coins = stub.return_value.SendCoins
        send_coins.side_effect = FakeRpcError(INSUFFICIENT_FUNDS)
        command = Command()

        command.send_onchain_payments()
        command.send_onchain_payments()
        self.assertEqual(send_coins.call_count, 1)
        self.assertQueued(payout)

        now = timezone.now()
        with patch(
            "django.utils.timezone.now", return_value=now + timedelta(minutes=2)
        ):
            command.send_onchain_payments()
        self.assertEqual(send_coins.call_count, 2)
        self.assertQueued(payout)
        self.assertEqual(payout.order_paid_TX.logs.count("**not sent**"), 1)

        send_coins.side_effect = None
        send_coins.return_value = MagicMock(txid="ab" * 32)
        with patch(
            "django.utils.timezone.now", return_value=now + timedelta(minutes=4)
        ):
            command.send_onchain_payments()
            command.send_onchain_payments()
        self.assertEqual(send_coins.call_count, 3)
        self.assertSent(payout)

    def test_refused_payout_does_not_hold_up_others(self, stub):
        refused, other = self._make_payout(), self._make_payout()

        def send_coins(request):
            if str(refused.order_paid_TX.id) in request.label:
                raise FakeRpcError(INSUFFICIENT_FUNDS)
            return MagicMock(txid="cd" * 32)

        stub.return_value.SendCoins.side_effect = send_coins
        Command().send_onchain_payments()
        self.assertQueued(refused)
        self.assertSent(other)
