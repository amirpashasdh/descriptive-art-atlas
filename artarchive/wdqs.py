"""Wikidata Query Service client.

Two hard-won constraints baked in here:
  * stdlib urllib has no CA bundle on this machine -> we use `requests` (certifi).
  * WDQS enforces a ~60s query timeout and throttles aggressively. Any query
    that touches all ~1.1M painting items times out, so callers MUST slice.
    A 429/503 carries Retry-After; we honour it.
"""
from __future__ import annotations
import time, logging, requests

WDQS = "https://query.wikidata.org/sparql"
UA = "art-archive/0.1 (research harvester; amirpashasadehs@gmail.com)"
log = logging.getLogger(__name__)


class WDQSError(RuntimeError):
    pass


class Client:
    def __init__(self, delay: float = 1.0, tries: int = 4, timeout: int = 90):
        self.delay, self.tries, self.timeout = delay, tries, timeout
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA,
                               "Accept": "application/sparql-results+json"})
        self._last = 0.0

    def _throttle(self):
        gap = time.monotonic() - self._last
        if gap < self.delay:
            time.sleep(self.delay - gap)
        self._last = time.monotonic()

    def select(self, query: str) -> list[dict]:
        """Run a SELECT; return bindings as a list of {var: value} dicts."""
        last = None
        for attempt in range(1, self.tries + 1):
            self._throttle()
            try:
                r = self.s.get(WDQS, params={"query": query}, timeout=self.timeout)
            except requests.RequestException as e:
                last = e
                log.warning("WDQS transport error (%s/%s): %s", attempt, self.tries, e)
            else:
                if r.status_code == 200:
                    try:
                        raw = r.json()["results"]["bindings"]
                    except ValueError as e:
                        last = e
                        log.warning("WDQS non-JSON body (%s/%s)", attempt, self.tries)
                    else:
                        return [{k: v["value"] for k, v in row.items()} for row in raw]
                elif r.status_code in (429, 500, 502, 503, 504):
                    wait = float(r.headers.get("Retry-After", 5 * attempt))
                    last = WDQSError(f"HTTP {r.status_code}")
                    log.warning("WDQS %s, sleeping %ss (%s/%s)",
                                r.status_code, wait, attempt, self.tries)
                    time.sleep(wait)
                    continue
                else:
                    raise WDQSError(f"HTTP {r.status_code}: {r.text[:300]}")
            time.sleep(2 * attempt)
        raise WDQSError(f"gave up after {self.tries} attempts: {last}")

    def count(self, where: str) -> int:
        rows = self.select("SELECT (COUNT(*) AS ?c) WHERE { %s }" % where)
        return int(rows[0]["c"]) if rows else 0
