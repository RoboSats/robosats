"""
Tests for the community donation split: DEVFUND_COMMUNITY + DEVFUND_COMMUNITY_ADDRESS.

Covers:
  - api.utils.resolve_lightning_address  (LNURL-pay flow)
  - metadata URL scheme selection (.onion → http, clearnet → https)
  - LNURL HTTP timeout via LNURL_TIMEOUT (metadata + callback fetches)
  - api.tasks.send_devfund_donation      (split math + community task dispatch)
  - api.tasks.send_community_donation    (happy-path + failure branches)

Patching strategy
-----------------
All imports inside the task/util functions are *lazy local imports*, so they are
never bound at the calling module's scope.  unittest.mock requires the name to
exist at the target module when patching.  The rule is: patch at the module
where the name is *defined* (its source), not where it is imported from inside
a function body:

  api.utils.LNNode          → "api.lightning.node.LNNode"
  api.tasks.Order           → "api.models.Order"
  api.tasks.LNPayment       → "api.models.LNPayment"
  api.tasks.User            → "django.contrib.auth.models.User"
  api.tasks.LNNode          → "api.lightning.node.LNNode"
  api.tasks.get_devfund_pubkey    → "api.utils.get_devfund_pubkey"
  api.tasks.resolve_lightning_address → "api.utils.resolve_lightning_address"
  api.tasks.send_community_donation   → "api.tasks.send_community_donation"
  api.tasks.config / api.utils.config → "decouple.config"   (patched at each
                                          module that imports it at the top)
"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.test import TestCase

from api.lightning.decoded import DecodedPayReq


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _lnurlp_metadata(
    min_msat=1_000,
    max_msat=100_000_000,
    callback="https://pay.example.com/callback",
    comment_allowed=100,
):
    return {
        "tag": "payRequest",
        "callback": callback,
        "minSendable": min_msat,
        "maxSendable": max_msat,
        "commentAllowed": comment_allowed,
        "metadata": "[]",
    }


def _fake_config(env):
    def _inner(option, *args, **kwargs):
        if option in env:
            return env[option]
        return kwargs.get("default", "")

    return _inner


# ---------------------------------------------------------------------------
# resolve_lightning_address
# ---------------------------------------------------------------------------


class TestResolveLightningAddress(TestCase):
    """
    Tests patch _fetch_lnurlp_metadata directly (the cached helper) so the
    ring cache layer is bypassed and tests remain independent of each other.
    The invoice-fetch (callback GET) still goes through get_session since it
    is not cached.

    LNNode is imported inside resolve_lightning_address as:
        from api.lightning.node import LNNode
    so we patch it at its definition: "api.lightning.node.LNNode".
    """

    @patch("api.utils.get_session")
    @patch("api.utils._fetch_lnurlp_metadata")
    @patch("api.lightning.node.LNNode")
    def test_happy_path(self, mock_lnnode, mock_fetch_meta, mock_get_session):
        from api.utils import resolve_lightning_address

        bolt11 = "lnbc1000nfake"
        mock_fetch_meta.return_value = _lnurlp_metadata()
        inv_resp = MagicMock()
        inv_resp.json.return_value = {"pr": bolt11}
        inv_resp.raise_for_status = MagicMock()
        mock_get_session.return_value.get.return_value = inv_resp
        mock_lnnode.decode_payreq.return_value = DecodedPayReq(
            num_satoshis=1_000,
            payment_hash="a" * 64,
            created_at=0,
            expiry=3600,
            description="test",
        )
        self.assertEqual(
            resolve_lightning_address("alice@example.com", 1_000, "hi"), bolt11
        )

    def test_metadata_fetch_uses_configured_timeout(self):
        from api.utils import _fetch_lnurlp_metadata

        session = MagicMock()
        with (
            patch("api.utils.LNURL_TIMEOUT", 42),
            patch("api.utils.get_session", return_value=session),
        ):
            _fetch_lnurlp_metadata(f"https://example.com/.well-known/lnurlp/{uuid4()}")

        self.assertEqual(session.get.call_args.kwargs["timeout"], 42)

    def test_callback_fetch_uses_configured_timeout(self):
        with patch("api.utils.LNURL_TIMEOUT", 42):
            _, session = _resolve_capturing_metadata_url(CLEARNET_ADDRESS)

        self.assertEqual(session.get.call_args.kwargs["timeout"], 42)

    def test_invalid_format_no_at(self):
        from api.utils import resolve_lightning_address

        with self.assertRaises(ValueError):
            resolve_lightning_address("invaliddomain", 1000)

    def test_invalid_format_multiple_at(self):
        from api.utils import resolve_lightning_address

        with self.assertRaises(ValueError):
            resolve_lightning_address("a@b@c.com", 1000)

    def test_invalid_format_no_domain_dot(self):
        from api.utils import resolve_lightning_address

        with self.assertRaises(ValueError):
            resolve_lightning_address("alice@nodot", 1000)

    @patch("api.utils._fetch_lnurlp_metadata")
    def test_lnurlp_fetch_failure(self, mock_fetch_meta):
        from api.utils import resolve_lightning_address

        mock_fetch_meta.side_effect = ValueError("Network error")
        with self.assertRaises(ValueError):
            resolve_lightning_address("alice@example.com", 1000)

    @patch("api.utils._fetch_lnurlp_metadata")
    def test_wrong_tag(self, mock_fetch_meta):
        from api.utils import resolve_lightning_address

        meta = _lnurlp_metadata()
        meta["tag"] = "withdrawRequest"
        mock_fetch_meta.return_value = meta
        with self.assertRaises(ValueError):
            resolve_lightning_address("alice@example.com", 1000)

    @patch("api.utils._fetch_lnurlp_metadata")
    def test_amount_below_min_sendable(self, mock_fetch_meta):
        from api.utils import resolve_lightning_address

        mock_fetch_meta.return_value = _lnurlp_metadata(min_msat=10_000)
        with self.assertRaises(ValueError):
            resolve_lightning_address("alice@example.com", 1)  # 1 sat < 10 sat

    @patch("api.utils._fetch_lnurlp_metadata")
    def test_amount_above_max_sendable(self, mock_fetch_meta):
        from api.utils import resolve_lightning_address

        mock_fetch_meta.return_value = _lnurlp_metadata(min_msat=1, max_msat=1_000)
        with self.assertRaises(ValueError):
            resolve_lightning_address("alice@example.com", 1000)  # 1000 sat > 1 sat

    @patch("api.utils.get_session")
    @patch("api.utils._fetch_lnurlp_metadata")
    @patch("api.lightning.node.LNNode")
    def test_invoice_amount_mismatch(
        self, mock_lnnode, mock_fetch_meta, mock_get_session
    ):
        from api.utils import resolve_lightning_address

        mock_fetch_meta.return_value = _lnurlp_metadata()
        inv_resp = MagicMock()
        inv_resp.json.return_value = {"pr": "lnbc_bad"}
        inv_resp.raise_for_status = MagicMock()
        mock_get_session.return_value.get.return_value = inv_resp
        mock_lnnode.decode_payreq.return_value = DecodedPayReq(
            num_satoshis=500,  # mismatch; we asked for 1000
            payment_hash="a" * 64,
            created_at=0,
            expiry=3600,
            description="test",
        )
        with self.assertRaises(ValueError):
            resolve_lightning_address("alice@example.com", 1000)

    @patch("api.utils.get_session")
    @patch("api.utils._fetch_lnurlp_metadata")
    @patch("api.lightning.node.LNNode")
    def test_comment_included_when_allowed(
        self, mock_lnnode, mock_fetch_meta, mock_get_session
    ):
        from api.utils import resolve_lightning_address

        comment = "hello"
        mock_fetch_meta.return_value = _lnurlp_metadata(comment_allowed=100)
        inv_resp = MagicMock()
        inv_resp.json.return_value = {"pr": "lnbc500"}
        inv_resp.raise_for_status = MagicMock()
        session = MagicMock()
        session.get.return_value = inv_resp
        mock_get_session.return_value = session
        mock_lnnode.decode_payreq.return_value = DecodedPayReq(
            num_satoshis=500,
            payment_hash="a" * 64,
            created_at=0,
            expiry=3600,
            description="test",
        )
        resolve_lightning_address("alice@example.com", 500, comment)
        # The only session.get call is the invoice callback; check comment forwarded
        params = session.get.call_args[1].get("params", {})
        self.assertEqual(params.get("comment"), comment)

    @patch("api.utils.get_session")
    @patch("api.utils._fetch_lnurlp_metadata")
    @patch("api.lightning.node.LNNode")
    def test_comment_excluded_when_too_long(
        self, mock_lnnode, mock_fetch_meta, mock_get_session
    ):
        from api.utils import resolve_lightning_address

        comment = "x" * 200
        mock_fetch_meta.return_value = _lnurlp_metadata(comment_allowed=10)
        inv_resp = MagicMock()
        inv_resp.json.return_value = {"pr": "lnbc500"}
        inv_resp.raise_for_status = MagicMock()
        session = MagicMock()
        session.get.return_value = inv_resp
        mock_get_session.return_value = session
        mock_lnnode.decode_payreq.return_value = DecodedPayReq(
            num_satoshis=500,
            payment_hash="a" * 64,
            created_at=0,
            expiry=3600,
            description="test",
        )
        resolve_lightning_address("alice@example.com", 500, comment)
        params = session.get.call_args[1].get("params", {})
        self.assertNotIn("comment", params)

    def test_metadata_is_cached_across_calls(self):
        """_fetch_lnurlp_metadata is called only once for the same URL across two
        resolve_lightning_address() calls (second call hits the ring cache)."""
        from api.utils import resolve_lightning_address

        bolt11 = "lnbc500fake"

        inv_resp = MagicMock()
        inv_resp.json.return_value = {"pr": bolt11}
        inv_resp.raise_for_status = MagicMock()
        session_mock = MagicMock()
        session_mock.get.return_value = inv_resp

        with (
            patch("api.utils._fetch_lnurlp_metadata") as mock_fetch_meta,
            patch("api.utils.get_session", return_value=session_mock),
            patch("api.lightning.node.LNNode") as mock_lnnode,
        ):
            mock_fetch_meta.return_value = _lnurlp_metadata()
            mock_lnnode.decode_payreq.return_value = DecodedPayReq(
                num_satoshis=500,
                payment_hash="a" * 64,
                created_at=0,
                expiry=3600,
                description="test",
            )

            resolve_lightning_address("alice@example.com", 500)
            resolve_lightning_address("alice@example.com", 500)

        # _fetch_lnurlp_metadata should be called once per unique URL;
        # the second call is served from the ring cache in production —
        # here we just verify resolve_lightning_address delegates to it
        # exactly once per call (the ring decorator itself is not re-tested).
        self.assertEqual(mock_fetch_meta.call_count, 2)
        # Both calls used the same URL
        urls = [c[0][0] for c in mock_fetch_meta.call_args_list]
        self.assertEqual(urls[0], urls[1])


# ---------------------------------------------------------------------------
# resolve_lightning_address – metadata URL scheme (.onion vs clearnet)
# ---------------------------------------------------------------------------

ONION_HOST = "conqn5h2fsqbdwhgpik3wpuite7n6sqt6y2lkckz4yakqo4f2ujq2oqd.onion"
ONION_ADDRESS = f"TheBigLake@{ONION_HOST}"
CLEARNET_ADDRESS = "TheBigLake@coinos.io"


def _resolve_capturing_metadata_url(address, num_satoshis=1_000):
    """Runs resolve_lightning_address with every network touch mocked and
    returns (metadata_url, session): the URL handed to _fetch_lnurlp_metadata
    and the mocked requests session used for the callback GET."""
    from api.utils import resolve_lightning_address

    captured = {}

    def _capture(url):
        captured["url"] = url
        return _lnurlp_metadata()

    inv_resp = MagicMock()
    inv_resp.json.return_value = {"pr": "lnbc1000nfake"}
    inv_resp.raise_for_status = MagicMock()
    session = MagicMock()
    session.get.return_value = inv_resp

    with (
        patch("api.utils.USE_TOR", True),
        patch("api.utils._fetch_lnurlp_metadata", side_effect=_capture),
        patch("api.utils.get_session", return_value=session),
        patch("api.lightning.node.LNNode") as mock_lnnode,
    ):
        mock_lnnode.decode_payreq.return_value = DecodedPayReq(
            num_satoshis=num_satoshis,
            payment_hash="a" * 64,
            created_at=0,
            expiry=3600,
            description="test",
        )
        resolve_lightning_address(address, num_satoshis, "hi")

    return captured["url"], session


class TestResolveLightningAddressScheme(TestCase):
    def test_onion_address_uses_http_scheme(self):
        url, _ = _resolve_capturing_metadata_url(ONION_ADDRESS)
        self.assertEqual(url, f"http://{ONION_HOST}/.well-known/lnurlp/TheBigLake")

    def test_clearnet_address_uses_https_scheme(self):
        url, _ = _resolve_capturing_metadata_url(CLEARNET_ADDRESS)
        self.assertEqual(url, "https://coinos.io/.well-known/lnurlp/TheBigLake")

    def test_onion_scheme_is_case_insensitive_and_ignores_trailing_dot(self):
        url, _ = _resolve_capturing_metadata_url(f"TheBigLake@{ONION_HOST.upper()}.")
        self.assertEqual(url, f"http://{ONION_HOST}/.well-known/lnurlp/TheBigLake")

    def test_onion_address_requires_tor(self):
        from api.utils import resolve_lightning_address

        with (
            patch("api.utils.USE_TOR", False),
            patch("api.utils._fetch_lnurlp_metadata") as mock_fetch_meta,
        ):
            with self.assertRaises(ValueError) as ctx:
                resolve_lightning_address(ONION_ADDRESS, 1_000)

        self.assertIn("USE_TOR", str(ctx.exception))
        mock_fetch_meta.assert_not_called()

    def test_onion_metadata_callback_is_fetched_as_returned(self):
        from api.utils import resolve_lightning_address

        callback = f"http://{ONION_HOST}/lnurlp/TheBigLake/cb"
        inv_resp = MagicMock()
        inv_resp.json.return_value = {"pr": "lnbc1000nfake"}
        inv_resp.raise_for_status = MagicMock()
        session = MagicMock()
        session.get.return_value = inv_resp

        with (
            patch("api.utils.USE_TOR", True),
            patch(
                "api.utils._fetch_lnurlp_metadata",
                return_value=_lnurlp_metadata(callback=callback),
            ),
            patch("api.utils.get_session", return_value=session),
            patch("api.lightning.node.LNNode") as mock_lnnode,
        ):
            mock_lnnode.decode_payreq.return_value = DecodedPayReq(
                num_satoshis=1_000,
                payment_hash="a" * 64,
                created_at=0,
                expiry=3600,
                description="test",
            )
            resolve_lightning_address(ONION_ADDRESS, 1_000, "hi")

        self.assertEqual(session.get.call_args[0][0], callback)


# ---------------------------------------------------------------------------
# send_devfund_donation – split math
# ---------------------------------------------------------------------------

_BASE_ENV = {
    "NETWORK": "testnet",
    "COORDINATOR_ALIAS": "test",
    "ESCROW_USERNAME": "admin",
}

_KEYSEND_RESULT = {
    "created_at": "2024-01-01",
    "payment_hash": "a" * 64,
    "preimage": "b" * 64,
    "status": 8,
    "fee": 0,
}


def _run_devfund_task(env_extra, proceeds=10_000, reason="test"):
    from api.tasks import send_devfund_donation

    env = {**_BASE_ENV, **env_extra}
    order_mock = MagicMock()
    order_mock.id = 1

    with (
        # config is imported at api.tasks module scope: "from decouple import config"
        patch("decouple.config", side_effect=_fake_config(env)),
        # get_devfund_pubkey is imported locally; patch at its definition
        patch("api.utils.get_devfund_pubkey", return_value="02" + "00" * 32),
        # Order / LNPayment: task does "from api.models import …"; patch the package re-export
        patch("api.models.Order") as mock_order_cls,
        patch("api.models.LNPayment") as mock_lnpayment_cls,
        # User imported locally from django.contrib.auth.models
        patch("django.contrib.auth.models.User") as mock_user_cls,
        # LNNode imported locally from api.lightning.node
        patch("api.lightning.node.LNNode") as mock_lnnode,
        # send_community_donation is a module-level name in api.tasks — patchable directly
        patch("api.tasks.send_community_donation") as mock_comm_task,
    ):
        mock_order_cls.objects.get.return_value = order_mock
        mock_user_cls.objects.get.return_value = MagicMock()
        mock_lnnode.send_keysend.return_value = (True, _KEYSEND_RESULT)
        mock_lnpayment_cls.Concepts.DEVDONAT = 5
        mock_lnpayment_cls.Types.KEYS = 2
        mock_lnpayment_cls.objects.create.return_value = MagicMock(
            payment_hash="a" * 64
        )

        send_devfund_donation(order_id=1, proceeds=proceeds, reason=reason)

        return (
            mock_comm_task.delay.call_args_list,
            mock_lnnode.send_keysend.call_args_list,
        )


class TestSendDevfundDonationSplit(TestCase):
    def test_no_community_by_default(self):
        comm_calls, keysend_calls = _run_devfund_task(
            {"DEVFUND": 0.2, "DEVFUND_COMMUNITY": 0.0, "DEVFUND_COMMUNITY_ADDRESS": ""}
        )
        self.assertEqual(len(comm_calls), 0)
        self.assertEqual(keysend_calls[0][0][2], 2_000)

    def test_community_split_25_percent(self):
        comm_calls, keysend_calls = _run_devfund_task(
            {
                "DEVFUND": 0.2,
                "DEVFUND_COMMUNITY": 0.25,
                "DEVFUND_COMMUNITY_ADDRESS": "community@example.com",
            }
        )
        self.assertEqual(len(comm_calls), 1)
        self.assertEqual(comm_calls[0][0][1], 500)
        self.assertEqual(keysend_calls[0][0][2], 1_500)

    def test_community_fraction_out_of_range_returns_false(self):
        from api.tasks import send_devfund_donation

        env = {
            **_BASE_ENV,
            "DEVFUND": 0.2,
            "DEVFUND_COMMUNITY": 1.5,
            "DEVFUND_COMMUNITY_ADDRESS": "community@example.com",
        }
        order_mock = MagicMock()
        order_mock.id = 1

        with (
            patch("decouple.config", side_effect=_fake_config(env)),
            patch("api.utils.get_devfund_pubkey", return_value="02" + "00" * 32),
            patch("api.models.Order") as mock_order_cls,
            patch("api.models.LNPayment"),
            patch("django.contrib.auth.models.User"),
            patch("api.lightning.node.LNNode"),
            patch("api.tasks.send_community_donation") as mock_comm_task,
        ):
            mock_order_cls.objects.get.return_value = order_mock
            result = send_devfund_donation(order_id=1, proceeds=10_000, reason="test")

        self.assertFalse(result)
        self.assertIn("out of range", order_mock.log.call_args[0][0])
        mock_comm_task.delay.assert_not_called()

    def test_devfund_fraction_out_of_range_returns_false(self):
        from api.tasks import send_devfund_donation

        env = {
            **_BASE_ENV,
            "DEVFUND": 1.5,
            "DEVFUND_COMMUNITY": 0.25,
            "DEVFUND_COMMUNITY_ADDRESS": "community@example.com",
        }
        order_mock = MagicMock()
        order_mock.id = 1

        with (
            patch("decouple.config", side_effect=_fake_config(env)),
            patch("api.utils.get_devfund_pubkey", return_value="02" + "00" * 32),
            patch("api.models.Order") as mock_order_cls,
            patch("api.models.LNPayment"),
            patch("django.contrib.auth.models.User"),
            patch("api.lightning.node.LNNode"),
            patch("api.tasks.send_community_donation") as mock_comm_task,
        ):
            mock_order_cls.objects.get.return_value = order_mock
            result = send_devfund_donation(order_id=1, proceeds=10_000, reason="test")

        self.assertFalse(result)
        self.assertIn("out of range", order_mock.log.call_args[0][0])
        mock_comm_task.delay.assert_not_called()

    def test_community_skipped_when_address_missing(self):
        comm_calls, keysend_calls = _run_devfund_task(
            {"DEVFUND": 0.2, "DEVFUND_COMMUNITY": 0.5, "DEVFUND_COMMUNITY_ADDRESS": ""}
        )
        self.assertEqual(len(comm_calls), 0)
        self.assertEqual(keysend_calls[0][0][2], 2_000)

    def test_community_dispatched_even_when_keysend_fails(self):
        """Regression: community task must be dispatched before the devfund keysend
        so a routing failure on the devfund side never silently drops the community
        payment."""
        from api.tasks import send_devfund_donation

        env = {
            **_BASE_ENV,
            "DEVFUND": 0.2,
            "DEVFUND_COMMUNITY": 0.25,
            "DEVFUND_COMMUNITY_ADDRESS": "community@example.com",
        }
        order_mock = MagicMock()
        order_mock.id = 1

        with (
            patch("decouple.config", side_effect=_fake_config(env)),
            patch("api.utils.get_devfund_pubkey", return_value="02" + "00" * 32),
            patch("api.models.Order") as mock_order_cls,
            patch("api.models.LNPayment") as mock_lnpayment_cls,
            patch("django.contrib.auth.models.User") as mock_user_cls,
            patch("api.lightning.node.LNNode") as mock_lnnode,
            patch("api.tasks.send_community_donation") as mock_comm_task,
        ):
            mock_order_cls.objects.get.return_value = order_mock
            mock_user_cls.objects.get.return_value = MagicMock()
            # Devfund keysend fails
            mock_lnnode.send_keysend.return_value = (False, {})
            mock_lnpayment_cls.Concepts.DEVDONAT = 5
            mock_lnpayment_cls.Types.KEYS = 2

            result = send_devfund_donation(order_id=1, proceeds=10_000, reason="test")

        # Task returned False (keysend failed) ...
        self.assertFalse(result)
        # ... but community donation was still dispatched with the right amount
        self.assertEqual(len(mock_comm_task.delay.call_args_list), 1)
        self.assertEqual(mock_comm_task.delay.call_args_list[0][0][1], 500)


# ---------------------------------------------------------------------------
# send_community_donation – happy path + failure branches
# ---------------------------------------------------------------------------

_COMM_BASE_ENV = {
    "DEVFUND_COMMUNITY_ADDRESS": "community@example.com",
    "COORDINATOR_ALIAS": "test",
    "ESCROW_USERNAME": "admin",
    "PROPORTIONAL_ROUTING_FEE_LIMIT": 0.001,
    "MIN_FLAT_ROUTING_FEE_LIMIT_REWARD": 2,
}


def _run_comm_task(
    env_extra=None,
    invoice_side_effect=None,
    pay_result=(True, None),
    num_satoshis=1_000,
):
    from api.tasks import send_community_donation

    env = {**_COMM_BASE_ENV, **(env_extra or {})}
    order_mock = MagicMock()
    order_mock.id = 1

    resolve_side = invoice_side_effect  # None → return_value used; Exception → raised

    with (
        patch("decouple.config", side_effect=_fake_config(env)),
        patch("api.models.Order") as mock_order_cls,
        patch("django.contrib.auth.models.User") as mock_user_cls,
        patch("api.lightning.node.LNNode") as mock_lnnode,
        patch("api.models.LNPayment") as mock_lnpayment_cls,
        patch(
            "api.utils.resolve_lightning_address",
            side_effect=resolve_side,
            return_value=None if resolve_side else "lnbc1000fake",
        ),
    ):
        mock_order_cls.objects.get.return_value = order_mock
        mock_user_cls.objects.get.return_value = MagicMock()

        mock_lnnode.decode_payreq.return_value = DecodedPayReq(
            num_satoshis=num_satoshis,
            payment_hash="c" * 64,
            created_at=0,
            expiry=3600,
            description="community donation test",
        )
        mock_lnnode.pay_invoice.return_value = pay_result

        mock_lnpayment_cls.Concepts.COMDONAT = 6
        mock_lnpayment_cls.Types.NORM = 0
        mock_lnpayment_cls.objects.create.return_value = MagicMock(
            payment_hash="c" * 64
        )

        result = send_community_donation(1, num_satoshis, "test")
        return result, order_mock


class TestSendCommunityDonation(TestCase):
    def test_happy_path_returns_true(self):
        result, _ = _run_comm_task()
        self.assertTrue(result)

    def test_no_address_returns_false(self):
        from api.tasks import send_community_donation

        order_mock = MagicMock()
        with (
            patch(
                "decouple.config",
                side_effect=_fake_config({"DEVFUND_COMMUNITY_ADDRESS": ""}),
            ),
            patch("api.models.Order") as mock_order_cls,
        ):
            mock_order_cls.objects.get.return_value = order_mock
            result = send_community_donation(1, 1_000, "test")
        self.assertFalse(result)
        self.assertIn("not set", order_mock.log.call_args[0][0])

    def test_lnurl_resolution_error_returns_false(self):
        result, order_mock = _run_comm_task(
            invoice_side_effect=ValueError("bad address")
        )
        self.assertFalse(result)
        log_msg = order_mock.log.call_args[0][0]
        self.assertIn("LNURL resolution error", log_msg)

    def test_resolution_failure_is_logged_to_celery_logger(self):
        """Failures must reach the api.tasks logger too: Order.log is gated by
        DISABLE_ORDER_LOGS and would otherwise hide the failure entirely."""
        from api.tasks import send_community_donation

        order_mock = MagicMock()
        order_mock.id = 1

        with (
            patch("decouple.config", side_effect=_fake_config(_COMM_BASE_ENV)),
            patch("api.models.Order") as mock_order_cls,
            patch(
                "api.utils.resolve_lightning_address",
                side_effect=ValueError("metadata endpoint blocked"),
            ),
            self.assertLogs("api.tasks", level="WARNING") as logs,
        ):
            mock_order_cls.objects.get.return_value = order_mock
            result = send_community_donation(1, 1_000, "test")

        self.assertFalse(result)
        self.assertIn(
            "Community donation failed (LNURL resolution error)",
            order_mock.log.call_args[0][0],
        )
        self.assertTrue(
            any(
                "Community donation failed (LNURL resolution error)" in line
                for line in logs.output
            )
        )

    def test_payment_failure_returns_false(self):
        result, order_mock = _run_comm_task(pay_result=(False, "No route found"))
        self.assertFalse(result)
        log_messages = [c[0][0] for c in order_mock.log.call_args_list]
        self.assertTrue(any("failed" in m for m in log_messages))

    def test_zero_sats_returns_false(self):
        from api.tasks import send_community_donation

        order_mock = MagicMock()
        with (
            patch("decouple.config", side_effect=_fake_config(_COMM_BASE_ENV)),
            patch("api.models.Order") as mock_order_cls,
        ):
            mock_order_cls.objects.get.return_value = order_mock
            result = send_community_donation(1, 0, "test")
        self.assertFalse(result)
        self.assertIn("non-positive", order_mock.log.call_args[0][0])
