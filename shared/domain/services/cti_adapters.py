import logging
from decimal import Decimal

import aiohttp

logger = logging.getLogger("naso-cti")


class CTIAdapters:
    """
    NASO CTI Enchancer API
    Modulo "Keyless" per OSINT passivo. Scrape and open APIs.
    """

    @classmethod
    async def fetch_btc_balance(cls, btc_address: str) -> dict:
        """
        [Blockchain OSINT] Fetch the balance from blockchain.info, no API key required.
        Utile per valutare il volume economico di un Ransomware gang target.
        """
        logger.info(f"[CTI ADAPTER] Fetching Blockchain data for {btc_address}")
        url = f"https://blockchain.info/rawaddr/{btc_address}"

        async with aiohttp.ClientSession() as session:
            try:
                # rate limit friendly timeout
                async with session.get(url, timeout=10) as response:
                    if response.status == 200:
                        data = await response.json()
                        balance_satoshi = data.get("final_balance", 0)
                        total_received = data.get("total_received", 0)

                        return {
                            "btc_address": btc_address,
                            "balance_btc": balance_satoshi / 100000000.0,
                            "total_received_btc": total_received / 100000000.0,
                            "tx_count": data.get("n_tx", 0),
                        }
                    else:
                        logger.warning(f"[CTI BTC] Blockchain API returned {response.status}")
                        return {}
            except Exception as e:
                logger.error(f"[CTI BTC] Request failed: {e}")
                return {}

    # Public Nano node RPC, no API key required (https://docs.nano.org/commands/rpc-protocol/).
    NANO_RPC_URL = "https://node.somenano.com/proxy"
    # 1 XNO = 10^30 raw, the unit the node reports balances in.
    NANO_RAW_PER_XNO = Decimal(10) ** 30

    @classmethod
    async def fetch_nano_balance(cls, nano_address: str) -> dict:
        """
        [Blockchain OSINT] Fetch a Nano (XNO) account's balance from a public node, no API key required.
        Read-only: `account_info` only reports the account's state.
        """
        logger.info(f"[CTI ADAPTER] Fetching Nano account data for {nano_address}")
        payload = {"action": "account_info", "account": nano_address}

        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(cls.NANO_RPC_URL, json=payload, timeout=10) as response:
                    if response.status == 200:
                        # content_type=None: some public nodes answer JSON as text/html.
                        data = await response.json(content_type=None)
                        if "balance" not in data:
                            # e.g. {"error": "Account not found"} for an address that never received funds
                            logger.info(f"[CTI NANO] Node answered: {data.get('error', 'no balance field')}")
                            return {}
                        balance_raw = str(data["balance"])
                        return {
                            "nano_address": nano_address,
                            "balance_xno": float(Decimal(balance_raw) / cls.NANO_RAW_PER_XNO),
                            "balance_raw": balance_raw,
                            "block_count": int(data.get("block_count", 0)),
                            "explorer_url": f"https://nanexplorer.com/nano/accounts/{nano_address}",
                        }
                    else:
                        logger.warning(f"[CTI NANO] Nano node returned {response.status}")
                        return {}
            except Exception as e:
                logger.error(f"[CTI NANO] Request failed: {e}")
                return {}

    @classmethod
    async def fetch_threatfox_ioc(cls, search_term: str) -> dict:
        """
        [AlienVault / ThreatFox fallback] Open POST keyless.
        Useful for quickly correlating IPs or domains extracted by the Babel node.
        """
        logger.info(f"[CTI ADAPTER] Querying ThreatFox for {search_term}")
        url = "https://threatfox-api.abuse.ch/api/v1/"
        payload = {"query": "search_ioc", "search_term": search_term}

        async with aiohttp.ClientSession() as session:
            try:
                async with session.post(url, json=payload, timeout=10) as response:
                    if response.status == 200:
                        data = await response.json()
                        if data.get("query_status") == "ok":
                            return {"threatfox_matches": data.get("data", [])[:3]}  # Return top 3
                        return {}
                    else:
                        return {}
            except Exception as e:
                logger.error(f"[CTI THREATFOX] Request failed: {e}")
                return {}
