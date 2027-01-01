"""
Unit tests for collaborative cancel requests around 'fiat sent'.

Cancel is refused in FSE, and undo_confirm_fiat_sent() brings the order back to CHA.
A request made before 'fiat sent' must not survive: otherwise, after the undo, the
other side's cancel accepts it at once and the escrow goes back to the seller while
the buyer may already have paid the fiat.

Tests:
    1. A pending request is cleared when the buyer confirms 'fiat sent'.
    2. After undoing 'fiat sent', the other side's cancel only registers a new request
       (order stays in CHA, nothing is returned).
    3. After the undo, a new request plus the other side's acceptance still cancels.
    4. Cancel is still refused in FSE (error 1021).
    5. A request in CHA is still accepted by the other side.
    6. No request pending: nothing is saved or logged for them.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.errors import new_error
from api.logics import Logics
from api.models import LNPayment, Order

NOOP_LN = "api.logics.LNNode"
NOOP_NOTIFY = "api.logics.send_notification"
NOOP_NOSTR = "api.logics.nostr_send_order_event"


def _make_lnpayment(concept, sender_user, sats):
    now = timezone.now()
    return LNPayment.objects.create(
        type=LNPayment.Types.HOLD,
        concept=concept,
        status=LNPayment.Status.LOCKED,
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


@patch(NOOP_NOSTR)
@patch(NOOP_NOTIFY)
@patch(f"{NOOP_LN}.cancel_return_hold_invoice", return_value=True)
class CollaborativeCancelAroundFiatSentTest(TestCase):
    def setUp(self):
        self.buyer, self.seller = _make_users(2)
        now = timezone.now()
        self.order = Order.objects.create(
            type=Order.Types.BUY,
            status=Order.Status.CHA,
            created_at=now,
            expires_at=now + timedelta(hours=3),
            has_range=False,
            amount=100,
            satoshis=100_000,
            t0_satoshis=100_000,
            last_satoshis=100_000,
            maker=self.buyer,
            taker=self.seller,
            maker_bond=_make_lnpayment(LNPayment.Concepts.MAKEBOND, self.buyer, 3_000),
            taker_bond=_make_lnpayment(LNPayment.Concepts.TAKEBOND, self.seller, 3_000),
            trade_escrow=_make_lnpayment(
                LNPayment.Concepts.TRESCROW, self.seller, 100_000
            ),
            bond_size=3,
        )

    def _cancel(self, user):
        return Logics.cancel_order(self.order, user)

    def _assert_no_requests(self):
        self.order.refresh_from_db()
        self.assertFalse(self.order.maker_asked_cancel)
        self.assertFalse(self.order.taker_asked_cancel)

    def test_fiat_sent_clears_a_pending_request(self, mock_cancel, *_):
        self.assertEqual(self._cancel(self.seller), (True, None))

        with patch.object(Order, "log", autospec=True) as mock_log:
            self.assertEqual(Logics.confirm_fiat(self.order, self.buyer), (True, None))

        self._assert_no_requests()
        self.assertEqual(self.order.status, Order.Status.FSE)
        self.assertTrue(
            any("were cleared" in c.args[1] for c in mock_log.call_args_list)
        )
        mock_cancel.assert_not_called()

    def test_undo_fiat_sent_does_not_revive_an_old_request(self, mock_cancel, *_):
        self.assertEqual(self._cancel(self.buyer), (True, None))
        Logics.confirm_fiat(self.order, self.buyer)
        self.assertEqual(
            Logics.undo_confirm_fiat_sent(self.order, self.buyer), (True, None)
        )
        self._assert_no_requests()
        self.assertEqual(self.order.status, Order.Status.CHA)

        self.assertEqual(self._cancel(self.seller), (True, None))

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CHA)
        self.assertTrue(self.order.taker_asked_cancel)
        self.assertFalse(self.order.maker_asked_cancel)
        mock_cancel.assert_not_called()

    def test_new_request_after_undo_can_still_be_accepted(self, mock_cancel, *_):
        self._cancel(self.buyer)
        Logics.confirm_fiat(self.order, self.buyer)
        Logics.undo_confirm_fiat_sent(self.order, self.buyer)

        self.assertEqual(self._cancel(self.seller), (True, None))
        self.assertEqual(self._cancel(self.buyer), (True, None))

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CCA)
        self.assertEqual(mock_cancel.call_count, 3)

    def test_cancel_is_still_refused_after_fiat_sent(self, mock_cancel, *_):
        self._cancel(self.buyer)
        Logics.confirm_fiat(self.order, self.buyer)

        valid, context = self._cancel(self.seller)

        self.assertFalse(valid)
        self.assertEqual(context, new_error(1021))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.FSE)
        mock_cancel.assert_not_called()

    def test_request_in_chat_is_still_accepted(self, mock_cancel, *_):
        self._cancel(self.buyer)

        self.assertEqual(self._cancel(self.seller), (True, None))

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.CCA)
        self.assertEqual(mock_cancel.call_count, 3)

    def test_no_pending_request_saves_and_logs_nothing(self, *_):
        with (
            patch.object(Order, "save", autospec=True) as mock_save,
            patch.object(Order, "log", autospec=True) as mock_log,
        ):
            Logics._clear_collab_cancel_requests(self.order, "test")

        mock_save.assert_not_called()
        mock_log.assert_not_called()
