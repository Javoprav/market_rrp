"""Контроль базовых цен Яндекс Маркета. Запуск: python main.py --help"""

import argparse
from collections import Counter
import configparser
from contextlib import closing
from dataclasses import dataclass, replace
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from zipfile import BadZipFile

from market_api import Market, MarketError, download, timestamp
from pay_workbook import export_pay_workbook
from price_status import check_price
from pricing import D, DataIssue, correct, estimate_pay, money, normal, number, plan
from runtime import State, single_instance, waiting, write_csv
from workbooks import extract_offers, load_catalog


ROOT = Path(__file__).resolve().parent
MAX_AGE = 30 * 60
READY = "К ОТПРАВКЕ"
LOG = logging.getLogger("rrp")


@dataclass(frozen=True)
class Settings:
    business: int
    unit: Path
    regular: Path
    promo: Path
    out: Path
    keyfile: Path
    interval: int
    tolerance: D
    promo_policy: str
    publish: bool
    allow_missing_unit: bool = False

    @classmethod
    def read(cls, path):
        ini = configparser.ConfigParser(interpolation=None)
        with path.open(encoding="utf-8-sig") as f:
            ini.read_file(f)
        s = ini["market"]

        def local(key):
            return (path.parent / Path(os.path.expandvars(s[key])).expanduser()).resolve()

        tolerance = number(s["below_rrp_percent"])
        if tolerance is None or not 0 <= tolerance < 100:
            raise DataIssue("below_rrp_percent должен быть от 0 до 100 (исключая 100)")
        policy = s["promo_policy"].strip().lower()
        if policy not in ("promo", "higher"):
            raise DataIssue("promo_policy должен быть promo или higher")
        interval = s.getint("interval_minutes")
        if interval < 2:
            raise DataIssue("Минимальный интервал заказа отчётов без подписки — 2 минуты")
        if s.getint("business_id") < 1:
            raise DataIssue("business_id должен быть положительным целым")
        return cls(s.getint("business_id"), local("unit_file"), local("regular_file"), local("promo_file"),
                   local("output_dir"), local("key_file"), interval, tolerance / 100, policy,
                   s.getboolean("publish"), s.getboolean("allow_missing_unit", fallback=False))

    def key(self):
        key = os.getenv("YANDEX_MARKET_API_KEY", "").strip()
        if not key and self.keyfile.is_file():
            key = self.keyfile.read_text(encoding="utf-8-sig").strip()
        if not key or len(key.splitlines()) != 1:
            raise DataIssue("Укажите API-Key одной строкой в market_key.txt или в YANDEX_MARKET_API_KEY")
        return key

    def versions(self):
        versions = []
        for path in (self.unit, self.regular, self.promo):
            st = path.stat()
            versions.append((st.st_size, st.st_mtime_ns))
        return tuple(versions)


def hold(p, why):
    p.status, p.reason = "ОЖИДАНИЕ", why


def prepare(p, live, report_at):
    if not live:
        hold(p, "API не подтвердил цену SKU")
        return None
    if live.get("currencyId") != "RUR":
        hold(p, "API не подтвердил валюту RUR")
        return None
    if money(live.get("value")) != p.offer.current:
        hold(p, "Цена в кабинете уже отличается от отчёта")
        return None
    updated = timestamp(live.get("updatedAt"))
    if updated is not None and updated > report_at:
        hold(p, "Цена кабинета обновлена после заказа отчёта")
        return None
    raw_min = live.get("minimumForBestseller")
    existing = money(raw_min)
    if (raw_min is not None and existing is None) or (p.offer.bestseller and existing != p.offer.bestseller):
        hold(p, "Действующий минимум для Бестселлеров изменился или не распознан")
        return None
    price = {"value": p.new, "currencyId": "RUR", "discountBase": p.strike}
    # При пропуске поля Маркет удаляет прежний минимум для Бестселлеров.
    if existing is not None:
        price["minimumForBestseller"] = int(existing) if existing == int(existing) else float(existing)
        p.offer = replace(p.offer, bestseller=existing)
    return {"offerId": p.offer.sku, "price": price}


def send(api, state, entries, fresh):
    if not entries:
        return
    fresh()
    plans = [p for p, _ in entries]
    ids = state.reserve(plans)  # Зафиксировать попытку до передачи управления сети.
    try:
        api.update([item for _, item in entries])
    except MarketError as exc:
        rejected = 400 <= exc.code < 500 and exc.code != 408
        state.finish(ids, "rejected" if rejected else "unknown", str(exc))
        if exc.code in (400, 422) and len(entries) > 1:
            mid = len(entries) // 2
            send(api, state, entries[:mid], fresh)
            send(api, state, entries[mid:], fresh)
            return
        for p in plans:
            p.status = "ОТКЛОНЕНО" if rejected else "ОТВЕТ НЕ ПОЛУЧЕН"
            p.reason = str(exc)
        if exc.code in (400, 422):
            LOG.warning("%s: %s", plans[0].offer.sku, exc)
            return
        raise
    state.finish(ids, "accepted")
    for p in plans:
        p.status = "ПРИНЯТО API"


def reconcile(api, state, plans, report_at, publish, fresh, catalog):
    quarantine = api.quarantine()
    previous = state.latest()
    fresh()
    responses = state.learn(plans, previous, report_at, quarantine)
    candidates = []
    now = time.time()
    for p in plans:
        if p.offer.sku in quarantine:
            hold(p, "Карантин по цене в кабинете Маркета")
        elif p.status == READY:
            response = responses.get(p.offer.sku)
            if response is not None:
                profile = catalog.promo_profile if p.group == "Акционный" else catalog.regular_profile
                correct(p, profile, response)
            if p.status != READY:
                continue
            reason = waiting(p, previous.get(p.offer.sku), now)
            if reason:
                hold(p, reason)
            else:
                candidates.append(p)
    for start in range(0, len(candidates), 200):
        fresh()
        batch = candidates[start:start + 200]
        snapshot = api.prices([p.offer.sku for p in batch])
        entries = []
        for p in batch:
            item = prepare(p, snapshot.get(p.offer.sku), report_at)
            if item is not None:
                entries.append((p, item))
        if publish:
            send(api, state, entries, fresh)


def cycle(cfg, api, state, offline, publish, save_report=None, pay_workbook=None):
    versions = cfg.versions()
    catalog = load_catalog(cfg.unit, cfg.regular, cfg.promo, allow_missing_unit=cfg.allow_missing_unit)
    if offline is not None:
        offers = extract_offers(offline, cfg.business, offline=True)
        report_at = None
        mode = "offline"
    else:
        url, report_at = api.report(state, MAX_AGE)
        with download(url) as f:
            if save_report is not None:
                with save_report.open("xb") as target:
                    shutil.copyfileobj(f, target)
                f.seek(0)
                LOG.info("Отчёт Маркета сохранён: %s", save_report.resolve())
            offers = extract_offers(f, cfg.business)
        mode = "live" if publish else "preview"
    pay_rate = estimate_pay([offer for offer in offers if normal(offer.sku) not in catalog.promo.aliases])
    if pay_rate is not None:
        LOG.info("Медианная скидка Пэй для основного прайса: %s%%", (pay_rate * 100).normalize())
    plans = plan(offers, catalog, cfg.tolerance, cfg.promo_policy,
                 pay_rate=pay_rate, allow_missing_unit=cfg.allow_missing_unit)

    def fresh():
        if cfg.versions() != versions:
            raise DataIssue("Книга Excel изменилась во время расчёта. Нужен новый цикл")
        if report_at is not None and time.time() - report_at > MAX_AGE:
            raise DataIssue("Истекли 30 минут с запроса отчёта. Нужен новый цикл")

    try:
        fresh()
        if offline is None:
            reconcile(api, state, plans, report_at, publish, fresh, catalog)
    except Exception:
        for p in plans:
            if p.status == READY:
                hold(p, "Цикл прерван до отправки или проверки. См. market.log")
        raise
    finally:
        result = write_csv(cfg.out / f"plan_{mode}.csv", plans)
        counts = Counter(p.status for p in plans)
        LOG.info("%s | %s | %s", mode, ", ".join(f"{k} {v}" for k, v in counts.items()), result)

    if pay_workbook is not None:
        if pay_rate is None:
            raise DataIssue("Для записи B5 нужны цены с Пэй и без Пэй хотя бы по трём разным SKU основного прайса")
        fresh()
        export_pay_workbook(cfg.regular, pay_workbook, pay_rate)
        LOG.info("Книга с обновлённой скидкой Пэй сохранена: %s", pay_workbook.resolve())


def options():
    cli = argparse.ArgumentParser(description="Поддержание РРЦ в кабинете Яндекс Маркета")
    cli.add_argument("--config", type=Path, default=ROOT / "settings.ini", help="путь к settings.ini")
    cli.add_argument("--offline", nargs="?", type=str, const="", metavar="XLSX",
                     help="один локальный расчёт по выгрузке, без токена и публикации")
    cli.add_argument("--once", action="store_true", help="выполнить один цикл и завершить")
    cli.add_argument("--save-report", type=Path, metavar="XLSX",
                     help="сохранить исходный отчёт API в новый файл при --preview --once")
    cli.add_argument("--pay-workbook", type=Path, metavar="XLSX",
                     help="сохранить копию основного прайса с обновлённой B5 при --offline или --preview --once")
    group = cli.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="публиковать базовые цены")
    group.add_argument("--preview", action="store_true", help="только рассчитать по свежему отчёту API")
    group.add_argument("--check-price", metavar="SKU", help="проверить текущую базовую цену одного SKU через API")
    args = cli.parse_args()
    if args.offline is not None and args.apply:
        cli.error("--offline и --apply несовместимы")
    if args.check_price is not None:
        args.check_price = args.check_price.strip()
        if not args.check_price or args.offline is not None:
            cli.error("--check-price требует непустой SKU и запускается без --offline")
    if args.save_report is not None and (args.offline is not None or not (args.preview and args.once)):
        cli.error("--save-report требует --preview --once без --offline")
    if args.pay_workbook is not None and args.offline is None and not (args.preview and args.once):
        cli.error("--pay-workbook требует --offline или --preview --once")
    return args


def main():
    args = options()
    cfg = Settings.read(args.config.resolve())
    state_path = cfg.out / f"state_{cfg.business}.sqlite3"
    if args.check_price is not None:
        check_price(Market(cfg.key(), cfg.business), cfg.business, state_path, args.check_price)
        return 0
    offline = None if args.offline is None else (Path(args.offline).resolve() if args.offline else cfg.regular)
    publish = offline is None and not args.preview and (args.apply or cfg.publish)
    api = None if offline is not None else Market(cfg.key(), cfg.business)
    cfg.out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), RotatingFileHandler(cfg.out / "market.log",
                                  maxBytes=2_000_000, backupCount=3, encoding="utf-8")])
    mode = "локальный расчёт" if offline else ("ПУБЛИКАЦИЯ" if publish else "просмотр по API")
    LOG.info("Кабинет %s | %s", cfg.business, mode)
    with single_instance(cfg.out / f"run_{cfg.business}.lock"), closing(State(state_path)) as state:
        while True:
            start = time.monotonic()
            try:
                cycle(cfg, api, state, offline, publish, args.save_report, args.pay_workbook)
            except (MarketError, OSError, ValueError, KeyError, BadZipFile, sqlite3.Error) as exc:
                LOG.error("%s", exc)
                if args.once or offline is not None:
                    return 1
            except Exception:
                LOG.exception("Цикл прерван")
                if args.once or offline is not None:
                    return 1
            if args.once or offline is not None:
                return 0
            # Один процесс, один отчёт за такт. Долгий цикл не создаёт очередь заданий.
            period = cfg.interval * 60
            time.sleep(period - (time.monotonic() - start) % period)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Работа остановлена.")
    except (RuntimeError, ValueError, OSError, KeyError, configparser.Error, sqlite3.Error) as error:
        print(f"Ошибка запуска: {error}", file=sys.stderr)
        sys.exit(1)

