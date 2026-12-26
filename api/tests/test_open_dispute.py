"""
Unit tests for Logics.open_dispute() after the removal of automatic_dispute_resolution.

Chat now runs over Nostr; the coordinator's Message table is no longer a reliable
record of who participated in the conversation.  Deciding a dispute winner based on
coordinator-side message counts would punish a robot that did write in chat via Nostr
but whose message was not stored locally.  The automatic_dispute_resolution method has
therefore been removed.  Every dispute triggered by a CHA/FSE timeout now goes through
the full custody path: escrow and both bonds are settled to the coordinator, the order
moves to DIS, and the dispute_opened notification is sent.  The coordinator resolves
it manually via the admin.

Tests:
    1. Expired CHA order — full custody path taken (settle_escrow + both bonds settled,
       status DIS, is_disputed=True, notification fired).
    2. Logics no longer exposes automatic_dispute_resolution at all.
    3. Order in wrong status → error 1013 returned, no Lightning calls made.
    4. Order expires_at too far in the future (>18 h) → error 1054, no calls made.
    5. FSE order whose seller already settled the escrow, but the node does not
       report it SETTLED yet (LND v0.22 PENDING_SETTLE): both bonds are settled
       anyway, the escrow is not settled again, and the log says what happened.
    6. Same, but the node reports the escrow CANCELED (collection failed after
       the preimage was released): bonds settled, log says it was not received.
    7. Same, but the node reports the escrow SETTLED: the trade is finished
       (bonds returned, buyer paid) instead of opening a dispute, also when the
       order expires.
    8. A bond the node already shows settled is recorded as settled; a bond no
       longer locked is not settled and the log says so.
    9. A bond the node already shows canceled ("invoice already canceled": its
       HTLC timed out) is recorded as returned and the dispute still opens.
   10. Onchain payout, escrow received: order_expires pays the buyer instead of
       cancelling the payout first and leaving the order with no way out.
   11. Onchain payout already cancelled, escrow received: the bonds are not
       returned, the dispute opens with both bonds settled.
   12. Onchain payout, escrow not received yet: the dispute opens and only then
       the payout is cancelled.
   13. A CHA order with an onchain payout and a received escrow reaches SUC.
"""

import os

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.logics import Logics
from api.models import LNPayment, OnchainPayment, Order

NOOP_LN = "api.logics.LNNode"
NOOP_NOTIFY = "api.logics.send_notification"
NOOP_NOTIFY_MODEL = "api.models.order.send_notification"


def _make_lnpayment(concept, sender_user, sats, status=LNPayment.Status.LOCKED):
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
        sender=sender_user,
    )


def _make_users(n):
    return [
        User.objects.create_user(username=f"robot_{uuid.uuid4().hex[:8]}", password="x")
        for _ in range(n)
    ]


def _make_order(maker, taker, maker_bond, taker_bond, trade_escrow, status, expires_at):
    now = timezone.now()
    return Order.objects.create(
        type=Order.Types.BUY,
        status=status,
        created_at=now,
        expires_at=expires_at,
        has_range=False,
        amount=100,
        satoshis=100_000,
        t0_satoshis=100_000,
        last_satoshis=100_000,
        maker=maker,
        taker=taker,
        maker_bond=maker_bond,
        taker_bond=taker_bond,
        trade_escrow=trade_escrow,
        bond_size=3,
    )


class OpenDisputeFullCustodyTest(TestCase):
    """
    An expired CHA order must follow the full custody path: settle escrow,
    settle both bonds, set is_disputed=True, move to DIS, fire notification.
    No auto-resolution is attempted regardless of chat message counts.
    """

    def setUp(self):
        self.maker, self.taker = _make_users(2)
        self.maker_bond = _make_lnpayment(
            LNPayment.Concepts.MAKEBOND, self.maker, 3_000
        )
        self.taker_bond = _make_lnpayment(
            LNPayment.Concepts.TAKEBOND, self.taker, 3_000
        )
        self.trade_escrow = _make_lnpayment(
            LNPayment.Concepts.TRESCROW, self.taker, 100_000
        )
        self.order = _make_order(
            maker=self.maker,
            taker=self.taker,
            maker_bond=self.maker_bond,
            taker_bond=self.taker_bond,
            trade_escrow=self.trade_escrow,
            status=Order.Status.CHA,
            expires_at=timezone.now() - timedelta(minutes=1),
        )

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_expired_cha_order_opens_full_dispute(
        self, mock_settle, mock_cancel, mock_notify, mock_notify_model
    ):
        valid, ctx = Logics.open_dispute(self.order)

        self.assertTrue(valid)
        self.assertIsNone(ctx)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertTrue(self.order.is_disputed)

        self.maker_bond.refresh_from_db()
        self.taker_bond.refresh_from_db()
        self.trade_escrow.refresh_from_db()
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.trade_escrow.status, LNPayment.Status.SETLED)

        mock_notify.delay.assert_called_once_with(
            order_id=self.order.id, message="dispute_opened"
        )

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_no_add_slashed_rewards_called(
        self, mock_settle, mock_cancel, mock_notify, mock_notify_model
    ):
        with patch("api.logics.Logics.add_slashed_rewards") as mock_slash:
            Logics.open_dispute(self.order)
            mock_slash.assert_not_called()

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_no_return_bond_called(
        self, mock_settle, mock_cancel, mock_notify, mock_notify_model
    ):
        with patch("api.logics.Logics.return_bond") as mock_return:
            Logics.open_dispute(self.order)
            mock_return.assert_not_called()


class AutomaticDisputeResolutionRemovedTest(TestCase):
    def test_method_does_not_exist(self):
        self.assertFalse(
            hasattr(Logics, "automatic_dispute_resolution"),
            "automatic_dispute_resolution must not exist on Logics",
        )


class OpenDisputeInvalidStatusTest(TestCase):
    def setUp(self):
        self.maker, self.taker = _make_users(2)
        self.maker_bond = _make_lnpayment(
            LNPayment.Concepts.MAKEBOND, self.maker, 3_000
        )
        self.taker_bond = _make_lnpayment(
            LNPayment.Concepts.TAKEBOND, self.taker, 3_000
        )
        self.trade_escrow = _make_lnpayment(
            LNPayment.Concepts.TRESCROW, self.taker, 100_000
        )
        self.order = _make_order(
            maker=self.maker,
            taker=self.taker,
            maker_bond=self.maker_bond,
            taker_bond=self.taker_bond,
            trade_escrow=self.trade_escrow,
            status=Order.Status.WFE,
            expires_at=timezone.now() - timedelta(minutes=1),
        )

    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_wrong_status_returns_error_1013(self, mock_settle):
        valid, ctx = Logics.open_dispute(self.order)

        self.assertFalse(valid)
        self.assertIn("bad_request", ctx)
        mock_settle.assert_not_called()


class OpenDisputeTooEarlyTest(TestCase):
    def setUp(self):
        self.maker, self.taker = _make_users(2)
        self.maker_bond = _make_lnpayment(
            LNPayment.Concepts.MAKEBOND, self.maker, 3_000
        )
        self.taker_bond = _make_lnpayment(
            LNPayment.Concepts.TAKEBOND, self.taker, 3_000
        )
        self.trade_escrow = _make_lnpayment(
            LNPayment.Concepts.TRESCROW, self.taker, 100_000
        )
        self.order = _make_order(
            maker=self.maker,
            taker=self.taker,
            maker_bond=self.maker_bond,
            taker_bond=self.taker_bond,
            trade_escrow=self.trade_escrow,
            status=Order.Status.CHA,
            expires_at=timezone.now() + timedelta(hours=24),
        )

    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_too_early_returns_error_1054(self, mock_settle):
        valid, ctx = Logics.open_dispute(self.order)

        self.assertFalse(valid)
        self.assertIn("bad_request", ctx)
        mock_settle.assert_not_called()


LOGS_ON = {"DISABLE_ORDER_LOGS": "False"}


@patch.dict(os.environ, LOGS_ON)
class OpenDisputeSettledEscrowTest(TestCase):
    """The seller confirmed and the escrow preimage was released (escrow SETLED in
    the database), but the order expires before the node reports it SETTLED."""

    def setUp(self):
        self.maker, self.taker = _make_users(2)
        self.maker_bond = _make_lnpayment(
            LNPayment.Concepts.MAKEBOND, self.maker, 3_000
        )
        self.taker_bond = _make_lnpayment(
            LNPayment.Concepts.TAKEBOND, self.taker, 3_000
        )
        self.trade_escrow = _make_lnpayment(
            LNPayment.Concepts.TRESCROW,
            self.taker,
            100_000,
            status=LNPayment.Status.SETLED,
        )
        now = timezone.now()
        self.payout = LNPayment.objects.create(
            type=LNPayment.Types.NORM,
            concept=LNPayment.Concepts.PAYBUYER,
            status=LNPayment.Status.VALIDI,
            payment_hash=uuid.uuid4().hex,
            num_satoshis=99_000,
            created_at=now,
            expires_at=now + timedelta(hours=1),
            receiver=self.maker,
        )
        self.order = _make_order(
            maker=self.maker,
            taker=self.taker,
            maker_bond=self.maker_bond,
            taker_bond=self.taker_bond,
            trade_escrow=self.trade_escrow,
            status=Order.Status.FSE,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.order.payout = self.payout
        self.order.is_fiat_sent = True
        self.order.save(update_fields=["payout", "is_fiat_sent"])

    def _refresh(self):
        for obj in (self.order, self.maker_bond, self.taker_bond, self.trade_escrow):
            obj.refresh_from_db()

    def _events(self):
        self.order.refresh_from_db()
        return [e["event"] for e in json.loads(self.order.logs)]

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.LOCKED, 0),
    )
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_escrow_pending_settles_bonds(
        self, mock_settle, _check, _lookup, mock_cancel, mock_notify, _m
    ):
        valid, ctx = Logics.open_dispute(self.order)

        self.assertTrue(valid)
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.trade_escrow.status, LNPayment.Status.SETLED)
        # Only the two bonds: the escrow preimage was already released.
        settled = sorted(c.args[0] for c in mock_settle.call_args_list)
        self.assertEqual(
            settled, sorted([self.maker_bond.preimage, self.taker_bond.preimage])
        )
        mock_cancel.assert_not_called()
        mock_notify.delay.assert_called_once_with(
            order_id=self.order.id, message="dispute_opened"
        )
        events = self._events()
        self.assertIn("Maker bond was **settled**", events)
        self.assertIn("Taker bond was **settled**", events)
        self.assertTrue(any("does not report it as received yet" in e for e in events))

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.CANCEL, 0),
    )
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_escrow_collection_failed(self, mock_settle, _c, _l, _n, _m):
        valid, ctx = Logics.open_dispute(self.order)

        self.assertTrue(valid)
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(mock_settle.call_count, 2)
        self.assertTrue(any("collection **failed**" in e for e in self._events()))

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_escrow_received_finishes_trade(
        self, mock_settle, _check, mock_cancel, mock_notify, _m
    ):
        valid, ctx = Logics.open_dispute(self.order)

        self.assertFalse(valid)
        self.assertIn("bad_request", ctx)
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.PAY)
        self.assertFalse(self.order.is_disputed)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.RETNED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.RETNED)
        mock_settle.assert_not_called()
        self.assertEqual(mock_cancel.call_count, 2)
        mock_notify.delay.assert_called_once_with(
            order_id=self.order.id, message="trade_successful"
        )

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch("api.logics.nostr_send_order_event")
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_order_expires_finishes_trade(
        self, mock_settle, _check, _cancel, _nostr, _n, _m
    ):
        self.assertTrue(Logics.order_expires(self.order))

        self._refresh()
        self.assertEqual(self.order.status, Order.Status.PAY)
        mock_settle.assert_not_called()
        self.assertTrue(
            any("finished instead of opening a dispute" in e for e in self._events())
        )

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.LOCKED, 0),
    )
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_bond_already_settled_or_unlocked(self, mock_settle, _c, _l, _n, _m):
        # The node already shows the maker bond settled (an earlier attempt
        # settled it); the taker bond is no longer locked.
        mock_settle.side_effect = Exception("invoice already settled")
        self.taker_bond.status = LNPayment.Status.RETNED
        self.taker_bond.save(update_fields=["status"])

        valid, ctx = Logics.open_dispute(self.order)

        self.assertTrue(valid)
        self._refresh()
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.RETNED)
        mock_settle.assert_called_once_with(self.maker_bond.preimage)
        events = self._events()
        self.assertIn("Maker bond was **settled**", events)
        self.assertIn("Taker bond was **not settled** (Returned)", events)

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_other_settle_errors_are_raised(self, mock_settle, _c, _n, _m):
        self.trade_escrow.status = LNPayment.Status.LOCKED
        self.trade_escrow.save(update_fields=["status"])
        mock_settle.side_effect = Exception("wallet locked, unlock it")

        with self.assertRaises(Exception):
            Logics.open_dispute(self.order)

        self._refresh()
        self.assertEqual(self.order.status, Order.Status.FSE)

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.CANCEL, 0),
    )
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_bond_already_canceled_is_returned(self, mock_settle, _c, _l, _n, _m):
        # Escrow and taker bond ride on the seller's channel: both HTLCs timed
        # out while the coordinator's node was down. The maker bond still settles.
        def settle(preimage):
            if preimage == self.taker_bond.preimage:
                raise Exception("invoice already canceled")
            return True

        mock_settle.side_effect = settle

        valid, ctx = Logics.open_dispute(self.order)

        self.assertTrue(valid)
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.RETNED)
        events = self._events()
        self.assertIn("Maker bond was **settled**", events)
        self.assertIn("Taker bond was **not settled** (Returned)", events)
        self.assertTrue(any("collection **failed**" in e for e in events))


@patch.dict(os.environ, LOGS_ON)
class OpenDisputeOnchainPayoutTest(TestCase):
    """The seller confirmed (escrow SETLED in the database) and the buyer is paid
    onchain. order_expires used to cancel the onchain payout before open_dispute."""

    def setUp(self):
        self.maker, self.taker = _make_users(2)
        self.maker_bond = _make_lnpayment(
            LNPayment.Concepts.MAKEBOND, self.maker, 3_000
        )
        self.taker_bond = _make_lnpayment(
            LNPayment.Concepts.TAKEBOND, self.taker, 3_000
        )
        self.trade_escrow = _make_lnpayment(
            LNPayment.Concepts.TRESCROW,
            self.taker,
            100_000,
            status=LNPayment.Status.SETLED,
        )
        self.payout_tx = OnchainPayment.objects.create(
            status=OnchainPayment.Status.VALID,
            address="bcrt1qexampleexampleexampleexampleexample0",
            num_satoshis=95_000,
            sent_satoshis=94_000,
            balance=None,
            receiver=self.maker,
        )
        self.order = _make_order(
            maker=self.maker,
            taker=self.taker,
            maker_bond=self.maker_bond,
            taker_bond=self.taker_bond,
            trade_escrow=self.trade_escrow,
            status=Order.Status.FSE,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.order.is_swap = True
        self.order.payout_tx = self.payout_tx
        self.order.is_fiat_sent = True
        self.order.save(update_fields=["is_swap", "payout_tx", "is_fiat_sent"])

    def _refresh(self):
        for obj in (
            self.order,
            self.maker_bond,
            self.taker_bond,
            self.trade_escrow,
            self.payout_tx,
        ):
            obj.refresh_from_db()

    def _events(self):
        self.order.refresh_from_db()
        return [e["event"] for e in json.loads(self.order.logs)]

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch("api.logics.Logics.compute_proceeds")
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_order_expires_pays_onchain(
        self, mock_settle, _check, mock_cancel, _proceeds, _n, _m
    ):
        self.assertTrue(Logics.order_expires(self.order))

        self._refresh()
        self.assertEqual(self.order.status, Order.Status.SUC)
        self.assertFalse(self.order.is_disputed)
        self.assertEqual(self.payout_tx.status, OnchainPayment.Status.QUEUE)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.RETNED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.RETNED)
        mock_settle.assert_not_called()
        events = self._events()
        self.assertFalse(any("was **cancelled**" in e for e in events))
        self.assertTrue(
            any("finished instead of opening a dispute" in e for e in events)
        )

        # A later pass changes nothing.
        self.assertFalse(Logics.order_expires(self.order))
        self.assertEqual(mock_cancel.call_count, 2)

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.SETLED, 0),
    )
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_cancelled_payout_opens_dispute(
        self, mock_settle, _check, mock_cancel, _l, mock_notify, _m
    ):
        self.payout_tx.status = OnchainPayment.Status.CANCE
        self.payout_tx.save(update_fields=["status"])

        self.assertFalse(Logics.finish_seller_confirmation(self.order))
        mock_cancel.assert_not_called()

        valid, ctx = Logics.open_dispute(self.order)

        self.assertTrue(valid)
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.SETLED)
        mock_cancel.assert_not_called()
        self.assertEqual(mock_settle.call_count, 2)
        mock_notify.delay.assert_called_once_with(
            order_id=self.order.id, message="dispute_opened"
        )
        self.assertIn("Trade escrow was **settled**", self._events())

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(
        f"{NOOP_LN}.lookup_invoice_status",
        return_value=(LNPayment.Status.LOCKED, 0),
    )
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_order_expires_cancels_payout_once_disputed(
        self, mock_settle, _check, mock_cancel, _l, _n, _m
    ):
        self.assertTrue(Logics.order_expires(self.order))

        self._refresh()
        self.assertEqual(self.order.status, Order.Status.DIS)
        self.assertEqual(self.payout_tx.status, OnchainPayment.Status.CANCE)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.SETLED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.SETLED)
        mock_cancel.assert_not_called()

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch("api.logics.Logics.compute_proceeds")
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    def test_cha_order_onchain_reaches_suc(self, _check, _cancel, _proceeds, _n, _m):
        self.order.status = Order.Status.CHA
        self.order.save(update_fields=["status"])

        self.assertTrue(Logics.finish_seller_confirmation(self.order))

        self._refresh()
        self.assertEqual(self.order.status, Order.Status.SUC)
        self.assertEqual(self.payout_tx.status, OnchainPayment.Status.QUEUE)
