import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import timedelta
from unittest.mock import MagicMock, Mock, mock_open, patch

import numpy as np
import requests
from decouple import config
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from api.models import Robot
from api.mempool import _fetch_mempool_fees
from api import utils as api_utils
from api.utils import (
    BITCOIND_RPC_TIMEOUT,
    base91_to_hex,
    bitcoind_rpc,
    get_cln_version,
    get_exchange_rates,
    get_federation_short_alias,
    get_lnd_version,
    get_minning_fee,
    get_robosats_commit,
    get_session,
    hex_to_base91,
    is_valid_token,
    render_order_logs,
    mining_fee,
    robosats_commit_cache,
    validate_action_signature,
    validate_onchain_address,
    validate_pgp_keys,
    validate_signed_action_timestamp,
    verify_signed_message,
    weighted_median,
)


def _read_robot_key(name: str) -> str:
    with open(f"tests/robots/1/{name}") as file:
        return file.read()


def _gen_test_key(homedir: str, creation_date: str | None = None):
    lines = [
        "Key-Type: RSA",
        "Key-Length: 4096",
        "Subkey-Type: RSA",
        "Subkey-Length: 4096",
        "Name-Real: Test Robot",
        "Name-Email: test@test.com",
        "Expire-Date: 0",
    ]
    if creation_date is not None:
        lines.append(f"Creation-Date: {creation_date}")
    lines.extend(["%no-protection", "%commit"])
    batch = "\n".join(lines) + "\n"
    subprocess.run(
        ["gpg", "--batch", "--homedir", homedir, "--gen-key"],
        input=batch,
        text=True,
        capture_output=True,
        check=True,
    )
    result = subprocess.run(
        ["gpg", "--homedir", homedir, "--list-keys", "--with-colons"],
        capture_output=True,
        text=True,
        check=True,
    )
    fingerprint = [
        line for line in result.stdout.splitlines() if line.startswith("fpr:")
    ][0].split(":")[9]
    pub = subprocess.run(
        ["gpg", "--homedir", homedir, "--armor", "--export", fingerprint],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    priv = subprocess.run(
        ["gpg", "--homedir", homedir, "--armor", "--export-secret-keys", fingerprint],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return pub, priv


class TestUtils(TestCase):
    @patch("api.utils.config")
    @patch("api.utils.requests.session")
    def test_get_session(self, mock_session, mock_config):
        mock_config.return_value = True
        session = get_session()
        self.assertEqual(session, mock_session.return_value)

    @patch("api.utils.config")
    @patch("api.utils.requests.post")
    def test_bitcoind_rpc(self, mock_post, mock_config):
        mock_config.side_effect = ["url", "user", "password"]
        mock_post.return_value.json.return_value = {"result": "response"}
        response = bitcoind_rpc("method", ["params"])
        self.assertEqual(response, "response")

    @patch("api.utils.config")
    @patch("api.utils.requests.post")
    def test_bitcoind_rpc_sets_request_timeout(self, mock_post, mock_config):
        mock_config.side_effect = ["url", "user", "password"]
        mock_post.return_value.json.return_value = {"result": "response"}
        bitcoind_rpc("method", ["params"])
        self.assertEqual(mock_post.call_args.kwargs["timeout"], BITCOIND_RPC_TIMEOUT)

    @patch("api.utils.bitcoind_rpc")
    def test_validate_onchain_address(self, mock_bitcoind_rpc):
        mock_bitcoind_rpc.return_value = {"isvalid": True}
        result, error = validate_onchain_address("address")
        self.assertTrue(result)
        self.assertIsNone(error)

    @patch("api.utils.bitcoind_rpc")
    def test_validate_onchain_address_when_bitcoind_times_out(self, mock_bitcoind_rpc):
        mock_bitcoind_rpc.side_effect = requests.exceptions.Timeout()
        result, error = validate_onchain_address("address")
        self.assertFalse(result)
        self.assertEqual(
            error,
            {"bad_address": "Unable to validate address, check bitcoind backend"},
        )

    @patch("api.utils.config")
    @patch("api.utils.get_session")
    def test_get_exchange_rates(self, mock_get_session, mock_config):
        # Mock the config function to return the list of API URLs
        mock_config.return_value = [
            "https://api.yadio.io/exrates/BTC",
            "https://blockchain.info/ticker",
        ]

        # Mock the get_session function to return a mock session object
        mock_session = mock_get_session.return_value

        # Mock the get method of the session object to return a mock response
        mock_response_blockchain = Mock()
        mock_response_yadio = Mock()
        mock_session.get.side_effect = [mock_response_yadio, mock_response_blockchain]

        # Mock the json method of the response object to return a dictionary of exchange rates
        mock_response_blockchain.json.return_value = {
            "USD": {
                "15m": 10001,
                "last": 10001,
                "buy": 10001,
                "sell": 10001,
                "symbol": "USD",
            }
        }
        mock_response_yadio.json.return_value = {"BTC": {"USD": 10000}}

        # Call the get_exchange_rates function with a list of currencies
        currencies = ["USD"]
        rates = get_exchange_rates(currencies)

        # Assert that the function returns a list of exchange rates
        self.assertIsInstance(rates, list)
        self.assertEqual(len(rates), len(currencies))
        self.assertEqual(
            rates[0], np.median([10000, 10001])
        )  # Check if the median is correctly calculated

        # Assert that the get method of the session object was called with the correct arguments
        mock_session.get.assert_any_call("https://blockchain.info/ticker")
        mock_session.get.assert_any_call("https://api.yadio.io/exrates/BTC")

        # Assert that the json method of the response object was called
        mock_response_blockchain.json.assert_called_once()
        mock_response_yadio.json.assert_called_once()

    @patch("api.mempool.MEMPOOL_API_URL", "http://mempool.onion")
    @patch("api.mempool.get_session")
    def test_fetch_mempool_fees(self, mock_get_session):
        mock_response = Mock()
        mock_response.json.return_value = {"fastestFee": 55, "economyFee": 12}
        mock_session = mock_get_session.return_value
        mock_session.get.return_value = mock_response

        data = _fetch_mempool_fees()

        self.assertEqual(data, {"fastestFee": 55, "economyFee": 12})
        mock_session.get.assert_called_once_with(
            "http://mempool.onion/api/v1/fees/recommended",
            timeout=(10.0, 10.0),
        )
        mock_response.raise_for_status.assert_called_once()

    @patch("api.utils._mempool_fees_with_hard_timeout")
    def test_get_minning_fee_success(self, mock_hard_timeout):
        mining_fee.clear()
        mock_hard_timeout.return_value = {"fastestFee": 55, "economyFee": 12}

        self.assertEqual(get_minning_fee("suggested", 1000), 55)
        self.assertEqual(get_minning_fee("minimum", 1000), 12)

    @patch("api.lightning.node.LNNode.estimate_fee")
    @patch("api.utils._mempool_fees_with_hard_timeout")
    def test_get_minning_fee_falls_back_on_timeout(
        self, mock_hard_timeout, mock_estimate_fee
    ):
        mining_fee.clear()
        mock_hard_timeout.side_effect = TimeoutError("timed out")
        mock_estimate_fee.return_value = {"mining_fee_rate": 7}

        value = get_minning_fee("suggested", 1000)

        self.assertEqual(value, 7)
        mock_estimate_fee.assert_called_once()

    if config("LNVENDOR", cast=str) == "LND":

        def test_get_lnd_version(self):
            version = get_lnd_version()
            self.assertTrue(isinstance(version, str))

    elif config("LNVENDOR", cast=str) == "CLN":

        def test_get_cln_version(self):
            version = get_cln_version()
            self.assertTrue(isinstance(version, str))

    @patch(
        "builtins.open", new_callable=mock_open, read_data="00000000000000000000 dev"
    )
    def test_get_robosats_commit(self, mock_file):
        # ring.dict caches results in-process; clear the cache so the function
        # body actually runs and our builtins.open mock is exercised.
        robosats_commit_cache.clear()

        # Call the get_robosats_commit function
        commit_hash = get_robosats_commit()

        # Assert that the function returns a string
        self.assertIsInstance(commit_hash, str)

        # Assert that the open function was called with the correct arguments
        mock_file.assert_called_once_with("commit_sha")

        # Assert that the read method of the file object was called
        mock_file().read.assert_called_once()

    def test_weighted_median(self):
        values = [1, 2, 3, 4, 5]
        weights = [1, 1, 1, 1, 1]
        median = weighted_median(values, sample_weight=weights)
        self.assertEqual(median, 3)

    def test_validate_pgp_keys(self):
        # Example test client generated GPG keys
        client_pub_key = r"-----BEGIN PGP PUBLIC KEY BLOCK-----\\mDMEZVO9bxYJKwYBBAHaRw8BAQdAVyePBQK63FB2r5ZpIqO998WaqZjmro+LFNH+\sw2raQC0TFJvYm9TYXRzIElEIGVkN2QzYjJiMmU1ODlhYjI2NzIwNjA1ZTc0MTRh\YjRmYmNhMjFjYjRiMzFlNWI0ZTYyYTZmYTUxYzI0YTllYWKIjAQQFgoAPgWCZVO9\bwQLCQcICZAuNFtLSY2XJAMVCAoEFgACAQIZAQKbAwIeARYhBDIhViOFpzWovPuw\vC40W0tJjZckAACTeAEA+AdXmA8p6I+FFqXaFVRh5JRa5ZoO4xhGb+QY00kgZisB\AJee8XdW6FHBj2J3b4M9AYqufdpvuj+lLmaVAshN9U4MuDgEZVO9bxIKKwYBBAGX\VQEFAQEHQORkbvSesg9oJeCRKigTNdQ5tkgmVGXfdz/+vwBIl3E3AwEIB4h4BBgW\CAAqBYJlU71vCZAuNFtLSY2XJAKbDBYhBDIhViOFpzWovPuwvC40W0tJjZckAABZ\1AD/RIJM/WNb28pYqtq4XmeOaqLCrbQs2ua8mXpGBZSl8E0BALWSlbHICYTNy9L6\KV0a5pXbxcXpzejcjpJmVwzuWz8P\=32+r\-----END PGP PUBLIC KEY BLOCK-----"
        client_enc_priv_key = r"-----BEGIN PGP PRIVATE KEY BLOCK-----\\xYYEZVO9bxYJKwYBBAHaRw8BAQdAVyePBQK63FB2r5ZpIqO998WaqZjmro+L\FNH+sw2raQD+CQMIHkZZZnDa6d/gHioGTKf6JevirkCBWwz8tFLGFs5DFwjD\tI4ew9CJd09AUxfMq2WvTilhMNrdw2nmqtmAoaIyIo43azVT1VQoxSDnWxFv\Tc1MUm9ib1NhdHMgSUQgZWQ3ZDNiMmIyZTU4OWFiMjY3MjA2MDVlNzQxNGFi\NGZiY2EyMWNiNGIzMWU1YjRlNjJhNmZhNTFjMjRhOWVhYsKMBBAWCgA+BYJl\U71vBAsJBwgJkC40W0tJjZckAxUICgQWAAIBAhkBApsDAh4BFiEEMiFWI4Wn\Nai8+7C8LjRbS0mNlyQAAJN4AQD4B1eYDynoj4UWpdoVVGHklFrlmg7jGEZv\5BjTSSBmKwEAl57xd1boUcGPYndvgz0Biq592m+6P6UuZpUCyE31TgzHiwRl\U71vEgorBgEEAZdVAQUBAQdA5GRu9J6yD2gl4JEqKBM11Dm2SCZUZd93P/6/\AEiXcTcDAQgH/gkDCGSRul0JyboW4JZSQVlHNVlx2mrfE1gRTh2R5hJWU9Kg\aw2gET8OwWDYU4F8wKTo/s7BGn+HN4jrZeLw1k/etKUKLzuPC06KUXhj3rMF\Ti3CeAQYFggAKgWCZVO9bwmQLjRbS0mNlyQCmwwWIQQyIVYjhac1qLz7sLwu\NFtLSY2XJAAAWdQA/0SCTP1jW9vKWKrauF5njmqiwq20LNrmvJl6RgWUpfBN\AQC1kpWxyAmEzcvS+ildGuaV28XF6c3o3I6SZlcM7ls/Dw==\=YAfZ\-----END PGP PRIVATE KEY BLOCK-----"

        # Example valid formatted GPG keys
        with open("tests/robots/1/pub_key", "r") as file:
            # Read the contents of the file
            pub_key = file.read()
        with open("tests/robots/1/enc_priv_key", "r") as file:
            # Read the contents of the file
            enc_priv_key = file.read()

        # Test for success
        is_valid, error, returned_pub_key, returned_enc_priv_key = validate_pgp_keys(
            client_pub_key, client_enc_priv_key
        )
        self.assertTrue(is_valid)
        self.assertIsNone(error)
        self.assertEqual(returned_pub_key, pub_key)
        self.assertEqual(returned_enc_priv_key, enc_priv_key)

        # Test for failure
        is_valid, error, returned_pub_key, returned_enc_priv_key = validate_pgp_keys(
            client_pub_key[:50], client_enc_priv_key + "invalid"
        )
        self.assertFalse(is_valid)
        self.assertIsNotNone(error)
        self.assertIsNone(returned_pub_key)
        self.assertIsNone(returned_enc_priv_key)

    def test_pgp_key_13h_ago_passes(self):
        ts = (timezone.now() - timedelta(hours=13)).strftime("%Y%m%dT%H%M%S")
        tmp = tempfile.mkdtemp()
        try:
            pub_key, enc_priv_key = _gen_test_key(tmp, creation_date=ts)
            is_valid, error, _, _ = validate_pgp_keys(pub_key, enc_priv_key)
            self.assertTrue(is_valid)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pgp_key_11h_ago_fails(self):
        ts = (timezone.now() - timedelta(hours=11)).strftime("%Y%m%dT%H%M%S")
        tmp = tempfile.mkdtemp()
        try:
            pub_key, enc_priv_key = _gen_test_key(tmp, creation_date=ts)
            is_valid, error, _, _ = validate_pgp_keys(pub_key, enc_priv_key)
            self.assertFalse(is_valid)
            self.assertEqual(error["error_code"], 1056)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pgp_key_now_fails(self):
        tmp = tempfile.mkdtemp()
        try:
            pub_key, enc_priv_key = _gen_test_key(tmp)
            is_valid, error, _, _ = validate_pgp_keys(pub_key, enc_priv_key)
            self.assertFalse(is_valid)
            self.assertEqual(error["error_code"], 1056)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @patch("api.utils.gnupg.GPG")
    def test_pgp_rejects_malformed_format(self, mock_gpg):
        enc_priv_key = _read_robot_key("enc_priv_key")
        malformed_keys = [
            "",
            "-----BEGIN PGP PUBLIC KEY BLOCK-----",
            "a\nb\nc",
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nAAAA\n=xxxx\n-----END PGP PRIVATE KEY BLOCK-----",
            "-----BEGIN PGP PUBLIC KEY BLOCK-----\nAAAA\n=xxxx\n-----END PGP PUBLIC KEY BLOCK-----",
            "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nnot!base64==\n=xxxx\n-----END PGP PUBLIC KEY BLOCK-----",
        ]

        for key in malformed_keys:
            with self.subTest(key=key):
                (
                    is_valid,
                    error,
                    returned_pub_key,
                    returned_enc_priv_key,
                ) = validate_pgp_keys(key, enc_priv_key)
                self.assertFalse(is_valid)
                self.assertEqual(error["error_code"], 1034)
                self.assertIsNone(returned_pub_key)
                self.assertIsNone(returned_enc_priv_key)

        mock_gpg.assert_not_called()

    def test_pgp_duplicate_key_rejected(self):
        pub_key = _read_robot_key("pub_key")
        enc_priv_key = _read_robot_key("enc_priv_key")

        user = User.objects.create_user(username="duplicate-robot")
        user.robot.public_key = pub_key
        user.robot.save(update_fields=["public_key"])
        self.assertTrue(Robot.objects.filter(public_key=pub_key).exists())

        is_valid, error, returned_pub_key, returned_enc_priv_key = validate_pgp_keys(
            pub_key, enc_priv_key
        )

        self.assertFalse(is_valid)
        self.assertEqual(error["error_code"], 1055)
        self.assertIsNone(returned_pub_key)
        self.assertIsNone(returned_enc_priv_key)

    def _import_result(
        self, imported=1, results=None, fingerprints=None, sec_imported=1
    ):
        result = MagicMock()
        result.imported = imported
        result.results = results if results is not None else []
        result.fingerprints = fingerprints if fingerprints is not None else []
        result.sec_imported = sec_imported
        result.stderr = ""
        result.returncode = 0
        result.summary = ""
        return result

    @patch("api.utils.gnupg.GPG")
    def test_pgp_pub_empty_results_no_crash(self, mock_gpg):
        pub_key = _read_robot_key("pub_key")
        enc_priv_key = _read_robot_key("enc_priv_key")
        fingerprint = "A" * 40

        gpg = mock_gpg.return_value
        gpg.import_keys.side_effect = [
            self._import_result(imported=0, results=[], fingerprints=[fingerprint]),
            self._import_result(sec_imported=1, fingerprints=[fingerprint]),
        ]
        gpg.list_keys.return_value = [{"date": "0"}]

        is_valid, error, returned_pub_key, _ = validate_pgp_keys(pub_key, enc_priv_key)

        self.assertTrue(is_valid)
        self.assertIsNone(error)
        self.assertEqual(returned_pub_key, gpg.export_keys.return_value)

    @patch("api.utils.gnupg.GPG")
    def test_pgp_pub_empty_fingerprints_no_crash(self, mock_gpg):
        pub_key = _read_robot_key("pub_key")
        enc_priv_key = _read_robot_key("enc_priv_key")

        gpg = mock_gpg.return_value
        gpg.import_keys.side_effect = [
            self._import_result(imported=1, results=[], fingerprints=[]),
            self._import_result(sec_imported=1, fingerprints=["A" * 40]),
        ]

        is_valid, error, _, _ = validate_pgp_keys(pub_key, enc_priv_key)

        self.assertTrue(is_valid)
        self.assertIsNone(error)
        gpg.list_keys.assert_not_called()
        gpg.export_keys.assert_not_called()

    @patch("api.utils.gnupg.GPG")
    def test_pgp_priv_empty_results_no_crash(self, mock_gpg):
        pub_key = _read_robot_key("pub_key")
        enc_priv_key = _read_robot_key("enc_priv_key")

        gpg = mock_gpg.return_value
        gpg.import_keys.side_effect = [
            self._import_result(imported=1, fingerprints=["A" * 40]),
            self._import_result(sec_imported=0, results=[]),
        ]
        gpg.list_keys.return_value = [{"date": "0"}]

        is_valid, error, returned_pub_key, returned_enc_priv_key = validate_pgp_keys(
            pub_key, enc_priv_key
        )

        self.assertTrue(is_valid)
        self.assertIsNone(error)
        self.assertEqual(returned_pub_key, gpg.export_keys.return_value)
        self.assertEqual(returned_enc_priv_key, enc_priv_key)

    def test_verify_signed_message(self):
        # Call the verify_signed_message function with a mock public key and a mock signed message
        with open("tests/robots/1/pub_key", "r") as file:
            # Read the contents of the file
            pub_key = file.read()
        with open("tests/robots/1/signed_message", "r") as file:
            # Read the contents of the file
            signed_message = file.read()

        valid, message = verify_signed_message(pub_key, signed_message)

        # Assert that the function returns True and a string
        self.assertTrue(valid)
        self.assertIsInstance(message, str)

        unsigned_message = "This message is unsigned cleartext"
        valid, message = verify_signed_message(pub_key, unsigned_message)

        # Assert that the function returns False and None tuple of a boolean and a string
        self.assertFalse(valid)
        self.assertIsNone(message)

    def test_verify_signed_message_undoes_dash_escaping(self):
        """
        Fixture generated with the frontend's own openpgp.js build: a dispute
        statement JSON with attached chat logs whose cleartext contains lines
        starting with '-'. The expected-cleartext fixture holds the pre-signing
        text for byte-exact comparison after unescaping.
        """
        with open("tests/robots/1/chat_logs_pub_key", "r") as file:
            pub_key = file.read()
        with open("tests/robots/1/signed_message_chat_logs", "r") as file:
            signed_message = file.read()
        with open("tests/robots/1/signed_message_chat_logs_cleartext", "r") as file:
            expected_cleartext = file.read()

        valid, extracted = verify_signed_message(pub_key, signed_message)

        self.assertTrue(valid)
        self.assertEqual(extracted, expected_cleartext.strip())
        self.assertEqual(extracted.splitlines()[0], "- attached chat log item")
        self.assertIn("-- end of log", extracted)
        json_lines = "\n".join(extracted.splitlines()[1:-1])
        parsed = json.loads(json_lines)
        self.assertTrue(
            parsed["messages"][0]["encryptedMessage"].startswith(
                "-----BEGIN PGP MESSAGE-----"
            )
        )

    def test_verify_signed_message_unicode_chat_logs(self):
        """
        Fixture generated with the frontend's own openpgp.js build and stored
        LF-normalized like every other fixture (the mixed-line-ending
        pre-commit hook rewrites CRLF files). The test synthesizes the CRLF
        armor body openpgp.js emits on the wire (CRLF line joins, LF before
        the signature block) at runtime, so the CRLF normalization inside
        verify_signed_message is exercised on every run without committing a
        line-ending-sensitive file. Also guards the UTF-8 byte handoff to
        gpg — python-gnupg 0.5.7 re-encodes str inputs with its latin-1
        default, which made every non-ASCII statement fail verification with
        error 1048.
        """
        with open("tests/robots/1/pub_key", "r", encoding="utf-8") as file:
            pub_key = file.read()
        with open(
            "tests/robots/1/signed_message_unicode_chat_logs", "r", encoding="utf-8"
        ) as file:
            signed_message = file.read()
        with open(
            "tests/robots/1/signed_message_unicode_chat_logs_cleartext",
            "r",
            encoding="utf-8",
        ) as file:
            expected_cleartext = file.read()

        header = "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
        footer = "-----BEGIN PGP SIGNATURE-----"
        head, rest = signed_message.split(header, 1)
        body, tail = rest.split(footer, 1)
        crlf_signed = (
            head
            + header
            + "\r\n".join(body.rstrip("\n").split("\n"))
            + "\n"
            + footer
            + tail
        )
        self.assertIn("\r\n", crlf_signed)

        valid, extracted = verify_signed_message(pub_key, crlf_signed)

        self.assertTrue(valid)
        self.assertEqual(extracted, expected_cleartext.strip())
        self.assertIn("acentuação", extracted)
        self.assertIn("🤖", extracted)
        parsed = json.loads(extracted)
        self.assertTrue(
            parsed["messages"][0]["encryptedMessage"].startswith(
                "-----BEGIN PGP MESSAGE-----"
            )
        )

    def test_base91_to_hex(self):
        base91_str = "base91_string"
        with patch("api.utils.decode") as mock_decode:
            mock_decode.return_value = b"hex_string"
            hex_str = base91_to_hex(base91_str)
            self.assertEqual(hex_str, "6865785f737472696e67")  # 'hex_string' in hex

    def test_hex_to_base91(self):
        hex_str = "6865785f737472696e67"  # 'hex_string' in hex
        with patch("api.utils.encode") as mock_encode:
            mock_encode.return_value = "base91_string"
            base91_str = hex_to_base91(hex_str)
            self.assertEqual(base91_str, "base91_string")

    def test_is_valid_token(self):
        valid_token_1 = "Tl1S(#SvZ&I$sF9w=qQ|lG<8!JAqT8d}~jnVXX4E"
        valid_token_2 = '8Wo`Vy*<DiJ"kGO2v1xhJkVW]b{NPITio:s2<JkC'
        valid_token_3 = "c3g{U#M(.:OIEt)(hj6<Zk3/z`5MMMxu:v,V^R[C"

        self.assertTrue(is_valid_token(valid_token_1))
        self.assertTrue(is_valid_token(valid_token_2))
        self.assertTrue(is_valid_token(valid_token_3))

        invalid_token_1 = "Tl1S(#SvZ&I$sF9w=qQ|lG<8!JAqT8d}~jnVXX4EA"
        invalid_token_2 = "Tl1S(#SvZ&I$sF9w=qQ|lG<8!JAqT8d}~jnVXX"
        invalid_token_3 = "	,B,,NU|(_Ba"

        self.assertFalse(is_valid_token(invalid_token_1))
        self.assertFalse(is_valid_token(invalid_token_2))
        self.assertFalse(is_valid_token(invalid_token_3))

    def test_render_order_logs(self):
        import json

        raw = json.dumps(
            [
                {
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "level": "INFO",
                    "event": "Pre-Taken by Robot(1, robot_name) for 100 fiat units",
                }
            ]
        )
        html_out = render_order_logs(raw)
        self.assertIn(
            '<b><a href="/coordinator/api/robot/1">robot_name</a></b>', html_out
        )

    def test_render_order_logs_escapes_html(self):
        import json

        raw = json.dumps(
            [
                {
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "level": "INFO",
                    "event": "<script>alert(1)</script>",
                }
            ]
        )
        html_out = render_order_logs(raw)
        self.assertNotIn("<script>", html_out)
        self.assertIn("&lt;script&gt;", html_out)


class TestGetFederationShortAlias(TestCase):
    """Unit-test the COORDINATOR_ALIAS → federation shortAlias resolver."""

    def setUp(self):
        get_federation_short_alias.cache_clear()
        self._tmp_paths = []

    def tearDown(self):
        get_federation_short_alias.cache_clear()
        for path in self._tmp_paths:
            os.unlink(path)

    def _write_doc(self, doc):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(doc, tmp)
        tmp.close()
        self._tmp_paths.append(tmp.name)
        return tmp.name

    def _patch_config(self, mock_config, coordinator_alias, federation_path):
        mock_config.side_effect = lambda key, **kw: {
            "COORDINATOR_ALIAS": coordinator_alias,
            "FEDERATION_JSON_PATH": federation_path,
        }.get(key, kw.get("default", ""))

    @patch("api.utils.config")
    def test_key_match_returns_key(self, mock_config):
        path = self._write_doc(
            {"temple": {"shortAlias": "temple", "identifier": "templeofsats"}}
        )
        self._patch_config(mock_config, "temple", path)
        self.assertEqual(get_federation_short_alias(), "temple")

    @patch("api.utils.config")
    def test_identifier_match_returns_short_alias(self, mock_config):
        path = self._write_doc(
            {"lake": {"shortAlias": "lake", "identifier": "thebiglake"}}
        )
        self._patch_config(mock_config, "TheBigLake", path)
        self.assertEqual(get_federation_short_alias(), "lake")

    @patch("api.utils.config")
    def test_identifier_match_is_case_insensitive(self, mock_config):
        path = self._write_doc(
            {"temple": {"shortAlias": "temple", "identifier": "templeofsats"}}
        )
        self._patch_config(mock_config, "TempleOfSats", path)
        self.assertEqual(get_federation_short_alias(), "temple")

    @patch("api.utils.config")
    def test_long_alias_match_ignores_spaces_and_case(self, mock_config):
        path = self._write_doc(
            {
                "temple": {
                    "shortAlias": "temple",
                    "longAlias": "Temple of Sats",
                    "identifier": "templeofsats",
                }
            }
        )
        self._patch_config(mock_config, "Temple Of Sats", path)
        self.assertEqual(get_federation_short_alias(), "temple")

    @patch("api.utils.config")
    def test_long_alias_match_when_identifier_diverges(self, mock_config):
        path = self._write_doc(
            {
                "bazaar": {
                    "shortAlias": "bazaar",
                    "longAlias": "LibreBazaar",
                    "identifier": "bazaar",
                }
            }
        )
        self._patch_config(mock_config, "LibreBazaar", path)
        self.assertEqual(get_federation_short_alias(), "bazaar")

    @patch("api.utils._FEDERATION_BUNDLED_PATH", "/nonexistent/bundled.json")
    @patch("api.utils.config")
    def test_no_match_falls_back_to_raw_alias(self, mock_config):
        path = self._write_doc(
            {"bazaar": {"shortAlias": "bazaar", "identifier": "bazaar"}}
        )
        self._patch_config(mock_config, "unknowncoord", path)
        self.assertEqual(get_federation_short_alias(), "unknowncoord")

    @patch("api.utils.config")
    def test_unset_federation_path_uses_bundled(self, mock_config):
        bundled = self._write_doc(
            {"lake": {"shortAlias": "lake", "identifier": "thebiglake"}}
        )
        self._patch_config(mock_config, "TheBigLake", "")
        with patch("api.utils._FEDERATION_BUNDLED_PATH", bundled):
            self.assertEqual(get_federation_short_alias(), "lake")

    @patch("api.utils.config")
    def test_invalid_custom_path_falls_back_to_bundled(self, mock_config):
        bundled = self._write_doc(
            {"lake": {"shortAlias": "lake", "identifier": "thebiglake"}}
        )
        self._patch_config(mock_config, "TheBigLake", "/nonexistent/custom.json")
        with patch("api.utils._FEDERATION_BUNDLED_PATH", bundled):
            self.assertEqual(get_federation_short_alias(), "lake")

    @patch("api.utils._FEDERATION_BUNDLED_PATH", "/nonexistent/bundled.json")
    @patch("api.utils.config")
    def test_both_paths_invalid_falls_back_to_raw_alias(self, mock_config):
        self._patch_config(mock_config, "somecoord", "/nonexistent/custom.json")
        self.assertEqual(get_federation_short_alias(), "somecoord")

    @patch("api.utils.config")
    def test_empty_alias_returns_empty(self, mock_config):
        self._patch_config(mock_config, "", "")
        self.assertEqual(get_federation_short_alias(), "")


class ValidateActionSignatureTest(TestCase):
    def setUp(self):
        robot = MagicMock()
        robot.public_key = "pub_key_block"
        patcher = patch("api.utils.Robot.objects.get", return_value=robot)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _user(self):
        return MagicMock()

    def test_disabled_flag_allows_unsigned(self):
        user = self._user()
        with patch("api.utils.REQUIRE_SIGNED_ACTIONS", False):
            valid, error = validate_action_signature(user, "confirm:1:alias", None)
        self.assertTrue(valid)
        self.assertIsNone(error)

    def test_missing_signature_returns_client_outdated(self):
        # "No signature at all" and "signature failed to verify" are different
        # problems with different fixes, so they must not share an error code.
        user = self._user()
        with patch("api.utils.REQUIRE_SIGNED_ACTIONS", True):
            valid, error = validate_action_signature(user, "confirm:1:alias", None)
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1059)

    def test_outdated_client_is_pointed_at_the_coordinator(self):
        # Outdated clients render this message as-is, so the address in it is
        # the entire fix for those users and has to survive rendering.
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch.dict(os.environ, {"HOST_NAME": "test.onion"}),
        ):
            _, error = validate_action_signature(user, "confirm:1:alias", None)
        self.assertIn("outdated client", error["bad_request"])
        self.assertIn("recover your robot", error["bad_request"])
        self.assertIn("http://test.onion", error["bad_request"])

    def test_shadow_mode_notes_unsigned_once_per_user(self):
        user = self._user()
        api_utils.SHADOW_MODE_WARNED.clear()
        self.addCleanup(api_utils.SHADOW_MODE_WARNED.clear)
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", False),
            self.assertLogs("api.utils", level="WARNING") as logged,
        ):
            valid, error = validate_action_signature(user, "confirm:1:alias", None)
            valid, error = validate_action_signature(user, "confirm:1:alias", None)
        self.assertTrue(valid)
        self.assertIsNone(error)
        self.assertEqual(len(logged.output), 1)

    def test_invalid_signature_rejected(self):
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(False, None),
            ),
        ):
            valid, error = validate_action_signature(user, "confirm:1:alias", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_content_mismatch_rejected(self):
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(True, "cancel:1:alias"),
            ),
        ):
            valid, error = validate_action_signature(user, "confirm:1:alias", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_foreign_alias_is_content_mismatch(self):
        # Order actions get the alias binding from the expected content built
        # by the view, so a signature for another coordinator is just a
        # mismatch (1048). The dedicated 1061 belongs to the timestamped
        # helper, which rebuilds no expected content of its own.
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(True, "confirm:1:other"),
            ),
        ):
            valid, error = validate_action_signature(user, "confirm:1:alias", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_valid_signature_accepted(self):
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(True, "confirm:1:alias"),
            ),
        ):
            valid, error = validate_action_signature(user, "confirm:1:alias", "sig")
        self.assertTrue(valid)
        self.assertIsNone(error)


class ValidateSignedActionTimestampTest(TestCase):
    def setUp(self):
        robot = MagicMock()
        robot.public_key = "pub_key_block"
        patcher = patch("api.utils.Robot.objects.get", return_value=robot)
        patcher.start()
        self.addCleanup(patcher.stop)

        alias_patcher = patch(
            "api.utils.get_federation_short_alias", return_value="robosats"
        )
        alias_patcher.start()
        self.addCleanup(alias_patcher.stop)

    def _user(self):
        return MagicMock()

    def test_disabled_flag_allows_unsigned(self):
        user = self._user()
        with patch("api.utils.REQUIRE_SIGNED_ACTIONS", False):
            valid, error = validate_signed_action_timestamp(user, "make", None)
        self.assertTrue(valid)
        self.assertIsNone(error)

    def test_missing_signature_returns_client_outdated(self):
        user = self._user()
        with patch("api.utils.REQUIRE_SIGNED_ACTIONS", True):
            valid, error = validate_signed_action_timestamp(user, "make", None)
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1059)

    def test_invalid_signature_rejected(self):
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(False, None),
            ),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_wrong_action_prefix_rejected(self):
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(True, "stealth:robosats:1700000000"),
            ),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_non_integer_timestamp_rejected(self):
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(True, "make:robosats:not-a-number"),
            ),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_missing_alias_segment_rejected(self):
        # A signature without the coordinator segment comes from a client that
        # predates the alias binding. It does not match the expected content,
        # so it is a signature failure (1048), not a foreign-coordinator one.
        user = self._user()
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch(
                "api.utils.verify_signed_message",
                return_value=(True, "make:1700000000"),
            ),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1048)

    def test_foreign_alias_rejected_with_own_code(self):
        # A signature valid for another coordinator is the replay of a captured
        # request. Neither a malformed signature (1048) nor a skewed clock
        # (1060), it gets its own code and names both coordinators.
        user = self._user()
        fresh = f"make:other:{int(time.time())}"
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch("api.utils.verify_signed_message", return_value=(True, fresh)),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1061)
        self.assertIn("other", error["bad_request"])
        self.assertIn("robosats", error["bad_request"])

    def test_expired_timestamp_returns_clock_skew(self):
        # A signature that verifies but falls outside the window is a device
        # with a skewed clock. The human needs "fix your clock", and it must
        # not be counted among the signature failures.
        user = self._user()
        stale = "make:robosats:1000000000"
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch("api.utils.verify_signed_message", return_value=(True, stale)),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertFalse(valid)
        self.assertEqual(error["error_code"], 1060)

    def test_fresh_timestamp_accepted(self):
        user = self._user()
        fresh = f"make:robosats:{int(time.time())}"
        with (
            patch("api.utils.REQUIRE_SIGNED_ACTIONS", True),
            patch("api.utils.verify_signed_message", return_value=(True, fresh)),
        ):
            valid, error = validate_signed_action_timestamp(user, "make", "sig")
        self.assertTrue(valid)
        self.assertIsNone(error)
