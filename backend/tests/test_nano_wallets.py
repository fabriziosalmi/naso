"""Nano (XNO) wallet extraction and its keyless balance lookup.

Pure tests: the Babel node is regex + checksum only, and the CTI adapter's
HTTP session is replaced with a stub, so nothing here touches the network.
The addresses are Nano's public genesis account and its well-known burn
address, not anyone's personal wallet.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from shared.domain.services import cti_adapters
from shared.domain.services.cti_adapters import CTIAdapters
from shared.utils.babel_node import BabelNode

GENESIS = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
BURN = "nano_1111111111111111111111111111111111111111111111111111hifc8npp"


# ─── Extraction ──────────────────────────────────────────────────────────────


def test_valid_nano_addresses_pass_the_checksum():
    assert BabelNode.is_valid_nano_address(GENESIS)
    assert BabelNode.is_valid_nano_address(BURN)
    # The legacy xrb_ prefix encodes the same account.
    assert BabelNode.is_valid_nano_address("xrb_" + GENESIS[5:])


def test_one_changed_character_fails_the_checksum():
    tampered = GENESIS[:-1] + ("4" if GENESIS[-1] != "4" else "5")
    assert BabelNode.REGEX_NANO_ADDRESS.fullmatch(tampered)
    assert not BabelNode.is_valid_nano_address(tampered)


def test_extract_entities_finds_nano_wallets_in_leak_text():
    text = f"send the ransom to {GENESIS} or {BURN}. dup {GENESIS}"
    entities = BabelNode.extract_entities(text)
    assert sorted(entities["nano_wallets"]) == sorted([GENESIS, BURN])


def test_extract_entities_drops_checksum_failures_and_lookalikes():
    tampered = GENESIS[:-1] + ("4" if GENESIS[-1] != "4" else "5")
    text = f"{tampered} nano_short {GENESIS.upper()} xno_{GENESIS[5:]}"
    assert BabelNode.extract_entities(text)["nano_wallets"] == []


def test_nano_address_is_not_reported_as_another_coin():
    entities = BabelNode.extract_entities(f"wallet: {GENESIS}")
    assert entities["btc_wallets"] == []
    assert entities["xmr_wallets"] == []


def test_existing_extractors_are_unchanged():
    entities = BabelNode.extract_entities("btc 1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa mail ops@acme.example.com")
    assert entities["btc_wallets"] == ["1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"]
    assert entities["emails"] == ["ops@acme.example.com"]
    assert entities["nano_wallets"] == []


# ─── CTI lookup ──────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def json(self, content_type="application/json"):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    calls: list = []

    def __init__(self, status, body):
        self._status = status
        self._body = body

    def post(self, url, json=None, timeout=None):
        _FakeSession.calls.append((url, json))
        return _FakeResponse(self._status, self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _session(status, body):
    _FakeSession.calls = []
    return patch.object(cti_adapters.aiohttp, "ClientSession", lambda: _FakeSession(status, body))


@pytest.mark.asyncio
async def test_fetch_nano_balance_converts_raw_to_xno():
    body = {"balance": "1500000000000000000000000000000", "block_count": "44"}
    with _session(200, body):
        result = await CTIAdapters.fetch_nano_balance(GENESIS)
    assert _FakeSession.calls == [
        (CTIAdapters.NANO_RPC_URL, {"action": "account_info", "account": GENESIS, "receivable": "true"})
    ]
    assert result == {
        "nano_address": GENESIS,
        "balance_xno": 1.5,
        "balance_raw": "1500000000000000000000000000000",
        "receivable_xno": 0.0,
        "receivable_raw": "0",
        "block_count": 44,
        "explorer_url": f"https://nanexplorer.com/nano/accounts/{GENESIS}",
    }


@pytest.mark.asyncio
async def test_fetch_nano_balance_unopened_account_returns_empty():
    with _session(200, {"error": "Account not found"}):
        assert await CTIAdapters.fetch_nano_balance(BURN) == {}


class _ActionSession(_FakeSession):
    """Answers each RPC action with its own body."""

    def post(self, url, json=None, timeout=None):
        _FakeSession.calls.append((url, json))
        return _FakeResponse(200, self._body[json["action"]])


@pytest.mark.asyncio
async def test_fetch_nano_balance_reports_receivable_raw_exactly():
    raw = "1234567890123456789012345678901"  # > 2**53
    body = {"balance": "0", "receivable": raw, "block_count": "2"}
    with _session(200, body):
        result = await CTIAdapters.fetch_nano_balance(GENESIS)
    assert result["receivable_raw"] == raw
    assert result["receivable_xno"] == pytest.approx(1.234567890123456789)
    assert result["block_count"] == 2


@pytest.mark.asyncio
async def test_fetch_nano_balance_unopened_account_with_receivable_funds():
    bodies = {
        "account_info": {"error": "Account not found"},
        "account_balance": {"balance": "0", "receivable": "1234567890123456789012345678901"},
    }
    _FakeSession.calls = []
    with patch.object(cti_adapters.aiohttp, "ClientSession", lambda: _ActionSession(200, bodies)):
        result = await CTIAdapters.fetch_nano_balance(BURN)
    assert [c[1]["action"] for c in _FakeSession.calls] == ["account_info", "account_balance"]
    assert result["balance_raw"] == "0"
    assert result["receivable_raw"] == "1234567890123456789012345678901"
    assert result["block_count"] == 0


@pytest.mark.asyncio
async def test_fetch_nano_balance_http_error_returns_empty():
    with _session(503, {}):
        assert await CTIAdapters.fetch_nano_balance(GENESIS) == {}
