"""Локальный журнал отправок, блокировка второго процесса и отчёт для Excel."""

from contextlib import contextmanager
import csv
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import os
from pathlib import Path
import sqlite3
import tempfile
import time

from pricing import D, KOP


@contextmanager
def single_instance(path):
    with path.open("a+b") as f:
        if path.stat().st_size == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError("Уже запущен экземпляр проекта для этого кабинета") from None
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Уже запущен экземпляр проекта для этого кабинета") from None
        yield  # ОС освобождает блокировку при закрытии файла или завершении процесса.


class State:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS report_job (id TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS writes (
                id INTEGER PRIMARY KEY, sku TEXT NOT NULL, old_price TEXT NOT NULL,
                new_price INTEGER NOT NULL, display TEXT NOT NULL, sent REAL NOT NULL,
                status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS writes_sku ON writes(sku, id);
        """)
        if "rule" not in {row[1] for row in self.db.execute("PRAGMA table_info(writes)")}:
            with self.db:
                self.db.execute("ALTER TABLE writes ADD COLUMN rule TEXT NOT NULL DEFAULT ''")

    def job(self):
        return self.db.execute("SELECT id, created FROM report_job LIMIT 1").fetchone()

    def set_job(self, rid, created):
        with self.db:
            self.db.execute("DELETE FROM report_job")
            self.db.execute("INSERT INTO report_job VALUES (?,?)", (rid, created))

    def clear_job(self):
        with self.db:
            self.db.execute("DELETE FROM report_job")

    def latest(self):
        rows = self.db.execute("""
            SELECT sku, old_price, new_price, display, sent, rule FROM writes
            WHERE id IN (SELECT MAX(id) FROM writes WHERE status != 'rejected' GROUP BY sku)
        """)
        return {sku: (D(old), new, D(display), sent, rule) for sku, old, new, display, sent, rule in rows}

    def reserve(self, decisions):
        ids = []
        with self.db:
            for p in decisions:
                cur = self.db.execute("""
                    INSERT INTO writes(sku,old_price,new_price,display,sent,rule,status) VALUES (?,?,?,?,?,?,'pending')
                """, (p.offer.sku, str(p.offer.current), p.new, str(p.offer.display), time.time(), pricing_rule(p)))
                ids.append(cur.lastrowid)
        return ids

    def finish(self, ids, status, message=""):
        with self.db:
            self.db.executemany("UPDATE writes SET status=?,message=? WHERE id=?",
                                [(status, message, i) for i in ids])

    def close(self):
        self.db.close()


def pricing_rule(p):
    return "/".join(str(D(v).normalize()) for v in (p.target, p.floor, p.pay, p.lower, p.upper))


def waiting(p, previous, now):
    if previous is None:
        return ""
    old, requested, displayed, sent_at, rule = previous
    if p.offer.current == old and now - sent_at < 1800:
        return "Предыдущая отправка ещё не подтверждена ценой кабинета"
    if p.offer.current == requested and p.floor <= requested and (not rule or rule == pricing_rule(p)):
        # При фиксированной промоцене на витрине деление на новый коэффициент
        # при каждом проходе иначе разгонит цену кабинета.
        change = requested - old
        response = p.offer.display - displayed
        same_direction = (p.new - requested) * change > 0
        expected_move = abs(displayed * change / old)
        if response == 0 or (same_direction and
                             (response * change < 0 or abs(response) < expected_move / 4)):
            return "Витрина ещё не отразила предыдущую коррекцию цены кабинета"
    return ""


def excel_value(value):
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value.quantize(KOP, rounding=ROUND_HALF_UP), "f").replace(".", ",")
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


HEADERS = ["SKU", "Прайс", "Обычная РРЦ", "AG расчёт ЛК", "AB минимум ЛК", "РРЦ по акции",
           "Цель витрины", "Нижний порог витрины", "Верхний порог витрины", "Мин. цена ЛК для расчёта",
           "Поправка Пэй, %", "Текущая цена ЛК", "На витрине от", "Оценка с Пэй",
           "Отклонение от цели, %", "Новая цена ЛК", "Зачёркнутая цена", "Прогноз с Пэй",
           "Действующий минимум акции Маркета", "Статус", "Причина", "Примечание"]


def write_csv(path, plans):
    # Замена целиком: Excel не увидит наполовину записанный расчёт.
    with tempfile.NamedTemporaryFile("w", encoding="utf-8-sig", newline="", dir=path.parent,
                                     prefix="plan_", suffix=".tmp", delete=False) as f:
        tmp = Path(f.name)
        writer = csv.writer(f, delimiter=";")
        writer.writerow(HEADERS)
        for p in plans:
            deviation = (p.observed / p.target - 1) * 100 if p.observed and p.target else None
            pay_pct = p.pay * 100 if p.pay is not None else None
            note = p.note
            if p.minimum and p.offer.bestseller and p.offer.bestseller < p.minimum:
                note = ". ".join(filter(None, [note, "Минимум действующей акции Маркета ниже AB"]))
            values = (p.offer.sku, p.group, p.regular, p.calculated, p.minimum, p.special,
                      p.target, p.lower, p.upper, p.floor, pay_pct, p.offer.current, p.offer.display,
                      p.observed, deviation, p.new, p.strike, p.forecast, p.offer.bestseller,
                      p.status, p.reason, note)
            writer.writerow(map(excel_value, values))
    try:
        tmp.replace(path)
    except PermissionError:  # Excel для Windows иногда удерживает открытый CSV.
        path = path.with_name(path.stem + datetime.now().strftime("_%Y%m%d_%H%M%S_%f.csv"))
        tmp.replace(path)
    return path
