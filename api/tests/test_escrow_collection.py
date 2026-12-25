"""
Payouts and dispute credits backed by a trade escrow that is settled in the
database but not received by the node.

Since LND v0.22 a settled hold invoice stays PENDING_SETTLE (looked up as
ACCEPTED) until its HTLC is irrevocably settled, and ends CANCELED if the
collection fails after the preimage was released. The database status SETLED
then does not mean the coordinator holds the sats.

Tests:
    1. escrow_collection_problem: None only when the node reports SETTLED;
       a reason when it does not, when the lookup fails, or when the database
       does not say SETLED.
    2. follow_invoices.send_onchain_payments holds a queued onchain payout
       while the node does not report the escrow SETTLED, and sends it once
       it does.
    3. The admin dispute actions refuse to credit or pay out a dispute whose
       escrow the node does not report SETTLED, and work once it does.
    4. They also refuse while a bond is not SETTLED in the node (pending, or
       CANCELED after RoboSats settled it).
    5. "return what was collected" closes a dispute whose escrow or bond ended
       CANCELED: it credits only what the node collected, and refuses while
       anything is pending or when everything was collected.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase
from django.utils import timezone

from api.admin import OrderAdmin
from api.logics import escrow_collection_problem
from api.management.commands.follow_invoices import Command as FollowInvoices
from api.models import LNPayment, OnchainPayment, Order

NOOP_LN = "api.logics.LNNode"
NOOP_SLEEP = "api.logics.time.sleep"


def _make_lnpayment(concept, sender, sats, status=LNPayment.Status.SETLED):
    now = timezone.now()
    return LNPayment.objects.create(
        type=LNPayment.Types.HOLD,
        concept=concept,
        status=status,
        payment_hash=uuid.uuid4().hex,
        preimage=uuid.uuid4().hex,
        num_satoshis=sats,
        created_at=now,
        expires_at=now + timedelta(hours=1),
        sender=sender,
    )


class EscrowCollectionBase(TestCase):
    def setUp(self):
        self.maker, self.taker = [
            User.objects.create_user(
                username=f"robot_{uuid.uuid4().hex[:8]}", password="x"
            )
            for _ in range(2)
        ]
        self.maker_bond = _make_lnpayment(
            LNPayment.Concepts.MAKEBOND, self.maker, 3_000
        )
        self.taker_bond = _make_lnpayment(
            LNPayment.Concepts.TAKEBOND, self.taker, 3_000
        )
        self.trade_escrow = _make_lnpayment(
            LNPayment.Concepts.TRESCROW, self.taker, 100_000
        )
        now = timezone.now()
        self.order = Order.objects.create(
            type=Order.Types.BUY,
            status=Order.Status.DIS,
            is_disputed=True,
            created_at=now,
            expires_at=now + timedelta(hours=1),
            has_range=False,
            amount=100,
            satoshis=100_000,
            t0_satoshis=100_000,
            last_satoshis=100_000,
            maker=self.maker,
            taker=self.taker,
            maker_bond=self.maker_bond,
            taker_bond=self.taker_bond,
            trade_escrow=self.trade_escrow,
            bond_size=3,
        )


class EscrowCollectionProblemTest(EscrowCollectionBase):
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    def test_settled_in_node(self, _check):
        self.assertIsNone(escrow_collection_problem(self.order))

    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    def test_not_settled_in_node(self, _check):
        self.assertIn("does not show", escrow_collection_problem(self.order))

    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", side_effect=Exception("boom"))
    def test_lookup_error(self, _check):
        self.assertIn("could not check", escrow_collection_problem(self.order))

    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    def test_not_settled_in_database(self, mock_check):
        self.trade_escrow.status = LNPayment.Status.LOCKED
        self.trade_escrow.save(update_fields=["status"])
        self.assertIn("not settled", escrow_collection_problem(self.order))
        mock_check.assert_not_called()

    @patch(NOOP_SLEEP)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    def test_wait_polls(self, mock_check, mock_sleep):
        mock_check.side_effect = [False, False, True]
        self.assertIsNone(escrow_collection_problem(self.order, wait=True))
        self.assertEqual(mock_check.call_count, 3)


class OnchainPayoutHeldTest(EscrowCollectionBase):
    def setUp(self):
        super().setUp()
        self.payout_tx = OnchainPayment.objects.create(
            status=OnchainPayment.Status.QUEUE,
            address="bcrt1qexampleexampleexampleexampleexample0",
            num_satoshis=95_000,
            sent_satoshis=94_000,
            balance=None,
            receiver=self.maker,
        )
        self.order.status = Order.Status.SUC
        self.order.is_disputed = False
        self.order.is_swap = True
        self.order.payout_tx = self.payout_tx
        self.order.save(update_fields=["status", "is_disputed", "is_swap", "payout_tx"])

    @patch("api.management.commands.follow_invoices.LNNode.pay_onchain")
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    def test_held_until_escrow_received(self, mock_check, mock_pay):
        command = FollowInvoices()

        mock_check.return_value = False
        command.send_onchain_payments()
        mock_pay.assert_not_called()

        mock_check.return_value = True
        command.send_onchain_payments()
        mock_pay.assert_called_once()
        self.assertEqual(mock_pay.call_args.args[0].pk, self.payout_tx.pk)


@patch(NOOP_SLEEP)
@patch("api.admin.send_notification")
class AdminDisputeGuardTest(EscrowCollectionBase):
    def _admin(self, action):
        request = RequestFactory().post("/")
        request.session = "session"
        setattr(request, "_messages", FallbackStorage(request))
        order_admin = OrderAdmin(model=Order, admin_site=AdminSite())
        getattr(order_admin, action)(request, Order.objects.filter(id=self.order.id))
        return [str(m) for m in request._messages]

    def _rewards(self):
        self.maker.robot.refresh_from_db()
        self.taker.robot.refresh_from_db()
        return self.maker.robot.earned_rewards, self.taker.robot.earned_rewards

    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.LOCKED, 0),
    )
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    def test_refused_while_not_received(self, _check, _lookup, _notify, _sleep):
        for action in (
            "maker_wins",
            "taker_wins",
            "return_everything",
            "successful_trade",
        ):
            messages = self._admin(action)
            self.assertTrue(
                any("dispute not solved" in m for m in messages), (action, messages)
            )
            self.order.refresh_from_db()
            self.assertEqual(self.order.status, Order.Status.DIS)
            self.assertEqual(self._rewards(), (0, 0))

    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.SETLED, 0),
    )
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    def test_taker_wins_once_received(self, _check, _lookup, _notify, _sleep):
        self._admin("taker_wins")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.MLD)
        # The taker is the seller of a BUY order: own bond + escrow.
        self.assertEqual(self._rewards()[1], 3_000 + 100_000)

    def _node(self, mock_lookup, mock_check, settled, canceled):
        """Node state per hold invoice: settled, canceled, else pending."""

        def lookup(lnpayment):
            if lnpayment.payment_hash in canceled:
                return LNPayment.Status.CANCEL, 0
            if lnpayment.payment_hash in settled:
                return LNPayment.Status.SETLED, 0
            return LNPayment.Status.LOCKED, 0

        mock_lookup.side_effect = lookup
        mock_check.side_effect = lambda payment_hash: payment_hash in settled

    @patch(f"{NOOP_LN}.lookup_invoice_status")
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    def test_escrow_and_taker_bond_canceled(
        self, mock_check, mock_lookup, _notify, _sleep
    ):
        # Collection failed after the dispute opened: escrow and taker bond
        # (both on the seller's channel) CANCELED, the maker bond SETTLED.
        self._node(
            mock_lookup,
            mock_check,
            settled={self.maker_bond.payment_hash},
            canceled={self.trade_escrow.payment_hash, self.taker_bond.payment_hash},
        )
        for action in (
            "maker_wins",
            "taker_wins",
            "return_everything",
            "successful_trade",
        ):
            messages = self._admin(action)
            self.assertTrue(
                any("return what was collected" in m for m in messages),
                (action, messages),
            )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self._rewards(), (0, 0))

        messages = self._admin("return_collected")

        self.assertTrue(any("solved" in m for m in messages), messages)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CCA)
        # Only the maker bond reached the coordinator.
        self.assertEqual(self._rewards(), (3_000, 0))
        self.trade_escrow.refresh_from_db()
        self.taker_bond.refresh_from_db()
        self.maker_bond.refresh_from_db()
        self.assertEqual(self.trade_escrow.status, LNPayment.Status.RETNED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.RETNED)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)

    @patch(f"{NOOP_LN}.lookup_invoice_status")
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    def test_bond_returned_escrow_received(
        self, mock_check, mock_lookup, _notify, _sleep
    ):
        # The bond was already recorded as returned (settle_hold_for_dispute
        # found it canceled); the escrow is received.
        self.taker_bond.status = LNPayment.Status.RETNED
        self.taker_bond.save(update_fields=["status"])
        self._node(
            mock_lookup,
            mock_check,
            settled={self.maker_bond.payment_hash, self.trade_escrow.payment_hash},
            canceled={self.taker_bond.payment_hash},
        )
        messages = self._admin("successful_trade")
        self.assertTrue(any("taker bond" in m for m in messages), messages)
        self.assertEqual(self._rewards(), (0, 0))

        self._admin("return_collected")

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CCA)
        # The seller (taker) gets the escrow back, not the bond it already has.
        self.assertEqual(self._rewards(), (3_000, 100_000))

    @patch(f"{NOOP_LN}.lookup_invoice_status")
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    def test_return_collected_refused(self, mock_check, mock_lookup, _notify, _sleep):
        # Escrow still pending in the node.
        self._node(
            mock_lookup,
            mock_check,
            settled={self.maker_bond.payment_hash},
            canceled={self.taker_bond.payment_hash},
        )
        messages = self._admin("return_collected")
        self.assertTrue(any("pending" in m for m in messages), messages)

        # Everything collected: the regular actions apply.
        self._node(
            mock_lookup,
            mock_check,
            settled={
                self.maker_bond.payment_hash,
                self.taker_bond.payment_hash,
                self.trade_escrow.payment_hash,
            },
            canceled=set(),
        )
        messages = self._admin("return_collected")
        self.assertTrue(any("collected everything" in m for m in messages), messages)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self._rewards(), (0, 0))
