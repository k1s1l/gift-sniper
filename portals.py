"""Small Portals Marketplace client (portals-market.com).

The API is unofficial and can change without notice. Endpoints are the ones
the Portals web app uses (also documented by the `portalsmp` library).
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote_plus

from curl_cffi import requests

import os
from urllib.parse import urlsplit

# Portals has changed its domain before (portals-market.com → portal-market.com
# in late 2026). Set PORTALS_API_URL to the address the
# official Portals mini app uses now (DevTools → Network → Request URL), e.g.
# https://example.com/api/ — only take it from the official @portals app.
API_URL = (os.environ.get("PORTALS_API_URL") or "https://portal-market.com/api/").rstrip("/") + "/"
_parts = urlsplit(API_URL)
SITE = f"{_parts.scheme}://{_parts.netloc}"

# All users' bots share one server IP, so requests to Portals are spaced out
# globally: at most one every MIN_INTERVAL seconds for the whole process.
MIN_INTERVAL = float(os.environ.get("PORTALS_MIN_INTERVAL") or 1.2)
_rl_lock = threading.Lock()
_next_at = 0.0


def _throttle():
    global _next_at
    with _rl_lock:
        now = time.monotonic()
        wait = _next_at - now
        _next_at = max(now, _next_at) + MIN_INTERVAL
    if wait > 0:
        time.sleep(wait)


class PortalsError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"HTTP {status}: {text[:300]}")
        self.status = status


class RateLimited(PortalsError):
    """Portals answered 429: too many requests from this server."""
    def __init__(self, status: int, text: str, retry_after: float | None = None):
        super().__init__(status, text)
        self.retry_after = retry_after


class AuthExpired(PortalsError):
    pass


def _cap(text: str) -> str:
    # Portals expects "Plush Pepe", "Durov's Cap" etc.
    for word in re.findall(r"\w+(?:'\w+)?", text):
        text = text.replace(word, word[0].upper() + word[1:], 1)
    return text


def _list_param(values) -> str:
    if isinstance(values, str):
        values = [values]
    return "%2C".join(quote_plus(_cap(v)) for v in values)


@dataclass
class Listing:
    id: str
    name: str          # collection, e.g. "Plush Pepe"
    number: int | None # gift number in collection
    price: float
    model: str | None
    backdrop: str | None
    symbol: str | None
    floor_price: float | None  # collection floor as reported by Portals
    raw: dict

    @classmethod
    def from_api(cls, d: dict) -> "Listing":
        attrs = {a.get("type"): a.get("value") for a in d.get("attributes") or []}
        fp = d.get("floor_price")
        return cls(
            id=d["id"],
            name=d.get("name", ""),
            number=d.get("external_collection_number"),
            price=float(d["price"]),
            model=attrs.get("model"),
            backdrop=attrs.get("backdrop"),
            symbol=attrs.get("symbol"),
            floor_price=float(fp) if fp else None,
            raw=d,
        )

    def title(self) -> str:
        return f"{self.name} #{self.number} ({self.model} / {self.backdrop} / {self.symbol})"

    def url(self) -> str:
        if self.raw.get("tg_id"):  # e.g. "LunarSnake-181300", given by Portals
            return f"https://t.me/nft/{self.raw['tg_id']}"
        slug = self.name.replace(" ", "").replace("'", "").replace("-", "")
        return f"https://t.me/nft/{slug}-{self.number}"


class PortalsClient:
    def __init__(self, auth_data: str, timeout: float = 15):
        self.timeout = timeout
        self.set_auth(auth_data)

    def set_auth(self, auth_data: str):
        auth_data = auth_data.strip()
        if not auth_data.startswith("tma "):
            auth_data = "tma " + auth_data
        self.headers = {
            "Authorization": auth_data,
            "Accept": "application/json, text/plain, */*",
            "Origin": SITE,
            "Referer": SITE + "/",
        }

    def _req(self, method: str, path: str, urgent: bool = False, **kw):
        if not urgent:  # a buy must not wait in the queue behind price lookups
            _throttle()
        r = requests.request(method, API_URL + path, headers=self.headers,
                             impersonate="chrome", timeout=self.timeout, **kw)
        if r.status_code == 429:
            ra = r.headers.get("Retry-After")
            raise RateLimited(429, r.text, float(ra) if ra and ra.replace(".", "", 1).isdigit() else None)
        if r.status_code in (401, 403):
            raise AuthExpired(r.status_code, r.text)
        if r.status_code not in (200, 204):
            raise PortalsError(r.status_code, r.text)
        return r.json() if r.status_code == 200 and r.content else None

    # ---- read ----
    def search(self, *, collections=None, model=None, sort="latest",
               limit=20, offset=0, max_price: float | None = None) -> list[Listing]:
        sorts = {"latest": "listed_at+desc", "price_asc": "price+asc"}
        q = f"nfts/search?offset={offset}&limit={limit}&sort_by={sorts[sort]}&status=listed"
        if max_price is not None:
            q += f"&min_price=0&max_price={int(max_price) + 1}"
        if collections:
            q += f"&filter_by_collections={_list_param(collections)}"
        if model:
            q += f"&filter_by_models={_list_param(model)}"
        data = self._req("GET", q) or {}
        return [Listing.from_api(x) for x in data.get("results") or []]

    def balance(self) -> dict:
        return self._req("GET", "users/wallets/") or {}

    def owned_ids(self, max_pages: int = 25) -> set[str]:
        """IDs of all gifts on my Portals account (listed and unlisted).
        Raises on an unexpected response so a glitch never looks like 'all sold'."""
        ids: set[str] = set()
        for status in ("listed", "unlisted"):
            for page in range(max_pages):
                data = self._req("GET", f"nfts/owned?offset={page * 20}&limit=20&status={status}")
                if not isinstance(data, dict) or not isinstance(data.get("nfts"), list):
                    raise PortalsError(0, f"неожиданный ответ nfts/owned: {str(data)[:200]}")
                ids.update(n["id"] for n in data["nfts"] if isinstance(n, dict) and "id" in n)
                if len(data["nfts"]) < 20:
                    break
        return ids

    def market_sales(self, collection: str, model: str | None = None, limit: int = 20) -> list[dict]:
        """Recent completed purchases on the market for a collection/model."""
        q = (f"market/actions/?offset=0&limit={limit}&sort_by=listed_at+desc&action_types=buy"
             f"&filter_by_collections={_list_param(collection)}")
        if model:
            q += f"&filter_by_models={_list_param(model)}"
        data = self._req("GET", q) or {}
        return data.get("actions") or [] if isinstance(data, dict) else []

    def change_price(self, nft_id: str, price: float):
        return self._req("POST", f"nfts/{nft_id}/list", json={"price": f"{price:.2f}"})

    # ---- write ----
    def buy(self, listing: Listing):
        # The exact current price is sent: if the seller changed it, the buy fails.
        payload = {"nft_details": [{"id": listing.id, "price": listing.raw["price"]}]}
        return self._req("POST", "nfts", urgent=True, json=payload)

    def list_for_sale(self, nft_id: str, price: float):
        payload = {"nft_prices": [{"nft_id": nft_id, "price": f"{price:.2f}"}]}
        return self._req("POST", "nfts/bulk-list", json=payload)


async def fetch_auth_via_telegram(api_id: int, api_hash: str, session: str = "account") -> str:
    """Get fresh authData by opening the Portals mini app from your own
    Telegram account (needs `pip install kurigram`). First run asks for
    your phone number and login code in the terminal."""
    from urllib.parse import unquote
    from pyrogram import Client
    from pyrogram.raw.functions.messages import RequestAppWebView
    from pyrogram.raw.functions.users import GetUsers
    from pyrogram.raw.types import InputBotAppShortName, InputUser

    async with Client(session, api_id=api_id, api_hash=api_hash) as client:
        peer = await client.resolve_peer("portals")
        bot_raw = (await client.invoke(GetUsers(id=[peer])))[0]
        bot = InputUser(user_id=bot_raw.id, access_hash=bot_raw.access_hash)
        wv = await client.invoke(RequestAppWebView(
            peer=peer, app=InputBotAppShortName(bot_id=bot, short_name="market"),
            platform="desktop"))
        init = unquote(wv.url.split("tgWebAppData=", 1)[1].split("&tgWebAppVersion", 1)[0])
        return f"tma {init}"
