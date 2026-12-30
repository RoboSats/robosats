"""
Unit tests for Logics.reconcile_reward_withdrawals and LNNode.track_payment.

A reward withdrawal is paid inside the HTTP request. When the worker is killed
mid-payment the WITHREWA row stays VALIDI/FLIGHT with earned_rewards already
at 0. The reconcile task asks the node what happened and settles the row:
SUCCEEDED credits claimed_rewards, FAILED (or never initiated and expired)
refunds earned_rewards, anything else is left for the next run.

The node lookup is mocked; payment rows and robots are real DB rows.
"""

import contextlib
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import grpc
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.logics import Logics
from api.models import LNPayment

TRACK = "api.logics.LNNode.track_payment"


def _robot_user(earned=0, claimed=0):
    user = User.objects.create(username=f"reconcile-{uuid.uuid4().hex[:8]}")
    user.robot.earned_rewards = earned
    user.robot.claimed_rewards = claimed
    user.robot.save(update_fields=["earned_rewards", "claimed_rewards"])
    return user


def _withdrawal(
    user,
    status=LNPayment.Status.VALIDI,
    age=timedelta(minutes=10),
    expires_in=timedelta(hours=1),
    num_satoshis=490,
    routing_budget_ppm=20000,
    routing_budget_sats=10,
):
    started = timezone.now() - age
    return LNPayment.objects.create(
        concept=LNPayment.Concepts.WITHREWA,
        type=LNPayment.Types.NORM,
        status=status,
        receiver=user,
        payment_hash=uuid.uuid4().hex,
        invoice=f"lnbcrt{uuid.uuid4().hex}",
        num_satoshis=num_satoshis,
        routing_budget_ppm=routing_budget_ppm,
        routing_budget_sats=routing_budget_sats,
        created_at=started,
        expires_at=timezone.now() + expires_in,
        last_routing_time=started,
    )


def _node(status, **extra):
    return {"status": status, "failure_reason": None, **extra}


class ReconcileRewardWithdrawalsTest(TestCase):
    def _reconcile(self, node_result):
        with patch(TRACK, return_value=node_result) as track:
            results = Logics.reconcile_reward_withdrawals()
        return results, track

    def _assert_robot(self, user, earned, claimed):
        user.robot.refresh_from_db()
        self.assertEqual(user.robot.earned_rewards, earned)
        self.assertEqual(user.robot.claimed_rewards, claimed)

    def test_succeeded_credits_claimed_rewards(self):
        user = _robot_user(claimed=100)
        lnp = _withdrawal(user)

        self._reconcile(_node(LNPayment.Status.SUCCED, fee=1.5, preimage="ab" * 32))

        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.SUCCED)
        self.assertEqual(float(lnp.fee), 1.5)
        self.assertEqual(lnp.preimage, "ab" * 32)
        self._assert_robot(user, earned=0, claimed=590)

    def test_failed_refunds_reserved_rewards(self):
        user = _robot_user()
        lnp = _withdrawal(user)

        self._reconcile(
            {
                "status": LNPayment.Status.FAILRO,
                "failure_reason": LNPayment.FailureReason.TIMEOUT,
            }
        )

        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.FAILRO)
        self.assertEqual(lnp.failure_reason, LNPayment.FailureReason.TIMEOUT)
        self._assert_robot(user, earned=500, claimed=0)

    def test_failed_without_robot_budget_refunds_net_amount(self):
        user = _robot_user()
        _withdrawal(user, num_satoshis=500, routing_budget_ppm=0, routing_budget_sats=2)

        self._reconcile(_node(LNPayment.Status.FAILRO))

        self._assert_robot(user, earned=500, claimed=0)

    def test_not_initiated_and_expired_refunds(self):
        user = _robot_user()
        lnp = _withdrawal(user, expires_in=-timedelta(minutes=1))

        self._reconcile(_node(None))

        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.FAILRO)
        self._assert_robot(user, earned=500, claimed=0)

    def test_not_initiated_and_not_expired_is_left_alone(self):
        user = _robot_user()
        lnp = _withdrawal(user)

        self._reconcile(_node(None))

        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.VALIDI)
        self._assert_robot(user, earned=0, claimed=0)

    def test_in_flight_is_left_alone(self):
        user = _robot_user()
        lnp = _withdrawal(user, status=LNPayment.Status.FLIGHT)

        self._reconcile(_node(LNPayment.Status.FLIGHT))

        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.FLIGHT)
        self._assert_robot(user, earned=0, claimed=0)

    def test_final_rows_are_not_looked_up(self):
        user = _robot_user()
        succeeded = _withdrawal(user, status=LNPayment.Status.SUCCED)
        failed = _withdrawal(user, status=LNPayment.Status.FAILRO)

        _, track = self._reconcile(_node(LNPayment.Status.FAILRO))

        track.assert_not_called()
        succeeded.refresh_from_db()
        failed.refresh_from_db()
        self.assertEqual(succeeded.status, LNPayment.Status.SUCCED)
        self.assertEqual(failed.status, LNPayment.Status.FAILRO)
        self._assert_robot(user, earned=0, claimed=0)

    def test_recent_withdrawal_is_not_looked_up(self):
        user = _robot_user()
        _withdrawal(user, age=timedelta(seconds=30))

        _, track = self._reconcile(_node(LNPayment.Status.FAILRO))

        track.assert_not_called()
        self._assert_robot(user, earned=0, claimed=0)

    def test_other_concepts_are_not_looked_up(self):
        user = _robot_user()
        lnp = _withdrawal(user)
        lnp.concept = LNPayment.Concepts.COMDONAT
        lnp.save(update_fields=["concept"])

        _, track = self._reconcile(_node(LNPayment.Status.FAILRO))

        track.assert_not_called()

    def test_node_unreachable_is_left_for_next_run(self):
        user = _robot_user()
        lnp = _withdrawal(user)

        with patch(TRACK, side_effect=Exception("connection refused")):
            results = Logics.reconcile_reward_withdrawals()

        self.assertIn("node lookup failed", results[lnp.payment_hash])
        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.VALIDI)
        self._assert_robot(user, earned=0, claimed=0)

    def test_repeated_runs_refund_once(self):
        user = _robot_user()
        _withdrawal(user)

        self._reconcile(_node(LNPayment.Status.FAILRO))
        _, track = self._reconcile(_node(LNPayment.Status.FAILRO))

        track.assert_not_called()
        self._assert_robot(user, earned=500, claimed=0)

    def test_row_resolved_concurrently_is_not_credited_again(self):
        user = _robot_user()
        lnp = _withdrawal(user)

        def resolved_elsewhere(lnpayment):
            LNPayment.objects.filter(pk=lnpayment.pk).update(
                status=LNPayment.Status.FAILRO
            )
            return _node(LNPayment.Status.FAILRO)

        with patch(TRACK, side_effect=resolved_elsewhere):
            Logics.reconcile_reward_withdrawals()

        lnp.refresh_from_db()
        self.assertEqual(lnp.status, LNPayment.Status.FAILRO)
        self._assert_robot(user, earned=0, claimed=0)

    def test_task_is_scheduled(self):
        from robosats.celery import app

        tasks = {entry["task"] for entry in app.conf.beat_schedule.values()}
        self.assertIn("reconcile_reward_withdrawals", tasks)


class _Stream:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.cancel = MagicMock()

    def __iter__(self):
        return self

    def __next__(self):
        if self.error:
            raise self.error
        return self.response


class _RpcError(grpc.RpcError):
    def __init__(self, details):
        self.details_text = details

    def __str__(self):
        return self.details_text


def _lnpayment():
    lnp = MagicMock(spec=LNPayment)
    lnp.payment_hash = "aa" * 32
    lnp.invoice = "lnbcrt1..."
    return lnp


class LNDTrackPaymentTest(TestCase):
    @contextlib.contextmanager
    def _stubs(self, stream, features=()):
        router = MagicMock()
        router.TrackPaymentV2.return_value = stream
        lightning = MagicMock()
        lightning.DecodePayReq.return_value = MagicMock(
            features={bit: MagicMock() for bit in features}
        )
        with (
            patch(
                "api.lightning.lnd.router_pb2_grpc.RouterStub",
                return_value=router,
            ),
            patch(
                "api.lightning.lnd.lightning_pb2_grpc.LightningStub",
                return_value=lightning,
            ),
        ):
            from api.lightning.lnd import LNDNode

            yield LNDNode

    def _payment(self, status, **fields):
        from api.lightning import lightning_pb2

        return MagicMock(
            status=getattr(lightning_pb2.Payment.PaymentStatus, status), **fields
        )

    def test_succeeded(self):
        stream = _Stream(
            self._payment("SUCCEEDED", fee_msat=1500, payment_preimage="ab" * 32)
        )
        with self._stubs(stream) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.SUCCED)
        self.assertEqual(result["fee"], 1.5)
        self.assertEqual(result["preimage"], "ab" * 32)
        stream.cancel.assert_called_once()

    def test_failed(self):
        stream = _Stream(self._payment("FAILED", failure_reason=1))
        with self._stubs(stream) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.FAILRO)
        self.assertEqual(result["failure_reason"], 1)

    def test_in_flight(self):
        stream = _Stream(self._payment("IN_FLIGHT"))
        with self._stubs(stream) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.FLIGHT)

    def test_not_initiated(self):
        stream = _Stream(error=_RpcError("payment isn't initiated"))
        with self._stubs(stream) as node:
            result = node.track_payment(_lnpayment())

        self.assertIsNone(result["status"])

    def test_not_initiated_amp_invoice_stays_undecided(self):
        stream = _Stream(error=_RpcError("payment isn't initiated"))
        with self._stubs(stream, features=(30,)) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.FLIGHT)

    def test_other_errors_raise(self):
        stream = _Stream(error=_RpcError("connection refused"))
        with self._stubs(stream) as node:
            with self.assertRaises(grpc.RpcError):
                node.track_payment(_lnpayment())


class CLNTrackPaymentTest(TestCase):
    @contextlib.contextmanager
    def _stub(self, pays):
        from api.tests.test_lightning_node import _make_cln_import_patches

        nodestub = MagicMock()
        nodestub.ListPays.return_value = MagicMock(pays=pays)
        with contextlib.ExitStack() as stack:
            for patcher in _make_cln_import_patches():
                stack.enter_context(patcher)
            from api.lightning.cln import CLNNode

            stack.enter_context(
                patch("api.lightning.cln.node_pb2_grpc.NodeStub", return_value=nodestub)
            )
            yield CLNNode

    def _pay(self, status, **fields):
        from api.lightning import node_pb2

        return MagicMock(
            status=getattr(node_pb2.ListpaysPays.ListpaysPaysStatus, status), **fields
        )

    def test_no_pays_is_not_initiated(self):
        with self._stub([]) as node:
            result = node.track_payment(_lnpayment())

        self.assertIsNone(result["status"])

    def test_complete(self):
        pay = self._pay(
            "COMPLETE",
            amount_sent_msat=MagicMock(msat=491_500),
            amount_msat=MagicMock(msat=490_000),
            preimage=bytes.fromhex("ab" * 32),
        )
        with self._stub([self._pay("FAILED"), pay]) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.SUCCED)
        self.assertEqual(result["fee"], 1.5)
        self.assertEqual(result["preimage"], "ab" * 32)

    def test_all_failed(self):
        with self._stub([self._pay("FAILED"), self._pay("FAILED")]) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.FAILRO)

    def test_pending(self):
        with self._stub([self._pay("FAILED"), self._pay("PENDING")]) as node:
            result = node.track_payment(_lnpayment())

        self.assertEqual(result["status"], LNPayment.Status.FLIGHT)
