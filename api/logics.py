import math
import time
from datetime import timedelta

from decouple import config, Csv
from django.contrib.auth.models import User
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.utils.html import format_html
from django.db import transaction

from api.lightning.node import LNNode
from api.errors import new_error
from api.models import (
    Currency,
    LNPayment,
    MarketTick,
    OnchainPayment,
    Order,
    TakeOrder,
    Robot,
)
from api.tasks import send_devfund_donation, send_notification, nostr_send_order_event
from api.utils import get_minning_fee, validate_onchain_address, location_country

FEE = float(config("FEE"))
MAKER_FEE_SPLIT = float(config("MAKER_FEE_SPLIT"))

ESCROW_USERNAME = config("ESCROW_USERNAME")
PENALTY_TIMEOUT = int(config("PENALTY_TIMEOUT"))

MIN_ORDER_SIZE = config("MIN_ORDER_SIZE", cast=int, default=20_000)
MAX_ORDER_SIZE = config("MAX_ORDER_SIZE", cast=int, default=500_000)

EXP_MAKER_BOND_INVOICE = int(config("EXP_MAKER_BOND_INVOICE"))
EXP_TAKER_BOND_INVOICE = int(config("EXP_TAKER_BOND_INVOICE"))

BLOCK_TIME = float(config("BLOCK_TIME"))
MAX_MINING_NETWORK_SPEEDUP_EXPECTED = float(
    config("MAX_MINING_NETWORK_SPEEDUP_EXPECTED")
)

GEOBLOCKED_COUNTRIES = config("GEOBLOCKED_COUNTRIES", cast=Csv(), default="")

# How long to wait for the node to report a hold invoice as SETTLED after settling it
# (LND v0.22 reports it as ACCEPTED until the HTLC is irrevocably settled with the peer).
# Default: 30 lookups 0.2 s apart, about 6 s.
HTLC_SETTLED_CHECK_ATTEMPTS = max(
    1, config("HTLC_SETTLED_CHECK_ATTEMPTS", cast=int, default=30)
)
HTLC_SETTLED_CHECK_INTERVAL = max(
    0.0, config("HTLC_SETTLED_CHECK_INTERVAL", cast=float, default=0.2)
)


def payout_problem(lnpayment):
    """Why a buyer payout must not be sent now, or None. Checked right before every
    attempt, against the lightning node and not only the database: the escrow that
    backs it must be settled in the lightning node and cover it, and PAYOUT_MAX_SATS
    (if set) caps a single payout."""
    if lnpayment.concept != LNPayment.Concepts.PAYBUYER:
        return "not a buyer payout"
    order = Order.objects.filter(payout=lnpayment).first()
    if order is None:
        return "no order has this payout"
    if order.status not in (Order.Status.PAY, Order.Status.FAI):
        return f"order status is {order.get_status_display()}"
    escrow = order.trade_escrow
    if escrow is None or escrow.status != LNPayment.Status.SETLED:
        return "the trade escrow is not settled"
    if escrow.num_satoshis < lnpayment.num_satoshis:
        return f"payout {lnpayment.num_satoshis} > escrow {escrow.num_satoshis}"
    cap = config("PAYOUT_MAX_SATS", cast=int, default=0)
    if cap and lnpayment.num_satoshis > cap:
        return f"payout {lnpayment.num_satoshis} is over PAYOUT_MAX_SATS ({cap})"
    return escrow_collection_problem(order)


def escrow_collection_problem(order, wait=False):
    """Why the trade escrow of an order can't be paid out or credited yet, or None.
    The database status is not enough: since LND v0.22 a settled hold invoice is
    PENDING_SETTLE until the HTLC is irrevocably settled, and it ends CANCELED
    (nothing received) if collection fails after the preimage was released.
    With wait=True, polls like Logics.wait_htlc_settled."""
    escrow = order.trade_escrow
    if escrow is None or escrow.status != LNPayment.Status.SETLED:
        return "the trade escrow is not settled"
    try:
        if wait:
            settled = Logics.wait_htlc_settled(escrow.payment_hash)
        else:
            settled = LNNode.double_check_htlc_is_settled(escrow.payment_hash)
    except Exception as e:
        return f"could not check the escrow in the lightning node ({e})"
    if not settled:
        return "the lightning node does not show the trade escrow as settled"
    return None


def hold_invoice_state(lnpayment, wait=False):
    """What the coordinator holds of a hold invoice, as the node reports it:
    "settled" (received), "returned" (the node shows it CANCELED, or RoboSats
    returned it: nothing was received) or "pending" (still locked, the settle
    not final yet under LND v0.22, or the node could not be checked).
    With wait=True, polls like Logics.wait_htlc_settled."""
    if lnpayment is None or lnpayment.status in (
        LNPayment.Status.RETNED,
        LNPayment.Status.CANCEL,
    ):
        return "returned"
    status, _ = LNNode.lookup_invoice_status(lnpayment)
    if status == LNPayment.Status.CANCEL:
        return "returned"
    if lnpayment.status != LNPayment.Status.SETLED:
        return "pending"
    try:
        if wait:
            settled = Logics.wait_htlc_settled(lnpayment.payment_hash)
        else:
            settled = LNNode.double_check_htlc_is_settled(lnpayment.payment_hash)
    except Exception:
        return "pending"
    return "settled" if settled else "pending"


class Logics:
    @classmethod
    def validate_already_maker_or_taker(cls, user):
        """Validates if a use is already not part of an active order"""

        active_order_status = [
            Order.Status.WFB,
            Order.Status.PUB,
            Order.Status.PAU,
            Order.Status.TAK,
            Order.Status.WF2,
            Order.Status.WFE,
            Order.Status.WFI,
            Order.Status.CHA,
            Order.Status.FSE,
            Order.Status.DIS,
            Order.Status.WFR,
        ]
        """Checks if the user is already partipant of an active order"""
        queryset_maker = Order.objects.filter(
            maker=user, status__in=active_order_status
        )
        if queryset_maker.exists():
            return (
                False,
                new_error(1000),
                queryset_maker[0],
            )

        queryset_taker = Order.objects.filter(
            taker=user, status__in=active_order_status
        )
        queryset_pretaker = TakeOrder.objects.filter(
            taker=user, expires_at__gt=timezone.now()
        )
        if queryset_taker.exists():
            return (
                False,
                new_error(1001),
                queryset_taker[0],
            )
        elif queryset_pretaker.exists():
            return (
                False,
                new_error(1002),
                queryset_pretaker[0].order,
            )

        # Edge case when the user is in an order that is failing payment and he is the buyer
        queryset = Order.objects.filter(
            Q(maker=user) | Q(taker=user),
            status__in=[Order.Status.FAI, Order.Status.PAY],
        )
        if queryset.exists():
            order = queryset[0]
            if cls.is_buyer(order, user):
                return (
                    False,
                    new_error(1003),
                    order,
                )

        return True, None, None

    @classmethod
    def validate_order_size(cls, order):
        """Validates if order size in Sats is within limits at t0"""
        if not order.has_range:
            if order.t0_satoshis > MAX_ORDER_SIZE:
                return False, new_error(
                    1004,
                    {
                        "order_amount": order.t0_satoshis,
                        "max_order_size": MAX_ORDER_SIZE,
                    },
                )
            if order.t0_satoshis < MIN_ORDER_SIZE:
                return False, new_error(
                    1005,
                    {
                        "order_amount": order.t0_satoshis,
                        "min_order_size": MIN_ORDER_SIZE,
                    },
                )
        elif order.has_range:
            min_sats = cls.calc_sats(
                order.min_amount, order.currency.exchange_rate, order.premium
            )
            max_sats = cls.calc_sats(
                order.max_amount, order.currency.exchange_rate, order.premium
            )
            if min_sats > max_sats / 1.5:
                return False, new_error(1006)
            elif max_sats > MAX_ORDER_SIZE:
                return False, new_error(
                    1007, {"max_sats": int(max_sats), "max_order_size": MAX_ORDER_SIZE}
                )
            elif min_sats < MIN_ORDER_SIZE:
                return False, new_error(
                    1008, {"min_sats": int(min_sats), "min_order_size": MIN_ORDER_SIZE}
                )
            elif min_sats < max_sats / 15:
                return False, new_error(1009)

        return True, None

    @classmethod
    def validate_location(cls, order) -> bool:
        if not (order.latitude or order.longitude):
            return True, None

        country = location_country(order.longitude, order.latitude)
        if country in GEOBLOCKED_COUNTRIES:
            return False, new_error(1010, {"country": country})
        else:
            return True, None

    def validate_amount_within_range(order, amount):
        if amount > float(order.max_amount) or amount < float(order.min_amount):
            return False, new_error(1011)

        return True, None

    def user_activity_status(last_seen):
        if last_seen > (timezone.now() - timedelta(minutes=2)):
            return "Active"
        elif last_seen > (timezone.now() - timedelta(minutes=10)):
            return "Seen recently"
        else:
            return "Inactive"

    @classmethod
    def take(cls, order, user, amount=None):
        is_penalized, time_out = cls.is_penalized(user)
        take_order = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        )
        if is_penalized:
            return False, new_error(1012, {"time_out": time_out})
        elif take_order.exists():
            order.log(
                f"Order already Pre-Taken by Robot({user.robot.id},{user.username}) for {order.amount} fiat units"
            )
            return True, None
        else:
            take_order = TakeOrder.objects.create(
                taker=user,
                order=order,
                expires_at=timezone.now()
                + timedelta(seconds=order.t_to_expire(Order.Status.TAK)),
            )

            if order.has_range:
                take_order.amount = amount
            else:
                take_order.amount = order.amount
            take_order.save(update_fields=["amount"])

            order.log(
                f"Pre-Taken by Robot({user.robot.id},{user.username}) for {order.amount} fiat units"
            )
            return True, None

    def is_buyer(order, user):
        is_maker = order.maker == user
        is_taker = order.taker == user
        is_pretaker = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        ).exists()
        return (is_maker and order.type == Order.Types.BUY) or (
            (is_pretaker or is_taker) and order.type == Order.Types.SELL
        )

    def is_seller(order, user):
        is_maker = order.maker == user
        is_taker = order.taker == user
        is_pretaker = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        ).exists()
        return (is_maker and order.type == Order.Types.SELL) or (
            (is_pretaker or is_taker) and order.type == Order.Types.BUY
        )

    def calc_sats(amount, exchange_rate, premium):
        exchange_rate = float(exchange_rate)
        premium_rate = exchange_rate * (1 + float(premium) / 100)
        return (float(amount) / premium_rate) * 100 * 1000 * 1000

    @classmethod
    def satoshis_now(cls, order, take_amount=None):
        """checks trade amount in sats"""
        if order.is_explicit:
            satoshis_now = order.satoshis
        else:
            if take_amount is not None:
                amount = take_amount
            else:
                amount = order.amount if order.amount is not None else order.max_amount

            satoshis_now = cls.calc_sats(
                amount, order.currency.exchange_rate, order.premium
            )
        return int(satoshis_now)

    def price_and_premium_now(order):
        """computes order price and premium with current rates"""
        exchange_rate = float(order.currency.exchange_rate)
        if not order.is_explicit:
            premium = order.premium
            price = exchange_rate * (1 + float(premium) / 100)
        else:
            amount = order.amount if not order.has_range else order.max_amount
            order_rate = float(amount) / (float(order.satoshis) / 100_000_000)
            premium = order_rate / exchange_rate - 1
            premium = int(premium * 10_000) / 100  # 2 decimals left
            price = order_rate

        significant_digits = 5
        price = round(
            price, significant_digits - int(math.floor(math.log10(abs(price)))) - 1
        )

        return price, premium

    @classmethod
    def take_order_expires(cls, take_order):
        if take_order.expires_at > timezone.now():
            take_order.expires_at = timezone.now()
            take_order.save(update_fields=["expires_at"])
        cls.cancel_bond(take_order.taker_bond)

    @classmethod
    def order_expires(cls, order):
        """General cases when time runs out."""

        # Do not change order status if an order in any with
        # any of these status is sent to expire here
        does_not_expire = [
            Order.Status.UCA,
            Order.Status.EXP,
            Order.Status.TLD,
            Order.Status.DIS,
            Order.Status.CCA,
            Order.Status.PAY,
            Order.Status.SUC,
            Order.Status.FAI,
            Order.Status.MLD,
        ]

        # in any case, if order is_swap and there is an onchain_payment, cancel it.
        # In CHA/FSE only once the dispute is open: open_dispute finishes the trade
        # (and pays this payout) if the seller confirmed and the escrow was received.
        if order.status not in does_not_expire and order.status not in [
            Order.Status.CHA,
            Order.Status.FSE,
        ]:
            cls.cancel_onchain_payment(order)

        if order.status in does_not_expire:
            return False

        elif order.status == Order.Status.WFB:
            order.update_status(Order.Status.EXP)
            order.expiry_reason = Order.ExpiryReasons.NMBOND
            cls.cancel_bond(order.maker_bond)
            order.save(update_fields=["expiry_reason"])

            order.log("Order expired while waiting for maker bond")
            order.log("Maker bond was cancelled")

            return True

        elif order.status in [Order.Status.PUB, Order.Status.PAU]:
            cls.return_bond(order.maker_bond)
            order.update_status(Order.Status.EXP)
            order.expiry_reason = Order.ExpiryReasons.NTAKEN

            take_orders_queryset = TakeOrder.objects.filter(order=order)
            for idx, take_order in enumerate(take_orders_queryset):
                cls.take_order_expires(take_order)

            order.save(update_fields=["expiry_reason"])

            send_notification.delay(order_id=order.id, message="order_expired_untaken")

            nostr_send_order_event.delay(order_id=order.id)

            order.log("Order expired while public or paused")
            order.log("Maker bond was **unlocked**")

            return True

        elif order.status == Order.Status.WF2:
            """Weird case where an order expires and both participants
            did not proceed with the contract. Likely the site was
            down or there was a bug. Still bonds must be charged
            to avoid service DDOS."""

            cls.settle_bond(order.maker_bond)
            cls.settle_bond(order.taker_bond)
            cls.cancel_escrow(order)
            order.update_status(Order.Status.EXP)
            order.expiry_reason = Order.ExpiryReasons.NESINV
            order.save(update_fields=["expiry_reason"])

            order.log(
                "Order expired while waiting for both buyer invoice and seller escrow"
            )
            order.log("Maker bond was **settled**")
            order.log("Taker bond was **settled**")

            return True

        elif order.status == Order.Status.WFE:
            maker_is_seller = cls.is_seller(order, order.maker)
            # If maker is seller, settle the bond and order goes to expired
            if maker_is_seller:
                cls.settle_bond(order.maker_bond)
                cls.return_bond(order.taker_bond)
                # If seller is offline the escrow LNpayment does not exist
                try:
                    cls.cancel_escrow(order)
                except Exception:
                    pass
                order.update_status(Order.Status.EXP)
                order.expiry_reason = Order.ExpiryReasons.NESCRO
                order.save(update_fields=["expiry_reason"])
                # Reward taker with part of the maker bond
                cls.add_slashed_rewards(order, order.maker_bond, order.taker_bond)

                order.log("Order expired while waiting for escrow of the maker/seller")
                order.log("Maker bond was **settled**")
                order.log("Taker bond was **unlocked**")

                return True

            # If maker is buyer, settle the taker's bond order goes back to public
            else:
                cls.settle_bond(order.taker_bond)
                # If seller is offline the escrow LNpayment does not even exist
                try:
                    cls.cancel_escrow(order)
                except Exception:
                    pass
                taker_bond = order.taker_bond
                cls.publish_order(order)
                send_notification.delay(order_id=order.id, message="order_published")
                # Reward maker with part of the taker bond
                cls.add_slashed_rewards(order, taker_bond, order.maker_bond)

                order.log("Order expired while waiting for escrow of the taker/seller")
                order.log("Taker bond was **settled**")

                return True

        elif order.status == Order.Status.WFI:
            # The trade could happen without a buyer invoice. However, this user
            # is likely AFK; will probably desert the contract as well.

            maker_is_buyer = cls.is_buyer(order, order.maker)
            # If maker is buyer, settle the bond and order goes to expired
            if maker_is_buyer:
                cls.settle_bond(order.maker_bond)
                cls.return_bond(order.taker_bond)
                cls.return_escrow(order)
                order.update_status(Order.Status.EXP)
                order.expiry_reason = Order.ExpiryReasons.NINVOI
                order.save(update_fields=["expiry_reason"])
                # Reward taker with part of the maker bond
                cls.add_slashed_rewards(order, order.maker_bond, order.taker_bond)

                order.log("Order expired while waiting for invoice of the maker/buyer")
                order.log("Maker bond was **settled**")
                order.log("Taker bond was **unlocked**")

                return True

            # If maker is seller settle the taker's bond, order goes back to public
            else:
                cls.settle_bond(order.taker_bond)
                cls.return_escrow(order)
                taker_bond = order.taker_bond
                cls.publish_order(order)
                send_notification.delay(order_id=order.id, message="order_published")
                # Reward maker with part of the taker bond
                cls.add_slashed_rewards(order, taker_bond, order.maker_bond)

                order.log("Order expired while waiting for invoice of the taker/buyer")
                order.log("Taker bond was **settled**")

                return True

        elif order.status in [Order.Status.CHA, Order.Status.FSE]:
            # Another weird case. The time to confirm 'fiat sent or received' expired. Yet no dispute
            # was opened. Hint: a seller-scammer could persuade a buyer to not click "fiat
            # sent", we assume this is a dispute case by default.
            valid, _ = cls.open_dispute(order)
            if valid:
                cls.cancel_onchain_payment(order)
                order.log(
                    "Order expired during chat and a dispute was opened automatically"
                )
            elif order.status in [Order.Status.PAY, Order.Status.SUC]:
                # The seller had confirmed and the node reports the escrow
                # settled: open_dispute finished the trade instead.
                order.log(
                    "Order expired after the seller confirmed and the trade escrow was settled: the trade was finished instead of opening a dispute"
                )
            return True

    @classmethod
    def kick_taker(cls, take_order):
        """The taker did not lock the taker_bond. Now he has to go"""
        cls.take_order_expires(take_order)
        # Add a time out to the taker
        if take_order.taker:
            robot = take_order.taker.robot
            robot.penalty_expiration = timezone.now() + timedelta(
                seconds=PENALTY_TIMEOUT
            )
            robot.save(update_fields=["penalty_expiration"])

        take_order.order.log("Taker was kicked out of the order")
        return True

    @classmethod
    def open_dispute(cls, order, user=None):
        # Always settle escrow and bonds during a dispute. Disputes
        # can take long to resolve, it might trigger force closure
        # for unresolved HTLCs) Dispute winner will have to submit a
        # new invoice for value of escrow + bond.

        valid_status_open_dispute = [
            Order.Status.CHA,
            Order.Status.FSE,
        ]

        if order.status not in valid_status_open_dispute:
            return False, new_error(1013)

        if order.expires_at and timezone.now() < order.expires_at - timedelta(hours=18):
            return False, new_error(1054)

        # Same row lock as finish_seller_confirmation, so a seller confirmation that
        # follow_invoices is finishing and this dispute can't interleave.
        with transaction.atomic():
            Order.objects.select_for_update().get(pk=order.pk)
            order.refresh_from_db()
            if order.status not in valid_status_open_dispute:
                return False, new_error(1013)
            return cls._open_dispute_locked(order, user)

    @classmethod
    def _open_dispute_locked(cls, order, user):
        escrow_event = None
        if order.trade_escrow.status == LNPayment.Status.SETLED:
            # The seller already confirmed and the escrow preimage was released.
            # If the node reports it settled, the trade is done: finish it.
            if cls.finish_seller_confirmation(order):
                return False, new_error(1013)
            # Received, but the buyer can't be paid now (e.g. the payout was
            # cancelled); not collected yet (LND v0.22 PENDING_SETTLE, e.g. a
            # peer offline); or CANCELED: collection failed after the preimage
            # was released.
            state = hold_invoice_state(order.trade_escrow)
            if state == "settled":
                escrow_event = "Trade escrow was **settled**"
            elif state == "returned":
                escrow_event = "Trade escrow was settled by the seller, but the lightning node reports its collection **failed** (CANCELED): it was not received"
            else:
                escrow_event = "Trade escrow was settled by the seller, but the lightning node does not report it as received yet"
        else:
            escrow = cls.settle_hold_for_dispute(order.trade_escrow)
            if escrow.status == LNPayment.Status.SETLED:
                escrow_event = "Trade escrow was **settled**"
            else:
                status = LNPayment.Status(escrow.status).label
                escrow_event = f"Trade escrow was **not settled** ({status})"

        # The bonds are settled whatever the escrow state: otherwise they stay
        # locked and the node cancels them back to their payers later on.
        maker_bond = cls.settle_hold_for_dispute(order.maker_bond)
        taker_bond = cls.settle_hold_for_dispute(order.taker_bond)

        order.is_disputed = True
        order.update_status(Order.Status.DIS)
        order.expires_at = timezone.now() + timedelta(
            seconds=order.t_to_expire(Order.Status.DIS)
        )
        order.save(update_fields=["is_disputed", "expires_at"])

        # User could be None if a dispute is open automatically due to time expiration.
        if user is not None:
            robot = user.robot
            robot.num_disputes = robot.num_disputes + 1
            if robot.orders_disputes_started:
                robot.orders_disputes_started = (
                    f"{robot.orders_disputes_started},{order.id}"
                )
            else:
                robot.orders_disputes_started = str(order.id)
            robot.save(update_fields=["num_disputes", "orders_disputes_started"])

        send_notification.delay(order_id=order.id, message="dispute_opened")
        order.log(
            f"Dispute was opened {f'by Robot({user.robot.id},{user.username})' if user else ''}"
        )
        order.log(escrow_event)
        for name, bond in (("Maker", maker_bond), ("Taker", taker_bond)):
            if bond is not None and bond.status == LNPayment.Status.SETLED:
                order.log(f"{name} bond was **settled**")
            else:
                status = LNPayment.Status(bond.status).label if bond else "missing"
                order.log(f"{name} bond was **not settled** ({status})")

        return True, None

    @classmethod
    def settle_hold_for_dispute(cls, lnpayment):
        """Settles a hold invoice that is still locked and returns it. One the node
        already shows settled (e.g. an earlier attempt failed after settling it in
        the node) is recorded as settled. One the node already shows canceled (its
        HTLC timed out, so the payer has the sats back) is recorded as returned.
        Other errors are raised."""
        if lnpayment is None or lnpayment.status != LNPayment.Status.LOCKED:
            return lnpayment
        try:
            settled = LNNode.settle_hold_invoice(lnpayment.preimage)
        except Exception as e:
            if "invoice already canceled" in str(e):
                lnpayment.status = LNPayment.Status.RETNED
                lnpayment.save(update_fields=["status"])
                return lnpayment
            if "invoice already settled" not in str(e):
                raise
            settled = True
        if settled:
            lnpayment.status = LNPayment.Status.SETLED
            lnpayment.save(update_fields=["status"])
        return lnpayment

    def dispute_statement(order, user, statement):
        """Updates the dispute statements"""

        if not order.status == Order.Status.DIS:
            return False, new_error(1014)

        if len(statement) > 50_000:
            return False, new_error(2000)

        if len(statement) < 100:
            return False, new_error(2001)

        if order.maker == user:
            order.maker_statement = statement
            order.save(update_fields=["maker_statement"])
        else:
            order.taker_statement = statement
            order.save(update_fields=["taker_statement"])

        # If both statements are in, move status to wait for dispute resolution
        if order.maker_statement not in [None, ""] and order.taker_statement not in [
            None,
            "",
        ]:
            order.update_status(Order.Status.WFR)
            order.expires_at = timezone.now() + timedelta(
                seconds=order.t_to_expire(Order.Status.WFR)
            )
            order.save(update_fields=["status", "expires_at"])

        order.log(
            f"Dispute statement submitted by Robot({user.robot.id},{user.username}) with length of {len(statement)} chars"
        )
        return True, None

    def compute_swap_fee_rate(balance):
        shape = str(config("SWAP_FEE_SHAPE"))

        if shape == "linear":
            MIN_SWAP_FEE = config("MIN_SWAP_FEE", cast=float, default=0.01)
            MIN_SWAP_POINT = float(config("MIN_SWAP_POINT"))
            MAX_SWAP_FEE = float(config("MAX_SWAP_FEE"))
            MAX_SWAP_POINT = float(config("MAX_SWAP_POINT"))
            if float(balance.onchain_fraction) > MIN_SWAP_POINT:
                swap_fee_rate = MIN_SWAP_FEE
            else:
                slope = (MAX_SWAP_FEE - MIN_SWAP_FEE) / (
                    MAX_SWAP_POINT - MIN_SWAP_POINT
                )
                swap_fee_rate = (
                    slope * (balance.onchain_fraction - MAX_SWAP_POINT) + MAX_SWAP_FEE
                )

        elif shape == "exponential":
            MIN_SWAP_FEE = config("MIN_SWAP_FEE", cast=float, default=0.01)
            MAX_SWAP_FEE = float(config("MAX_SWAP_FEE"))
            SWAP_LAMBDA = float(config("SWAP_LAMBDA"))
            swap_fee_rate = MIN_SWAP_FEE + (MAX_SWAP_FEE - MIN_SWAP_FEE) * math.exp(
                -SWAP_LAMBDA * float(balance.onchain_fraction)
            )

        return swap_fee_rate * 100

    @classmethod
    def create_onchain_payment(cls, order, user, preliminary_amount):
        """
        Creates an empty OnchainPayment for order.payout_tx.
        It sets the fees to be applied to this order if onchain Swap is used.
        If the user submits a LN invoice instead. The returned OnchainPayment goes unused.
        """
        # Make sure no invoice payout is attached to order
        order.payout = None

        # Create onchain_payment
        onchain_payment = OnchainPayment.objects.create(receiver=user)

        # Compute a safer available  onchain liquidity: (confirmed_utxos - reserve - pending_outgoing_txs))
        # Accounts for already committed outgoing TX for previous users.
        confirmed = onchain_payment.balance.onchain_confirmed
        # We assume a reserve of 300K Sats (3 times higher than LND's default anchor reserve)
        reserve = 300_000
        pending_txs = OnchainPayment.objects.filter(
            status__in=[OnchainPayment.Status.VALID, OnchainPayment.Status.QUEUE]
        ).aggregate(Sum("num_satoshis"))["num_satoshis__sum"]

        if pending_txs is None:
            pending_txs = 0

        available_onchain = confirmed - reserve - pending_txs
        if (
            preliminary_amount > available_onchain
        ):  # Not enough onchain balance to commit for this swap.
            return False

        suggested_mining_fee_rate = get_minning_fee("suggested", preliminary_amount)

        # Hardcap mining fee suggested at 1000 sats/vbyte
        if suggested_mining_fee_rate > 1000:
            suggested_mining_fee_rate = 1000

        onchain_payment.suggested_mining_fee_rate = max(2.05, suggested_mining_fee_rate)
        onchain_payment.swap_fee_rate = cls.compute_swap_fee_rate(
            onchain_payment.balance
        )
        onchain_payment.save()

        order.payout_tx = onchain_payment
        order.save(update_fields=["payout_tx"])

        order.log(
            f"Empty OnchainPayment({order.payout_tx.id},{order.payout_tx}) was created. Available onchain balance is {available_onchain} Sats"
        )

        return True

    @classmethod
    def payout_amount(cls, order, user):
        """Computes buyer invoice amount. Uses order.last_satoshis,
        that is the final trade amount set at Taker Bond time
        Adds context for onchain swap.
        """
        if not cls.is_buyer(order, user):
            return False, None

        if user == order.maker:
            fee_fraction = FEE * MAKER_FEE_SPLIT
        elif user == order.taker:
            fee_fraction = FEE * (1 - MAKER_FEE_SPLIT)

        fee_sats = order.last_satoshis * fee_fraction

        context = {}
        # context necessary for the user to submit a LN invoice
        context["invoice_amount"] = round(
            order.last_satoshis - fee_sats
        )  # Trading fee to buyer is charged here.

        # context necessary for the user to submit an onchain address
        MIN_SWAP_AMOUNT = config("MIN_SWAP_AMOUNT", cast=int, default=20_000)
        MAX_SWAP_AMOUNT = config("MAX_SWAP_AMOUNT", cast=int, default=500_000)

        if context["invoice_amount"] < MIN_SWAP_AMOUNT:
            context["swap_allowed"] = False
            context["swap_failure_reason"] = (
                f"Order amount is smaller than the minimum swap available of {MIN_SWAP_AMOUNT} Sats"
            )
            order.log(
                f"Onchain payment option was not offered: amount is smaller than the minimum swap available of {MIN_SWAP_AMOUNT} Sats",
                level="WARN",
            )
            return True, context
        elif context["invoice_amount"] > MAX_SWAP_AMOUNT:
            context["swap_allowed"] = False
            context["swap_failure_reason"] = (
                f"Order amount is bigger than the maximum swap available of {MAX_SWAP_AMOUNT} Sats"
            )
            order.log(
                f"Onchain payment option was not offered: amount is bigger than the maximum swap available of {MAX_SWAP_AMOUNT} Sats",
                level="WARN",
            )
            return True, context

        if config("DISABLE_ONCHAIN", cast=bool, default=True):
            context["swap_allowed"] = False
            context["swap_failure_reason"] = "On-the-fly submarine swaps are disabled"
            order.log(
                "Onchain payment option was not offered: on-the-fly submarine swaps are disabled"
            )
            return True, context

        if order.payout_tx is None:
            # Creates the OnchainPayment object and checks node balance
            valid = cls.create_onchain_payment(
                order, user, preliminary_amount=context["invoice_amount"]
            )
            if valid:
                order.log(
                    f"Suggested mining fee is {order.payout_tx.suggested_mining_fee_rate} Sats/vbyte, the swap fee rate is {order.payout_tx.swap_fee_rate}%"
                )
            else:
                context["swap_allowed"] = False
                context["swap_failure_reason"] = (
                    "Not enough onchain liquidity available to offer a swap"
                )
                order.log(
                    "Onchain payment option was not offered: onchain liquidity available to offer a swap",
                    level="WARN",
                )
                return True, context

        context["swap_allowed"] = True
        context["suggested_mining_fee_rate"] = float(
            order.payout_tx.suggested_mining_fee_rate
        )
        context["swap_fee_rate"] = order.payout_tx.swap_fee_rate

        return True, context

    @classmethod
    def escrow_amount(cls, order, user):
        """Computes escrow invoice amount. Uses order.last_satoshis,
        that is the final trade amount set at Taker Bond time"""

        if user == order.maker:
            fee_fraction = FEE * MAKER_FEE_SPLIT
        elif user == order.taker:
            fee_fraction = FEE * (1 - MAKER_FEE_SPLIT)

        fee_sats = order.last_satoshis * fee_fraction

        if cls.is_seller(order, user):
            escrow_amount = round(
                order.last_satoshis + fee_sats
            )  # Trading fee to seller is charged here.

        return True, {"escrow_amount": escrow_amount}

    @classmethod
    def update_address(cls, order, user, address, mining_fee_rate):
        # Empty address?
        if not address:
            return False, new_error(4000)
        # only the buyer can post a buyer address
        if not cls.is_buyer(order, user):
            return False, new_error(1015)
        # not the right time to submit
        if not (
            order.taker_bond.status
            == order.maker_bond.status
            == LNPayment.Status.LOCKED
        ) or order.status not in [Order.Status.WFI, Order.Status.WF2]:
            order.log(
                f"Robot({user.robot.id},{user.username}) attempted to submit an address while the order was in status {order.status}",
                level="ERROR",
            )
            return False, new_error(1016)
        # not a valid address
        valid, context = validate_onchain_address(address)
        if not valid:
            order.log(
                format_html("The address {address} is not valid", address=address),
                level="WARN",
            )
            return False, context

        num_satoshis = cls.payout_amount(order, user)[1]["invoice_amount"]
        if mining_fee_rate:
            # not a valid mining fee
            min_mining_fee_rate = get_minning_fee("minimum", num_satoshis)

            min_mining_fee_rate = max(2, min_mining_fee_rate)

            if float(mining_fee_rate) < min_mining_fee_rate:
                order.log(
                    f"The onchain fee {float(mining_fee_rate)} Sats/vbytes proposed by Robot({user.robot.id},{user.username}) is less than the current minimum mining fee {min_mining_fee_rate} Sats",
                    level="WARN",
                )
                return False, new_error(
                    4001, {"min_mining_fee_rate": min_mining_fee_rate}
                )
            elif float(mining_fee_rate) > 500:
                order.log(
                    f"The onchain fee {float(mining_fee_rate)} Sats/vbytes proposed by Robot({user.robot.id},{user.username}) is higher than the absolute maximum mining fee 500 Sats",
                    level="WARN",
                )
                return False, new_error(4002)
            order.payout_tx.mining_fee_rate = float(mining_fee_rate)
        # If not mining fee provider use backend's suggested fee rate
        else:
            order.payout_tx.mining_fee_rate = order.payout_tx.suggested_mining_fee_rate

        tx = order.payout_tx
        tx.address = address
        tx.mining_fee_sats = int(tx.mining_fee_rate * 280)
        tx.num_satoshis = num_satoshis
        tx.sent_satoshis = int(
            float(tx.num_satoshis)
            - float(tx.num_satoshis) * float(tx.swap_fee_rate) / 100
            - float(tx.mining_fee_sats)
        )

        if float(tx.sent_satoshis) < 20_000:
            order.log(
                f"The onchain Sats to be sent ({float(tx.sent_satoshis)}) are below the dust limit of 20,000 Sats",
                level="WARN",
            )
            return False, new_error(4003)
        tx.status = OnchainPayment.Status.VALID
        tx.save()

        order.is_swap = True
        order.save(update_fields=["is_swap"])

        order.log(
            f"Robot({user.robot.id},{user.username}) added an onchain address OnchainPayment({tx.id},{address[:6]}...{address[-4:]}) as payout method. Amount to be sent is {tx.sent_satoshis} Sats, mining fee is {tx.mining_fee_sats} Sats"
        )
        cls.move_state_updated_payout_method(order)

        return True, None

    @classmethod
    def update_invoice(cls, order, user, invoice, routing_budget_ppm):
        # Empty invoice?
        if not invoice:
            order.log(
                f"Robot({user.robot.id},{user.username}) submitted an empty invoice",
                level="WARN",
            )
            return False, new_error(3000)
        # only the buyer can post a buyer invoice
        if not cls.is_buyer(order, user):
            return False, new_error(1017)
        if not order.taker_bond:
            return False, new_error(1018)
        if (
            not (
                order.taker_bond.status
                == order.maker_bond.status
                == LNPayment.Status.LOCKED
            )
            and not order.status == Order.Status.FAI
        ):
            return False, new_error(1019)
        if order.status == Order.Status.FAI:
            if order.payout.status != LNPayment.Status.EXPIRE:
                return False, new_error(3001)
        if order.status not in (Order.Status.WF2, Order.Status.WFI, Order.Status.FAI):
            return False, new_error(3001)
        if order.payout and order.payout.status == LNPayment.Status.FLIGHT:
            return False, new_error(3001)

        # cancel onchain_payout if existing
        cls.cancel_onchain_payment(order)

        num_satoshis = cls.payout_amount(order, user)[1]["invoice_amount"]
        routing_budget_sats = float(num_satoshis) * (
            float(routing_budget_ppm) / 1_000_000
        )
        num_satoshis = int(num_satoshis - routing_budget_sats)
        payout = LNNode.validate_ln_invoice(invoice, num_satoshis, routing_budget_ppm)

        if not payout["valid"]:
            return False, payout["context"]

        if order.payout:
            if order.payout.payment_hash == payout["payment_hash"]:
                return False, new_error(3002)

        order.payout = LNPayment.objects.create(
            concept=LNPayment.Concepts.PAYBUYER,
            type=LNPayment.Types.NORM,
            sender=User.objects.get(username=ESCROW_USERNAME),
            receiver=user,
            routing_budget_ppm=routing_budget_ppm,
            routing_budget_sats=routing_budget_sats,
            invoice=invoice,
            status=LNPayment.Status.VALIDI,
            num_satoshis=num_satoshis,
            description=payout["description"],
            payment_hash=payout["payment_hash"],
            created_at=payout["created_at"],
            expires_at=payout["expires_at"],
        )

        order.is_swap = False
        order.save(update_fields=["payout", "is_swap"])

        order.log(
            f"Robot({user.robot.id},{user.username}) added the invoice LNPayment({order.payout.payment_hash},{order.payout.payment_hash}) as payout method. Amount to be sent is {order.payout.num_satoshis} Sats, routing budget is {order.payout.routing_budget_sats} Sats ({order.payout.routing_budget_ppm}ppm)"
        )

        cls.move_state_updated_payout_method(order)

        return True, None

    @classmethod
    def move_state_updated_payout_method(cls, order):
        # If the order status is 'Waiting for invoice'. Move forward to 'chat'
        if order.status == Order.Status.WFI:
            order.update_status(Order.Status.CHA)
            order.expires_at = timezone.now() + timedelta(
                seconds=order.t_to_expire(Order.Status.CHA)
            )
            send_notification.delay(order_id=order.id, message="fiat_exchange_starts")

        # If the order status is 'Waiting for both'. Move forward to 'waiting for escrow'
        elif order.status == Order.Status.WF2:
            # If the escrow does not exist, or is not locked move to WFE.
            if order.trade_escrow is None:
                order.update_status(Order.Status.WFE)

            # If the escrow is locked move to Chat.
            elif order.trade_escrow.status == LNPayment.Status.LOCKED:
                order.update_status(Order.Status.CHA)
                order.expires_at = timezone.now() + timedelta(
                    seconds=order.t_to_expire(Order.Status.CHA)
                )
                send_notification.delay(
                    order_id=order.id, message="fiat_exchange_starts"
                )
            else:
                order.update_status(Order.Status.WFE)

        # If the order status is 'Failed Routing'. Retry payment.
        elif LNNode.double_check_htlc_is_settled(order.trade_escrow.payment_hash):
            if order.transition_status(
                Order.Status.PAY, from_statuses=[Order.Status.FAI]
            ):
                order.payout.status = LNPayment.Status.FLIGHT
                order.payout.routing_attempts = 0
                order.payout.save(update_fields=["status", "routing_attempts"])

        order.save(update_fields=["expires_at"])
        return True

    def is_penalized(user):
        """Checks if a user that is not participant of orders
        has a limit on taking or making a order"""

        if user.robot.penalty_expiration:
            if user.robot.penalty_expiration > timezone.now():
                time_out = (user.robot.penalty_expiration - timezone.now()).seconds
                return True, time_out

        return False, None

    @classmethod
    def close_public_order(
        cls, order, actor="maker", notification_message="public_order_cancelled"
    ):
        """Closes a Public/Paused order: unlocks the maker bond, expires
        every pending pretaker bond, notifies and republishes the Nostr
        event. Shared by the maker's own cancel flow and the coordinator's
        admin action. Refuses orders that are not Public/Paused."""

        if order.status not in [Order.Status.PUB, Order.Status.PAU]:
            return False, None

        # Return the maker bond. If this fails, the order is left untouched.
        if not cls.return_bond(order.maker_bond):
            return False, None

        # Atomically flip PUB/PAU -> UCA. If the status is no longer
        # PUB/PAU (e.g. a taker locked the bond concurrently and the
        # contract was formalized), do not clobber the live contract.
        if not order.transition_status(
            Order.Status.UCA,
            from_statuses=[Order.Status.PUB, Order.Status.PAU],
        ):
            return False, None

        order.log(f"Order cancelled by {actor} while public or paused")
        order.log("Maker bond was **unlocked**")

        take_orders_queryset = TakeOrder.objects.filter(order=order)
        for idx, take_order in enumerate(take_orders_queryset):
            order.log("Pretaker bond was **unlocked**")
            try:
                cls.take_order_expires(take_order)
            except Exception as e:
                order.log(
                    f"Failed to expire TakeOrder({take_order.id}): {e}",
                    level="ERROR",
                )

        send_notification.delay(order_id=order.id, message=notification_message)

        nostr_send_order_event.delay(order_id=order.id)

        return True, None

    @classmethod
    def cancel_order(cls, order, user, cancel_status=None):
        # If cancel status is specified, do no cancel the order
        # if it is not the correct one.
        # This prevents the client from cancelling an order that
        # recently changed status.
        if cancel_status is not None:
            if order.status != cancel_status:
                return False, new_error(
                    1020, {"order_status": order.status, "cancel_status": cancel_status}
                )

        # Do not change order status if an is in order
        # any of these status
        do_not_cancel = [
            Order.Status.UCA,
            Order.Status.EXP,
            Order.Status.TLD,
            Order.Status.DIS,
            Order.Status.CCA,
            Order.Status.PAY,
            Order.Status.SUC,
            Order.Status.FAI,
            Order.Status.MLD,
        ]

        if order.status in do_not_cancel:
            return False, new_error(1021)

        # 1) When maker cancels before bond
        # The order never shows up on the book and order
        # status becomes "cancelled"
        if order.status == Order.Status.WFB and order.maker == user:
            cls.cancel_bond(order.maker_bond)
            order.update_status(Order.Status.UCA)

            order.log("Order expired while waiting for maker bond")
            order.log("Maker bond was cancelled")

            nostr_send_order_event.delay(order_id=order.id)

            return True, None

        elif order.status in [Order.Status.PUB, Order.Status.PAU]:
            if order.maker == user:
                # 2.a) When maker cancels after bond
                #
                # The order disapears from book and goes to cancelled. If strict, maker is charged the bond
                # to prevent DDOS on the LN node and order book. If not strict, maker is returned
                # the bond (more user friendly).
                # Return the maker bond (Maker gets returned the bond for cancelling public order)
                valid, _ = cls.close_public_order(order)
                if valid:
                    return True, None
                # Fall through to the generic error, as when the
                # bond could not be unlocked before the refactor.
            else:
                # 2.b) When pretaker cancels before bond
                # LNPayment "take_order" is expired
                take_order_query = TakeOrder.objects.filter(
                    order=order, taker=user, expires_at__gt=timezone.now()
                )

                if take_order_query.exists():
                    take_order = take_order_query.first()
                    # adds a timeout penalty
                    cls.kick_taker(take_order)

                    order.log("Taker cancelled before locking the bond")

                    return True, None

        # 4) When taker or maker cancel after bond (before escrow)
        #
        # The order goes into cancelled status if maker cancels.
        # The order goes into the public book if taker cancels.
        # In both cases there is a small fee.

        # 4.a) When maker cancel after bond (before escrow)
        # The order into cancelled status if maker cancels.
        elif (
            order.status in [Order.Status.WF2, Order.Status.WFE] and order.maker == user
        ):
            # cancel onchain payment if existing
            cls.cancel_onchain_payment(order)
            # Settle the maker bond (Maker loses the bond for canceling an ongoing trade)
            valid = cls.settle_bond(order.maker_bond)
            cls.return_bond(order.taker_bond)  # returns taker bond
            cls.cancel_escrow(order)

            if valid:
                order.update_status(Order.Status.UCA)
                # Reward taker with part of the maker bond
                cls.add_slashed_rewards(order, order.maker_bond, order.taker_bond)

                order.log("Maker cancelled before escrow was locked")
                order.log("Maker bond was **settled**")
                order.log("Taker bond was **unlocked**")

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

        # 4.b) When taker cancel after bond (before escrow)
        # The order into cancelled status if mtker cancels.
        elif (
            order.status in [Order.Status.WF2, Order.Status.WFE] and order.taker == user
        ):
            # cancel onchain payment if existing
            cls.cancel_onchain_payment(order)
            # Settle the maker bond (Maker loses the bond for canceling an ongoing trade)
            valid = cls.settle_bond(order.taker_bond)
            if valid:
                taker_bond = order.taker_bond
                cls.publish_order(order)
                send_notification.delay(order_id=order.id, message="order_published")
                # Reward maker with part of the taker bond
                cls.add_slashed_rewards(order, taker_bond, order.maker_bond)

                order.log("Taker cancelled before escrow was locked")
                order.log("Taker bond was **settled**")
                order.log("Maker bond was **unlocked**")

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

        # 5) When trade collateral has been posted (after escrow)
        #
        # Always goes to CCA status. Collaboration is needed.
        # When a user asks for cancel, 'order.m/t/aker_asked_cancel' goes True.
        # When the second user asks for cancel. Order is totally cancelled.
        # Must have a small cost for both parties to prevent node DDOS.
        elif order.status in [Order.Status.WFI, Order.Status.CHA] and not (
            order.trade_escrow and order.trade_escrow.status == LNPayment.Status.SETLED
        ):
            # An escrow the seller already settled can't be returned: such an order
            # (CHA after an undone "fiat sent") is finished by follow_invoices.
            # if the maker had asked, and now the taker does: cancel order, return everything
            if order.maker_asked_cancel and user == order.taker:
                cls.collaborative_cancel(order)
                order.log(
                    f"Taker Robot({user.robot.id},{user.username}) accepted the collaborative cancellation"
                )

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

            # if the taker had asked, and now the maker does: cancel order, return everything
            elif order.taker_asked_cancel and user == order.maker:
                cls.collaborative_cancel(order)
                order.log(
                    f"Maker Robot({user.robot.id},{user.username}) accepted the collaborative cancellation"
                )

                nostr_send_order_event.delay(order_id=order.id)

                return True, None

            # Otherwise just make true the asked for cancel flags
            elif user == order.taker:
                order.taker_asked_cancel = True
                order.save(update_fields=["taker_asked_cancel"])
                order.log(
                    f"Taker Robot({user.robot.id},{user.username}) asked for collaborative cancellation"
                )
                return True, None

            elif user == order.maker:
                order.maker_asked_cancel = True
                order.save(update_fields=["maker_asked_cancel"])
                order.log(
                    f"Maker Robot({user.robot.id},{user.username}) asked for collaborative cancellation"
                )
                return True, None

        order.log(
            f"Cancel request was sent by Robot({user.robot.id},{user.username}) on an invalid status {order.status}: *{Order.Status(order.status).label}*"
        )
        return False, new_error(1021)

    @classmethod
    def collaborative_cancel(cls, order):
        if order.status not in [Order.Status.WFI, Order.Status.CHA]:
            return
        # cancel onchain payment if existing
        cls.cancel_onchain_payment(order)
        cls.return_bond(order.maker_bond)
        cls.return_bond(order.taker_bond)
        cls.return_escrow(order)
        order.update_status(Order.Status.CCA)
        send_notification.delay(order_id=order.id, message="collaborative_cancelled")

        nostr_send_order_event.delay(order_id=order.id)

        order.log("Order was collaboratively cancelled")
        order.log("Maker bond was **unlocked**")
        order.log("Taker bond was **unlocked**")
        order.log("Trade escrow was **unlocked**")

        return

    @classmethod
    def publish_order(cls, order):
        order.status = Order.Status.PUB
        order.expires_at = order.created_at + timedelta(
            seconds=order.t_to_expire(Order.Status.PUB)
        )
        if order.has_range:
            order.amount = None
            order.last_satoshis = cls.satoshis_now(order)
            order.last_satoshis_time = timezone.now()

        # clear fields in case of re-publishing after expiry
        order.taker = None
        order.taker_bond = None
        order.trade_escrow = None
        order.payout = None
        order.payout_tx = None

        order.save()  # update all fields

        nostr_send_order_event.delay(order_id=order.id)

        order.log(f"Order({order.id},{str(order)}) is public in the order book")
        return

    def compute_cltv_expiry_blocks(order, invoice_concept):
        """Computes timelock CLTV expiry of the last hop in blocks for hodl invoices

        invoice_concepts (str): maker_bond, taker_bond, trade_escrow
        """
        # Every invoice_concept must be locked by at least the fiat exchange duration
        # Every invoice must also be locked for deposit_time (order.escrow_duration or WFE status)
        cltv_expiry_secs = order.t_to_expire(Order.Status.CHA)
        cltv_expiry_secs += order.t_to_expire(Order.Status.WFE)

        # Maker bond must also be locked for the full public duration plus the taker bond locking time
        if invoice_concept == "maker_bond":
            cltv_expiry_secs += order.t_to_expire(Order.Status.PUB)
            cltv_expiry_secs += order.t_to_expire(Order.Status.TAK)

        # Add a safety marging by multiplying by the maxium expected mining network speed up
        safe_cltv_expiry_secs = cltv_expiry_secs * MAX_MINING_NETWORK_SPEEDUP_EXPECTED
        # Convert to blocks using assummed average block time (~8 mins/block)
        cltv_expiry_blocks = int(safe_cltv_expiry_secs / (BLOCK_TIME * 60))

        return cltv_expiry_blocks

    @classmethod
    def gen_maker_hold_invoice(cls, order, user):
        # Do not gen and cancel if order is older than expiry time
        if order.expires_at < timezone.now():
            cls.order_expires(order)
            return False, new_error(1022)

        # Return the previous invoice if there was one and is still unpaid
        if order.maker_bond:
            return True, {
                "bond_invoice": order.maker_bond.invoice,
                "bond_satoshis": order.maker_bond.num_satoshis,
            }

        # If there was no maker_bond object yet, generates one
        order.last_satoshis = cls.satoshis_now(order)
        order.last_satoshis_time = timezone.now()
        bond_satoshis = int(order.last_satoshis * order.bond_size / 100)

        if user.robot.wants_stealth:
            description = f"{config('NODE_ALIAS')} - Payment reference: {order.reference}. This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
        else:
            description = f"{config('NODE_ALIAS')} - Publishing '{str(order)}' - Maker bond - This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."

        # Gen hold Invoice
        try:
            hold_payment = LNNode.gen_hold_invoice(
                bond_satoshis,
                description,
                invoice_expiry=order.t_to_expire(Order.Status.WFB),
                cltv_expiry_blocks=cls.compute_cltv_expiry_blocks(order, "maker_bond"),
                order_id=order.id,
                lnpayment_concept=LNPayment.Concepts.MAKEBOND.label,
                time=int(timezone.now().timestamp()),
            )
        except Exception as e:
            print(str(e))
            if "failed to connect to all addresses" in str(e):
                return False, new_error(1023)
            elif "wallet locked" in str(e):
                return False, new_error(1024)

        order.maker_bond = LNPayment.objects.create(
            concept=LNPayment.Concepts.MAKEBOND,
            type=LNPayment.Types.HOLD,
            sender=user,
            receiver=User.objects.get(username=ESCROW_USERNAME),
            invoice=hold_payment["invoice"],
            preimage=hold_payment["preimage"],
            status=LNPayment.Status.INVGEN,
            num_satoshis=bond_satoshis,
            description=description,
            payment_hash=hold_payment["payment_hash"],
            created_at=hold_payment["created_at"],
            expires_at=hold_payment["expires_at"],
            cltv_expiry=hold_payment["cltv_expiry"],
        )

        order.save(update_fields=["last_satoshis", "last_satoshis_time", "maker_bond"])

        order.log(
            f"Maker bond LNPayment({order.maker_bond.payment_hash},{str(order.maker_bond)}) was created"
        )

        return True, {
            "bond_invoice": hold_payment["invoice"],
            "bond_satoshis": bond_satoshis,
        }

    @classmethod
    def finalize_contract(cls, take_order):
        """When the taker locks the taker_bond
        the contract is final"""
        order = take_order.order

        order.taker = take_order.taker
        order.taker_bond = take_order.taker_bond

        if order.has_range:
            order.amount = take_order.amount

        # THE TRADE AMOUNT IS FINAL WITH THE CONFIRMATION OF THE TAKER BOND!
        # (This is the last update to "last_satoshis", it becomes the escrow amount next)
        order.last_satoshis = cls.satoshis_now(order)
        order.last_satoshis_time = timezone.now()

        # With the bond confirmation the order is extended 'public_order_duration' hours
        order.expires_at = timezone.now() + timedelta(
            seconds=order.t_to_expire(Order.Status.WF2)
        )
        order.status = Order.Status.WF2
        order.save(
            update_fields=[
                "status",
                "taker",
                "taker_bond",
                "amount",
                "last_satoshis",
                "last_satoshis_time",
                "expires_at",
            ]
        )

        order.taker_bond.status = LNPayment.Status.LOCKED
        order.taker_bond.save(update_fields=["status"])

        # Both users robots are added one more contract // Unsafe can add more than once.
        order.maker.robot.total_contracts += 1
        order.taker.robot.total_contracts += 1
        order.maker.robot.save(update_fields=["total_contracts"])
        order.taker.robot.save(update_fields=["total_contracts"])

        take_order.delete()

        # Log a market tick
        try:
            market_tick = MarketTick.log_a_tick(order)
            order.log(
                f"New Market Tick logged as MarketTick({market_tick.id},{market_tick})"
            )
        except Exception:
            pass
        send_notification.delay(order_id=order.id, message="order_taken_confirmed")

        nostr_send_order_event.delay(order_id=order.id)

        order.log(
            f"**Contract formalized.** Maker: Robot({order.maker.robot.id},{order.maker}). Taker: Robot({order.taker.robot.id},{order.taker}). API median price {order.currency.exchange_rate} {dict(Currency.currency_choices)[order.currency.currency]}/BTC. Premium is {order.premium}%. Contract size {order.last_satoshis} Sats"
        )
        return True

    @classmethod
    def gen_taker_hold_invoice(cls, order, user):
        take_order = TakeOrder.objects.filter(
            taker=user, order=order, expires_at__gt=timezone.now()
        ).first()

        # Do not gen and kick out the taker if order is older than expiry time
        if order.expires_at < timezone.now():
            cls.order_expires(order)
            return False, new_error(1025)

        # Do not gen if a taker invoice exist. Do not return if it is already locked. Return the old one if still waiting.
        if take_order.taker_bond:
            return True, {
                "bond_invoice": take_order.taker_bond.invoice,
                "bond_satoshis": take_order.taker_bond.num_satoshis,
                "expires_at": take_order.expires_at,
            }

        # If there was no taker_bond object yet, generates one
        take_order.last_satoshis = cls.satoshis_now(order, take_order.amount)
        take_order.last_satoshis_time = timezone.now()
        bond_satoshis = int(take_order.last_satoshis * order.bond_size / 100)
        pos_text = "Buying" if cls.is_buyer(order, user) else "Selling"
        if user.robot.wants_stealth:
            description = f"{config('NODE_ALIAS')} - Payment reference: {order.reference}. This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
        else:
            description = (
                f"{config('NODE_ALIAS')} - Taking 'Order {order.id}' {pos_text} BTC for {str(float(take_order.amount)) + Currency.currency_dict[str(order.currency.currency)]}"
                + " - Taker bond - This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
            )

        # Gen hold Invoice
        try:
            hold_payment = LNNode.gen_hold_invoice(
                bond_satoshis,
                description,
                invoice_expiry=order.t_to_expire(Order.Status.TAK),
                cltv_expiry_blocks=cls.compute_cltv_expiry_blocks(order, "taker_bond"),
                order_id=order.id,
                lnpayment_concept=LNPayment.Concepts.TAKEBOND.label,
                time=int(timezone.now().timestamp()),
            )

        except Exception as e:
            if "status = StatusCode.UNAVAILABLE" in str(e):
                return False, new_error(1023)

        take_order.taker_bond = LNPayment.objects.create(
            concept=LNPayment.Concepts.TAKEBOND,
            type=LNPayment.Types.HOLD,
            sender=user,
            receiver=User.objects.get(username=ESCROW_USERNAME),
            invoice=hold_payment["invoice"],
            preimage=hold_payment["preimage"],
            status=LNPayment.Status.INVGEN,
            num_satoshis=bond_satoshis,
            description=description,
            payment_hash=hold_payment["payment_hash"],
            created_at=hold_payment["created_at"],
            expires_at=hold_payment["expires_at"],
            cltv_expiry=hold_payment["cltv_expiry"],
        )

        take_order.expires_at = timezone.now() + timedelta(
            seconds=order.t_to_expire(Order.Status.TAK)
        )
        take_order.save(
            update_fields=[
                "expires_at",
                "last_satoshis",
                "last_satoshis_time",
                "taker_bond",
                "expires_at",
            ]
        )

        order.log(
            f"Taker bond invoice LNPayment({hold_payment['payment_hash']},{str(take_order.taker_bond)}) was created"
        )

        return True, {
            "bond_invoice": hold_payment["invoice"],
            "bond_satoshis": bond_satoshis,
            "expires_at": take_order.expires_at,
        }

    def trade_escrow_received(order):
        """Moves the order forward"""
        # If status is 'Waiting for both' move to Waiting for invoice
        if order.status == Order.Status.WF2:
            order.update_status(Order.Status.WFI)
        # If status is 'Waiting for invoice' move to Chat
        elif order.status == Order.Status.WFE:
            order.update_status(Order.Status.CHA)
            order.expires_at = timezone.now() + timedelta(
                seconds=order.t_to_expire(Order.Status.CHA)
            )
            order.save(update_fields=["expires_at"])
            send_notification.delay(order_id=order.id, message="fiat_exchange_starts")

    @classmethod
    def gen_escrow_hold_invoice(cls, order, user):
        # Do not generate if escrow deposit time has expired
        if order.expires_at < timezone.now():
            cls.order_expires(order)
            return False, new_error(1026)

        # Do not gen if an escrow invoice exist. Do not return if it is already locked. Return the old one if still waiting.
        if order.trade_escrow:
            return True, {
                "escrow_invoice": order.trade_escrow.invoice,
                "escrow_satoshis": order.trade_escrow.num_satoshis,
            }

        # If there was no taker_bond object yet, generate one
        escrow_satoshis = cls.escrow_amount(order, user)[1][
            "escrow_amount"
        ]  # Amount was fixed when taker bond was locked, fee applied here
        order.log(f"Escrow invoice amount is calculated as {escrow_satoshis} Sats")

        if user.robot.wants_stealth:
            description = f"{config('NODE_ALIAS')} - Payment reference: {order.reference}. This payment WILL FREEZE IN YOUR WALLET, check on the trading platform if the lock was successful. It will be unlocked (fail) unless you cheat or cancel unilaterally."
        else:
            description = f"{config('NODE_ALIAS')} - Escrow amount for '{str(order)}' - It WILL FREEZE IN YOUR WALLET. It will be released to the buyer once you confirm you received the fiat. It will automatically return if buyer does not confirm the payment."

        # Gen hold Invoice
        try:
            hold_payment = LNNode.gen_hold_invoice(
                escrow_satoshis,
                description,
                invoice_expiry=order.t_to_expire(Order.Status.WF2),
                cltv_expiry_blocks=cls.compute_cltv_expiry_blocks(
                    order, "trade_escrow"
                ),
                order_id=order.id,
                lnpayment_concept=LNPayment.Concepts.TRESCROW.label,
                time=int(timezone.now().timestamp()),
            )

        except Exception as e:
            if "status = StatusCode.UNAVAILABLE" in str(e):
                return False, new_error(1023)

        order.trade_escrow = LNPayment.objects.create(
            concept=LNPayment.Concepts.TRESCROW,
            type=LNPayment.Types.HOLD,
            sender=user,
            receiver=User.objects.get(username=ESCROW_USERNAME),
            invoice=hold_payment["invoice"],
            preimage=hold_payment["preimage"],
            status=LNPayment.Status.INVGEN,
            num_satoshis=escrow_satoshis,
            description=description,
            payment_hash=hold_payment["payment_hash"],
            created_at=hold_payment["created_at"],
            expires_at=hold_payment["expires_at"],
            cltv_expiry=hold_payment["cltv_expiry"],
        )

        order.save(update_fields=["trade_escrow"])

        order.log(
            f"Trade escrow invoice LNPayment({hold_payment['payment_hash']},{str(order.trade_escrow)}) was created"
        )

        return True, {
            "escrow_invoice": hold_payment["invoice"],
            "escrow_satoshis": escrow_satoshis,
        }

    def settle_escrow(order):
        """Settles the trade escrow hold invoice"""
        if LNNode.settle_hold_invoice(order.trade_escrow.preimage):
            order.trade_escrow.status = LNPayment.Status.SETLED
            order.trade_escrow.save(update_fields=["status"])
            order.log("Trade escrow was **settled**")
            return True

    def settle_bond(bond):
        """Settles the bond hold invoice"""
        if LNNode.settle_hold_invoice(bond.preimage):
            bond.status = LNPayment.Status.SETLED
            bond.save(update_fields=["status"])
            return True

    def return_escrow(order):
        """returns the trade escrow"""
        if LNNode.cancel_return_hold_invoice(order.trade_escrow.payment_hash):
            order.trade_escrow.status = LNPayment.Status.RETNED
            order.trade_escrow.save(update_fields=["status"])
            order.log("Trade escrow was **unlocked**")
            return True

    def cancel_escrow(order):
        """returns the trade escrow"""
        # Same as return escrow, but used when the invoice was never LOCKED
        if LNNode.cancel_return_hold_invoice(order.trade_escrow.payment_hash):
            order.trade_escrow.status = LNPayment.Status.CANCEL
            order.trade_escrow.save(update_fields=["status"])
            order.log("Trade escrow was **cancelled**")
            return True

    def return_bond(bond):
        """returns a bond"""
        if bond is None:
            return
        try:
            LNNode.cancel_return_hold_invoice(bond.payment_hash)
            bond.status = LNPayment.Status.RETNED
            bond.save(update_fields=["status"])
            return True
        except Exception as e:
            if "invoice already settled" in str(e):
                bond.status = LNPayment.Status.SETLED
                bond.save(update_fields=["status"])
                return True
            else:
                raise e

    def cancel_onchain_payment(order):
        """Cancel onchain_payment if existing"""

        if order.payout_tx:
            order.payout_tx.status = OnchainPayment.Status.CANCE
            order.payout_tx.save(update_fields=["status"])

            order.log(
                f"Onchain payment OnchainPayment({order.payout_tx.id},{str(order.payout_tx)}) was **cancelled**"
            )

            return True
        else:
            return False

    def cancel_bond(bond):
        """cancel a bond"""
        # Same as return bond, but used when the invoice was never LOCKED
        if bond is None:
            return True
        try:
            LNNode.cancel_return_hold_invoice(bond.payment_hash)
            bond.status = LNPayment.Status.CANCEL
            bond.save(update_fields=["status"])
            return True
        except Exception as e:
            if "invoice already settled" in str(e):
                bond.status = LNPayment.Status.SETLED
                bond.save(update_fields=["status"])
                return True
            else:
                raise e

    @classmethod
    def pay_buyer(cls, order):
        """Pays buyer invoice or onchain address"""

        # Pay to buyer invoice
        if not order.is_swap:
            # Background process "follow_invoices" will try to pay this invoice until success
            order.payout.status = LNPayment.Status.FLIGHT
            order.payout.save(update_fields=["status"])

            order.update_status(Order.Status.PAY)
            order.contract_finalization_time = timezone.now()
            order.save(update_fields=["contract_finalization_time"])

            send_notification.delay(order_id=order.id, message="trade_successful")
            order.log("**Paying buyer invoice**")
            return True

        # Pay onchain to address
        else:
            if not order.payout_tx.status == OnchainPayment.Status.VALID:
                return False
            else:
                # Add onchain payment to queue
                order.payout_tx.status = OnchainPayment.Status.QUEUE
                order.payout_tx.save(update_fields=["status"])

                cls.complete_order(order)
                order.contract_finalization_time = timezone.now()
                order.save(update_fields=["contract_finalization_time"])

                send_notification.delay(order_id=order.id, message="trade_successful")
                order.log("**Paying buyer onchain address**")
                return True

    @classmethod
    def complete_order(cls, order):
        """
        Completes the order after the the sats are successfully paid out
        and computes the coordinator revenue.
        """
        if not order.transition_status(
            Order.Status.SUC,
            from_statuses=[Order.Status.FSE, Order.Status.PAY, Order.Status.FAI],
        ):
            return

        # Computes coordinator trade revenue
        cls.compute_proceeds(order)

    @classmethod
    def confirm_fiat(cls, order, user):
        """If Order is in the CHAT states:
        If user is buyer: fiat_sent goes to true.
        If User is seller and fiat_sent is true: settle the escrow and pay buyer invoice!
        """

        if order.status == Order.Status.CHA or order.status == Order.Status.FSE:
            # If buyer mark fiat sent
            if cls.is_buyer(order, user):
                order.update_status(Order.Status.FSE)
                order.is_fiat_sent = True
                order.save(update_fields=["is_fiat_sent"])

                order.log("Buyer confirmed 'fiat sent'")

            # If seller and fiat was sent, SETTLE ESCROW AND PAY BUYER INVOICE
            elif cls.is_seller(order, user):
                if not order.is_fiat_sent:
                    return False, new_error(1027)

                # Make sure the trade escrow is at least as big as the buyer invoice
                num_satoshis = (
                    order.payout_tx.num_satoshis
                    if order.is_swap
                    else order.payout.num_satoshis
                )
                if order.trade_escrow.num_satoshis <= num_satoshis:
                    return False, new_error(1028)

                # !!! KEY LINE - SETTLES THE TRADE ESCROW !!!
                if order.trade_escrow.status != LNPayment.Status.SETLED:
                    if cls.settle_escrow(order):
                        order.trade_escrow.status = LNPayment.Status.SETLED
                        order.trade_escrow.save(update_fields=["status"])

                if cls.wait_htlc_settled(order.trade_escrow.payment_hash):
                    cls.finish_seller_confirmation(order)
                    return True, None

        else:
            return False, new_error(1029)

        return True, None

    @classmethod
    def wait_htlc_settled(cls, payment_hash):
        """Polls the node until it reports the hold invoice as settled.
        Returns False if it is still not settled after the last attempt."""
        attempts = HTLC_SETTLED_CHECK_ATTEMPTS
        for attempt in range(attempts):
            if LNNode.double_check_htlc_is_settled(payment_hash):
                return True
            if attempt + 1 < attempts:
                time.sleep(HTLC_SETTLED_CHECK_INTERVAL)
        return False

    @classmethod
    def finish_seller_confirmation(cls, order):
        """Returns the bonds and pays the buyer of an order whose seller confirmed
        and whose trade escrow is settled in the database and in the node. Safe to
        call more than once. Normally the order is in FSE; CHA covers an order that
        "undo fiat sent" moved back after the escrow was settled (allowed before
        undo_confirm_fiat_sent refused it)."""
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            escrow = locked.trade_escrow
            if locked.status not in (Order.Status.FSE, Order.Status.CHA):
                return False
            if escrow is None or escrow.status != LNPayment.Status.SETLED:
                return False
            if not LNNode.double_check_htlc_is_settled(escrow.payment_hash):
                return False
            # Check the buyer can be paid before returning the bonds: a cancelled
            # onchain payout would leave the trade with no bonds and no payout.
            if locked.is_swap:
                payable = (
                    locked.payout_tx is not None
                    and locked.payout_tx.status == OnchainPayment.Status.VALID
                )
            else:
                payable = locked.payout is not None
            if not payable:
                return False
            if locked.status == Order.Status.CHA:
                locked.log(
                    "The seller had confirmed and the trade escrow is settled: finishing the trade although 'fiat sent' was undone"
                )
                # complete_order (onchain payouts) only moves on from FSE.
                locked.update_status(Order.Status.FSE)

            # RETURN THE BONDS
            cls.return_bond(locked.taker_bond)
            cls.return_bond(locked.maker_bond)
            locked.log("Taker bond was **unlocked**")
            locked.log("Maker bond was **unlocked**")
            # !!! KEY LINE - PAYS THE BUYER INVOICE !!!
            paid = cls.pay_buyer(locked)

        order.refresh_from_db()
        return bool(paid)

    @classmethod
    def undo_confirm_fiat_sent(cls, order, user):
        """If Order is in the CHAT states:
        If user is buyer: fiat_sent goes to true.
        """
        if not cls.is_buyer(order, user):
            return False, new_error(1030)

        if order.status != Order.Status.FSE:
            return False, new_error(1031)
        if order.trade_escrow.status == LNPayment.Status.SETLED:
            return False, new_error(1031)
        order.update_status(Order.Status.CHA)
        order.is_fiat_sent = False
        order.reverted_fiat_sent = True
        order.save(update_fields=["is_fiat_sent", "reverted_fiat_sent"])

        order.log(
            f"Buyer Robot({user.robot.id},{user.username}) reverted the confirmation of 'fiat sent'"
        )

        return True, None

    def pause_unpause_public_order(order, user):
        if not order.maker == user:
            return False, new_error(1032)
        else:
            if order.status == Order.Status.PUB:
                order.update_status(Order.Status.PAU)
                order.log(
                    f"Robot({user.robot.id},{user.username}) paused the public order"
                )

                nostr_send_order_event.delay(order_id=order.id)
            elif order.status == Order.Status.PAU:
                order.update_status(Order.Status.PUB)
                order.log(
                    f"Robot({user.robot.id},{user.username}) made public the paused order"
                )

                nostr_send_order_event.delay(order_id=order.id)
            else:
                order.log(
                    f"Robot({user.robot.id},{user.username}) tried to pause/unpause an order that was not public or paused",
                    level="WARN",
                )
                return False, new_error(1033)

        return True, None

    @classmethod
    def rate_platform(cls, user, rating):
        user.robot.platform_rating = rating
        user.robot.save(update_fields=["platform_rating"])
        return True, None

    @classmethod
    def reward_source_problem(cls, order, slashed_bond, staked_bond, reward):
        """Why a slashed bond must not be rewarded, or None: one bond is this order's
        maker bond and the other a taker bond of another robot (the taker's link is
        already cleared when the order goes back to the book, so it can't be required),
        the slashed bond is settled in the database AND in the lightning node (the sats
        really are the coordinator's), and the reward is not larger than the smaller
        bond."""
        pair = {slashed_bond.pk, staked_bond.pk}
        if order.maker_bond_id not in pair or len(pair) != 2:
            return "the bonds are not this order's maker bond and a taker bond"
        other = staked_bond if slashed_bond.pk == order.maker_bond_id else slashed_bond
        if other.concept != LNPayment.Concepts.TAKEBOND:
            return "the other bond is not a taker bond"
        if slashed_bond.sender_id == staked_bond.sender_id:
            return "slashed and staked bond are the same robot's"
        slashed_bond.refresh_from_db(fields=["status"])
        if slashed_bond.status != LNPayment.Status.SETLED:
            return "the slashed bond is not settled"
        if reward < 0 or reward > min(
            slashed_bond.num_satoshis, staked_bond.num_satoshis
        ):
            return f"reward {reward} is larger than the smaller bond"
        try:
            if not cls.wait_htlc_settled(slashed_bond.payment_hash):
                return "the lightning node does not show the slashed bond as settled"
        except Exception as e:
            return f"could not check the slashed bond in the lightning node ({e})"
        return None

    @classmethod
    def add_slashed_rewards(cls, order, slashed_bond, staked_bond):
        """
        When a bond is slashed due to overtime, rewards the user that was waiting.

        slashed_bond is the bond settled by the robot who forfeits his bond.
        staked_bond is the bond that was at stake by the robot who is rewarded.

        It may happen that the Sats at stake by the maker are larger than the Sats
        at stake by the taker (range amount orders where the taker does not take the
        maximum available). In those cases, the change is added back also to the robot
        that was slashed (discounted by the forfeited amount).
        """
        reward_fraction = config("SLASHED_BOND_REWARD_SPLIT", cast=float, default=0.5)

        if staked_bond.num_satoshis < slashed_bond.num_satoshis:
            slashed_satoshis = min(slashed_bond.num_satoshis, staked_bond.num_satoshis)
            slashed_return = int(slashed_bond.num_satoshis - slashed_satoshis)
        else:
            slashed_satoshis = slashed_bond.num_satoshis
            slashed_return = 0

        reward = int(slashed_satoshis * reward_fraction)
        rewarded_robot = staked_bond.sender.robot
        problem = cls.reward_source_problem(order, slashed_bond, staked_bond, reward)
        if problem:
            order.log(
                f"Reward for slashed bond {slashed_bond.payment_hash} NOT CREDITED: {problem}",
                level="WARN",
            )
            return
        new_proceeds = int(slashed_satoshis * (1 - reward_fraction))
        slashed_robot_log = ""
        with transaction.atomic():
            # Only the call that marks the bond as rewarded credits it: a second call
            # for the same bond (concurrent cancels, retries) finds it already marked.
            claimed = LNPayment.objects.filter(
                pk=slashed_bond.pk, rewarded_at__isnull=True
            ).update(rewarded_at=timezone.now())
            if not claimed:
                order.log(
                    f"Reward for slashed bond {slashed_bond.payment_hash} NOT CREDITED: already rewarded",
                    level="WARN",
                )
                return
            Robot.objects.filter(pk=rewarded_robot.pk).update(
                earned_rewards=F("earned_rewards") + reward
            )
            if slashed_return > 100:
                slashed_robot = slashed_bond.sender.robot
                Robot.objects.filter(pk=slashed_robot.pk).update(
                    earned_rewards=F("earned_rewards") + slashed_return
                )
                slashed_robot_log = f"Robot({slashed_robot.id},{slashed_robot.user.username}) was returned {slashed_return} Sats)"
            Order.objects.filter(pk=order.pk).update(
                proceeds=F("proceeds") + new_proceeds
            )
        order.refresh_from_db(fields=["proceeds"])
        send_devfund_donation.delay(order.id, new_proceeds, "slashed bond")
        order.log(
            f"Robot({rewarded_robot.id},{rewarded_robot.user.username}) was rewarded {reward} Sats. {slashed_robot_log}"
        )
        return

    @classmethod
    def withdraw_rewards(cls, user, invoice, routing_budget_ppm):
        # only a user with positive withdraw balance can use this

        with transaction.atomic():
            user.robot = Robot.objects.select_for_update().get(pk=user.robot.pk)

            if user.robot.earned_rewards < 1:
                return False, new_error(3003)

            original_rewards = user.robot.earned_rewards
            num_satoshis = original_rewards

            # Optional limits on what leaves as rewards, whatever inflated a balance:
            # one withdrawal per robot every REWARD_WITHDRAW_COOLDOWN seconds, and at
            # most REWARD_WITHDRAW_GLOBAL_DAILY_MAX Sats for all robots in 24 hours.
            withdrawals = LNPayment.objects.filter(
                concept=LNPayment.Concepts.WITHREWA,
                status__in=[
                    LNPayment.Status.VALIDI,
                    LNPayment.Status.FLIGHT,
                    LNPayment.Status.SUCCED,
                ],
            )
            # The refusals say when to come back, so nobody has to guess.
            cooldown = config("REWARD_WITHDRAW_COOLDOWN", cast=int, default=0)
            if cooldown:
                last = withdrawals.filter(receiver=user).order_by("-created_at").first()
                if last and last.created_at > timezone.now() - timedelta(
                    seconds=cooldown
                ):
                    until = last.created_at + timedelta(seconds=cooldown)
                    return False, {
                        "bad_invoice": "You withdrew your rewards recently. You can "
                        f"withdraw again from {until:%Y-%m-%d %H:%M} UTC."
                    }
            global_max = config("REWARD_WITHDRAW_GLOBAL_DAILY_MAX", cast=int, default=0)
            if global_max:
                recent = withdrawals.filter(
                    created_at__gt=timezone.now() - timedelta(hours=24)
                ).order_by("created_at")
                withdrawn = recent.aggregate(
                    net=Sum("num_satoshis"), budget=Sum("routing_budget_sats")
                )
                withdrawn_total = int(withdrawn["net"] or 0) + int(
                    withdrawn["budget"] or 0
                )
                if withdrawn_total + original_rewards > global_max:
                    # Room comes back as past withdrawals leave the 24-hour window.
                    until, freed = None, 0
                    excess = withdrawn_total + original_rewards - global_max
                    if original_rewards <= global_max:
                        for created_at, net_sats, budget_sats in recent.values_list(
                            "created_at", "num_satoshis", "routing_budget_sats"
                        ):
                            freed += int(net_sats) + int(budget_sats)
                            if freed >= excess:
                                until = created_at + timedelta(hours=24)
                                break
                    when = (
                        f"Try again from {until:%Y-%m-%d %H:%M} UTC."
                        if until
                        else "Try again later."
                    )
                    return False, {
                        "bad_invoice": f"Reward withdrawals are paused for now. {when}"
                    }

            if (
                routing_budget_ppm is not None
                and routing_budget_ppm is not False
                and routing_budget_ppm > 0
            ):
                routing_budget_sats = original_rewards * routing_budget_ppm // 1_000_000
                num_satoshis = (
                    original_rewards * (1_000_000 - routing_budget_ppm) // 1_000_000
                )
            else:
                routing_budget_sats = int(
                    max(
                        num_satoshis * float(config("PROPORTIONAL_ROUTING_FEE_LIMIT")),
                        float(config("MIN_FLAT_ROUTING_FEE_LIMIT_REWARD")),
                    )
                )  # 1000 ppm or 2 sats
                routing_budget_ppm = 0

            reward_payout = LNNode.validate_ln_invoice(
                invoice,
                num_satoshis,
                routing_budget_ppm,
                routing_budget_sats=routing_budget_sats,
            )

            if not reward_payout["valid"]:
                return False, reward_payout["context"]

            try:
                with transaction.atomic():
                    lnpayment = LNPayment.objects.create(
                        concept=LNPayment.Concepts.WITHREWA,
                        type=LNPayment.Types.NORM,
                        sender=User.objects.get(username=ESCROW_USERNAME),
                        status=LNPayment.Status.VALIDI,
                        receiver=user,
                        invoice=invoice,
                        num_satoshis=num_satoshis,
                        description=reward_payout["description"],
                        payment_hash=reward_payout["payment_hash"],
                        created_at=reward_payout["created_at"],
                        expires_at=reward_payout["expires_at"],
                        routing_budget_ppm=routing_budget_ppm,
                        routing_budget_sats=routing_budget_sats,
                    )
            # Might fail if payment_hash already exists in DB
            except Exception:
                return False, new_error(3004)

            user.robot.earned_rewards = 0
            user.robot.save(update_fields=["earned_rewards"])

        # Pays the invoice.
        paid, failure_reason = LNNode.pay_invoice(lnpayment)
        if paid:
            Robot.objects.filter(pk=user.robot.pk).update(
                claimed_rewards=F("claimed_rewards") + num_satoshis
            )
            user.robot.refresh_from_db(fields=["earned_rewards", "claimed_rewards"])
            return True, None

        # Re-fetch lnpayment to get the status written by pay_invoice.
        lnpayment.refresh_from_db(fields=["status"])

        # Pending or unknown payments may still settle. Only a confirmed failure
        # can refund the reserved rewards.
        if lnpayment.status == LNPayment.Status.FAILRO:
            Robot.objects.filter(pk=user.robot.pk).update(
                earned_rewards=F("earned_rewards") + original_rewards
            )
            user.robot.refresh_from_db(fields=["earned_rewards", "claimed_rewards"])
            return False, new_error(3005, {"failure_reason": failure_reason})

        return False, new_error(3006, {"failure_reason": failure_reason})

    @classmethod
    def compute_proceeds(cls, order):
        """
        Computes Coordinator trade proceeds for finished orders.
        """

        if order.is_swap:
            payout_sats = (
                order.payout_tx.sent_satoshis + order.payout_tx.mining_fee_sats
            )
            new_proceeds = int(order.trade_escrow.num_satoshis - payout_sats)
        else:
            payout_sats = order.payout.num_satoshis + order.payout.fee
            new_proceeds = int(order.trade_escrow.num_satoshis - payout_sats)

        order.proceeds += new_proceeds
        order.save(update_fields=["proceeds"])

        order.log(
            f"Order({order.id},{str(order)}) proceedings are incremented by {new_proceeds} Sats, totalling {order.proceeds} Sats"
        )

        send_devfund_donation.delay(order.id, new_proceeds, "successful order")

    @classmethod
    def summarize_trade(cls, order, user):
        """
        Summarizes a finished order. Returns a dict with
        amounts, fees, costs, etc, for buyer and seller.
        """
        if order.status not in [Order.Status.SUC, Order.Status.PAY, Order.Status.FAI]:
            return False, new_error(5000)

        context = {}

        users = {"taker": order.taker, "maker": order.maker}
        for order_user in users:
            summary = {}
            summary["trade_fee_percent"] = (
                FEE * MAKER_FEE_SPLIT
                if order_user == "maker"
                else FEE * (1 - MAKER_FEE_SPLIT)
            )
            summary["bond_size_sats"] = (
                order.maker_bond.num_satoshis
                if order_user == "maker"
                else order.taker_bond.num_satoshis
            )
            summary["bond_size_percent"] = order.bond_size
            summary["is_buyer"] = cls.is_buyer(order, users[order_user])

            if summary["is_buyer"]:
                summary["sent_fiat"] = order.amount
                if order.is_swap:
                    summary["received_sats"] = order.payout_tx.sent_satoshis
                else:
                    summary["received_sats"] = order.payout.num_satoshis
                    summary["payment_hash"] = order.payout.payment_hash
                    summary["preimage"] = (
                        order.payout.preimage if order.payout.preimage else "processing"
                    )
                summary["trade_fee_sats"] = round(
                    order.last_satoshis
                    - summary["received_sats"]
                    - (order.payout.routing_budget_sats if not order.is_swap else 0)
                )
                # Only add context for swap costs if the user is the swap recipient. Peer should not know whether it was a swap
                if users[order_user] == user and order.is_swap:
                    summary["is_swap"] = order.is_swap
                    summary["received_onchain_sats"] = order.payout_tx.sent_satoshis
                    summary["address"] = order.payout_tx.address
                    summary["txid"] = order.payout_tx.txid
                    summary["mining_fee_sats"] = order.payout_tx.mining_fee_sats
                    summary["swap_fee_sats"] = round(
                        order.payout_tx.num_satoshis
                        - order.payout_tx.mining_fee_sats
                        - order.payout_tx.sent_satoshis
                    )
                    summary["swap_fee_percent"] = order.payout_tx.swap_fee_rate
                    summary["trade_fee_sats"] = round(
                        order.last_satoshis
                        - summary["received_sats"]
                        - summary["mining_fee_sats"]
                        - summary["swap_fee_sats"]
                    )
            else:
                summary["sent_sats"] = order.trade_escrow.num_satoshis
                summary["received_fiat"] = order.amount
                summary["trade_fee_sats"] = round(
                    summary["sent_sats"] - order.last_satoshis
                )
            context[f"{order_user}_summary"] = summary

        platform_summary = {}
        platform_summary["contract_exchange_rate"] = float(order.amount) / (
            float(order.last_satoshis) / 100_000_000
        )
        if order.last_satoshis_time is not None:
            platform_summary["contract_timestamp"] = order.last_satoshis_time
            if order.contract_finalization_time is None:
                order.contract_finalization_time = timezone.now()
                order.save(update_fields=["contract_finalization_time"])
            platform_summary["contract_total_time"] = (
                order.contract_finalization_time - order.last_satoshis_time
            ).total_seconds()
        if not order.is_swap:
            platform_summary["routing_budget_sats"] = order.payout.routing_budget_sats
            platform_summary["trade_revenue_sats"] = int(
                order.trade_escrow.num_satoshis - order.payout.num_satoshis
            )
        else:
            platform_summary["routing_fee_sats"] = 0
            platform_summary["trade_revenue_sats"] = int(
                order.trade_escrow.num_satoshis - order.payout_tx.num_satoshis
            )
        context["platform_summary"] = platform_summary

        return True, context
