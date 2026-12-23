"""Mobile-money gifts through a Stellar SEP-24 anchor, via a SpeakWise relay.

Flow:
1. The relay account authenticates with the anchor (SEP-10) and opens an
   interactive deposit (SEP-24). The attendee completes the anchor's hosted
   page (on a real anchor this is where they pay with Mobile Money).
2. The anchor sends the deposited asset to the relay account.
3. The relay forwards it to the speaker's wallet with the gift's memo, so the
   payment is verifiable exactly like a direct Stellar gift.

The anchor will only deposit to the account that authenticated, which is why
a relay is needed. That makes SpeakWise briefly custodial for these gifts, so
this is gated to testnet unless ``STELLAR_ANCHOR_ALLOW_MAINNET`` is set.
"""

import time
from decimal import Decimal
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core.cache import cache
from stellar_sdk import Asset, Keypair, Server, TransactionBuilder
from stellar_sdk import exceptions as sdk_exceptions
from stellar_sdk.sep.exceptions import InvalidSep10ChallengeError
from stellar_sdk.sep.stellar_toml import fetch_stellar_toml
from stellar_sdk.sep.stellar_web_authentication import read_challenge_transaction

from gifts.services.stellar import (
    HorizonUnavailableError,
    get_horizon_url,
    get_network,
    get_network_passphrase,
    get_usdc_issuer,
)

# SEP-24 statuses after which the anchor will never send funds.
ANCHOR_FAILED_STATUSES = {
    "error",
    "expired",
    "refunded",
    "no_market",
    "too_small",
    "too_large",
}


class AnchorError(Exception):
    """Raised when the anchor rejects a request or is unreachable."""


def get_anchor_domain() -> str:
    """Return the configured anchor home domain."""
    return getattr(settings, "STELLAR_ANCHOR_HOME_DOMAIN", "testanchor.stellar.org")


def get_relay_keypair() -> Keypair | None:
    """Return the relay keypair, or None if no secret is configured."""
    secret = getattr(settings, "STELLAR_RELAY_SECRET", "")
    if not secret:
        return None
    try:
        return Keypair.from_secret(secret)
    except sdk_exceptions.Ed25519SecretSeedInvalidError:
        return None


def is_mobile_money_enabled() -> bool:
    """Return True if anchor deposits can be offered to attendees."""
    if get_relay_keypair() is None:
        return False
    if get_network() == "testnet":
        return True
    return bool(getattr(settings, "STELLAR_ANCHOR_ALLOW_MAINNET", False))


def anchor_asset_code(asset_code: str) -> str:
    """Map our asset codes to SEP-24 asset codes."""
    return "native" if asset_code == "XLM" else asset_code


def _anchor_toml() -> dict:
    """Fetch (and cache) the anchor's stellar.toml."""
    key = f"anchor_toml:{get_anchor_domain()}"
    toml = cache.get(key)
    if toml is None:
        try:
            toml = dict(fetch_stellar_toml(get_anchor_domain()))
        except Exception as exc:  # network or parse errors from the SDK
            raise AnchorError("Could not reach the mobile money provider.") from exc
        cache.set(key, toml, 3600)
    return toml


def _anchor_token() -> str:
    """Return a cached SEP-10 JWT for the relay account."""
    relay = get_relay_keypair()
    if relay is None:
        raise AnchorError("Mobile money gifts are not configured.")
    key = f"anchor_jwt:{get_anchor_domain()}:{relay.public_key}"
    token = cache.get(key)
    if token:
        return token

    toml = _anchor_toml()
    auth_url = toml.get("WEB_AUTH_ENDPOINT")
    signing_key = toml.get("SIGNING_KEY")
    if not auth_url or not signing_key:
        raise AnchorError("The mobile money provider does not support SEP-10.")

    try:
        challenge = requests.get(
            auth_url, params={"account": relay.public_key}, timeout=15
        )
        challenge.raise_for_status()
        challenge_xdr = challenge.json()["transaction"]
        # Verifies the challenge really comes from the anchor's signing key.
        parsed = read_challenge_transaction(
            challenge_transaction=challenge_xdr,
            server_account_id=signing_key,
            home_domains=get_anchor_domain(),
            web_auth_domain=urlparse(auth_url).hostname,
            network_passphrase=get_network_passphrase(),
        )
        envelope = parsed.transaction
        envelope.sign(relay)
        resp = requests.post(
            auth_url, json={"transaction": envelope.to_xdr()}, timeout=15
        )
        resp.raise_for_status()
        token = resp.json()["token"]
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise AnchorError(
            "Could not authenticate with the mobile money provider."
        ) from exc
    except (InvalidSep10ChallengeError, sdk_exceptions.SdkError) as exc:
        raise AnchorError(
            "The mobile money provider sent an invalid challenge."
        ) from exc

    # Anchor tokens usually last 24h; refresh well before that.
    cache.set(key, token, 60 * 60)
    return token


def _sep24_url() -> str:
    url = _anchor_toml().get("TRANSFER_SERVER_SEP0024")
    if not url:
        raise AnchorError("The mobile money provider does not support SEP-24.")
    return url.rstrip("/")


def start_deposit(asset_code: str, amount: Decimal) -> dict:
    """Open an interactive deposit to the relay; return {"id", "url"}."""
    relay = get_relay_keypair()
    payload = {
        "asset_code": anchor_asset_code(asset_code),
        "account": relay.public_key,
        "amount": str(amount),
        "lang": "en",
    }
    if asset_code == "USDC":
        payload["asset_issuer"] = get_usdc_issuer()
    try:
        resp = requests.post(
            f"{_sep24_url()}/transactions/deposit/interactive",
            json=payload,
            headers={"Authorization": f"Bearer {_anchor_token()}"},
            timeout=15,
        )
    except requests.RequestException as exc:
        raise AnchorError("Could not reach the mobile money provider.") from exc

    data = resp.json() if resp.content else {}
    if not resp.ok or "url" not in data:
        raise AnchorError(
            data.get("error") or "The mobile money provider declined the deposit."
        )
    return {"id": data["id"], "url": data["url"]}


def get_deposit(anchor_tx_id: str) -> dict:
    """Return the anchor's SEP-24 transaction record."""
    try:
        resp = requests.get(
            f"{_sep24_url()}/transaction",
            params={"id": anchor_tx_id},
            headers={"Authorization": f"Bearer {_anchor_token()}"},
            timeout=15,
        )
    except requests.RequestException as exc:
        raise AnchorError("Could not reach the mobile money provider.") from exc
    if not resp.ok:
        raise AnchorError("Could not read the deposit status.")
    return resp.json().get("transaction", {})


def forward_to_speaker(
    destination: str, asset_code: str, amount: Decimal, memo: str
) -> str:
    """Send the deposited funds from the relay to the speaker; return tx hash."""
    relay = get_relay_keypair()
    server = Server(get_horizon_url())
    asset = Asset.native() if asset_code == "XLM" else Asset("USDC", get_usdc_issuer())
    try:
        source = server.load_account(relay.public_key)
        tx = (
            TransactionBuilder(
                source_account=source,
                network_passphrase=get_network_passphrase(),
                base_fee=server.fetch_base_fee(),
            )
            .append_payment_op(destination=destination, asset=asset, amount=str(amount))
            .add_text_memo(memo)
            .set_timeout(120)
            .build()
        )
        tx.sign(relay)
        result = server.submit_transaction(tx)
    except sdk_exceptions.BadRequestError as exc:
        codes = (exc.extras or {}).get("result_codes")
        raise AnchorError(f"Stellar rejected the forwarding payment: {codes}") from exc
    except (sdk_exceptions.ConnectionError, sdk_exceptions.BaseHorizonError) as exc:
        raise HorizonUnavailableError("Could not reach Stellar Horizon.") from exc
    return result["hash"]


def setup_relay(keypair: Keypair) -> list[str]:
    """Testnet helper: fund the relay with Friendbot and add a USDC trustline."""
    log = []
    server = Server(get_horizon_url())
    try:
        server.load_account(keypair.public_key)
        log.append("Relay account already exists.")
    except sdk_exceptions.NotFoundError:
        if get_network() != "testnet":
            raise AnchorError("Fund the relay account manually on mainnet.") from None
        requests.get(
            "https://friendbot.stellar.org",
            params={"addr": keypair.public_key},
            timeout=30,
        ).raise_for_status()
        log.append("Funded relay with Friendbot.")
        time.sleep(5)

    account = server.accounts().account_id(keypair.public_key).call()
    has_usdc = any(
        b.get("asset_code") == "USDC" and b.get("asset_issuer") == get_usdc_issuer()
        for b in account.get("balances", [])
    )
    if has_usdc:
        log.append("USDC trustline already present.")
        return log

    source = server.load_account(keypair.public_key)
    tx = (
        TransactionBuilder(
            source_account=source,
            network_passphrase=get_network_passphrase(),
            base_fee=server.fetch_base_fee(),
        )
        .append_change_trust_op(asset=Asset("USDC", get_usdc_issuer()))
        .set_timeout(120)
        .build()
    )
    tx.sign(keypair)
    server.submit_transaction(tx)
    log.append("Added USDC trustline.")
    return log
