"""Stellar StrKey validation and Horizon API client."""

import base64
import binascii
import struct
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings


class StellarError(Exception):
    """Base exception for Stellar service errors."""


class HorizonUnavailableError(StellarError):
    """Raised when Stellar Horizon cannot be reached or returns 5xx."""


class PaymentVerificationError(StellarError):
    """Raised when an on-chain Stellar payment does not match expectations."""


_ED25519_PUBLIC_KEY_VERSION = 6 << 3  # 'G' prefix in Stellar StrKey


def _crc16_xmodem(data: bytes) -> int:
    """Compute CRC16-XModem checksum used by Stellar StrKey encoding."""
    crc = 0x0000
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (
                ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
            )
    return crc


def is_valid_stellar_public_key(address: str) -> bool:
    """Return True if address is a valid Stellar Ed25519 G... public key."""
    if not isinstance(address, str):
        return False
    address = address.strip()
    if len(address) != 56 or not address.startswith("G"):
        return False
    try:
        decoded = base64.b32decode(address)
    except (binascii.Error, ValueError):
        return False
    if len(decoded) != 35:
        return False
    version = decoded[0]
    if version != _ED25519_PUBLIC_KEY_VERSION:
        return False
    payload = decoded[:-2]
    checksum = struct.unpack("<H", decoded[-2:])[0]
    return _crc16_xmodem(payload) == checksum


def get_horizon_url() -> str:
    """Return the configured Stellar Horizon base URL without trailing slash."""
    return getattr(
        settings, "STELLAR_HORIZON_URL", "https://horizon.stellar.org"
    ).rstrip("/")


NETWORK_PASSPHRASES = {
    "public": "Public Global Stellar Network ; September 2015",
    "testnet": "Test SDF Network ; September 2015",
}


def get_network() -> str:
    """Return the configured Stellar network name ("public" or "testnet")."""
    network = getattr(settings, "STELLAR_NETWORK", "public")
    return network if network in NETWORK_PASSPHRASES else "public"


def get_network_passphrase() -> str:
    """Return the network passphrase wallets need to sign for this network."""
    return NETWORK_PASSPHRASES[get_network()]


def get_usdc_issuer() -> str:
    """Return the configured Stellar USDC issuer public key."""
    return getattr(
        settings,
        "STELLAR_USDC_ISSUER",
        "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN",
    )


def fetch_account_status(public_key: str, timeout: int = 10) -> dict:
    """Query Stellar Horizon for account funding, USDC trustline, and balances."""
    url = f"{get_horizon_url()}/accounts/{public_key}"
    try:
        resp = requests.get(url, timeout=timeout)
    except requests.RequestException as exc:
        raise HorizonUnavailableError(
            "Unable to reach Stellar Horizon right now."
        ) from exc

    if resp.status_code == 404:
        return {
            "is_funded": False,
            "usdc_trustline_enabled": False,
            "balances": {"XLM": "0.0000000", "USDC": "0.0000000"},
        }

    if resp.status_code >= 500:
        raise HorizonUnavailableError(f"Stellar Horizon returned {resp.status_code}.")

    resp.raise_for_status()
    data = resp.json()
    usdc_issuer = get_usdc_issuer()
    xlm_balance = "0.0000000"
    usdc_balance = "0.0000000"
    usdc_trustline_enabled = False

    for bal in data.get("balances", []):
        asset_type = bal.get("asset_type")
        if asset_type == "native":
            xlm_balance = bal.get("balance", "0.0000000")
        elif (
            asset_type == "credit_alphanum4"
            and bal.get("asset_code") == "USDC"
            and bal.get("asset_issuer") == usdc_issuer
        ):
            usdc_trustline_enabled = True
            usdc_balance = bal.get("balance", "0.0000000")

    return {
        "is_funded": True,
        "usdc_trustline_enabled": usdc_trustline_enabled,
        "balances": {
            "XLM": xlm_balance,
            "USDC": usdc_balance,
        },
    }


def _operation_matches_source(op: dict, tx_data: dict, source: str | None) -> bool:
    """Return True if the operation was paid from ``source`` (or no source required)."""
    if source is None:
        return True
    return (
        op.get("from") or op.get("source_account") or tx_data.get("source_account")
    ) == source


def _operation_matches_asset(op: dict, asset_code: str, usdc_issuer: str) -> bool:
    """Return True if a Horizon payment operation matches the expected asset."""
    op_asset_type = op.get("asset_type")
    if asset_code == "XLM":
        return op_asset_type == "native"
    if asset_code == "USDC":
        return (
            op_asset_type == "credit_alphanum4"
            and op.get("asset_code") == "USDC"
            and op.get("asset_issuer") == usdc_issuer
        )
    return False


def verify_payment_transaction(
    tx_hash: str,
    destination: str,
    asset_code: str,
    min_amount: Decimal,
    expected_memo: str,
    source: str | None = None,
    timeout: int = 10,
) -> dict:
    """Verify on Horizon that tx_hash paid destination >= min_amount.

    The transaction must carry ``expected_memo`` as a text memo. Without this
    check, anyone could claim an unrelated payment to the speaker's wallet
    (visible on any public explorer) as their own gift.
    """
    horizon = get_horizon_url()
    usdc_issuer = get_usdc_issuer()
    tx_hash = tx_hash.strip().lower()

    try:
        tx_resp = requests.get(f"{horizon}/transactions/{tx_hash}", timeout=timeout)
    except requests.RequestException as exc:
        raise HorizonUnavailableError(
            "Unable to reach Stellar Horizon to verify transaction."
        ) from exc

    if tx_resp.status_code == 404:
        raise PaymentVerificationError("Transaction not found on Stellar.")
    if tx_resp.status_code >= 500:
        raise HorizonUnavailableError(
            f"Stellar Horizon returned {tx_resp.status_code}."
        )
    if not tx_resp.ok:
        raise PaymentVerificationError("Failed to fetch transaction from Stellar.")

    tx_data = tx_resp.json()
    if not tx_data.get("successful", False):
        raise PaymentVerificationError("Stellar transaction was not successful.")

    if tx_data.get("memo_type") != "text" or tx_data.get("memo") != expected_memo:
        raise PaymentVerificationError(
            f"Transaction memo does not match this gift. "
            f"The payment must include the text memo '{expected_memo}'."
        )

    try:
        ops_resp = requests.get(
            f"{horizon}/transactions/{tx_hash}/operations",
            params={"limit": 200},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise HorizonUnavailableError(
            "Unable to reach Stellar Horizon to inspect operations."
        ) from exc

    if ops_resp.status_code >= 500:
        raise HorizonUnavailableError(
            f"Stellar Horizon returned {ops_resp.status_code}."
        )
    if not ops_resp.ok:
        raise PaymentVerificationError("Unable to read Stellar transaction operations.")

    records = ops_resp.json().get("_embedded", {}).get("records", [])
    payment_types = {
        "payment",
        "path_payment_strict_receive",
        "path_payment_strict_send",
    }

    for op in records:
        if op.get("type") not in payment_types:
            continue
        if op.get("to") != destination:
            continue
        if not _operation_matches_asset(op, asset_code, usdc_issuer):
            continue
        if not _operation_matches_source(op, tx_data, source):
            continue
        try:
            paid_amount = Decimal(str(op.get("amount", "0")))
        except InvalidOperation:
            continue
        if paid_amount >= min_amount:
            return {
                "tx_hash": tx_hash,
                "amount": paid_amount,
                "asset_code": asset_code,
                "memo": tx_data.get("memo", ""),
            }

    raise PaymentVerificationError(
        "No matching payment operation found for this speaker wallet and amount."
    )


def find_payment_by_memo(
    destination: str,
    memo: str,
    asset_code: str,
    min_amount: Decimal,
    source: str | None = None,
    timeout: int = 10,
) -> dict | None:
    """Look up recent transactions on Horizon matching destination and memo."""
    horizon = get_horizon_url()
    try:
        resp = requests.get(
            f"{horizon}/accounts/{destination}/transactions",
            params={"order": "desc", "limit": 50},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise HorizonUnavailableError(
            "Unable to reach Stellar Horizon to check recent transactions."
        ) from exc

    if resp.status_code == 404:
        return None
    if resp.status_code >= 500:
        raise HorizonUnavailableError(f"Stellar Horizon returned {resp.status_code}.")
    if not resp.ok:
        return None

    records = resp.json().get("_embedded", {}).get("records", [])
    for tx in records:
        if not tx.get("successful", False):
            continue
        if tx.get("memo_type") != "text" or tx.get("memo") != memo:
            continue
        tx_hash = tx.get("hash")
        if not tx_hash:
            continue
        try:
            return verify_payment_transaction(
                tx_hash=tx_hash,
                destination=destination,
                asset_code=asset_code,
                min_amount=min_amount,
                expected_memo=memo,
                source=source,
                timeout=timeout,
            )
        except PaymentVerificationError:
            continue

    return None
