"""Пассивный мониторинг только что выставленных лотов через официальный eAPI."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from market_store import _sig_base
from scanner import parse_dt
from stalzone import demo_credentials_configured, make_client

FAST_MAX_ITEMS = 8
FAST_PAGE_SIZE = 200
FAST_MAX_PAGES = 10
FAST_SEEN_LIMIT = 10000
FAST_MIN_INTERVAL = 3
FAST_DEFAULT_INTERVAL = 5


def _integer(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _start_time(lot: dict) -> datetime | None:
    return parse_dt(lot.get("startTime") or lot.get("time_created"))


def _identity_base(item: str, lot: dict) -> str:
    started = str(lot.get("startTime") or lot.get("time_created") or "")
    return f"{_sig_base(item, lot)}:{started}"


def _identities(item: str, lots: list[dict]) -> list[str]:
    counts: dict[str, int] = {}
    result = []
    for lot in lots:
        base = _identity_base(item, lot)
        counts[base] = counts.get(base, 0) + 1
        count = counts[base]
        result.append(base if count == 1 else f"{base}:{count}")
    return result


def _price(lot: dict, key: str) -> int:
    value = _integer(lot.get(key))
    return value if value > 0 else 0


def _unit(total: int, amount: int) -> float | None:
    if total <= 0 or amount <= 0:
        return None
    return round(total / amount, 2)


class FastMonitor:
    def __init__(self, store, catalog, manager, cache_dir, log=None, history_store=None):
        self.store = store
        self.catalog = catalog
        self.manager = manager
        self.cache_dir = cache_dir
        self.log = log
        self.history_store = history_store
        self.interval = FAST_DEFAULT_INTERVAL
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._seen: dict[str, set[str]] = {}
        self._seen_order: dict[str, deque[str]] = {}
        self._cursors: dict[str, datetime | None] = {}
        self._initialized: set[str] = set()
        self._truncated: set[str] = set()
        self._events = deque(maxlen=500)
        self._seq = 0
        self.last_check: float | None = None
        self.last_error: str | None = None
        self.last_paused: str | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="fast-monitor")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check()
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
                if self.log:
                    self.log(f"Мониторинг новых лотов: {exc}")
            self._stop.wait(max(FAST_MIN_INTERVAL, int(self.interval)))

    def _fast_items(self, config: dict) -> list[str]:
        rules = config.get("item_rules") or {}
        items = []
        for item in config.get("watchlist") or []:
            rule = rules.get(item) or {}
            if rule.get("fast"):
                items.append(item)
        return items[:FAST_MAX_ITEMS]

    def _remember(self, item: str, identities: list[str]) -> None:
        seen = self._seen.setdefault(item, set())
        order = self._seen_order.setdefault(item, deque())
        for identity in identities:
            if identity in seen:
                continue
            seen.add(identity)
            order.append(identity)
            if len(order) > FAST_SEEN_LIMIT:
                oldest = order.popleft()
                seen.discard(oldest)

    def _fetch_item(self, client, item: str, initialized: bool, cursor: datetime | None,
                    seen: set[str]) -> tuple[str, list[dict], bool, bool, Exception | None]:
        if not initialized:
            try:
                data = client.get_lots(
                    item, limit=FAST_PAGE_SIZE, offset=0, sort="time_created", order="desc",
                    additional=True, force=True,
                )
                return item, list(data.get("lots") or []), True, False, None
            except Exception as exc:
                return item, [], False, False, exc

        lots: list[dict] = []
        offset = 0
        previous_marker = None
        for _ in range(FAST_MAX_PAGES):
            try:
                data = client.get_lots(
                    item, limit=FAST_PAGE_SIZE, offset=offset, sort="time_created", order="desc",
                    additional=True, force=True,
                )
            except Exception as exc:
                return item, lots, False, False, exc
            page = list(data.get("lots") or [])
            page_identities = _identities(item, page)
            marker = json.dumps(page, sort_keys=True, ensure_ascii=False, default=str)
            if marker and marker == previous_marker:
                return item, lots, True, False, None
            lots.extend(page)
            offset += len(page)
            total = _integer(data.get("total"))
            if not page or len(page) < FAST_PAGE_SIZE or (total > 0 and offset >= total):
                return item, lots, True, False, None

            starts = [_start_time(lot) for lot in page]
            known_starts = [value for value in starts if value is not None]
            oldest = min(known_starts) if known_starts else None
            if cursor is not None and oldest is not None and oldest < cursor:
                return item, lots, True, False, None

            previous_marker = marker
            if page_identities and all(identity in seen for identity in page_identities):
                if cursor is None or oldest is None or oldest < cursor:
                    return item, lots, True, False, None
        return item, lots, False, True, None

    def _event(self, item: str, lot: dict, identity: str, now: datetime) -> dict | None:
        amount = _integer(lot.get("amount"))
        if amount <= 0:
            return None
        additional = lot.get("additional") if isinstance(lot.get("additional"), dict) else {}
        name = item
        if self.catalog is not None:
            if hasattr(self.catalog, "display_name"):
                name = self.catalog.display_name(item)
            else:
                meta = self.catalog.get(item)
                if meta:
                    names = meta.get("name") or {}
                    name = names.get("ru") or names.get("en") or item
        started = _start_time(lot)
        buyout = _price(lot, "buyoutPrice")
        current = _price(lot, "currentPrice")
        start_price = _price(lot, "startPrice")
        buyout_unit = _unit(buyout, amount)
        return {
            "at": now.isoformat(),
            "listed_at": started.isoformat() if started else None,
            "item": item,
            "name": name,
            "amount": amount,
            "buyout_total": buyout or None,
            "buyout_unit": buyout_unit,
            "unit": buyout_unit,
            "current_total": current or None,
            "current_unit": _unit(current, amount),
            "start_total": start_price or None,
            "start_unit": _unit(start_price, amount),
            "end_time": lot.get("endTime"),
            "qlt": additional.get("qlt"),
            "ptn": additional.get("ptn"),
            "signature": identity,
            "_sort": started.timestamp() if started else now.timestamp(),
        }

    def _check(self) -> None:
        config = self.store.snapshot()
        items = self._fast_items(config)
        if not items:
            with self._lock:
                self.last_paused = "нет предметов с мониторингом новых лотов"
            return
        if not config.get("demo") and not (config.get("client_id") and config.get("client_secret")):
            with self._lock:
                self.last_paused = "не заданы ключи API"
            return
        if config.get("demo") and not demo_credentials_configured():
            with self._lock:
                self.last_paused = "не заданы локальные ключи демо-API"
            return
        self.interval = max(
            FAST_MIN_INTERVAL,
            min(300, int(config.get("fast_interval_sec", FAST_DEFAULT_INTERVAL) or FAST_DEFAULT_INTERVAL)),
        )
        try:
            client = make_client(config, self.cache_dir)
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
                self.last_check = time.time()
            return

        with self._lock:
            active = set(items)
            for key in ("_seen", "_seen_order", "_cursors"):
                state = getattr(self, key)
                for item in list(state):
                    if item not in active:
                        del state[item]
            self._initialized.intersection_update(active)
            self._truncated.intersection_update(active)
            requests = [
                (
                    item,
                    item in self._initialized,
                    self._cursors.get(item),
                    set(self._seen.get(item, set())),
                )
                for item in items
            ]
            self.last_paused = None

        def fetch(request):
            item, initialized, cursor, seen = request
            return self._fetch_item(client, item, initialized, cursor, seen)

        with ThreadPoolExecutor(max_workers=min(FAST_MAX_ITEMS, len(items)), thread_name_prefix="lots") as pool:
            results = list(pool.map(fetch, requests))

        now = datetime.now(timezone.utc)
        pending = []
        errors = []
        with self._lock:
            for item, lots, complete, truncated, error in results:
                if error is not None:
                    errors.append(f"{item}: {error}")
                initialized = item in self._initialized
                cursor = self._cursors.get(item)
                seen = self._seen.get(item, set())
                identities = _identities(item, lots)
                if initialized:
                    for lot, identity in zip(lots, identities):
                        started = _start_time(lot)
                        if identity in seen:
                            continue
                        if cursor is not None and started is not None and started < cursor:
                            continue
                        event = self._event(item, lot, identity, now)
                        if event is not None:
                            pending.append(event)
                self._remember(item, identities)
                if complete and error is None:
                    starts = [_start_time(lot) for lot in lots]
                    known_starts = [value for value in starts if value is not None]
                    if known_starts:
                        latest = max(known_starts)
                        if cursor is None or latest > cursor:
                            self._cursors[item] = latest
                    elif item not in self._cursors:
                        self._cursors[item] = None
                    self._initialized.add(item)
                    self._truncated.discard(item)
                elif truncated and error is None:
                    self._truncated.add(item)

            pending.sort(key=lambda event: event["_sort"])
            for event in pending:
                event.pop("_sort", None)
                self._seq += 1
                event["id"] = self._seq
                self._events.appendleft(event)
            self.last_check = time.time()
            self.last_error = "; ".join(errors) if errors else None

    def snapshot(self) -> dict:
        config = self.store.snapshot()
        items = self._fast_items(config)
        interval = max(
            FAST_MIN_INTERVAL,
            min(300, int(config.get("fast_interval_sec", FAST_DEFAULT_INTERVAL) or FAST_DEFAULT_INTERVAL)),
        )
        with self._lock:
            return {
                "running": bool(self._thread and self._thread.is_alive()),
                "enabled": bool(items),
                "items": items,
                "interval": interval,
                "last_check": (
                    datetime.fromtimestamp(self.last_check, timezone.utc).isoformat()
                    if self.last_check else None
                ),
                "paused": self.last_paused,
                "error": self.last_error,
                "baseline": [item for item in items if item not in self._initialized],
                "truncated": sorted(self._truncated),
                "total": self._seq,
                "retained": len(self._events),
                "events": list(self._events),
            }
