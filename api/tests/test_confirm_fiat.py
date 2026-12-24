"""
Unit tests for Logics.confirm_fiat() when the node reports the trade escrow as
settled some time after SettleInvoice returns.

Since LND v0.22, SettleInvoice moves an ordinary invoice to PENDING_SETTLE (shown
as ACCEPTED over RPC unless invoices.usestatuspendingsettle is set). The invoice
only reads SETTLED once every HTLC is irrevocably settled with the peer. A single
lookup right after SettleInvoice can therefore miss it.

Tests:
    1. Node reports SETTLED after a few lookups → bonds returned, buyer paid,
       order moves to PAY, the escrow is settled only once.
    2. Node reports SETTLED on the first lookup → no polling sleep.
    3. Node never reports SETTLED in the window → order stays in FSE with the
       escrow marked SETLED; bonds untouched; buyer not paid.
    4. Seller confirms again later → SettleInvoice is not called a second time,
       the order finishes once the node reports SETTLED.
    5. follow_invoices finishes an FSE order with a settled escrow once the node
       reports SETTLED, and leaves it alone while it does not.
    6. follow_invoices ignores orders that are not in FSE.
    7. Finishing twice returns the bonds and pays the buyer only once.
    8. The buyer cannot undo "fiat sent" once the escrow is settled.
    9. A slashed bond that the node reports SETTLED after a few lookups is
       accepted as a reward source.
   10. follow_invoices also finishes a CHA order with a settled escrow (moved
       back by "undo fiat sent" before undo was refused once settled).
   11. Such a CHA order can't be collaboratively cancelled (its escrow can't
       be returned).
   12. The polling window follows HTLC_SETTLED_CHECK_ATTEMPTS /
       HTLC_SETTLED_CHECK_INTERVAL.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

import api.logics
from api.logics import HTLC_SETTLED_CHECK_ATTEMPTS, Logics
from api.management.commands.follow_invoices import Command as FollowInvoices
from api.models import LNPayment, Order

NOOP_LN = "api.logics.LNNode"
NOOP_NOTIFY = "api.logics.send_notification"
NOOP_NOTIFY_MODEL = "api.models.order.send_notification"
NOOP_SLEEP = "api.logics.time.sleep"


def _make_lnpayment(
    concept,
    sender_user,
    sats,
    status=LNPayment.Status.LOCKED,
    type=LNPayment.Types.HOLD,
    receiver_user=None,
):
    now = timezone.now()
    return LNPayment.objects.create(
        type=type,
        concept=concept,
        status=status,
        payment_hash=uuid.uuid4().hex,
        preimage=uuid.uuid4().hex,
        num_satoshis=sats,
        created_at=now,
        expires_at=now + timedelta(hours=1),
        sender=sender_user,
        receiver=receiver_user,
    )


def _make_users(n):
    return [
        User.objects.create_user(username=f"robot_{uuid.uuid4().hex[:8]}", password="x")
        for _ in range(n)
    ]


class ConfirmFiatSettleDelayTest(TestCase):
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
        self.payout = _make_lnpayment(
            LNPayment.Concepts.PAYBUYER,
            None,
            99_000,
            status=LNPayment.Status.VALIDI,
            type=LNPayment.Types.NORM,
            receiver_user=self.maker,
        )
        now = timezone.now()
        self.order = Order.objects.create(
            type=Order.Types.BUY,
            status=Order.Status.FSE,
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
            payout=self.payout,
            is_fiat_sent=True,
            bond_size=3,
        )
        self.seller = self.taker
        self.buyer = self.maker

    def _refresh(self):
        for obj in (
            self.order,
            self.maker_bond,
            self.taker_bond,
            self.trade_escrow,
            self.payout,
        ):
            obj.refresh_from_db()

    def _assert_finished(self):
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.PAY)
        self.assertEqual(self.trade_escrow.status, LNPayment.Status.SETLED)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.RETNED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.RETNED)
        self.assertEqual(self.payout.status, LNPayment.Status.FLIGHT)

    def _assert_waiting(self):
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.FSE)
        self.assertEqual(self.trade_escrow.status, LNPayment.Status.SETLED)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.LOCKED)
        self.assertEqual(self.taker_bond.status, LNPayment.Status.LOCKED)
        self.assertEqual(self.payout.status, LNPayment.Status.VALIDI)

    @patch(NOOP_SLEEP)
    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_settled_after_a_few_lookups(
        self, mock_settle, mock_check, mock_cancel, mock_notify, _m, mock_sleep
    ):
        mock_check.side_effect = [False, False, True, True]

        valid, ctx = Logics.confirm_fiat(self.order, self.seller)

        self.assertTrue(valid)
        self.assertIsNone(ctx)
        self._assert_finished()
        mock_settle.assert_called_once_with(self.trade_escrow.preimage)
        self.assertEqual(mock_sleep.call_count, 2)
        self.assertEqual(mock_cancel.call_count, 2)
        mock_notify.delay.assert_called_once_with(
            order_id=self.order.id, message="trade_successful"
        )

    @patch(NOOP_SLEEP)
    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_settled_on_first_lookup(
        self, mock_settle, mock_check, mock_cancel, _n, _m, mock_sleep
    ):
        valid, ctx = Logics.confirm_fiat(self.order, self.seller)

        self.assertTrue(valid)
        self._assert_finished()
        mock_sleep.assert_not_called()

    @patch(NOOP_SLEEP)
    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_not_settled_in_window_keeps_order_waiting(
        self, mock_settle, mock_check, mock_cancel, mock_notify, _m, mock_sleep
    ):
        valid, ctx = Logics.confirm_fiat(self.order, self.seller)

        self.assertTrue(valid)
        self._assert_waiting()
        self.assertEqual(mock_check.call_count, HTLC_SETTLED_CHECK_ATTEMPTS)
        self.assertEqual(mock_sleep.call_count, HTLC_SETTLED_CHECK_ATTEMPTS - 1)
        mock_cancel.assert_not_called()
        mock_notify.delay.assert_not_called()

    @patch(NOOP_SLEEP)
    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    @patch(f"{NOOP_LN}.settle_hold_invoice", return_value=True)
    def test_second_confirmation_does_not_settle_again(
        self, mock_settle, mock_check, mock_cancel, _n, _m, _s
    ):
        mock_check.return_value = False
        Logics.confirm_fiat(self.order, self.seller)
        self._assert_waiting()

        mock_settle.side_effect = Exception("invoice already settled")
        mock_check.return_value = True
        valid, ctx = Logics.confirm_fiat(self.order, self.seller)

        self.assertTrue(valid)
        self._assert_finished()
        mock_settle.assert_called_once()

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_follow_invoices_finishes_order(
        self, mock_settle, mock_check, mock_cancel, _n, _m
    ):
        self.trade_escrow.status = LNPayment.Status.SETLED
        self.trade_escrow.save(update_fields=["status"])
        command = FollowInvoices()

        mock_check.return_value = False
        command.finish_settled_escrows()
        self._assert_waiting()

        mock_check.return_value = True
        command.finish_settled_escrows()
        self._assert_finished()
        mock_settle.assert_not_called()

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    def test_follow_invoices_ignores_other_statuses(
        self, mock_check, mock_cancel, _n, _m
    ):
        self.trade_escrow.status = LNPayment.Status.SETLED
        self.trade_escrow.save(update_fields=["status"])
        self.order.update_status(Order.Status.DIS)

        FollowInvoices().finish_settled_escrows()

        self._refresh()
        self.assertEqual(self.order.status, Order.Status.DIS)
        mock_check.assert_not_called()
        mock_cancel.assert_not_called()

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=True)
    def test_finish_runs_once(self, mock_check, mock_cancel, mock_notify, _m):
        self.trade_escrow.status = LNPayment.Status.SETLED
        self.trade_escrow.save(update_fields=["status"])

        self.assertTrue(Logics.finish_seller_confirmation(self.order))
        self.assertFalse(Logics.finish_seller_confirmation(self.order))

        self._assert_finished()
        self.assertEqual(mock_cancel.call_count, 2)
        mock_notify.delay.assert_called_once()

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    def test_buyer_cannot_undo_after_escrow_settled(self, _n, _m):
        self.trade_escrow.status = LNPayment.Status.SETLED
        self.trade_escrow.save(update_fields=["status"])

        valid, ctx = Logics.undo_confirm_fiat_sent(self.order, self.buyer)

        self.assertFalse(valid)
        self.assertIn("bad_request", ctx)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.FSE)
        self.assertTrue(self.order.is_fiat_sent)

    @patch(NOOP_SLEEP)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    def test_slashed_bond_settled_after_a_few_lookups(self, mock_check, mock_sleep):
        self.maker_bond.status = LNPayment.Status.SETLED
        self.maker_bond.save(update_fields=["status"])
        mock_check.side_effect = [False, False, True]

        problem = Logics.reward_source_problem(
            self.order, self.maker_bond, self.taker_bond, 1_500
        )

        self.assertIsNone(problem)
        self.assertEqual(mock_check.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled")
    @patch(f"{NOOP_LN}.settle_hold_invoice")
    def test_follow_invoices_finishes_undone_cha_order(
        self, mock_settle, mock_check, mock_cancel, mock_notify, _m
    ):
        # State left by "undo fiat sent" after the escrow was settled.
        self.trade_escrow.status = LNPayment.Status.SETLED
        self.trade_escrow.save(update_fields=["status"])
        self.order.update_status(Order.Status.CHA)
        self.order.is_fiat_sent = False
        self.order.reverted_fiat_sent = True
        self.order.save(update_fields=["is_fiat_sent", "reverted_fiat_sent"])
        command = FollowInvoices()

        mock_check.return_value = False
        command.finish_settled_escrows()
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.CHA)
        self.assertEqual(self.payout.status, LNPayment.Status.VALIDI)

        mock_check.return_value = True
        command.finish_settled_escrows()
        self._assert_finished()
        mock_settle.assert_not_called()
        self.assertEqual(mock_cancel.call_count, 2)
        mock_notify.delay.assert_called_once_with(
            order_id=self.order.id, message="trade_successful"
        )

    @patch(NOOP_NOTIFY_MODEL)
    @patch(NOOP_NOTIFY)
    @patch("api.logics.nostr_send_order_event")
    @patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
    def test_no_collaborative_cancel_with_settled_escrow(
        self, mock_cancel, _nostr, _n, _m
    ):
        self.trade_escrow.status = LNPayment.Status.SETLED
        self.trade_escrow.save(update_fields=["status"])
        self.order.update_status(Order.Status.CHA)
        self.order.maker_asked_cancel = True
        self.order.save(update_fields=["maker_asked_cancel"])

        valid, ctx = Logics.cancel_order(self.order, self.taker)

        self.assertFalse(valid)
        self.assertIn("bad_request", ctx)
        self._refresh()
        self.assertEqual(self.order.status, Order.Status.CHA)
        self.assertEqual(self.trade_escrow.status, LNPayment.Status.SETLED)
        self.assertEqual(self.maker_bond.status, LNPayment.Status.LOCKED)
        mock_cancel.assert_not_called()

    @patch(NOOP_SLEEP)
    @patch(f"{NOOP_LN}.double_check_htlc_is_settled", return_value=False)
    def test_wait_window_is_configurable(self, mock_check, mock_sleep):
        with patch.object(api.logics, "HTLC_SETTLED_CHECK_ATTEMPTS", 4), patch.object(
            api.logics, "HTLC_SETTLED_CHECK_INTERVAL", 1.5
        ):
            self.assertFalse(Logics.wait_htlc_settled(self.trade_escrow.payment_hash))

        self.assertEqual(mock_check.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 3)
        mock_sleep.assert_called_with(1.5)
