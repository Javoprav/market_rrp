"""Проверка опубликованной цены одного SKU и чтение локального журнала."""

from contextlib import closing
from datetime import datetime
import sqlite3
import sys

from market_api import MarketError, timestamp
from pricing import money


ATTEMPT_STATUS = {
    "accepted": "ПРИНЯТО API",
    "rejected": "ОТКЛОНЕНО",
    "unknown": "ОТВЕТ НЕ ПОЛУЧЕН",
    "pending": "ИТОГ ЕЩЁ НЕ ЗАПИСАН",
}


def local_time(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(sep=" ", timespec="seconds")


def last_price_attempt(path, sku):
    if not path.is_file():
        return None, None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('writes', 'price_feedback')"
        )}
        if "writes" not in tables:
            return None, None
        attempt = db.execute("""
            SELECT id, old_price, new_price, display, sent, status FROM writes
            WHERE sku = ? ORDER BY id DESC LIMIT 1
        """, (sku,)).fetchone()
        feedback = None
        if attempt is not None and "price_feedback" in tables:
            feedback = db.execute("""
                SELECT observed_at, display_after FROM price_feedback WHERE write_id = ?
            """, (attempt[0],)).fetchone()
        return attempt, feedback


def check_price(api, business, journal, sku):
    live = api.prices([sku]).get(sku, {})
    current = money(live.get("value"))
    if current is None or live.get("currencyId") != "RUR":
        raise MarketError(f"API не вернул базовую цену в рублях для SKU {sku}")

    print(f"Кабинет {business} | SKU {sku}")
    print(f"Текущая базовая цена по API: {current:f} ₽")
    updated = timestamp(live.get("updatedAt"))
    if updated is not None:
        print(f"Время обновления базовой цены по API: {local_time(updated)}")

    try:
        attempt, feedback = last_price_attempt(journal, sku)
    except sqlite3.Error as error:
        print(f"Не удалось прочитать локальный журнал: {error}", file=sys.stderr)
        return
    if attempt is None:
        print("В локальном журнале нет отправок для этого SKU.")
        return

    _, old, requested, display, sent, status = attempt
    print(f"Последняя отправка: {old} ₽ → {requested} ₽ | {ATTEMPT_STATUS.get(status, status)} | {local_time(sent)}")
    if current == requested:
        print("Цена в кабинете совпадает с последней отправленной ценой.")
    elif current == money(old):
        print("API показывает цену, которая была в отчёте перед отправкой.")
    else:
        print("Цена в кабинете отличается от последней отправленной цены.")
    if feedback is not None:
        observed_at, display_after = feedback
        print(f"Витрина по сохранённому отчёту: {display} ₽ → {display_after} ₽ | {local_time(observed_at)}")
    else:
        print("Для этой отправки пока нет сохранённого наблюдения витрины.")
