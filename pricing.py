"""Расчёт цен. Денежные суммы в рублях, доли в диапазоне 0…1."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import re
from statistics import median
from typing import Generic, TypeVar


D = Decimal
ONE = D(1)
KOP = D("0.01")
T = TypeVar("T")
LOOKALIKE = str.maketrans("АВСЕНКМОРТХ", "ABCEHKMOPTX")
NUMBER = r"[0-9]+(?:[,.][0-9]+)?"
RANGE = re.compile(rf"({NUMBER})(?:(?:[-–—−]|до)({NUMBER}))?")


class DataIssue(ValueError):
    pass


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        raw = "".join(str(value).split()).replace(",", ".")
        n = D(raw)
        return n if n.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def money(value):
    n = number(value)
    if n is None or n <= 0:
        return None
    # Excel хранит, например, 11924 рубля как 11924.000000000002.
    nearest = n.to_integral_value()
    return nearest if nearest > 0 and abs(n - nearest) < D("0.0000001") else n


def ceiling(n):
    return int(n.to_integral_value(rounding=ROUND_CEILING))


def display_low(value, *, exact=False):
    if isinstance(value, (int, float, D)):
        return money(value)
    text = "".join(str(value or "").casefold().split())
    for suffix in ("рублей", "рубля", "рубль", "руб.", "руб", "₽", "rur", "rub"):
        text = text.replace(suffix, "")
    m = RANGE.fullmatch(text.removeprefix("от"))
    if not m or (exact and (text.startswith("от") or m[2] is not None)):
        return None
    low = money(m[1])
    if m[2] and (low is None or (money(m[2]) or D(0)) < low):
        return None
    return low


def sku_text(value):
    return "" if value is None else str(value).strip()


def normal(sku):
    return re.sub(r"[\s./_\-]+", "", sku.upper().translate(LOOKALIKE))


class Lookup(Generic[T]):
    """Точное совпадение важнее похожего написания. Коллизии видны в отчёте."""

    def __init__(self, label):
        self.label = label
        self.values: dict[str, T] = {}
        self.conflicts: set[str] = set()
        self.aliases: dict[str, set[str]] = defaultdict(set)

    def add(self, sku, value):
        if sku in self.values and self.values[sku] != value:
            self.conflicts.add(sku)
        self.values[sku] = value
        self.aliases[normal(sku)].add(sku)

    def get(self, sku, allow_alias):
        key = sku
        if key not in self.values:
            candidates = self.aliases.get(normal(sku), set())
            if not candidates:
                return None
            if not allow_alias or len(candidates) != 1:
                raise DataIssue(f"Неоднозначное написание SKU ({self.label})")
            key = next(iter(candidates))
        if key in self.conflicts:
            raise DataIssue(f"Разные значения у одного SKU ({self.label})")
        return self.values[key]


@dataclass(frozen=True)
class Unit:
    rrp: D | None
    minimum: D | None
    calculated: D | None


@dataclass(frozen=True)
class Profile:
    pay: D
    upper: D
    reserve: D
    strike: D


@dataclass
class Catalog:
    units: Lookup
    refs: list[Lookup]
    promo: Lookup
    regular_profile: Profile
    promo_profile: Profile


@dataclass(frozen=True)
class Offer:
    sku: str
    current: D | None
    display: D | None
    bestseller: D | None = None
    error: str = ""
    display_is_without_pay: bool = False
    display_with_pay: D | None = None

    @property
    def pay_discount(self):
        if self.display_is_without_pay and self.display and self.display_with_pay:
            if self.display_with_pay <= self.display:
                return ONE - self.display_with_pay / self.display
        return None


def estimate_pay(offers):
    counts = Counter(normal(offer.sku) for offer in offers)
    samples = [rate for offer in offers
               if not offer.error and counts[normal(offer.sku)] == 1
               and (rate := offer.pay_discount) is not None]
    if len(samples) < 3:
        return None
    rate = median(samples).quantize(D("0.0001"), rounding=ROUND_HALF_UP)
    return rate if rate < ONE else None


@dataclass
class Decision:
    offer: Offer
    group: str = ""
    regular: D | None = None
    calculated: D | None = None
    minimum: D | None = None
    special: D | None = None
    target: D | None = None
    floor: int | None = None
    lower: D | None = None
    upper: D | None = None
    pay: D | None = None
    observed: D | None = None
    new: int | None = None
    strike: int | None = None
    forecast: D | None = None
    status: str = "ПРОПУСК"
    reason: str = ""
    note: str = ""
    unit_fallback: bool = False


def correct(p, profile, response=ONE):
    if p.observed < p.lower:
        why = "Витрина ниже нижнего порога"
    elif p.observed > p.upper:
        why = "Витрина выше верхнего порога"
    else:
        why = "Цена кабинета ниже минимума"
    current = p.offer.current
    desired = p.target * (ONE + profile.reserve)
    if response == ONE:
        p.new = max(p.floor, ceiling(desired * current / p.observed))
        p.forecast = D(p.new) * p.observed / current
        p.note = ""
    else:
        slope = p.observed * response / current
        p.new = max(p.floor, ceiling(current + (desired - p.observed) / slope))
        p.forecast = p.observed + (p.new - current) * slope
        p.note = "Учтена история реакции витрины"
    if p.unit_fallback and (p.minimum is None or p.calculated is None) and p.new < current:
        p.new = p.strike = p.forecast = None
        p.status, p.reason = "БЕЗ ИЗМЕНЕНИЯ", "Для снижения цены ЛК нужны AB и AG"
        return
    p.strike = ceiling(D(p.new) * profile.strike)
    floor_note = "Минимум ЛК ограничивает снижение" if p.forecast > p.upper and p.new == p.floor else ""
    p.note = ". ".join(filter(None, (p.note, floor_note)))
    if p.new == current:
        p.status = "БЕЗ ИЗМЕНЕНИЯ"
        p.reason = floor_note or "Расчёт уже равен текущей цене"
    else:
        p.status, p.reason = "К ОТПРАВКЕ", why


def decide(offer, cat, tolerance, promo_policy, allow_alias, pay_rate=None, *, allow_missing_unit=False):
    p = Decision(offer)
    try:
        unit = cat.units.get(offer.sku, allow_alias)
        # Пустая цена в акционном списке не должна возвращать SKU в общий проход.
        promo = cat.promo.get(offer.sku, allow_alias)
        is_promo = promo is not None
        p.group = "Акционный" if is_promo else "Основной"
        p.special = money(promo) if is_promo else None
        if unit is None and not allow_missing_unit:
            raise DataIssue("В юнитке нет однозначно сопоставленного SKU")
        if unit is not None:
            p.regular, p.minimum, p.calculated = unit.rrp, unit.minimum, unit.calculated
        rrp_from_unit = p.regular is not None
        if not rrp_from_unit:
            for ref in cat.refs:
                p.regular = ref.get(offer.sku, allow_alias)
                if p.regular is not None:
                    break
        missing_limits = p.minimum is None or p.calculated is None
        if missing_limits and not allow_missing_unit:
            raise DataIssue("Нет положительного AB или AG в сохранённой юнитке")
        if is_promo and p.special is None:
            raise DataIssue("Пустая или ошибочная цена E/D в акционном прайсе")
        if p.regular is None and (not is_promo or promo_policy == "higher"):
            raise DataIssue("Нет РРЦ в юнитке и справочниках автоматизатора")
        profile = cat.promo_profile if is_promo else cat.regular_profile
        p.target = p.special if is_promo else p.regular
        if is_promo and promo_policy == "higher":
            p.target = max(p.regular, p.special)
        p.floor = ceiling(max(value for value in (p.target, p.minimum, p.calculated) if value is not None))
        p.unit_fallback = allow_missing_unit and (missing_limits or not rrp_from_unit)
        p.lower = p.target if p.unit_fallback else p.target * (ONE - tolerance)
        p.upper = p.target * (ONE + profile.upper)
        p.pay = profile.pay
        if offer.error:
            raise DataIssue(offer.error)
        if offer.current is None:
            raise DataIssue("Нет положительной цены кабинета")
        if offer.display is None:
            msg = "Нет достоверной цены на витрине"
            if offer.current < p.floor:
                msg += ", цена кабинета ниже минимума"
            raise DataIssue(msg)
        actual_discount = offer.pay_discount
        if actual_discount is not None:
            p.pay = actual_discount
            p.observed = offer.display_with_pay
        else:
            if pay_rate is not None and offer.display_is_without_pay and not is_promo:
                p.pay = pay_rate
            p.observed = offer.display * (ONE - p.pay)
            if not p.unit_fallback:
                p.observed = p.observed.quantize(ONE, rounding=ROUND_HALF_UP)
        if p.observed <= 0:
            raise DataIssue("Нулевая оценка витрины с Пэй")
        if p.lower <= p.observed <= p.upper and offer.current >= p.floor:
            p.status, p.reason = "ОК", "Витрина в допуске, минимум ЛК соблюдён"
            return p
        correct(p, profile)
    except DataIssue as exc:
        p.reason = str(exc)
    return p


def plan(offers, catalog, tolerance, promo_policy, *, pay_rate=None, allow_missing_unit=False):
    counts = Counter(o.sku for o in offers)
    spellings = defaultdict(set)
    for o in offers:
        spellings[normal(o.sku)].add(o.sku)
    decisions = []
    seen = set()
    for o in offers:
        if o.sku in seen:
            continue
        seen.add(o.sku)
        if counts[o.sku] > 1:
            decisions.append(Decision(o, reason="Несколько строк SKU в отчёте Маркета"))
            continue
        decisions.append(decide(o, catalog, tolerance, promo_policy,
                                len(spellings[normal(o.sku)]) == 1, pay_rate,
                                allow_missing_unit=allow_missing_unit))
    for sku in catalog.promo.values:
        if sku not in counts and normal(sku) not in spellings:
            decisions.append(Decision(Offer(sku, None, None), group="Акционный",
                                      special=money(catalog.promo.values[sku]), reason="SKU отсутствует в отчёте Маркета"))
    return decisions

