"""Маршрутизация вопроса: готовый расчёт (app.services.insights) или генерация SQL моделью.

Возвращает план — имя расчёта и параметры — или None, если вопрос не типовой
(условия «среди тех, у кого…», ссылки «он/его» на прошлый ответ, нестандартные метрики).
Функция чистая: ей нужны только роли колонок, значения категорий и диапазон дат.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

from app.domain.ai.question_parser import (
    COMPARISON_RE,
    COUNT_KEYS,
    DIMENSION_PATTERNS,
    EXCLUDED_RE,
    STATUS_FILTER_RE,
    detect_ascending,
    detect_dimensions,
    detect_filters,
    detect_filters_detailed,
    enumerated_columns,
    value_groups,
    detect_limit,
    detect_metric,
    detect_metrics,
    is_complex,
    EXTREME_RE,
    finish_period,
    METRIC_REQUIRES,
    column_mentions,
    mentioned_dimensions,
    last_full_month,
    months_window,
    parse_periods,
    previous_period,
)


@dataclass
class Plan:
    kind: str                      # имя функции в app.services.insights
    intent: str                    # тип запроса для истории, графика и примеров
    kwargs: dict[str, Any] = field(default_factory=dict)
    chart_type: Optional[str] = None
    value_key: Optional[str] = None
    extended: bool = False         # развёрнутый ответ с рекомендациями
    # Показатели, которые модель должна увидеть: все колонки сразу (8 метрик разного масштаба)
    # сбивали 7B-модель — она путала лидера и порядок строк
    show_metrics: list[str] = field(default_factory=list)


_ADDITIVE = {"revenue", "profit", "orders", "quantity"}
_SHARE_RE = re.compile(r"дол[яиюе]\b|доля|процент|структур|распределени")
_PRONOUN_RE = re.compile(r"\b(он|она|оно|они|его|её|ее|их|него|неё|нее|них|ним|ними|нему|этот|эта|этого|этой|этих|там|тот|той|тех)\b")
_ELLIPTIC_RE = re.compile(r"^\s*(а|и|ну а|а что|а если|а как|а теперь)\b")
# Короткое уточнение начинается с предлога: «по прибыли?», «за октябрь?», «в Алматы?».
# «Общая выручка?» и «Средний чек?» — самостоятельные вопросы, хоть и короткие
_ELLIPTIC_START_RE = re.compile(r"^\s*(по|за|в|во|на|среди|у|из|с|со|для)\b")
# «Сколько клиентов», «сколько всего уникальных товаров» — но не «сколько заработал менеджер»
# и не «сколько продано товаров» (там спрашивают сумму и штуки, а не число различных значений)
_COUNT_DIM_RE = re.compile(
    r"сколько\s+(?:(?:у\s+нас|всего|уникальн\w+|разн\w+|различн\w+|активн\w+|нов\w+)\s+)*"
    r"(клиент|покупател|товар|продукт|позици|регион|город|менеджер|сотрудник|категори|бренд|канал|склад|магазин|"
    r"торгов\w+\s+точ|sku|артикул|контрагент)"
)
#: Возвраты товара — но не «возвращаемость клиентов» и не «клиенты не возвращаются»
RETURNS_RE = re.compile(r"возврат|возвращ[её]нн|(?<!не )возвраща(?:ют|ли|ет|ются|лись|ло)(?![а-яё])")
_RETENTION_RE = re.compile(r"повторн|больше одного раза|более одного раза|несколько раз|лояльн|удержан|возвращаемост|"
                           r"(?<![а-яё])(?:только|ровно|всего)\s+(?:один|1|одн\w*)\s+раз|(?<![а-яё])один\s+раз|разов\w+\s+(?:клиент|покуп)")
_CHURN_RE = re.compile(r"перестал|отток|ушл\w*\s+клиент|ушедш|потерян|неактивн|давно не покуп|не возвраща")
_PERIOD_WORDS_RE = re.compile(r"(?<![а-яё])(?:месяц|квартал|недел|год[ау]?(?![а-яё])|дн[ея]й|вчера|сегодня|20\d{2})")
_TIMELINE_RE = re.compile(r"по месяц|помесячн|динамик|тренд|по недел|по дням|сезонн|в течение года|"
                          r"по квартал|поквартальн|ежеквартальн|квартал\w*\s+к\s+квартал|как\s+(?:менял|изменял)")
_COUNT_DIM_MAP = {"клиент": "customer", "покупател": "customer", "товар": "product", "продукт": "product",
                  "позици": "product", "регион": "region", "город": "region", "менеджер": "manager",
                  "сотрудник": "manager", "категори": "category", "бренд": "brand", "канал": "channel",
                  "склад": "warehouse", "магазин": "warehouse", "sku": "product", "артикул": "product",
                  "контрагент": "customer"}


_DIM_LABELS = {"category": "категория", "region": "регион / город", "manager": "менеджер", "channel": "канал продаж",
               "brand": "бренд", "warehouse": "склад / магазин", "status": "статус заказа", "customer": "клиент",
               "product": "товар", "weekday": "дата"}


def _without_values(q: str, values: dict[str, list[str]]) -> str:
    """Вопрос без слов, узнанных как значения колонок («канал» в «Онлайн-канал»)."""
    for matched in detect_filters_detailed(q, values).values():
        for v in matched:
            for t in re.split(r"[^a-zа-яё0-9]+", str(v).lower()):
                if len(t) >= 4:
                    q = re.sub(r"(?<![a-zа-яё])" + re.escape(t[: max(4, len(t) - 2)]) + r"[a-zа-яё]*", " ", q)
    return q


def missing_dimensions(q: str, roles: dict[str, str], values: dict[str, list[str]], known: set[str] = frozenset()) -> list[str]:
    """Разрезы, названные в вопросе, для которых в данных нет колонки."""
    return [d for d in mentioned_dimensions(_without_values(q, values)) if d not in known and d not in roles]


def absent_concepts(question: str, roles: dict[str, str], values: dict[str, list[str]]) -> list[str]:
    """Чего вопрос просит, а в таблицах запроса нет: разрезы («менеджер») и отбор по статусу
    («только завершённые заказы»). roles — роли колонок ВСЕХ таблиц, которые уходят в запрос.

    Исключённое из расчёта («без учёта возвратов») не считается.
    """
    from app.domain.ai.column_roles import column_stems

    q = EXCLUDED_RE.sub(" ", question.lower())
    known = {"weekday"} if "date" in roles else set()
    if "product" in roles or "sku" in roles:
        known.add("product")
    status = "status" not in roles and STATUS_FILTER_RE.search(_without_values(q, values))
    # Колонка, названная своими словами («по каналу привлечения»), — разрез есть, хотя роли у неё нет:
    # её слова упоминанием разреза не считаем
    for col in column_mentions(q, list(values), skip=set(roles.values())):
        for st in column_stems(col):
            q = re.sub(r"(?<![a-zа-яё])" + re.escape(st) + r"[a-zа-яё]*", " ", q)
    out = [_DIM_LABELS.get(d, d) for d in missing_dimensions(q, roles, values, known)]
    if status:
        out.append(_DIM_LABELS["status"])
    return list(dict.fromkeys(out))


def concept_patterns(concepts: list[str]) -> list[re.Pattern]:
    """Как понятия (подписи из absent_concepts) называют в вопросе: «менеджер» → менеджер, сотрудник, продавец."""
    dims = {d for d, label in _DIM_LABELS.items() if label in concepts}
    return [pat for d, pat in DIMENSION_PATTERNS if d in dims]


def named_after(columns: list[str], concepts: list[str]) -> list[str]:
    """Колонки, названные одним из понятий (подписи из absent_concepts): «менеджер», «manager»."""
    from app.domain.ai.column_roles import infer_roles

    dims = {d for d, label in _DIM_LABELS.items() if label in concepts}
    out = []
    for col in columns:
        # По одной: в общем списке роль получает лишь одна колонка
        if dims & set(infer_roles([(col, "VARCHAR")])):
            out.append(col)
    return out


_METRIC_LABELS_REQ = {"profit": "прибыль", "margin_pct": "прибыль (для маржинальности)", "quantity": "количество",
                      "avg_discount": "скидка"}


def _names_column(token: str, col: str, roles: dict[str, str]) -> bool:
    """Слово вопроса называет саму колонку: «оплата» — «тип_оплаты», «категории» — роль category."""
    from app.domain.ai.column_roles import column_stems
    from app.domain.ai.question_parser import DIMENSION_PATTERNS

    if any(roles.get(d) == col and pat.search(token) for d, pat in DIMENSION_PATTERNS):
        return True
    return any(token.startswith(st) for st in column_stems(col))


def _is_elliptic(q: str) -> bool:
    ql = q.lower()
    return bool(_ELLIPTIC_RE.search(ql)) or (len(re.findall(r"\w+", q)) <= 3 and bool(_ELLIPTIC_START_RE.search(ql)))


def _drop_modifier_dims(q: str, dims: list[str]) -> list[str]:
    """«Продажи товаров по регионам» — разрез по регионам, «товаров» лишь уточняет показатель.

    Слово разреза сразу после показателя («продажи товаров», «средний чек клиентов») или после
    другого слова разреза («категориям товаров») — определение, а не второй разрез.
    """
    if not dims:
        return dims
    from app.domain.ai.question_parser import DIMENSION_PATTERNS, METRIC_PATTERNS

    # Единственный разрез-определение без признаков рейтинга («сколько продано товаров») — это итог
    sole_ok = len(dims) == 1 and bool(re.search(r"сколько|на как\w+ сумм|(?<![а-яё])общ", q)) and not re.search(
        r"топ|рейтинг|лучш|худш|самы|больше всего|меньше всего|кажд|(?<![а-яё])по\s|разрез|разбивк|лидер|"
        r"(?<![а-яё])(?:какой|какая|какое|какие|кто)(?![а-яё])", q)
    if len(dims) < 2 and not sole_ok:
        return dims

    pats = dict(DIMENSION_PATTERNS)
    keep = []
    for d in dims:
        m = pats[d].search(q)
        before = q[: m.start()] if m else ""
        prev_word = (re.findall(r"[a-zа-яё]+", before) or [""])[-1]
        modifier = bool(prev_word) and (
            any(p.search(prev_word) for _, p in METRIC_PATTERNS) or any(p.search(prev_word) for _, p in DIMENSION_PATTERNS)
            or prev_word in ("средний", "средняя", "среднее", "чек"))
        if not modifier:
            keep.append(d)
    if sole_ok:
        return keep
    return keep or dims


_CHANGE_WORDS = r"вырос|(?<![а-яё])рост|прирост|(?<![а-яё])упал|снизил|сократил|просел|измен"
_NUM_WORDS = {"дв": 2, "тр": 3, "четыр": 4, "пят": 5, "шест": 6, "девят": 9, "двенадц": 12}


def _last_months(q: str) -> Optional[int]:
    """«за последние 3 месяца», «последних трёх месяцев» → 3; один месяц — обычный «последний полный месяц»."""
    m = re.search(r"последни\w*\s+(\d{1,2}|[а-яё]+)\s+месяц", q)
    if not m:
        return None
    word = m.group(1)
    n = int(word) if word.isdigit() else next((v for k, v in _NUM_WORDS.items() if word.startswith(k)), None)
    return n if n and 2 <= n <= 12 else None


#: Значения статуса «возврат» в данных: слово вопроса про возвраты, а не фильтр
_RETURN_VALUE_RE = re.compile(r"(?:return|refund|возврат|возвращ)\w*(?:\s+товара)?")


def _window_in_data(months: int, data_start: Optional[date], data_end: Optional[date]) -> bool:
    """Оба окна по N полных месяцев лежат в данных; иначе готовый расчёт пуст — вопрос пишет SQL."""
    return bool(data_end) and (not data_start or months_window(data_end, months)[1].start >= data_start)


def _group_top_plan(q: str, dims: list[str], metric: Optional[str], limit: Optional[int], asc: bool,
                    period, filters) -> Optional[Plan]:
    """Группа — разрез сразу после «каждом/каждой», позиция — второй разрез вопроса."""
    from app.domain.ai.question_parser import DIMENSION_PATTERNS, without_product_group

    # «в каждой группе товаров» — группа одним словом «категория»
    m = re.search(r"(?<![а-яё])кажд\w*\s+([a-zа-яё]+)", without_product_group(q))
    if not m or len(dims) != 2 or not (limit or _SUPERLATIVE_RE.search(q) or re.search(r"(?<![а-яё])топ", q)):
        return None
    pats = dict(DIMENSION_PATTERNS)
    group = next((d for d in dims if pats.get(d) and pats[d].search(m.group(1))), None)
    if not group:
        return None
    item = next(d for d in dims if d != group)
    metric = metric or "revenue"
    return Plan("group_top", "top", {"group": group, "item": item, "metric": metric, "limit": limit or 1,
                                     "ascending": asc, "period": period, "filters": filters},
                None, metric)


def route(question: str, roles: dict[str, str], values: dict[str, list[str]],
          data_start: Optional[date], data_end: Optional[date],
          prev_question: Optional[str] = None,
          extra_filters: Optional[dict[str, list[str]]] = None) -> Optional[Plan]:
    """extra_filters — значения, найденные в данных за пределами списка values (колонки с сотнями значений).

    План отдаётся, только если расчёт понял вопрос целиком (coverage_gaps): иначе None — SQL-путь.
    """
    parsed: dict[str, Any] = {}
    plan = _route(question, roles, values, data_start, data_end, prev_question, extra_filters, parsed)
    if plan is None or plan.kind == "missing" or not parsed:
        return plan
    gaps = coverage_gaps(plan, parsed, roles, values, data_start, data_end)
    return None if gaps else plan


def _route(question: str, roles: dict[str, str], values: dict[str, list[str]],
           data_start: date | None, data_end: date | None,
           prev_question: str | None, extra_filters: dict[str, list[str]] | None,
           parsed: dict[str, Any]) -> Plan | None:
    q = question.lower()
    # «этот месяц / этот год» — период, а не ссылка на прошлый ответ
    if _PRONOUN_RE.search(re.sub(r"(?<![а-яё])(?:эт\w+|текущ\w*)\s+(?:месяц|год|квартал|недел)\w*", " ", q)):
        # «в каких регионах он продаёт» — «он» из прошлого ответа: это SQL с контекстом диалога
        return None
    if "product" not in roles and "sku" in roles:
        # Товар без названия — по артикулу: «топ товаров» на выгрузке «артикул, количество, сумма»
        roles = {**roles, "product": roles["sku"]}

    dims = _drop_modifier_dims(q, detect_dimensions(q, roles))
    metric = detect_metric(q)
    metrics_all = detect_metrics(q)
    periods = parse_periods(q, data_start, data_end) if data_end and data_start else []
    filters = detect_filters(q, values)
    # Перечисление ищем в тексте, откуда взяты фильтры: в «а в Астане?» после «Топ-5 товаров в Алматы»
    # Астана заменяет Алматы, а не перечисляется с ней (раньше добавлялся лишний разрез по городу)
    enum_q = q
    for col, vals in (extra_filters or {}).items():
        filters.setdefault(col, list(vals))
    limit = detect_limit(q)
    asc = detect_ascending(q)

    # Уточнение к прошлому вопросу: «а по прибыли?» — разрез и период оттуда, метрика отсюда
    if prev_question and _is_elliptic(question):
        pq = prev_question.lower()
        dims = dims or detect_dimensions(pq, roles)
        metric = metric or detect_metric(pq)
        metrics_all = metrics_all or detect_metrics(pq)
        if not periods and data_end and data_start:
            periods = parse_periods(pq, data_start, data_end)
        if not filters:
            filters = detect_filters(pq, values)
            enum_q = pq
        limit = limit or detect_limit(pq)
        q = pq + " " + q

    # Колонки, названные своими словами («по типу оплаты»), — разрезы любого набора данных
    role_cols = {v for v in roles.values()}
    extra_cols = column_mentions(q, list(values), skip=role_cols)
    # Колонка с ролью, названная своими словами («по торговым точкам» → торговая_точка) — тоже разрез
    for col in column_mentions(q, [c for c in values if c in role_cols]):
        role = next(r for r, c in roles.items() if c == col)
        # «номер_заказа», названный словом «заказов», — это показатель «число заказов», а не разрез
        if role not in dims and role in _DIM_LABELS:
            dims.append(role)

    # Вопрос про разрез или показатель, которого в данных нет («категории» при данных без категорий):
    # готовый расчёт ответил бы общим итогом — не на тот вопрос. Пусть разбирается SQL-путь
    # Слова, узнанные как значения («канал» в «Онлайн-канал»), — не упоминание разреза «канал продаж»
    known_dims = set(dims) | ({"product"} if "product" in roles else set())
    missing = [_DIM_LABELS.get(d, d) for d in missing_dimensions(q, roles, values, known_dims)] if not extra_cols else []
    # Нужная колонка — только для главного показателя: «на какую сумму продано товаров» — вопрос о выручке
    if metric and METRIC_REQUIRES.get(metric) and METRIC_REQUIRES[metric] not in roles:
        missing.append(_METRIC_LABELS_REQ[metric])
    if (_RETENTION_RE.search(q) or _CHURN_RE.search(q)) \
            and "customer" not in roles and not extra_cols:  # «с картой лояльности» — колонка, а не клиенты
        missing.append("клиент")
    if RETURNS_RE.search(q) and "returns" not in roles and "status" not in roles:
        missing.append("возвраты")
    if "date" not in roles and (periods or parse_periods(q, date(2000, 1, 1), date(2099, 12, 31))
                                or _PERIOD_WORDS_RE.search(q) or _TIMELINE_RE.search(q)):
        # Без колонки даты период не применить: раньше отвечали итогом за всё время
        missing.append("дата")
    if re.search(r"убыт|в минус", q) and "profit" not in roles:
        missing.append("прибыль")
    if missing:
        # SQL-путь при нехватке колонки выдумывал: «297 клиентов» без колонки клиента, склады = города.
        # Отвечаем честно без модели
        return Plan("missing", "sql", {"concepts": list(dict.fromkeys(missing))})

    # Колонки фильтров с несколькими значениями («в Астане и Алматы») — это разрез, а не фильтр
    multi = [c for c in enumerated_columns(enum_q, values) if c in filters]
    dim_cols = {roles.get(d, d) for d in dims} | set(extra_cols)
    # «Продажи по типам оплаты»: «оплат» есть и в имени колонки, и в значении «Онлайн-оплата» —
    # колонка-разрез не может быть ещё и фильтром, если значения не перечислены явно
    # Значение выбрасывается как фильтр законно, только если оно узнано по слову, которое называет колонку
    # («по типам оплаты» и значение «Онлайн-оплата»). «В категории Часы» — значение названо своим словом
    detailed = detect_filters_detailed(q, values)
    dropped_filters = [c for c in filters if c in dim_cols and c not in multi and c in detailed and
                       not all(_names_column(t, c, roles) for t in detailed[c].values())]
    filters = {c: v for c, v in filters.items() if c not in dim_cols or c in multi}
    # Перечисление, узнанное по части значения («Алматы» в «Флагман Алматы, ТРЦ …»), группируем по словам
    groups = {}
    for c in multi:
        g = value_groups(q, values, c)
        if any(len(v) > 1 for v in g.values()):
            groups = {"col": c, "groups": g}
            break
    group_dims = ([] if groups else multi) + [d for d in dims if roles.get(d) not in multi] + \
        [c for c in extra_cols if c not in multi]
    period = periods[0] if len(periods) == 1 else None
    fl = filters or None
    parsed.update(q=q, periods=periods, dims=dims, group_dims=group_dims, groups=groups, filters=filters,
                  metric=metric, metrics_all=metrics_all, limit=limit, ascending=asc, extra_cols=extra_cols,
                  extra_filters=extra_filters or {}, dropped_filters=dropped_filters)

    def bd(intent: str = "top", chart: Optional[str] = None) -> Plan:
        m = metric or "revenue"
        gd = group_dims[:1] if groups else group_dims[:2]
        if chart is None:
            chart = "heatmap" if len(gd) > 1 else ("pie" if _SHARE_RE.search(q) and m in _ADDITIVE and not asc else "bar")
        shown = list(dict.fromkeys([m] + metrics_all))
        kwargs = dict(dims=gd, metric=m, ascending=asc, limit=limit, period=period, filters=filters or None)
        if groups:
            kwargs["value_groups"] = groups
            if chart is None or chart == "bar":
                chart = "heatmap" if gd else "bar"
        return Plan("breakdown", intent, kwargs, chart, m, show_metrics=shown)

    # ── Особые вопросы ───────────────────────────────────────────────────────
    if re.search(r"прогноз|спрогноз|предскаж|ожидаем\w*\s+выручк|что будет", q):
        return Plan("forecast", "forecast", {}, "bar", "revenue")
    # «Какие товары дают 80 % выручки» — то же Парето, только без слова: класс A в ABC — первые 80 %
    if re.search(r"\babc\b|\bавс\b|abc-|парето|(?<![\d,.])80\s*(?:%|процент)\w*\s+(?:всей\s+|общ\w+\s+)?(?:выручк|продаж|оборот)", q):
        dim = dims[0] if dims else "product"
        return Plan("abc", "top", {"dim": dim, "period": period, "filters": fl}, "bar", "revenue")
    # Клиентские вопросы — раньше возвратов: «возвращаемость клиентов» — не возвраты товара
    if "customer" in roles and _CHURN_RE.search(q):
        return Plan("churned_customers", "sql", {"filters": fl}, None, "revenue")
    if "customer" in roles and _RETENTION_RE.search(q):
        return Plan("customers_overview", "sql", {"period": period, "filters": fl}, None, None)
    if RETURNS_RE.search(q) and not re.search(r"статус", q):
        # «Доля выручки возвращённых заказов» — сумма в деньгах, а не возвращённые штуки
        by_revenue = "revenue" in roles and bool(re.search(r"выручк|сумм|деньг|оборот", q))
        # Статус «Возврат» в данных совпадает со словом вопроса: фильтр по нему оставил бы только возвраты — 100 %
        status = roles.get("status")
        if fl and status in fl:
            kept = [v for v in fl[status] if not _RETURN_VALUE_RE.fullmatch(str(v).strip().lower())]
            fl = {k: v for k, v in fl.items() if k != status} | ({status: kept} if kept else {})
            fl = fl or None
        return Plan("returns_overview", "sql", {"period": period, "filters": fl, "dim": dims[0] if dims else None,
                                                "by_revenue": by_revenue},
                    "bar", "returned_revenue_pct" if by_revenue else "returned_units")
    if re.search(r"скидк", q) and re.search(r"влия|эффект|зависи|связ|окупа", q):
        return Plan("discount_effect", "sql", {"period": period, "filters": fl}, "bar", "margin_pct",
                    show_metrics=["orders", "avg_check", "margin_pct"])
    if re.search(r"убыт|в минус|отрицательн\w*\s+прибыл", q):
        return Plan("loss_items", "drop", {"dim": dims[0] if dims else "product", "period": period, "filters": fl},
                    "bar", "profit", show_metrics=["profit", "margin_pct"])
    if re.search(r"сводк|резюме|обзор|итоги\b|общ\w+ картин|рекомендац|как увеличить|как повысить|что улучшить|для руководства|точки роста", q):
        return Plan("summary_pack", "summary", {}, "pie", "revenue",
                    extended=bool(re.search(r"рекомендац|как увеличить|как повысить|что улучшить|точки роста", q)))
    # «падают» — но не «попадают в топ»; «упал» — но не «покупали»
    if re.search(r"(?<![а-яё])(?:пада|упал)|снижа|сниз|просед|просадк|падени|аномал|слаб\w*\s+мест|проблемн|отстающ", q):
        if dims:
            gran = "quarter" if "квартал" in q else "month"
            kwargs = {"dim": dims[0], "granularity": gran, "metric": metric or "revenue", "filters": fl}
            window = _last_months(q)
            if window:
                if not _window_in_data(window, data_start, data_end):
                    return None
                kwargs["months"] = window  # «упали за последние 2 месяца» — окно, а не один месяц
            return Plan("change_by_dimension", "drop", kwargs, "bar", "change_pct")
        return Plan("weak_spots", "drop", {}, "bar", "value")

    # «Какой бренд вырос сильнее всего за последние 3 месяца» — N полных месяцев против N предыдущих по разрезу
    window = _last_months(q)
    if window and len(dims) == 1 and not groups and re.search(_CHANGE_WORDS, q):
        if not _window_in_data(window, data_start, data_end):
            return None
        growth = bool(re.search(r"вырос|(?<![а-яё])рост|прирост|лучш", q))
        return Plan("change_by_dimension", "comparison",
                    {"dim": dims[0], "granularity": "month", "metric": metric or "revenue", "filters": fl,
                     "months": window, "ascending": not growth}, "bar", "change_pct")

    # «Топ-3 товара в каждом регионе», «лучший менеджер в каждой категории» — лидеры внутри групп
    # Разрезы — до чистки определений: в «самый продаваемый товар в каждом регионе» товар — позиция, а не определение
    raw_dims = [d for d in detect_dimensions(q, roles) if d in roles]
    top_in_groups = _group_top_plan(q, dims if len(dims) == 2 else raw_dims, metric, limit, asc, period, fl)
    if top_in_groups:
        return top_in_groups

    if is_complex(q):
        return None

    # ── Сравнения ────────────────────────────────────────────────────────────
    if re.search(r"месяц к месяцу|м/м|mom\b|по месяцам.*((?<![а-яё])рост|измен)|((?<![а-яё])рост|измен)\w*.*по месяцам", q):
        if group_dims or groups:
            return None  # динамика по каждому значению разреза — готового расчёта нет, пусть строит SQL
        return Plan("timeline", "chart", {"granularity": "month", "filters": filters or None}, "line", "revenue",
                    show_metrics=["revenue", "revenue_change_pct"])
    if COMPARISON_RE.search(q):
        if len(periods) >= 2:
            ps = sorted(periods[:2], key=lambda p: p.start)
            return Plan("compare", "comparison", {"periods": ps, "filters": filters or None}, "bar", metric or "revenue")
        if len(periods) == 1:
            prev = finish_period(previous_period(periods[0]), data_start, data_end)
            return Plan("compare", "comparison", {"periods": [prev, periods[0]],
                                                  "filters": filters or None}, "bar", metric or "revenue")
        if group_dims or groups:
            return bd("comparison")
        if data_end:
            cur = finish_period(last_full_month(data_end), data_start, data_end)
            prev = finish_period(previous_period(cur), data_start, data_end)
            return Plan("compare", "comparison", {"periods": [prev, cur], "filters": filters or None},
                        "bar", metric or "revenue")

    # ── Динамика ─────────────────────────────────────────────────────────────
    if _TIMELINE_RE.search(q) and group_dims:
        return None  # «динамика продаж по категориям»: ряд по каждой категории — это SQL, а не итог за всё время
    if _TIMELINE_RE.search(q) and not group_dims:
        gran = "week" if "недел" in q else "day" if "по дням" in q else "quarter" if "квартал" in q else "month"
        m = metric or "revenue"
        kwargs = {"granularity": gran, "period": period, "filters": filters or None}
        if m == "revenue":
            shown = list(dict.fromkeys(["revenue", "revenue_change_pct"] + metrics_all))
        else:
            # «Как менялась средняя скидка по кварталам» — ряд того показателя, о котором спросили
            kwargs["metric"] = m
            shown = [m, "change_pp" if m in ("avg_discount", "margin_pct") else "change_pct"]
        return Plan("timeline", "chart", kwargs, "line", m, show_metrics=shown)

    # ── Подсчёт уникальных: «сколько клиентов», «сколько товаров» ───────────
    m = _COUNT_DIM_RE.search(q)
    if m:
        dim = _COUNT_DIM_MAP.get(m.group(1), "warehouse")  # «торговых точек»
        if dim == "product" and "quantity" in roles and re.search(r"продан|продал", q):
            # «Сколько всего товаров продано» — штуки, а не число различных товаров
            return Plan("totals", "kpi", {"period": period, "filters": filters or None}, None, None,
                        show_metrics=["quantity"])
        if dim in roles:
            return Plan("totals", "kpi", {"period": period, "filters": filters or None, "count_dims": [dim]}, None, None,
                        show_metrics=[COUNT_KEYS.get(dim, dim)])

    # ── Разрезы ──────────────────────────────────────────────────────────────
    if group_dims or groups:
        return bd()

    # ── Итоги ────────────────────────────────────────────────────────────────
    if len(periods) >= 2:
        ps = sorted(periods[:2], key=lambda p: p.start)
        return Plan("compare", "comparison", {"periods": ps, "filters": filters or None}, "bar", metric or "revenue")
    if EXTREME_RE.search(q):
        return None  # «какая максимальная скидка», «самый крупный заказ» — не сумма и не среднее
    # Только период или фильтр («Алматы за октябрь») — не повод отдавать итоги: что считать, не сказано
    if metric or re.search(r"сколько|общ\w+|итог|всего|ключев|kpi|кпи|показател", q):
        broad = re.search(r"ключев|kpi|кпи|показател|итог", q)
        return Plan("totals", "kpi", {"period": period, "filters": filters or None}, None, None,
                    show_metrics=[] if broad else metrics_all)
    return None


# ── Страж покрытия вопроса ──────────────────────────────────────────────────────
# Роутер узнаёт знакомые слова и не видит остальных: «медианная сумма заказа» получала итоги,
# «наценка по брендам» — выручку по брендам. План отдаётся, только если вопрос понят целиком.

#: Слова, меняющие смысл вопроса → расчёты, которые этот смысл обслуживают (пусто — ни один)
_MEANING_WORDS: list[tuple[re.Pattern, frozenset[str]]] = [
    (re.compile(r"медиан|квантил|перцентил|разброс|дисперси|отклонени"), frozenset()),
    (re.compile(r"накопит|нарастающ|скользящ"), frozenset()),
    (re.compile(r"(?<![а-яё])нов(?:ый|ая|ое|ые|ых|ым|ыми|ого|ому|ую|ичк\w*)(?![а-яё])"), frozenset()),
    (re.compile(r"вместе|совместн|в\s+одном\s+(?:чеке|заказе)"), frozenset()),
    # Пересечение, а не перечисление: «и в Алматы, и в Астане» — купившие в обоих городах
    (re.compile(r"(?<![а-яё])и\s+(?:в|во|на|у|через)\s+[^\s,]+,?\s+и\s+(?:в|во|на|у|через)\s|(?<![а-яё])в\s+об[ое]их|"
                r"одновременно|и\s+там,?\s+и\s+там"), frozenset()),
    (re.compile(r"нетто|брутто|ндс"), frozenset()),
    # «По крупным заказам» — порог не задан, отбор строк пишет SQL; иначе условие терялось
    (re.compile(r"(?:(?:крупн|мелк|небольш|маленьк|дорог|дешёв|дешев)\w*|больш(?:ой|ая|ое|ие|их|им|ими))\s+(?:заказ|сделк|чек|покуп)"),
     frozenset()),
    # Удельные показатели: «в день», «на магазин», «на одного клиента»
    (re.compile(r"(?<![а-яё])(?:в|на)\s+(?:один\s+|одну\s+)?(?:день|сутки|недел[юя]|месяц|год)(?![а-яё])"),
     frozenset({"forecast"})),
    (re.compile(r"(?<![а-яё])на\s+(?:одн\w+\s+|каждо\w+\s+)?(?:магазин|точку|клиента|покупателя|менеджера|сотрудника|"
                r"продавца|человека|заказ|чек|единицу|позицию|товар|sku)(?![а-яё])|на\s+душу"), frozenset()),
    (re.compile(r"год\s+к\s+году|г/г|(?<![a-z])(?:yoy|lfl)(?![a-z])|аналогичн\w*\s+период|прошлогодн"), frozenset()),
    (re.compile(r"(?<![а-яё])план(?:а|у|ом|е|ы|ов|ов\w+)?(?![а-яё])|выполн\w+"), frozenset()),
    # «Почему» — разложение причин; текст по готовым просадкам пишет модель
    (re.compile(r"почему|из-за чего|с чем связ|причин"), frozenset({"weak_spots", "change_by_dimension"})),
    (re.compile(r"что такое|что значит|что означает|как\s+(?:счита|рассчит|вычисл|определя)|определени|формул"),
     frozenset()),
    (re.compile(r"(?<![а-яё])не\s+(?:прода|покупа|заказ|было|был|были|име|приноси|двига)"),
     frozenset({"churned_customers", "customers_overview"})),
    (re.compile(r"(?<![а-яё])(?:только|ровно|всего)\s+(?:один|1|одн\w*)\s+раз|(?<![а-яё])один\s+раз|разов\w+"),
     frozenset({"customers_overview"})),
    (re.compile(r"(?:аномал\w*|необычн\w*)\s+(?:успешн|высок|хорош|больш|рост)|всплеск|рекорд"), frozenset()),
    (re.compile(r"когорт|(?<![a-z])(?:xyz|rfm|ltv|cltv)(?![a-z])|корзин|частот\w*|интервал"), frozenset()),
    # Будущее — это прогноз, а не факт за прошлый такой же месяц
    (re.compile(r"продадим|заработаем|(?<![а-яё])будет|будут|ожида"), frozenset({"forecast"})),
    # Выборка строк, а не итог: «покажи все заказы», «список товаров»
    (re.compile(r"(?<![а-яё])(?:покажи|выведи|перечисли|выгрузи)\s+(?:все|всех|список)|список|перечень|построчн|"
                r"детализ|(?<![а-яё])строк"), frozenset()),
    # Исключения: «без Алматы», «кроме возвратов» — отрицательного фильтра у расчётов нет
    (re.compile(r"(?<![а-яё])без\s+(?!учет|учёт)|кроме|исключ|за\s+вычетом"), frozenset()),
]

#: Какие разобранные слоты принимает расчёт. Слот, который расчёт не принимает, потерялся бы
_ACCEPTS: dict[str, frozenset[str]] = {
    "totals": frozenset({"period", "filters", "metric", "dims"}),
    "breakdown": frozenset({"period", "filters", "metric", "dims", "limit"}),
    "compare": frozenset({"periods", "filters", "metric"}),
    "timeline": frozenset({"period", "filters", "metric"}),
    "forecast": frozenset(),
    "abc": frozenset({"period", "filters", "dims"}),
    "churned_customers": frozenset({"filters", "dims"}),
    "customers_overview": frozenset({"period", "filters", "dims"}),
    "returns_overview": frozenset({"period", "filters", "dims", "metric", "limit"}),
    "discount_effect": frozenset({"period", "filters", "metric"}),
    "loss_items": frozenset({"period", "filters", "dims", "metric"}),
    "summary_pack": frozenset({"metric"}),
    "change_by_dimension": frozenset({"dims", "filters", "metric"}),
    "weak_spots": frozenset({"metric"}),
    "group_top": frozenset({"period", "filters", "metric", "dims", "limit"}),
}
#: Расчёты, где показатель задан самим расчётом: «прибыль» в вопросе меняла бы ответ, а не уточняла его
_REVENUE_ONLY = {"timeline", "abc", "forecast"}
#: Общие расчёты: для них проверяется и остаток слов вопроса
_GENERIC = {"totals", "breakdown", "compare", "timeline", "group_top"}

_SUPERLATIVE_RE = re.compile(r"сам\w+|больше\s+(?:всего|всех)|меньше\s+(?:всего|всех)|лучш|худш|наибол|наимен|лидер|"
                             r"аутсайдер|максимальн|минимальн")
#: Шаг, которого у динамики нет: «по кварталам», «по годам», «по часам»
_STEP_UNSUPPORTED_RE = re.compile(r"по\s+(?:квартал|год|полугод|час|сезон)\w*|квартал\w*\s+к\s+квартал|"
                                  r"(?<![а-яё])(?:ежеквартальн|ежегодн|почасов)\w*")

#: Слова без своего смысла для расчёта: служебные, вопросительные, просьбы, оценки
_FILLER_RE = re.compile(
    r"(?:а|и|в|во|на|по|за|с|со|от|до|из|у|к|ко|о|об|обо|для|при|про|над|под|через|между|среди|или|либо|ли|же|бы|ну|да|"
    r"что|как|какой|какая|какое|какие|какую|каким|каких|каков\w*|кто|кого|кому|где|когда|сколько|насколько|чему|чем|"
    r"это|этот|эта|эти|этом|этой|этих|весь|вся|все|всё|всего|всех|всем|был|была|было|были|есть|быть|"
    r"мы|нас|нам|наш\w*|мне|меня|я|вы|вас|вам|ваш\w*|у нас|"
    r"покажи\w*|показать|дай|дайте|выведи\w*|посчитай\w*|подсчитай\w*|рассчитай\w*|найди\w*|скажи\w*|подскажи\w*|"
    r"назови\w*|сделай\w*|построй\w*|составь\w*|оцени\w*|нужн\w*|хочу|хотим|узнать|интересу\w*|пожалуйста|"
    r"общ\w*|итог\w*|суммарн\w*|целом|сумм\w*|величин\w*|размер\w*|объ[её]м\w*|уровень|уровне|значени\w*|показател\w*|"
    r"цифр\w*|результат\w*|данн\w*|отч[её]т\w*|информаци\w*|статистик\w*|анализ\w*|аналитик\w*|эффективност\w*|"
    r"ключев\w*|kpi|кпи|основн\w*|средн\w*|"
    r"кажд\w*|прошл\w*|предыдущ\w*|разрез\w*|разбивк\w*|разбей|разбить|группам|групп|рейтинг\w*|топ|лучш\w*|худш\w*|сам\w*|больше|меньше|наибол\w*|"
    r"наимен\w*|лидер\w*|лидиру\w*|аутсайдер\w*|отста\w*|ведущ\w*|высок\w*|низк\w*|крупн\w*|мелк\w*|хорош\w*|плох\w*|"
    r"при?нос\w*|принес\w*|принёс\w*|да[её]т|дают|дал[аио]?|давал\w*|обеспечи\w*|генерир\w*|приходит\w*|"
    r"прода[её]т\w*|продаю\w*|продавал\w*|продан\w*|купил\w*|покупа\w*|заказыва\w*|заработ\w*|"
    r"сравни\w*|сравнен\w*|против|относительно|изменил\w*|изменени\w*|изменял\w*|менял\w*|динамик\w*|тренд\w*|"
    r"рост\w*|прирост\w*|вырос\w*|упал\w*|выросл\w*|"
    r"компани\w*|бизнес\w*|сеть|сети|магазин\w*|таблиц\w*|"
    r"абсолютн\w*|процентах|деньгах|тенге|рубл\w*|доллар\w*|валют\w*|"
    r"уникальн\w*|различн\w*|разн\w*|активн\w*|количеств\w*|числ[оау]|"
    r"попада\w*|вход\w*|вошл\w*|просто|прямо|только|ещ[её]|тоже|также|теперь|сейчас|вообще|примерно|точно|именно|конкретно|"
    r"раз|раза|г|гг|шт)")
_WORD_RE = re.compile(r"[a-zа-яё0-9]+")


def _mark(spans: list[tuple[int, int]], rx: re.Pattern | str, q: str) -> None:
    rx = re.compile(rx) if isinstance(rx, str) else rx
    spans.extend(m.span() for m in rx.finditer(q) if m.end() > m.start())


def _residual_words(parsed: dict[str, Any], roles: dict[str, str], values: dict[str, list[str]],
                    data_start: date | None, data_end: date | None) -> list[str]:
    """Слова вопроса, которые не съел ни один слот и которые не служебные."""
    from app.domain.ai.column_roles import column_stems
    from app.domain.ai.column_roles import tokens as col_tokens
    from app.domain.ai.question_parser import (
        DIMENSION_PATTERNS,
        LIMIT_RES,
        METRIC_PATTERNS,
        _value_tokens,
        period_spans,
        token_pattern,
    )

    q = parsed["q"]
    spans: list[tuple[int, int]] = []
    if data_start and data_end:
        spans += period_spans(q, data_start, data_end)
    for _, pat in METRIC_PATTERNS + DIMENSION_PATTERNS:
        _mark(spans, pat, q)
    for rx in LIMIT_RES:
        _mark(spans, rx, q)
    for rx in (COMPARISON_RE, _TIMELINE_RE, _SHARE_RE, _COUNT_DIM_RE, _ELLIPTIC_RE,
               r"месяц\w*\s+к\s+месяц\w*|м/м|(?<![a-z])mom(?![a-z])", r"антирейтинг|аутсайдер",
               r"дн\w*\s+недел\w*|день\s+недел\w*", r"отмен[её]нн\w*|отмен\w*", r"распределени\w*"):
        _mark(spans, rx, q)
    tokens = {t for vals in detect_filters_detailed(q, values).values() for t in vals.values()}
    for vals in parsed.get("extra_filters", {}).values():
        tokens.update(t for v in vals for t in _value_tokens(str(v)))
    for t in tokens:
        _mark(spans, token_pattern(t), q)
    cols = set(parsed.get("extra_cols") or []) | {c for c in roles.values() if c in values or c in q}
    for col in cols:
        # Слова имени колонки целиком («тип» в «тип_оплаты») — column_stems короткие слова отбрасывает
        stems = column_stems(col) + [t[: max(3, len(t) - 2)] for t in col_tokens(col) if len(t) >= 3]
        for st in stems:
            _mark(spans, r"(?<![a-zа-яё])" + re.escape(st), q)

    out = []
    for m in _WORD_RE.finditer(q):
        w = m.group(0)
        if any(s < m.end() and m.start() < e for s, e in spans):
            continue
        if _FILLER_RE.fullmatch(w) or (len(w) <= 2 and not w.isdigit()):
            continue
        out.append(w)
    return out


def coverage_gaps(plan: Plan, parsed: dict[str, Any], roles: dict[str, str], values: dict[str, list[str]],
                  data_start: date | None, data_end: date | None) -> list[str]:
    """Что в вопросе осталось непонятым или непринятым расчётом. Пустой список — план отвечает на вопрос."""
    from app.domain.ai.question_parser import unparsed_period_words

    q = parsed["q"]
    kind = plan.kind
    gaps: list[str] = []
    for rx, served in _MEANING_WORDS:
        m = rx.search(q)
        if m and kind not in served:
            gaps.append(m.group(0))
    if data_start and data_end:
        words = unparsed_period_words(q, data_start, data_end)
        if kind == "forecast":
            words = [w for w in words if not re.search(r"месяц", w)]  # «на следующий месяц» — горизонт прогноза
        gaps += words

    accepts = _ACCEPTS.get(kind, frozenset())
    periods = parsed["periods"]
    if periods:
        if kind == "compare":
            pass
        elif "period" not in accepts:
            # «Какие категории падают в последнем квартале» — шаг расчёта, а не потерянный период
            if not (kind == "change_by_dimension" and len(periods) == 1
                    and (plan.kwargs.get("months") or re.search(r"последн\w*\s+(?:квартал|месяц)", q))):
                gaps.append("период")
        elif len(periods) > 1:
            gaps.append("два периода")
    if parsed["filters"] and "filters" not in accepts:
        gaps.append("фильтр")
    if parsed["dropped_filters"]:
        gaps.append("значение как фильтр")  # «Сколько товаров в категории Часы» — без фильтра считался весь ассортимент
    metric = parsed["metric"]
    # Динамика считает и другой показатель, если план его взял («как менялась скидка»); «рост прибыли м/м» — нет
    own_metric = kind == "timeline" and plan.kwargs.get("metric") == metric
    if metric and metric != "revenue" and ("metric" not in accepts or kind in _REVENUE_ONLY) and not own_metric:
        gaps.append(f"показатель {metric}")
    if parsed["limit"] and "limit" not in accepts:
        gaps.append("лимит")
    group_dims = parsed["group_dims"]
    if kind == "breakdown" and len(group_dims) > (1 if parsed["groups"] else 2):
        gaps.append("третий разрез")
    if kind in ("compare", "timeline", "forecast", "summary_pack", "weak_spots", "discount_effect") and \
            (group_dims or parsed["groups"]):
        gaps.append("разрез")
    if kind != "group_top" and re.search(r"(?<![а-яё])кажд", q) and (parsed["limit"] or _SUPERLATIVE_RE.search(q)):
        gaps.append("в каждой группе")  # «Топ-3 товара в каждой категории» — лидеры внутри групп, а не общий топ
    if kind in ("totals", "compare") and _SUPERLATIVE_RE.search(q) and not EXTREME_RE.search(q):
        gaps.append("лидер без разреза")  # «Кто продал больше всех» — не общий итог
    if kind == "totals" and _SHARE_RE.search(q):
        gaps.append("доля")  # «Какую долю занимает Алматы» — итог по фильтру без доли
    step_q = re.sub(r"\w*квартал\w*", " ", q) if kind == "timeline" and plan.kwargs.get("granularity") == "quarter" else q
    if kind != "change_by_dimension" and _STEP_UNSUPPORTED_RE.search(step_q):
        gaps.append("шаг")
    if kind == "weak_spots" and re.search(r"успешн|рост|всплеск|выше", q):
        gaps.append("рост")  # слабые места ищут просадки, а спросили про всплески
    if kind in _GENERIC:
        gaps += _residual_words(parsed, roles, values, data_start, data_end)
    return gaps
