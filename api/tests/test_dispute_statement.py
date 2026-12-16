"""
Unit tests for Logics.dispute_statement() and the submit_statement char limits.

The dispute statement is a cleartext PGP-signed payload extracted by
verify_signed_message() before reaching Logics. When the user attaches chat
logs, the extracted statement is a JSON document holding both the plaintext and
the original PGP ciphertext of each message, so the length limits and the
statement storage must tolerate that shape.

Tests:
    1. Order in wrong status -> error 1014.
    2. Statement shorter than 100 chars -> error 2001.
    3. Statement longer than 50,000 chars -> error 2000.
    4. Maker statement stored, order stays in DIS.
    5. Taker statement stored, order stays in DIS.
    6. Both statements in -> order moves to WFR with refreshed expiry.
    7. Boundaries accepted: exactly 100 and exactly 50,000 chars.
    8. JSON payload with attached chat logs (plaintext + PGP ciphertext) accepted.
"""

import json
import uuid
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.logics import Logics
from api.models import LNPayment, Order

STATEMENT_MIN_LENGTH = 100
STATEMENT_MAX_LENGTH = 50_000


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


def _statement_of_length(length):
    base = (
        "I am the maker and the taker never sent the fiat. My contact method is "
        "simplex: https://simplex.example/link. Please review the attached evidence."
    )
    if len(base) >= length:
        return base[:length]
    return base + " " + ("x" * (length - len(base) - 1))


def _chat_log_payload(n_messages=3):
    """A dispute statement shaped like the frontend's attach-logs export."""
    messages = []
    for i in range(1, n_messages + 1):
        messages.append(
            {
                "index": i,
                "encryptedMessage": "-----BEGIN PGP MESSAGE-----\n"
                + "a" * 64
                + "\n-----END PGP MESSAGE-----",
                "plainTextMessage": f"chat message {i}: the taker never sent the fiat",
                "validSignature": True,
                "userNick": "peerNick" if i % 2 else "urNick",
                "time": "2026-11-29 00:00:00",
            }
        )
    payload = {
        "statement": _statement_of_length(200),
        "messages": messages,
    }
    return json.dumps(payload, indent=2)


class DisputeStatementTest(TestCase):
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
            status=Order.Status.DIS,
            expires_at=timezone.now() + timedelta(days=1),
        )

    def test_wrong_status_returns_error_1014(self):
        self.order.update_status(Order.Status.CHA)
        valid, context = Logics.dispute_statement(
            self.order, self.maker, _statement_of_length(200)
        )
        self.assertFalse(valid)
        self.assertEqual(context["error_code"], 1014)

    def test_too_short_statement_returns_error_2001(self):
        valid, context = Logics.dispute_statement(
            self.order, self.maker, _statement_of_length(STATEMENT_MIN_LENGTH - 1)
        )
        self.assertFalse(valid)
        self.assertEqual(context["error_code"], 2001)

    def test_too_long_statement_returns_error_2000(self):
        valid, context = Logics.dispute_statement(
            self.order, self.maker, _statement_of_length(STATEMENT_MAX_LENGTH + 1)
        )
        self.assertFalse(valid)
        self.assertEqual(context["error_code"], 2000)

    def test_maker_statement_is_stored_and_order_stays_in_dispute(self):
        statement = _statement_of_length(500)
        valid, context = Logics.dispute_statement(self.order, self.maker, statement)
        self.assertTrue(valid)
        self.assertIsNone(context)
        self.order.refresh_from_db()
        self.assertEqual(self.order.maker_statement, statement)
        self.assertEqual(self.order.status, Order.Status.DIS)

    def test_taker_statement_is_stored_and_order_stays_in_dispute(self):
        statement = _statement_of_length(500)
        valid, context = Logics.dispute_statement(self.order, self.taker, statement)
        self.assertTrue(valid)
        self.order.refresh_from_db()
        self.assertEqual(self.order.taker_statement, statement)
        self.assertEqual(self.order.status, Order.Status.DIS)

    def test_both_statements_move_order_to_wait_for_resolution(self):
        valid, _ = Logics.dispute_statement(
            self.order, self.maker, _statement_of_length(500)
        )
        self.assertTrue(valid)
        valid, _ = Logics.dispute_statement(
            self.order, self.taker, _statement_of_length(500)
        )
        self.assertTrue(valid)

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, Order.Status.WFR)
        self.assertIsNotNone(self.order.expires_at)
        self.assertGreater(self.order.expires_at, timezone.now())

    def test_statement_boundaries_are_accepted(self):
        valid, context = Logics.dispute_statement(
            self.order, self.maker, _statement_of_length(STATEMENT_MIN_LENGTH)
        )
        self.assertTrue(valid, context)
        valid, context = Logics.dispute_statement(
            self.order, self.taker, _statement_of_length(STATEMENT_MAX_LENGTH)
        )
        self.assertTrue(valid, context)
        self.order.refresh_from_db()
        self.assertEqual(
            self.order.maker_statement, _statement_of_length(STATEMENT_MIN_LENGTH)
        )
        self.assertEqual(
            self.order.taker_statement, _statement_of_length(STATEMENT_MAX_LENGTH)
        )

    def test_statement_with_attached_chat_logs_is_accepted(self):
        statement = _chat_log_payload()
        self.assertGreater(len(statement), STATEMENT_MIN_LENGTH)
        self.assertLess(len(statement), STATEMENT_MAX_LENGTH)

        valid, context = Logics.dispute_statement(self.order, self.maker, statement)
        self.assertTrue(valid, context)

        self.order.refresh_from_db()
        parsed = json.loads(self.order.maker_statement)
        self.assertTrue(
            parsed["messages"][0]["encryptedMessage"].startswith(
                "-----BEGIN PGP MESSAGE-----"
            )
        )
        self.assertTrue(parsed["messages"][0]["plainTextMessage"])
