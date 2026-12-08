"""Локальный журнал отправок, блокировка второго процесса и отчёт для Excel."""

from collections import defaultdict
from contextlib import contextmanager
import csv
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import os
from pathlib import Path
import sqlite3
from statistics import median
import tempfile
import time

from pricing import D, KOP, ONE


FEEDBACK_WINDOW = 60 * 60
HISTORY_WINDOW = 30 * 24 * 60 * 60
MIN_SAMPLES = 3
MAX_SAMPLES = 9


@dataclass(frozen=True)
class Write:
    id: int
    old: D
    requested: int
    displayed: D
    sent_at: float
    rule: str
    status: str
    context: str | None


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
                status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',
                feedback_context TEXT
            );
            CREATE INDEX IF NOT EXISTS writes_sku ON writes(sku, id);
            CREATE TABLE IF NOT EXISTS price_feedback (
                write_id INTEGER PRIMARY KEY REFERENCES writes(id),
                observed_at REAL NOT NULL, display_after TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS price_feedback_observed_at ON price_feedback(observed_at);
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(writes)")}
        with self.db:
            if "rule" not in columns:
                self.db.execute("ALTER TABLE writes ADD COLUMN rule TEXT NOT NULL DEFAULT ''")
            if "feedback_context" not in columns:
                self.db.execute("ALTER TABLE writes ADD COLUMN feedback_context TEXT")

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
            SELECT sku, id, old_price, new_price, display, sent, rule, status, feedback_context FROM writes
            WHERE id IN (SELECT MAX(id) FROM writes WHERE status != 'rejected' GROUP BY sku)
        """)
        return {sku: Write(id_, D(old), new, D(display), sent, rule, status, context)
                for sku, id_, old, new, display, sent, rule, status, context in rows}

    def learn(self, plans, previous, report_at, quarantine):
        comparable = {p.offer.sku: p for p in plans if p.observed and p.offer.sku not in quarantine}
        observations = []
        for sku, p in comparable.items():
            write = previous.get(sku)
            if (write is None or write.status != "accepted" or p.offer.current != write.requested
                    or not 0 < report_at - write.sent_at <= FEEDBACK_WINDOW
                    or write.rule != pricing_rule(p) or write.context != feedback_context(p)):
                continue
            if display_response(write.old, write.requested, write.displayed, p.offer.display) is not None:
                observations.append((write.id, report_at, str(p.offer.display)))
        if observations:
            with self.db:
                self.db.executemany("""
                    INSERT INTO price_feedback (write_id, observed_at, display_after) VALUES (?, ?, ?)
                    ON CONFLICT(write_id) DO NOTHING
                """, observations)

        # Только для SKU, по которым в этом цикле нужен новый расчёт.
        candidates = {sku: p for sku, p in comparable.items()
                      if p.new is not None and p.new != p.offer.current}
        if not candidates:
            return {}
        signatures = {sku: (pricing_rule(p), feedback_context(p), p.offer.display / p.offer.current)
                      for sku, p in candidates.items()}
        rows = self.db.execute("""
            SELECT w.sku, w.rule, w.feedback_context, w.old_price, w.new_price, w.display, f.display_after
            FROM price_feedback AS f JOIN writes AS w ON w.id = f.write_id
            WHERE f.observed_at BETWEEN ? AND ? AND w.status = 'accepted'
            ORDER BY f.observed_at DESC
        """, (report_at - HISTORY_WINDOW, report_at))
        samples = defaultdict(list)
        for sku, rule, context, old, requested, before, after in rows:
            signature = signatures.get(sku)
            if signature is None or signature[:2] != (rule, context) or len(samples[sku]) >= MAX_SAMPLES:
                continue
            old, before = D(old), D(before)
            factor = display_response(old, requested, before, D(after))
            if factor is not None and abs(before / old - signature[2]) <= signature[2] * D("0.15"):
                samples[sku].append(factor)
        return {sku: factor for sku, values in samples.items()
                if (factor := learned_response(values)) is not None}

    def reserve(self, decisions):
        ids = []
        with self.db:
            for p in decisions:
                cur = self.db.execute("""
                    INSERT INTO writes(sku, old_price, new_price, display, sent, rule, feedback_context, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                """, (p.offer.sku, str(p.offer.current), p.new, str(p.offer.display), time.time(), pricing_rule(p),
                      feedback_context(p)))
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


def feedback_context(p):
    bestseller = p.offer.bestseller.normalize() if p.offer.bestseller is not None else ""
    context = f"{p.group}/{bestseller}"
    return f"{context}/без пэй" if p.offer.display_is_without_pay else context


def display_response(old, requested, before, after):
    if old <= 0 or before <= 0 or after <= 0:
        return None
    base_change = requested - old
    if abs(base_change) < old * D("0.01"):
        return None
    factor = (after - before) * old / (base_change * before)
    return factor if D("0.5") <= factor <= D(2) else None


def learned_response(samples):
    if len(samples) < MIN_SAMPLES:
        return None
    typical = median(samples)
    if any(abs(sample - typical) > typical / 4 for sample in samples):
        return None
    # Приближаем оценку к исходной формуле и ограничиваем изменение шага.
    factor = max(D("0.8"), min(D(4) / 3, (ONE + typical) / 2))
    if abs(factor - ONE) < D("0.05"):
        return None
    return factor


def waiting(p, previous, now):
    if previous is None:
        return ""
    old, requested, displayed = previous.old, previous.requested, previous.displayed
    if p.offer.current == old and now - previous.sent_at < 1800:
        return "Предыдущая отправка ещё не подтверждена ценой кабинета"
    if (p.offer.current == requested and p.floor <= requested
            and (not previous.rule or previous.rule == pricing_rule(p))):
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
            if p.unit_fallback:
                unit_note = "Витрина от РРЦ без допуска вниз"
                if p.minimum is None or p.calculated is None:
                    unit_note += ". При неполных AB/AG цена ЛК только повышается"
                note = ". ".join(filter(None, [note, unit_note]))
            if p.observed is not None and p.offer.pay_discount is not None:
                note = ". ".join(filter(None, [note, "Фактическая цена с Пэй из отчёта"]))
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

