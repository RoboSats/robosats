import html as html_lib
import functools
import json
import logging
import os
import re
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone

import gnupg
import numpy as np
import requests
import ring
from base91 import decode, encode
from decouple import config
from django.utils import timezone

from api.errors import new_error
from api.mempool import _mempool_fees_with_hard_timeout
from api.models import Robot

logger = logging.getLogger("api.utils")

TOR_PROXY = config("TOR_PROXY", default="127.0.0.1:9050")
USE_TOR = config("USE_TOR", cast=bool, default=True)
LNVENDOR = config("LNVENDOR", cast=str, default="LND")
LNURL_TIMEOUT = config("LNURL_TIMEOUT", cast=int, default=30)


def get_session():
    session = requests.session()
    # Tor uses the 9050 port as the default socks port
    if USE_TOR:
        session.proxies = {
            "http": "socks5h://" + TOR_PROXY,
            "https": "socks5h://" + TOR_PROXY,
        }
    return session


def parse_int_param(raw, error_code, error_params=None):
    """
    Parses a raw query-string value as an integer.
    Returns (value, None) on success, or (None, new_error payload) when the
    value is missing or not a valid integer literal.
    """
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, new_error(error_code, error_params)


_FEDERATION_BUNDLED_PATH = os.path.join(os.path.dirname(__file__), "federation.json")


def _federation_doc_paths() -> list[str]:
    """Custom FEDERATION_JSON_PATH first, bundled copy as fallback — mirrors _load_federation_doc."""
    paths = [config("FEDERATION_JSON_PATH", default="", cast=str).strip()]
    paths.append(_FEDERATION_BUNDLED_PATH)
    return [p for p in paths if p]


@functools.lru_cache(maxsize=1)
def get_federation_short_alias() -> str:
    """
    Resolves this coordinator's federation routing `shortAlias` from its
    COORDINATOR_ALIAS env identity, which may differ from the `shortAlias`
    used in /order/<shortAlias>/<orderId>/ URLs (e.g. 'LibreBazaar' → 'bazaar').
    Matches (lowercased, space-stripped) against each entry's key,
    `identifier` and `longAlias` in the federation document.
    """
    alias = config("COORDINATOR_ALIAS", cast=str, default="").lower().replace(" ", "")
    if not alias:
        return alias

    for path in _federation_doc_paths():
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"Could not load federation document '{path}': {e}")
            continue

        for key, entry in doc.items():
            candidates = (
                key,
                str(entry.get("identifier", "")),
                str(entry.get("longAlias", "")),
            )
            if alias in (c.lower().replace(" ", "") for c in candidates):
                return key

    return alias


def bitcoind_rpc(method, params=None):
    """
    Makes a RPC call to bitcoin core daemon
    :param method: RPC method to call
    :param params: list of params required by the calling RPC method
    :return:
    """

    BITCOIND_RPCURL = config("BITCOIND_RPCURL")
    BITCOIND_RPCUSER = config("BITCOIND_RPCUSER")
    BITCOIND_RPCPASSWORD = config("BITCOIND_RPCPASSWORD")

    if params is None:
        params = []

    payload = json.dumps(
        {"jsonrpc": "2.0", "id": "robosats", "method": method, "params": params}
    )
    return requests.post(
        BITCOIND_RPCURL, auth=(BITCOIND_RPCUSER, BITCOIND_RPCPASSWORD), data=payload
    ).json()["result"]


def validate_onchain_address(address):
    """
    Validates an onchain address
    """

    try:
        validation = bitcoind_rpc("validateaddress", [address])
        if not validation["isvalid"]:
            return False, {"bad_address": "Invalid address"}
    except Exception as e:
        logger.error(e)
        return False, {
            "bad_address": "Unable to validate address, check bitcoind backend"
        }

    return True, None


mining_fee = {}


@ring.dict(mining_fee, expire=60)  # keeps in cache for 60 seconds
def get_minning_fee(priority: str, preliminary_amount: int) -> int:
    """
    priority: (str) 'suggested' | 'minimum'
    Fetches suggested and minimum mining fee rates from mempool.space
    uses LND/CLN fee estimator as fallback.

    mempool.space response object:
    {
        fastestFee: 1,
        halfHourFee: 1,
        hourFee: 1,
        economyFee: 1,
        minimumFee: 1
    }
    Where 'suggested' is 'fastestFee' and 'minimum' is 'economyFee'
    """

    from api.lightning.node import LNNode

    try:
        data = _mempool_fees_with_hard_timeout()

        if priority == "suggested":
            value = data.get("fastestFee")
        elif priority == "minimum":
            value = data.get("economyFee")
        else:
            raise Exception(
                "an error occurred",
                "unexpected value for mining fee priority",
                priority,
            )

    except Exception as e:
        logger.warning(
            "Falling back to LN fee estimator after mempool fetch failed (%s)",
            type(e).__name__,
        )
        # Fetch mining fee from LND/CLN instance
        if priority == "suggested":
            target_conf = config("SUGGESTED_TARGET_CONF", cast=int, default=2)
        if priority == "minimum":
            target_conf = config("MINIMUM_TARGET_CONF", cast=int, default=24)

        value = LNNode.estimate_fee(
            amount_sats=preliminary_amount,
            target_conf=target_conf,
        )["mining_fee_rate"]

    return value


def get_devfund_pubkey() -> str:
    """Returns the devfund Lightning node pubkey from the DEVFUND_PUBKEY env variable."""
    return config("DEVFUND_PUBKEY", cast=str, default="")


lnurlp_metadata_cache = {}


@ring.dict(lnurlp_metadata_cache, expire=43200)  # keeps in cache for 12 hours
def _fetch_lnurlp_metadata(lnurlp_url: str) -> dict:
    """
    GETs and returns the raw LNURL-pay metadata dict for *lnurlp_url*.
    Cached per URL for 12 hours so repeated donations to the same Lightning
    Address never hit the remote server more than once every 12 hours.
    Raises ValueError on any network or HTTP error.
    """
    session = get_session()
    try:
        resp = session.get(lnurlp_url, timeout=LNURL_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        raise ValueError(f"Failed to fetch LNURL-pay metadata from {lnurlp_url}: {e}")


def resolve_lightning_address(
    address: str, num_satoshis: int, comment: str = ""
) -> str:
    """
    Resolves a Lightning Address (user@domain) via LNURL-pay and returns a
    BOLT11 invoice for exactly *num_satoshis* sats.

    Raises ValueError with a descriptive message on any validation failure so
    the caller can log it and skip the payment without crashing.

    Steps:
      1. Validate address format  (user@domain)
      2. GET {scheme}://{domain}/.well-known/lnurlp/{user}  →  LNURL-pay metadata
         (https, or http for .onion domains; cached per address for 12 hours
         via _fetch_lnurlp_metadata)
      3. Validate tag, minSendable / maxSendable bounds
      4. GET {callback}?amount={msat}[&comment=…]  →  bolt11 invoice
      5. Decode & verify the invoice amount matches num_satoshis exactly
    """
    from api.lightning.node import LNNode

    # --- 1. format check ---
    if "@" not in address or address.count("@") != 1:
        raise ValueError(f"Invalid Lightning Address format: {address!r}")
    user, domain = address.split("@", 1)
    if not user or not domain or "." not in domain:
        raise ValueError(f"Invalid Lightning Address format: {address!r}")

    # --- 2. fetch LNURL-pay metadata (cached 12 h) ---
    domain = domain.strip().lower().rstrip(".")
    scheme = "http" if domain.endswith(".onion") else "https"
    if domain.endswith(".onion") and not USE_TOR:
        raise ValueError(
            f"Onion address {address!r} requires USE_TOR=True to be resolved"
        )
    lnurlp_url = f"{scheme}://{domain}/.well-known/lnurlp/{user}"
    metadata = _fetch_lnurlp_metadata(lnurlp_url)

    # --- 3. validate metadata ---
    if metadata.get("tag") != "payRequest":
        raise ValueError(
            f"Unexpected LNURL-pay tag {metadata.get('tag')!r} for {address}"
        )
    callback = metadata.get("callback")
    if not callback:
        raise ValueError(f"No callback in LNURL-pay metadata for {address}")

    min_sendable_msat = metadata.get("minSendable", 0)
    max_sendable_msat = metadata.get("maxSendable", 0)
    amount_msat = num_satoshis * 1000

    if amount_msat < min_sendable_msat:
        raise ValueError(
            f"Amount {num_satoshis} sats ({amount_msat} msat) is below "
            f"minSendable {min_sendable_msat} msat for {address}"
        )
    if max_sendable_msat > 0 and amount_msat > max_sendable_msat:
        raise ValueError(
            f"Amount {num_satoshis} sats ({amount_msat} msat) exceeds "
            f"maxSendable {max_sendable_msat} msat for {address}"
        )

    # --- 4. request invoice ---
    params: dict = {"amount": amount_msat}
    comment_allowed = metadata.get("commentAllowed", 0)
    if comment and comment_allowed and len(comment) <= int(comment_allowed):
        params["comment"] = comment

    session = get_session()
    try:
        inv_resp = session.get(callback, params=params, timeout=LNURL_TIMEOUT)
        inv_resp.raise_for_status()
        inv_data = inv_resp.json()
    except Exception as e:
        raise ValueError(
            f"Failed to fetch invoice from LNURL-pay callback for {address}: {e}"
        )

    invoice = inv_data.get("pr")
    if not invoice:
        raise ValueError(
            f"No invoice (pr) in LNURL-pay callback response for {address}"
        )

    # --- 5. verify invoice amount ---
    try:
        decoded = LNNode.decode_payreq(invoice)
        invoice_sats = int(decoded.num_satoshis)
    except Exception as e:
        raise ValueError(f"Failed to decode invoice from {address}: {e}")

    if invoice_sats != num_satoshis:
        raise ValueError(
            f"Invoice amount mismatch for {address}: "
            f"expected {num_satoshis} sats, got {invoice_sats} sats"
        )

    return invoice


market_cache = {}


@ring.dict(market_cache, expire=30)  # keeps in cache for 30 seconds
def get_exchange_rates(currencies):
    """
    Params: list of currency codes.
    Checks for exchange rates in several public APIs.
    Returns the median price list.
    """

    session = get_session()

    APIS = config("MARKET_PRICE_APIS", cast=lambda v: [s.strip() for s in v.split(",")])

    api_rates = []
    for api_url in APIS:
        try:  # If one API is unavailable pass
            if "blockchain.info" in api_url:
                blockchain_prices = session.get(api_url).json()
                blockchain_rates = []
                for currency in currencies:
                    # Do not include ARS from Blockchain.info . This pricing is estimated wrongly.
                    if currency == "ARS":
                        blockchain_rates.append(np.nan)
                    else:
                        try:  # If a currency is missing place a None
                            blockchain_rates.append(
                                float(blockchain_prices[currency]["last"])
                            )
                        except Exception:
                            blockchain_rates.append(np.nan)
                api_rates.append(blockchain_rates)

            elif "yadio.io" in api_url:
                yadio_prices = session.get(api_url).json()
                yadio_rates = []
                for currency in currencies:
                    try:
                        yadio_rates.append(float(yadio_prices["BTC"][currency]))
                    except Exception:
                        yadio_rates.append(np.nan)
                api_rates.append(yadio_rates)

            # Tor proxied requests to bitpay.com will fail. Skip if USE_TOR is enabled.
            elif "bitpay.com" in api_url and not USE_TOR:
                headers = {
                    "X-Accept-Version": "2.0.0",
                    "Content-type": "application/json",
                }
                bitpay_prices = session.get(api_url, headers=headers).json()
                bitpay_prices = {
                    item["code"]: item["rate"] for item in bitpay_prices["data"]
                }
                bitpay_rates = []
                for currency in currencies:
                    try:
                        bitpay_rates.append(float(bitpay_prices[currency]))
                    except Exception:
                        bitpay_rates.append(np.nan)
                api_rates.append(bitpay_rates)

            # Tor proxied requests to criptoya.com will fail. Skip if USE_TOR is enabled.
            elif "criptoya.com" in api_url and not USE_TOR:
                criptoya_supported_currencies = [
                    "ARS",
                    "COP",
                    "MXN",
                    "BRL",
                    "PEN",
                    "CLP",
                    "USD",
                    "VES",
                ]
                criptoya_rates = []
                for currency in currencies:
                    if currency in criptoya_supported_currencies:
                        criptoya_exchanges = session.get(f"{api_url}/{currency}").json()
                        exchange_medians = [
                            np.median([exchange["ask"], exchange["bid"]])
                            for exchange in criptoya_exchanges.values()
                            if exchange["ask"] > 0 and exchange["bid"] > 0
                        ]
                        criptoya_rates.append(round(np.median(exchange_medians), 2))
                    else:
                        criptoya_rates.append(np.nan)
                api_rates.append(criptoya_rates)

        except Exception as e:
            print(f"Could not fetch BTC prices from {api_url}: {str(e)}")
            pass

    if len(api_rates) == 0:
        return None  # Wops there is not API available!

    exchange_rates = np.array(api_rates)
    median_rates = np.nanmedian(exchange_rates, axis=0)

    return median_rates.tolist()


lnd_version_cache = {}


@ring.dict(lnd_version_cache, expire=3600)
def get_lnd_version():
    if LNVENDOR == "LND":
        try:
            from api.lightning.lnd import LNDNode

            return LNDNode.get_version()
        except Exception:
            return "Not installed"
    else:
        return "Not installed"


cln_version_cache = {}


@ring.dict(cln_version_cache, expire=3600)
def get_cln_version():
    if LNVENDOR == "CLN":
        try:
            from api.lightning.cln import CLNNode

            return CLNNode.get_version()
        except Exception:
            return "Not installed"
    else:
        return "Not installed"


robosats_commit_cache = {}


@ring.dict(robosats_commit_cache, expire=99999)
def get_robosats_commit():
    # .git folder is included in .dockerignore. The build workflow will drop the commit_sha file in root
    with open("commit_sha") as f:
        commit_hash = f.read()

    return commit_hash


def weighted_median(values, sample_weight=None, quantiles=0.5, values_sorted=False):
    """Very close to numpy.percentile, but it supports weights.
    NOTE: quantiles should be in [0, 1]!
    :param values: numpy.array with data
    :param quantiles: array-like with many quantiles needed. For weighted median 0.5
    :param sample_weight: array-like of the same length as `array`
    :param values_sorted: bool, if True, then will avoid sorting of
        initial array assuming array is already sorted
    :return: numpy.array with computed quantiles.
    """
    values = np.array(values)
    quantiles = np.array(quantiles)
    if sample_weight is None:
        sample_weight = np.ones(len(values))
    sample_weight = np.array(sample_weight)
    assert np.all(quantiles >= 0) and np.all(quantiles <= 1), (
        "quantiles should be in [0, 1]"
    )

    if not values_sorted:
        sorter = np.argsort(values)
        values = values[sorter]
        sample_weight = sample_weight[sorter]

    weighted_quantiles = np.cumsum(sample_weight) - 0.5 * sample_weight
    weighted_quantiles -= weighted_quantiles[0]
    weighted_quantiles /= weighted_quantiles[-1]

    return np.interp(quantiles, weighted_quantiles, values)


def compute_avg_premium(queryset):
    premiums = []
    volumes = []

    # We exclude BTC, as LN <-> BTC swap premiums should not be  mixed with FIAT.

    for tick in queryset.exclude(currency=1000):
        premiums.append(float(tick.premium))
        volumes.append(float(tick.volume))

    total_volume = sum(volumes)

    # weighted_median_premium is the weighted median of the premiums by volume
    if len(premiums) > 0 and len(volumes) > 0:
        weighted_median_premium = weighted_median(
            values=premiums, sample_weight=volumes, quantiles=0.5, values_sorted=False
        )
    else:
        weighted_median_premium = 0.0
    return weighted_median_premium, total_volume


_ARMOR_BODY_LINE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


def _is_well_formed_pgp_key(key_text: str) -> bool:
    lines = key_text.strip().splitlines()
    if len(lines) < 4:
        return False
    if not lines[0].startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----"):
        return False
    if not lines[-1].startswith("-----END PGP PUBLIC KEY BLOCK-----"):
        return False
    try:
        blank_idx = next(
            i for i, line in enumerate(lines[1:-1], 1) if line.strip() == ""
        )
    except StopIteration:
        return False
    for line in lines[blank_idx + 1 : -1]:
        if line.startswith("="):
            continue
        if not _ARMOR_BODY_LINE.match(line):
            return False
    return True


def validate_pgp_keys(pub_key, enc_priv_key):
    """Validates PGP valid keys. Formats them in a way understandable by the frontend"""

    # Standardize format with linux linebreaks '\n'. Windows users submitting their own keys have '\r\n' breaking communication.
    enc_priv_key = enc_priv_key.replace("\r\n", "\n").replace("\\", "\n")
    pub_key = pub_key.replace("\r\n", "\n").replace("\\", "\n")

    if not _is_well_formed_pgp_key(pub_key):
        return (
            False,
            new_error(
                1034,
                {
                    "import_pub_result_stderr": "Invalid PGP key format",
                    "import_pub_result_returncode": "",
                    "import_pub_result_summary": "",
                    "import_pub_result_results": str([]),
                    "import_pub_result_imported": "0",
                },
            ),
            None,
            None,
        )

    if Robot.objects.filter(public_key=pub_key).exists():
        return (
            False,
            new_error(1055),
            None,
            None,
        )

    gpg = gnupg.GPG(gnupghome=config("GNUPG_DIR", default=None))

    # Try to import the public key
    import_pub_result = gpg.import_keys(pub_key.encode("utf-8"))
    if not import_pub_result.imported == 1:
        # If a robot is deleted and it is rebuilt with the same pubKey, the key will not be imported again
        # so we assert that the import error is "Not actually changed"
        if (
            import_pub_result.results
            and "Not actually changed" not in import_pub_result.results[0]["text"]
        ):
            return (
                False,
                new_error(
                    1034,
                    {
                        "import_pub_result_stderr": str(import_pub_result.stderr),
                        "import_pub_result_returncode": str(
                            import_pub_result.returncode
                        ),
                        "import_pub_result_summary": str(import_pub_result.summary),
                        "import_pub_result_results": str(import_pub_result.results),
                        "import_pub_result_imported": str(import_pub_result.imported),
                    },
                ),
                None,
                None,
            )
    # Check key creation timestamp
    if import_pub_result.fingerprints:
        keys = gpg.list_keys(keys=import_pub_result.fingerprints[0])
        if keys:
            key_creation = datetime.fromtimestamp(
                int(keys[0]["date"]), tz=datetime_timezone.utc
            )
            if key_creation > timezone.now() - timedelta(hours=12):
                return (
                    False,
                    new_error(1056, {"key_creation_date": key_creation.isoformat()}),
                    None,
                    None,
                )

    # Exports the public key again for uniform formatting.
    if import_pub_result.fingerprints:
        pub_key = gpg.export_keys(import_pub_result.fingerprints[0])

    # Try to import the encrypted private key (without passphrase)
    import_priv_result = gpg.import_keys(enc_priv_key.encode("utf-8"))
    if not import_priv_result.sec_imported == 1:
        if (
            import_priv_result.results
            and "Not actually changed" not in import_priv_result.results[0]["text"]
        ):
            return (
                False,
                new_error(
                    1034,
                    {
                        "import_priv_result_stderr": str(import_priv_result.stderr),
                        "import_priv_result_returncode": str(
                            import_priv_result.returncode
                        ),
                        "import_priv_result_summary": str(import_priv_result.summary),
                        "import_priv_result_results": str(import_priv_result.results),
                        "import_priv_result_imported": str(import_priv_result.imported),
                    },
                ),
                None,
                None,
            )

    return True, None, pub_key, enc_priv_key


def verify_signed_message(pub_key, signed_message):
    """
    Verifies a signed cleartext PGP message. Returns whether the signature
    is valid (was made by the given pub_key) and the content of the message.
    """
    gpg = gnupg.GPG(gnupghome=config("GNUPG_DIR", default=None))

    # import the public key
    import_result = gpg.import_keys(pub_key)

    # verify the signed message
    verified = gpg.verify(signed_message.encode("utf-8"))

    if verified.valid and verified.fingerprint == import_result.fingerprints[0]:
        header = "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
        footer = "-----BEGIN PGP SIGNATURE-----"
        cleartext_message = signed_message.split(header)[1].split(footer)[0]
        cleartext_message = cleartext_message.replace("\r\n", "\n")
        cleartext_message = "\n".join(
            line[2:] if line.startswith("- ") else line
            for line in cleartext_message.split("\n")
        ).strip()

        return True, cleartext_message
    else:
        return False, None


REQUIRE_SIGNED_ACTIONS = config("REQUIRE_SIGNED_ACTIONS", cast=bool, default=True)
ACTION_SIGNATURE_WINDOW = 300


def robot_recovery_url():
    """
    The coordinator's own address, for telling a user where they can recover
    their robot with a client that is able to sign. HOST_NAME holds a bare
    hostname, so the scheme is added here as it is for every other link the
    API builds.
    """
    return f"http://{config('HOST_NAME')}"


# Users already noted while enforcement is off, so the missing-signature signal
# costs one log line per user per process instead of one per request.
SHADOW_MODE_WARNED = set()


def warn_shadow_mode_unsigned(user, context):
    """
    Notes an unsigned action while REQUIRE_SIGNED_ACTIONS is off. Shadow mode is
    how a coordinator sizes its old-client population before turning enforcement
    on. Without a log line the only feedback is a meter nobody reads, and the
    flag gets flipped blind.
    """
    if user.pk in SHADOW_MODE_WARNED:
        return

    SHADOW_MODE_WARNED.add(user.pk)
    logger.warning(
        "Unsigned '%s' from user %s with REQUIRE_SIGNED_ACTIONS off "
        "(client too old to sign?)",
        context,
        user.pk,
    )


def validate_action_signature(user, expected_content, signature):
    """
    Validates the detached signature of an order action. The signature must be
    a valid cleartext PGP signature made with the robot's private key and its
    content must equal `expected_content`. The Robot row is always fetched
    fresh from the database.
    """
    if not REQUIRE_SIGNED_ACTIONS:
        if not signature:
            warn_shadow_mode_unsigned(user, "order action")
        return True, None

    if not signature:
        # A missing signature is a different problem from a bad one. A client
        # too old to sign sends none at all, and only that user can fix it, so
        # the answer has to be an instruction rather than a description. It
        # also keeps 1048 meaning exactly one thing: a signature that failed to
        # verify.
        return False, new_error(1059, {"recover_url": robot_recovery_url()})

    public_key = Robot.objects.get(user=user).public_key
    valid, content = verify_signed_message(public_key, signature)
    if not valid or content != expected_content:
        return False, new_error(1048)

    return True, None


def validate_signed_action_timestamp(user, action, signature):
    """
    Validates the detached signature of an action outside an order context.
    The signed content must be '{action}:{short_alias}:{unix_ts}' where
    short_alias is this coordinator's federation alias, and the embedded
    timestamp must be within ACTION_SIGNATURE_WINDOW seconds of server time.
    The coordinator binding keeps a signature captured at one coordinator from
    being replayed at another. The Robot row is always fetched fresh from the
    database.
    """
    if not REQUIRE_SIGNED_ACTIONS:
        if not signature:
            warn_shadow_mode_unsigned(user, action)
        return True, None

    if not signature:
        # Same split as in validate_action_signature: no signature at all is an
        # outdated client, not a malformed action.
        return False, new_error(1059, {"recover_url": robot_recovery_url()})

    public_key = Robot.objects.get(user=user).public_key
    valid, content = verify_signed_message(public_key, signature)
    if not valid:
        return False, new_error(1048)

    prefix = f"{action}:"
    if not content.startswith(prefix):
        return False, new_error(1048)

    try:
        signed_alias, signed_ts = content[len(prefix) :].split(":", 1)
        signed_at = int(signed_ts)
    except (TypeError, ValueError):
        return False, new_error(1048)

    short_alias = get_federation_short_alias()
    if signed_alias != short_alias:
        return False, new_error(
            1061,
            {"signed_for_alias": signed_alias, "coordinator_alias": short_alias},
        )

    now = datetime.now(datetime_timezone.utc).timestamp()
    if abs(now - signed_at) > ACTION_SIGNATURE_WINDOW:
        # A valid signature outside the window is a skewed device clock, not a
        # malformed action. It needs its own code so the two stay tellable apart
        # and the user is told to look at their clock.
        return False, new_error(1060)

    return True, None


def base91_to_hex(base91_str: str) -> str:
    bytes_data = decode(base91_str)
    return bytes_data.hex()


def hex_to_base91(hex_str: str) -> str:
    hex_bytes = bytes.fromhex(hex_str)
    base91_str = encode(hex_bytes)
    return base91_str


def is_valid_token(token: str) -> bool:
    num_chars = len(token)

    if not 38 < num_chars < 41:
        return False

    charset = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789!#$%&()*+,./:;<=>?@[]^_`{|}~"'
    return all(c in charset for c in token)


def location_country(lon: float, lat: float) -> str:
    """
    Returns the country code of a lon/lat location
    """

    from shapely.geometry import shape, Point
    from shapely.prepared import prep

    # Load the GeoJSON data from a local file
    with open("frontend/static/assets/geo/countries-coastline-10km.geo.json") as f:
        countries_geojeson = json.load(f)

    # Prepare the countries for reverse geocoding
    countries = {}
    for feature in countries_geojeson["features"]:
        geom = feature["geometry"]
        country_code = feature["properties"]["A3"]
        countries[country_code] = prep(shape(geom))

    point = Point(lon, lat)
    for country_code, geom in countries.items():
        if geom.contains(point):
            return country_code

    return "unknown"


def render_order_logs(raw):
    """
    Renders Order.logs (a JSON-encoded string) as a safe HTML table.

    Safety: every field is html.escape()'d before any formatting is applied.
    The two formatting rules (**bold** and Object(ID,NAME)) operate on
    already-escaped text, so user data can never inject HTML.
    """
    # Decode JSON. Old rows contain HTML (not JSON), so this will fail
    # gracefully and we show "No logs were recorded".
    try:
        entries = json.loads(raw) if raw else []
    except (json.JSONDecodeError, TypeError):
        entries = []

    if not entries:
        return "<b>No logs were recorded</b>"

    objects = ["LNPayment", "Robot", "Order", "OnchainPayment", "MarketTick"]
    rows = []

    for entry in entries:
        timestamp = html_lib.escape(str(entry.get("timestamp", "")))
        level = html_lib.escape(str(entry.get("level", "")))
        event = html_lib.escape(str(entry.get("event", "")))

        # **bold** -> <b>bold</b>
        event = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", event, flags=re.DOTALL)

        # *italic* -> <i>italic</i>
        event = re.sub(r"\*(.+?)\*", r"<i>\1</i>", event, flags=re.DOTALL)

        # Object(ID,NAME) -> hyperlink
        for obj in objects:
            event = re.sub(
                rf"{obj}\(([0-9a-fA-F\-]+),\s*([^)]+)\)",
                rf'<b><a href="/coordinator/api/{obj.lower()}/\1">\2</a></b>',
                event,
                flags=re.DOTALL,
            )

        rows.append(f"<tr><td>{timestamp}</td><td>{level}</td><td>{event}</td></tr>")

    header = (
        "<thead><tr><b><th>Timestamp</th><th>Level</th><th>Event</th></b></tr></thead>"
    )
    return f'<table style="width:100%">{header}{"".join(rows)}</table>'
