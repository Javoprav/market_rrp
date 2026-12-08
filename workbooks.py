"""Чтение сохранённых значений Excel. Исходные книги открываются только для чтения."""

from contextlib import contextmanager
from itertools import islice
from openpyxl import load_workbook

from pricing import Catalog, D, DataIssue, Lookup, Offer, Profile, Unit, display_low, money, number, sku_text


@contextmanager
def book(source):
    wb = load_workbook(source, read_only=True, data_only=True, keep_links=False)
    try:
        yield wb
    finally:
        wb.close()


def label(value):
    return " ".join(str(value or "").casefold().replace("ё", "е").replace("*", "").split()).strip(" :")


PAY_WITHOUT = ("на витрине без пэй", "цена без пэй", "цена на витрине без пэй",
               "на витрине без яндекс пэй", "цена без яндекс пэй", "цена на витрине без яндекс пэй")
PAY_WITH = ("на витрине с пэй", "цена с пэй", "цена на витрине с пэй",
            "на витрине с яндекс пэй", "цена с яндекс пэй", "цена на витрине с яндекс пэй")


def read_profile(wb):
    s = wb["Расчёт"]
    rows = list(s.iter_rows(min_row=3, max_row=7, max_col=2, values_only=True))
    reserve, upper, raw_pay, _, strike = (r[1] for r in rows)
    pay = number(str(raw_pay).rstrip("%"))
    if pay is not None and (pay > 1 or str(raw_pay).endswith("%")):
        pay /= 100
    reserve, upper, strike = number(reserve), number(upper), number(strike)
    if (pay is None or not 0 <= pay < 1 or reserve is None or not 0 <= reserve < 1
            or upper is None or not 0 <= upper < 1 or strike is None or not D("1.053") <= strike <= 100):
        raise DataIssue("Проверьте лист «Расчёт», значения B3, B4, B5 и B7")
    return Profile(pay, upper, reserve, strike)


def unit_table(wb, *, allow_missing_unit=False):
    sheet = next((s for s in wb if label(s.title) == "полный расчет"), None)
    if sheet is None:
        raise DataIssue("В юнитке отсутствует лист «Полный Расчет»")
    rows = sheet.iter_rows(max_col=33, values_only=True)
    for row in islice(rows, 25):
        if label(row[10]) == "ррц" and "минимальная цена" in label(row[27]):
            if "мин" not in label(row[32]) or "кабинет" not in label(row[2]):
                raise DataIssue("Проверьте столбцы C и AG листа «Полный Расчет»")
            break
    else:
        raise DataIssue("Не найдены заголовки K и AB листа «Полный Расчет»")
    lookup = Lookup("юнитка")
    for r in rows:
        sku = sku_text(r[2])
        if sku:
            lookup.add(sku, Unit(money(r[10]), money(r[27]), money(r[32])))
    if not allow_missing_unit:
        if not lookup.values:
            raise DataIssue("В юнитке нет SKU")
        if not any(item.minimum and item.calculated for item in lookup.values.values()):
            raise DataIssue("Нет сохранённых чисел AB и AG. Пересчитайте юнитку в Excel и сохраните файл")
    return lookup


def price_table(wb, name, *, promo=False):
    table = Lookup(name)
    rows = wb[name].iter_rows(max_col=5, values_only=True)
    for r in islice(rows, 25):
        if label(r[0]) == "артикул" and label(r[4]) in {"цена рц", "акционная"}:
            break
    else:
        raise DataIssue(f"В листе «{name}» отсутствуют артикул или цены D/E")
    for r in rows:
        sku = sku_text(r[0])
        if sku:
            value = money(r[4]) or money(r[3])
            if promo:
                table.add(sku, value if value is not None else D(0))  # SKU есть в акции даже при пустой цене.
            elif value is not None:
                table.add(sku, value)
    return table


def load_catalog(unit_path, regular_path, promo_path, *, allow_missing_unit=False):
    with book(unit_path) as wb:
        units = unit_table(wb, allow_missing_unit=allow_missing_unit)
    with book(regular_path) as wb:
        regular_profile = read_profile(wb)
        refs = [price_table(wb, name) for name in ("РРЦ-1С", "РРЦ") if name in wb.sheetnames]
        if "Комплекты" in wb.sheetnames:
            sets = Lookup("Комплекты")
            for r in wb["Комплекты"].iter_rows(min_row=2, max_col=20, values_only=True):
                sku, total = sku_text(r[0]), money(r[19])
                if sku and total is not None:
                    sets.add(sku, total)
            refs.append(sets)
    with book(promo_path) as wb:
        promo_profile = read_profile(wb)
        promo = price_table(wb, "РРЦ", promo=True)
    return Catalog(units, refs, promo, regular_profile, promo_profile)


def extract_offers(source, business, *, offline=False):
    with book(source) as wb:
        if offline and "Выгрузка_Яндекса" in wb.sheetnames:
            sheets = ["Выгрузка_Яндекса"]
        else:
            if "Расчёт" in wb.sheetnames:
                raise DataIssue("В режиме API ожидается свежий отчёт Маркета")
            sheets = ["Список товаров"] if "Список товаров" in wb.sheetnames else wb.sheetnames
        for name in sheets:
            sheet = wb[name]
            # Маркет может дописать товары после сохранения размеров листа в XLSX.
            sheet.reset_dimensions()
            rows = sheet.iter_rows(values_only=True)
            for row in islice(rows, 40):
                if row and label(row[0]) == "id кабинета" and len(row) > 1:
                    if sku_text(row[1]) != str(business):
                        raise DataIssue("ID кабинета в отчёте отличается от settings.ini")
                idx = {label(v): i for i, v in enumerate(row) if v is not None}
                without = next((name for name in PAY_WITHOUT if name in idx), None)
                if {"ваш sku", "цена"} <= idx.keys() and ("на витрине" in idx or without):
                    if "цена в магазине" in idx:
                        raise DataIssue("Получен отчёт с магазинными ценами, ожидаются базовые цены кабинета")
                    break
            else:
                continue
            with_pay = next((name for name in PAY_WITH if name in idx), None)
            offers = []
            for row in rows:
                def field(key):
                    j = idx.get(key)
                    return row[j] if j is not None and j < len(row) else None

                sku = sku_text(field("ваш sku"))
                if not sku or sku.casefold().startswith(("уникальный идентификатор товара", "ваш идентификатор товара")):
                    continue
                currency = label(field("валюта"))
                err = sku_text(field("критичные ошибки"))
                if currency and currency not in {"rur", "rub", "₽", "руб", "руб.", "рубль", "российский рубль",
                                                  "российские рубли", "российский рубль (rub)", "рубль рф"}:
                    err = f"Неизвестная валюта строки отчёта ({currency})"
                without_price = display_low(field(without), exact=True)
                with_price = display_low(field(with_pay), exact=True) if without_price is not None else None
                if with_price is not None and with_price > without_price:
                    with_price = None
                display = without_price or display_low(field("на витрине")) or display_low(field(without))
                offers.append(Offer(sku, display_low(field("цена")), display,
                                    money(field("минимум для акции")), err,
                                    display_is_without_pay=without_price is not None, display_with_pay=with_price))
            if not offers:
                raise DataIssue("В отчёте цен нет товаров")
            return offers
    raise DataIssue("В отчёте не найдены колонки «Ваш SKU», «Цена» и «На витрине»")

