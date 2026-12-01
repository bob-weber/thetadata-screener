"""tastytrade API client — positions only.

``quotes_snapshot.py`` uses this to list tastytrade positions next to Schwab's.
Quotes and option chains still come from Schwab: tastytrade option symbols are
in the same OCC format (``ASTS  261120P00027000``) that Schwab quotes, so a
tastytrade position goes through the same quote and roll-target code.

Authentication is OAuth 2.0 with a *personal grant*: the refresh token is made
once in the tastytrade developer portal and exchanged for a ~15-minute access
token on every run. There is no browser login and no token file. The grant
should carry only the ``read`` scope; ``trade`` is not needed for anything
here, and leaving it off means this credential cannot place orders.

Credentials live in ``TASTY_CREDS_FILE`` (gitignored), as key=value lines:

    client_id=YOUR_CLIENT_ID          # recorded for reference; not sent
    client_secret=YOUR_CLIENT_SECRET
    refresh_token=YOUR_REFRESH_TOKEN
    sandbox=false                     # optional; true → the cert environment

Smoke test (prints account endings and position counts, nothing else):

    gui-env/bin/python -m core.tastytrade_client
"""

from __future__ import annotations

import re
from pathlib import Path

import requests

TASTY_CREDS_FILE = Path("tastytrade_creds.txt")
PROD_URL = "https://api.tastyworks.com"
SANDBOX_URL = "https://api.cert.tastyworks.com"
USER_AGENT = "lso-tools/1.0"
TIMEOUT = 20


class TastyAuthError(RuntimeError):
    """The refresh token or client secret was refused — make a new grant."""


def load_credentials(path: Path = TASTY_CREDS_FILE) -> dict:
    """Read client_secret / refresh_token (and optional sandbox) from the creds file."""
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. Copy tastytrade_creds.txt.example to it and "
            "fill in client_secret and refresh_token.")
    creds: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, val = line.split("=", 1)
        creds[key.strip()] = val.strip()
    missing = {"client_secret", "refresh_token"} - {k for k, v in creds.items() if v}
    if missing:
        raise ValueError(f"{path} is missing: {', '.join(sorted(missing))}")
    return creds


class TastyClient:
    """Read-only REST client. ``session`` is injectable for tests."""

    def __init__(self, creds: dict, session=None):
        self.creds = creds
        sandbox = creds.get("sandbox", "").lower() in ("1", "true", "yes")
        self.base = SANDBOX_URL if sandbox else PROD_URL
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT,
                                     "Accept": "application/json"})
        self._token: str | None = None

    def _authenticate(self) -> None:
        resp = self.session.post(f"{self.base}/oauth/token", timeout=TIMEOUT, json={
            "grant_type": "refresh_token",
            "refresh_token": self.creds["refresh_token"],
            "client_secret": self.creds["client_secret"],
        })
        if resp.status_code in (400, 401, 403):
            raise TastyAuthError(
                f"tastytrade refused the refresh token (HTTP {resp.status_code}); "
                "create a new personal grant and update "
                f"{TASTY_CREDS_FILE}")
        resp.raise_for_status()
        self._token = resp.json()["access_token"]

    def _get(self, path: str) -> dict:
        if self._token is None:
            self._authenticate()
        resp = self.session.get(f"{self.base}{path}", timeout=TIMEOUT,
                                headers={"Authorization": f"Bearer {self._token}"})
        resp.raise_for_status()
        return resp.json()

    def account_numbers(self) -> list[str]:
        items = self._get("/customers/me/accounts").get("data", {}).get("items", [])
        return [str(it["account"]["account-number"]) for it in items
                if it.get("account", {}).get("account-number")]

    def positions(self, account_number: str) -> list[dict]:
        return self._get(f"/accounts/{account_number}/positions"
                         ).get("data", {}).get("items", [])


def get_client(session=None) -> TastyClient:
    return TastyClient(load_credentials(), session=session)


_OCC_RE = re.compile(r"^\s*([A-Z0-9.]{1,6})\s*(\d{6})([CP])(\d{8})\s*$")


def occ_symbol(sym: str) -> str | None:
    """Normalise an option symbol to the 21-character padded OCC form, or None."""
    m = _OCC_RE.match(sym or "")
    if not m:
        return None
    root, ymd, cp, strike = m.groups()
    return f"{root:<6}{ymd}{cp}{strike}"


if __name__ == "__main__":
    import sys
    try:
        client = get_client()
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))
    for num in client.account_numbers():
        items = client.positions(num)
        print(f"...{num[-3:]}: {len(items)} position(s)")
    print("tastytrade login OK.")
