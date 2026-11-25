"""Клиент Partner API. Формирует отчёт FILE с ценой «На витрине»."""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import shutil
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


API = "https://api.partner.market.yandex.ru/v2/"


class MarketError(RuntimeError):
    def __init__(self, message, code=0):
        super().__init__(message)
        self.code = code


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_seconds(raw, fallback):
    if raw:
        try:
            return max(0, float(raw))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return fallback


def timestamp(value):
    if not value:
        return None
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Время API без часового пояса")
    return dt.timestamp()


class Market:
    def __init__(self, key, business):
        self.key = key
        self.prefix = f"businesses/{business}/"
        self.business = business
        self.opener = build_opener(NoRedirect())

    def call(self, path, body=None, *, params=None, retry=True):
        url = API + path
        if params:
            url += "?" + urlencode(params)
        data = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request = Request(url, data=data, headers={"Api-Key": self.key, "Content-Type": "application/json",
                                                   "Accept": "application/json", "User-Agent": "MarketRRP/1.0"})
        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=40) as response:
                    result = json.load(response, parse_float=Decimal)
            except HTTPError as exc:
                with exc:
                    try:
                        errors = json.loads(exc.read(8192)).get("errors", [])
                    except (ValueError, AttributeError):
                        errors = []
                details = ", ".join(str(e.get("message", e.get("code", ""))) for e in errors if isinstance(e, dict))
                delay = retry_seconds(exc.headers.get("Retry-After"), 4 * (attempt + 1))
                if retry and attempt < 2 and exc.code in (420, 429, 500, 502, 503, 504) and delay <= 60:
                    time.sleep(delay)
                    continue
                raise MarketError(f"HTTP {exc.code} ({path}). {details}".rstrip(), exc.code) from None
            except (OSError, URLError, HTTPException, ValueError) as exc:
                if retry and attempt < 2:
                    time.sleep(3 * (attempt + 1))
                    continue
                raise MarketError(f"Не получен ответ API ({path}, {type(exc).__name__})") from None
            if not isinstance(result, dict):
                raise MarketError(f"Неизвестный ответ API ({path})")
            if result.get("status") != "OK" or result.get("errors"):
                raise MarketError(f"Ошибка API ({path}): {str(result.get('errors', ''))[:400]}")
            return result.get("result", {})
        raise AssertionError("Недостижимая ветвь")

    def pages(self, endpoint, body, limit):
        seen = set()
        params = {"limit": limit}
        while True:
            result = self.call(self.prefix + endpoint, body, params=params)
            if not isinstance(result.get("offers"), list):
                raise MarketError(f"У ответа {endpoint} отсутствует список offers")
            yield from result["offers"]
            token = (result.get("paging") or {}).get("nextPageToken")
            if not token:
                return
            if token in seen:
                raise MarketError(f"Маркет повторил страницу {endpoint}")
            seen.add(token)
            params["pageToken"] = token

    def quarantine(self):
        return {row["offerId"] for row in self.pages("price-quarantine", {}, 200)}

    def prices(self, ids):
        result = {}
        for obj in self.pages("offer-prices", {"offerIds": ids}, 200):
            sku = obj["offerId"]
            if sku in result:
                raise MarketError(f"Две цены API для SKU {sku}")
            result[sku] = obj.get("price") or {}
        return result

    def update(self, items):
        self.call(self.prefix + "offer-prices/updates", {"offers": items}, retry=False)

    def report(self, state, max_age):
        job = state.job()
        if job is None:
            started = time.time()
            result = self.call("reports/goods-prices/generate", {"businessId": self.business},
                               params={"format": "FILE"}, retry=False)
            rid = result.get("reportId")
            if not rid:
                raise MarketError("Маркет не вернул reportId")
            state.set_job(rid, started)
        else:
            rid, started = job
        deadline = time.monotonic() + 240
        while True:
            try:
                info = self.call("reports/info/" + quote(rid, safe=""))
            except MarketError as exc:
                if exc.code == 404:
                    state.clear_job()
                raise
            age_from = timestamp(info.get("generationRequestedAt")) or started
            status = info.get("status")
            if status == "DONE" and info.get("file"):
                state.clear_job()
                if time.time() - age_from > max_age:
                    raise MarketError("Отчёт устарел, в следующем цикле будет заказан новый")
                return info["file"], age_from
            if status not in ("PENDING", "PROCESSING") or info.get("subStatus") == "NO_DATA":
                state.clear_job()
                raise MarketError(f"Отчёт Маркета: {status}, {info.get('subStatus', '')}")
            if time.time() - started > 3600:
                state.clear_job()
                raise MarketError("Маркет формирует отчёт более часа. Следующий цикл запросит новый")
            if time.monotonic() >= deadline:
                raise MarketError("Отчёт ещё формируется. Следующий цикл продолжит проверку по reportId")
            delay = max(5, min(25, float(info.get("estimatedGenerationTime") or 5000) / 1000))
            time.sleep(delay)


@contextmanager
def download(url):
    if urlsplit(url).scheme != "https":
        raise MarketError("Маркет вернул некорректную ссылку на отчёт")
    # Отдельный запрос к подписанной ссылке. Заголовок Api-Key остаётся на хосте Partner API.
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as dest:
        try:
            with urlopen(url, timeout=60) as response:
                shutil.copyfileobj(response, dest)
        except (OSError, HTTPException) as exc:
            raise MarketError(f"Ошибка скачивания отчёта ({type(exc).__name__})") from None
        dest.seek(0)
        yield dest
