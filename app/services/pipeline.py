"""Общий конвейер ответа на вопрос: данные → промпт ответа → постобработка.

Им пользуются оба входа: WebSocket (streaming.process_question_streaming, его использует UI)
и HTTP (llm.process_question). Раньше это были две копии логики, и они разошлись:
HTTP-путь затирал готовые данные сгенерированным SQL, а исправление значений фильтров
было только в нём.

Порядок:
1. Типовой вопрос (domain.ai.router) — готовый расчёт (services.insights), без SQL от модели.
2. Остальное — SQL от модели: схема со значениями колонок, эталонные примеры,
   до трёх попыток «выполнить → взять ошибку → исправить».
3. Ответ модель пишет по уже отформатированным числам (domain.ai.data_format),
   после генерации разряды сверяются с данными.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Awaitable, Callable, Optional

from app.domain.ai import router as router_mod
from app.domain.ai import sql_shape
from app.domain.ai.data_format import KEY_LABELS, fix_magnitudes, format_rows_for_prompt, format_value, kind_of
from app.domain.ai.question_parser import detect_ascending
from app.domain.ai.intent_classifier import classify_intent
from app.domain.ai.response_builder import (
    clean_answer,
    detect_chart_type,
    has_cjk,
    normalize_currency,
)
from app.domain.ai.sql_examples import build_definitions, build_examples, select_examples
from app.domain.ai.sql_utils import (
    fix_current_date, fix_filter_values, fix_unknown_column, remap_table_names, unknown_column,
)
from app.services import analytics as analytics_svc
from app.services import insights
from app.services.currency import get_local_currency
from app.services.preanalysis import load_manifest
from app.shared.prompts.templates import (
    SUMMARY_PROMPT,
    SUMMARY_PROMPT_EXTENDED,
    currency_rule,
    get_system_prompt,
    get_tables_system_prompt,
    summary_system_message,
)
from app.utils.sql_safety import full_validate, sanitize_sql

logger = logging.getLogger(__name__)

Status = Callable[[str], Awaitable[None]]

#: Запрос выполнен, но условию ничего не соответствует — это ответ («таких товаров нет»), а не сбой
EMPTY_ANSWER = "Запрос выполнен: подходящих записей в данных нет."

#: Сколько раз просить модель исправить SQL после ошибки выполнения
SQL_FIX_ATTEMPTS = 3

#: Лимит токенов ответа: 250 обрывали топ-10 и разрезы «регион × категория» на полуслове
SUMMARY_NUM_PREDICT = 700


@dataclass
class Prepared:
    intent: str = "sql"
    data: Optional[list] = None
    sql: Optional[str] = None
    note: str = ""
    chart_type: Optional[str] = None
    chart_value_key: Optional[str] = None
    extended: bool = False
    answer: Optional[str] = None      # готовый ответ без генерации (уточнение, ошибка)
    prompt_rows: Optional[list] = None  # строки для модели — только нужные колонки (None — все)
    summary_question: Optional[str] = None  # вопрос с конкретным периодом вместо «прошлый месяц»
    error: Optional[str] = None
    extra: dict = field(default_factory=dict)


async def _noop(_: str) -> None:
    return None


# ── Готовые расчёты ───────────────────────────────────────────────────────────

def _run_plan(conn, ctx: insights.TableCtx, plan: router_mod.Plan, dataset_id, manifest) -> tuple[list, str]:
    if plan.kind == "weak_spots":
        rows = analytics_svc.find_weak_spots(conn, dataset_id=dataset_id, manifest=manifest)
        return rows, "Найденные слабые места и аномалии: просадки регионов (полные месяцы), низкая маржа, убыточные скидки, отстающие менеджеры."
    fn = getattr(insights, plan.kind)
    return fn(conn, ctx, **plan.kwargs)


#: Расчёты, у которых результат — рейтинг: лидера и порядок модель путала, поэтому их пишет код
# loss_items не здесь: там строки — наименее маржинальные, и «1-е место» модель читала как «лидер по прибыли»
_RANKED = {"breakdown", "returns_overview", "abc", "change_by_dimension", "churned_customers"}


def _is_num(v) -> bool:
    # Decimal — тоже число: DuckDB возвращает его для SUM(целое) * 1.2 и CAST(... AS DECIMAL)
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)


def ranking_note(rows: list[dict], value_key: str, ascending: bool = False) -> str:
    """«Рейтинг: 1-е место — Омаров Т. (713,44 млн); …; последнее — …» — порядок считает код."""
    if not rows or not isinstance(rows[0], dict) or value_key not in rows[0]:
        return ""
    labels = [k for k, v in rows[0].items() if isinstance(v, str)]
    if len(labels) != 1:
        return ""
    lk = labels[0]
    vals = [(r[lk], r[value_key]) for r in rows if _is_num(r.get(value_key))]
    if len(vals) < 2:
        return ""
    negative = all(v <= 0 for _, v in vals)
    if negative and not ascending:
        # Суммы возвратов со знаком «−»: «наибольший возврат» — наибольший по модулю, а не ближайший к нулю
        order = sorted(vals, key=lambda x: abs(x[1]), reverse=True)
    else:
        # По возрастанию («сильнее всего упали») — самое отрицательное первым
        order = sorted(vals, key=lambda x: x[1], reverse=not ascending)
    kind = kind_of(value_key, [v for _, v in vals])
    # Название показателя — как в «Отсортировано по показателю …»: раньше в одном пояснении было
    # «заказов» и «число заказов», и модель не понимала, что это одно и то же
    from app.domain.ai.question_parser import METRIC_LABELS

    label = METRIC_LABELS.get(value_key) or KEY_LABELS.get(value_key, value_key)
    metric = label + (" (по модулю, значения со знаком минус)" if negative and not ascending else "")
    places = "; ".join(f"{i + 1}-е место — {n} ({format_value(v, kind)})" for i, (n, v) in enumerate(order[:3]))
    tail = f"; последнее место — {order[-1][0]} ({format_value(order[-1][1], kind)})" if len(order) > 3 else ""
    direction = "от меньшего к большему" if ascending else "от большего к меньшему"
    return f"Рейтинг по показателю «{metric}» ({direction}), посчитан точно: {places}{tail}."


def sql_ranking_note(rows: list[dict], sql: str, question: str) -> str:
    """Рейтинг по строкам SQL модели с одной подписью — по тому, как SQL их отсортировал.

    Раньше бралась колонка последнего пункта ORDER BY: на «ORDER BY region, revenue DESC» это
    region, текстовая, и рейтинг уходил в первую числовую колонку.
    """
    if not rows or len(rows) < 2 or not isinstance(rows[0], dict):
        return ""
    first = rows[0]
    labels = [k for k, v in first.items() if isinstance(v, str)]
    nums = [k for k, v in first.items() if _is_num(v)]
    if not labels or not nums:
        return ""
    items = sql_shape.order_items(sql) or []
    sorted_by = [(k, not desc) for k, desc in items if k in nums]
    if len(labels) != 1:
        # Несколько подписей: какой рейтинг нужен, решает вопрос, а не порядок строк в SQL модели
        # («ORDER BY region, margin_pct» давал лидеров по марже внутри города на вопрос о прибыли
        # в каждой категории). Лидеров внутри групп считает question_views
        return ""
    key, asc = sorted_by[0] if sorted_by else (nums[0], detect_ascending(question))
    return ranking_note(rows, key, asc)


def grain_note(rows: list[dict]) -> str:
    """Что такое одна строка, когда подписей несколько: маржу пары «категория × менеджер» модель
    выдавала за маржинальность категории."""
    if not rows or not isinstance(rows[0], dict):
        return ""
    labels = [k for k, v in rows[0].items() if isinstance(v, str)]
    if len(labels) < 2:
        return ""
    combo = " × ".join(_label(k) for k in labels)
    return (f"Каждая строка — сочетание «{combo}»: показатели строки посчитаны для этого сочетания, "
            f"а не для «{_label(labels[0])}» в целом.")


def _fmt_value(v) -> str:
    return format_value(v, kind_of("", [v])) if _is_num(v) else str(v)


def conditions_note(sql: Optional[str], data_start, data_end) -> str:
    """Какие строки отобрал SQL и что охватывает таблица.

    Раньше было только «Данные охватывают 05.12.2025–05.12.2026» — охват всей таблицы. Строки
    результата (без даты и города) модель сверяла с вопросом «за первое полугодие» и писала,
    что период не соответствует и данных нет.
    """
    f = sql_shape.applied_filters(sql or "")
    parts = []
    if f and f.period:
        start, end = f.period
        if start and end:
            parts.append(f"период {start:%d.%m.%Y}–{end:%d.%m.%Y}")
        else:
            parts.append(f"период с {start:%d.%m.%Y}" if start else f"период по {end:%d.%m.%Y}")
    for c in (f.conditions if f else []):
        if c.op == "IN":
            parts.append(f"{_label(c.column)}: {', '.join(map(_fmt_value, c.values))}")
        elif c.op == "NOT IN":
            parts.append(f"{_label(c.column)}: кроме {', '.join(map(_fmt_value, c.values))}")
        else:
            parts.append(f"{_label(c.column)} {c.op} {_fmt_value(c.values[0])}")
    if parts and f and not f.complete:
        parts.append("и другие условия запроса")
    out = []
    if parts:
        out.append(f"Условия отбора уже применены к строкам: {'; '.join(parts)}. Все строки ниже — именно с этими "
                   f"условиями: не сверяй период вопроса с охватом таблицы и не пиши, что данных за период нет.")
    if data_start and data_end:
        out.append(f"Вся таблица (без условий запроса) охватывает {data_start:%d.%m.%Y}–{data_end:%d.%m.%Y}.")
        if f and f.period:
            start, end = f.period
            if (start and start < data_start) or (end and end > data_end):
                out.append(f"Часть запрошенного периода вне данных: данные есть только с {data_start:%d.%m.%Y} "
                           f"по {data_end:%d.%m.%Y} — скажи об этом.")
    return " ".join(out)


#: «в каждой категории», «по каждому региону», «среди каждого канала»
_EACH_RE = re.compile(r"(?<![а-яё])(?:в|во|по|для|среди|из)\s+кажд\w*\s+[а-яё]+")
#: Где кончается часть вопроса: «…, и покажи, какой менеджер …» — лидер ищется в своей части
_CLAUSE_SPLIT_RE = re.compile(r"[,;.!?]|\s(?:и|а\s+также|а)\s+(?=покажи|назови|скажи|определи|выведи|какой|какая|какие|кто)")


def _query_filters(ctx: insights.TableCtx, sql: str):
    """Условия SQL модели в виде, который принимают готовые расчёты: (период, фильтры-равенства).

    None — условия не переносятся: OR, JOIN, сравнение «больше/меньше» по числам, неизвестная колонка.
    """
    from app.domain.ai.question_parser import Period

    f = sql_shape.applied_filters(sql or "")
    if not f or not f.complete:
        return None
    columns = {c.lower(): c for c in ctx.columns}
    filters: dict[str, list] = {}
    for c in f.conditions:
        col = columns.get(c.column.lower())
        if not col or c.op not in ("=", "IN") or col in filters:
            return None
        filters[col] = [str(v) for v in c.values]
    period = None
    if f.period:
        start = f.period[0] or ctx.data_start
        end = f.period[1] or ctx.data_end
        if not start or not end or start > end:
            return None
        period = Period(f"{start:%d.%m.%Y}–{end:%d.%m.%Y}", start, end + timedelta(days=1))
    return period, filters


@dataclass
class QuestionViews:
    """Части вопроса, посчитанные кодом с условиями отбора из SQL модели.

    leaders — «какой менеджер дал наибольшую прибыль в каждой категории»: строки insights.group_leaders.
    comparisons — «сравни маржинальность по категориям в Алматы и Астане»: по одному на каждый
    перечисленный показатель, значения по группам и в целом.
    *_wanted — эта часть в вопросе есть; unparsed — в вопросе есть то, чего код не разбирает (второй
    период, «топ-5», лишний разрез). Ответ собирает код, только если всё распознано и посчитано.
    """
    period: object = None
    filters: dict = field(default_factory=dict)
    leaders_wanted: bool = False
    comparison_wanted: bool = False
    leaders: Optional[dict] = None
    comparisons: list = field(default_factory=list)
    unparsed: str = ""

    @property
    def any(self) -> bool:
        return bool(self.leaders or self.comparisons)

    @property
    def complete(self) -> bool:
        return (self.any and not self.unparsed and (self.leaders is not None or not self.leaders_wanted)
                and (bool(self.comparisons) or not self.comparison_wanted))


def _leader_clause(q: str, each: re.Match) -> tuple[str, str]:
    """Часть вопроса с «в каждой …» и всё остальное."""
    bounds = [0] + [m.end() for m in _CLAUSE_SPLIT_RE.finditer(q) if m.end() <= each.start()]
    start = bounds[-1]
    stop = next((m.start() for m in _CLAUSE_SPLIT_RE.finditer(q, each.end())), len(q))
    return q[start:stop], q[:start] + " " + q[stop:]


#: Между словами показателей при перечислении: «выручк|у и число |заказ», «маржу, средний чек и выручку»
_METRIC_JOIN_RE = re.compile(r"^[а-яё]*\s*(?:,\s*(?:и\s+|а\s+также\s+)?|и\s+|а\s+также\s+)(?:[а-яё]+\s+)?$")


def asked_metrics(text: str) -> list[str]:
    """Показатели, которые вопрос перечисляет через «и» или запятую, вместе с главным (detect_metric).

    Остальные слова показателей — часть условий или разрезов: «только завершённые заказы»,
    «по каналам продаж» не делают из вопроса о марже вопрос о числе заказов и выручке.
    """
    from app.domain.ai.question_parser import METRIC_PATTERNS, detect_metric

    main = detect_metric(text)
    if not main:
        return []
    hits: list[tuple[int, int, str]] = []
    for start, end, metric in sorted((m.start(), m.end(), metric) for metric, pat in METRIC_PATTERNS
                                     for m in pat.finditer(text)):
        if hits and start < hits[-1][1]:
            continue  # «средний чек» и «чек», «сумма продаж» и «продаж» — одно слово показателя
        hits.append((start, end, metric))
    chains, chain = [], []
    for i, hit in enumerate(hits):
        if chain and not _METRIC_JOIN_RE.match(text[hits[i - 1][1]:hit[0]]):
            chains.append(chain)
            chain = []
        chain.append(hit[2])
    chains.append(chain)
    found = next(c for c in chains if main in c)
    return list(dict.fromkeys(found))


def _leftover(rest: str, ctx: insights.TableCtx, question: str, dims: list[str]) -> str:
    """Что вопрос спрашивает сверх распознанного — тогда текст пишет модель с точными частями в пояснении."""
    from app.domain.ai.question_parser import detect_limit, parse_periods

    if _SUPERLATIVE_RE.search(rest) or detect_limit(rest):
        return "рейтинг вне «в каждой …»"
    if ctx.data_start and ctx.data_end and len(parse_periods(question, ctx.data_start, ctx.data_end)) > 1:
        return "несколько периодов"
    if len(dims) > 1:
        return "несколько разрезов"
    return ""


def question_views(conn, ctx: Optional[insights.TableCtx], question: str, sql: str) -> Optional[QuestionViews]:
    """Ответ на части вопроса, посчитанный кодом: строки SQL модели бывают не в том разрезе.

    «Сравни маржинальность по категориям в Алматы и Астане … какой менеджер дал наибольшую прибыль
    в каждой категории» — модель писала один SQL с менеджером, категорией и городом, и рассказчик
    выдавал маржу менеджера за маржу категории, а прибыль брал из соседней колонки. Здесь условия
    отбора берутся из SQL модели (их она пишет верно), разрезы — из вопроса, числа — готовыми
    расчётами. None — условия SQL не переносятся в готовые расчёты.
    """
    from app.domain.ai.question_parser import detect_dimensions, detect_metric

    if ctx is None or not ctx.roles:
        return None
    taken = _query_filters(ctx, sql)
    if taken is None:
        return None
    q = question.lower()
    each = _EACH_RE.search(q)
    views = QuestionViews(period=taken[0], filters=taken[1],
                          leaders_wanted=bool(each and _SUPERLATIVE_RE.search(q)),
                          comparison_wanted=classify_intent(question) == "comparison")
    rest = q
    if views.leaders_wanted:
        # В части с «в каждой …» — кто (менеджер), в чём (прибыль), в разрезе чего (категория)
        clause, rest = _leader_clause(q, each)
        groups = detect_dimensions(each.group(0), ctx.roles)
        items = [d for d in detect_dimensions(clause, ctx.roles) if d not in groups]
        metric = detect_metric(clause) or "revenue"
        if len(groups) == 1 and len(items) == 1 and not detect_ascending(clause):
            rows = insights.group_leaders(conn, ctx, groups[0], items[0], metric, views.period, views.filters)
            if rows:
                views.leaders = {"group": groups[0], "item": items[0], "metric": metric, "rows": rows}
    compared = [col for col, vals in views.filters.items() if len(set(vals)) >= 2]
    col = compared[0] if views.comparison_wanted and len(compared) == 1 else None
    dims = [d for d in detect_dimensions(rest, ctx.roles) if ctx.roles.get(d) != col]
    views.unparsed = _leftover(rest, ctx, question, dims)
    if not views.comparison_wanted:
        if views.leaders_wanted and not views.unparsed and (dims or detect_metric(rest)):
            # «Покажи выручку по месяцам и какой менеджер лучший в каждой категории» — выручку код не считал
            views.unparsed = "другая часть вопроса"
        return views
    if col is None or len(dims) > 1:
        return views
    metrics = asked_metrics(rest) or ["revenue"]
    totals, _ = insights.breakdown(conn, ctx, [col], metrics[0], period=views.period, filters=views.filters)
    rows, group, cut = [], None, ""
    if dims:
        group = ctx.roles.get(dims[0], dims[0])
        rows, cut = insights.breakdown(conn, ctx, [dims[0], col], metrics[0], period=views.period,
                                       filters=views.filters)
        rows = sorted(rows, key=lambda r: (str(r.get(group)), str(r.get(col))))
    if "Всего групп:" in cut or not totals or (dims and not rows):
        return views  # строки разреза обрезаны лимитом — шаблон показал бы не все группы
    for metric in metrics:
        if metric in totals[0] and (not rows or metric in rows[0]):
            views.comparisons.append({"col": col, "metric": metric, "group": group, "rows": rows,
                                      "values": [r.get(col) for r in totals], "totals": totals})
    if len(views.comparisons) < len(metrics):
        views.comparisons = []  # одного из перечисленных показателей нет в данных
    return views


def _compare_line(rows: list[dict], group: Optional[str], col: str, metric: str) -> str:
    kind = kind_of(metric, [r.get(metric) for r in rows])
    if group is None:
        return ", ".join(f"{r.get(col)} — {format_value(r.get(metric), kind)}" for r in rows)
    by_group: dict = {}
    for r in rows:
        by_group.setdefault(r.get(group), []).append(f"{r.get(col)} {format_value(r.get(metric), kind)}")
    return "; ".join(f"{g}: {', '.join(vs)}" for g, vs in by_group.items())


def views_note(views: Optional[QuestionViews]) -> str:
    """Посчитанные части вопроса — для рассказчика (режим «подробно» и неполное разложение)."""
    if not views or not views.any:
        return ""
    notes = []
    if views.leaders:
        lv = views.leaders
        notes.append(insights.leaders_text(lv["rows"], _label(lv["group"]), lv["metric"]))
    for c in views.comparisons:
        parts = [_compare_line(c["rows"], c["group"], c["col"], c["metric"])] if c["group"] else []
        parts.append(("в целом: " if parts else "") + _compare_line(c["totals"], None, c["col"], c["metric"]))
        notes.append(f"Сравнение «{_label(c['col'])}» по показателю «{_label(c['metric'])}» — " + "; ".join(parts))
    return ("ОТВЕТ НА ВОПРОС (посчитан точно, с теми же условиями отбора, что у запроса; цифры и лидеров бери отсюда, "
            "а не из строк ниже): " + ". ".join(n.rstrip(".") for n in notes) + ".")


def _views_scope(views: QuestionViews, skip: Optional[str] = None) -> str:
    """«период 01.01.2026–30.06.2026; статус: completed» — условия, с которыми посчитан ответ."""
    parts = [f"период {views.period.label}"] if views.period else []
    parts += [f"{_label(col)}: {', '.join(map(str, vals))}" for col, vals in views.filters.items() if col != skip]
    return f" ({'; '.join(parts)})" if parts else ""


def _capped(lines: list[str]) -> list[str]:
    if len(lines) <= _ROW_LIMIT:
        return lines
    return lines[:_ROW_LIMIT] + [f"… и ещё {len(lines) - _ROW_LIMIT} — полный список в таблице."]


def _comparison_text(c: dict, views: QuestionViews, currency: str) -> str:
    col, metric, group = c["col"], c["metric"], c["group"]
    values = c["values"]
    nums = [r.get(metric) for r in c["rows"] + c["totals"]]
    names = " и ".join(map(str, values)) if len(values) == 2 else ", ".join(map(str, values))
    head = (f"{_cap(_label(metric))}" + (f" по группам «{_label(group)}»" if group else "")
            + f": {names}{_views_scope(views, col)}:")
    lines, wins = [], {}
    if group:
        by_group: dict = {}
        for r in c["rows"]:
            by_group.setdefault(r.get(group), {})[r.get(col)] = r.get(metric)
        for g, vals in by_group.items():
            lines.append(f"- {g}: " + ", ".join(f"{v} — {_val(metric, vals.get(v), currency, nums)}" for v in values))
            scored = [(vals[v], v) for v in values if _is_num(vals.get(v))]
            if len(scored) == len(values) and len({s for s, _ in scored}) == len(scored):
                top = max(scored)[1]
                wins[top] = wins.get(top, 0) + 1
        lines = _capped(lines)
    total = {r.get(col): r.get(metric) for r in c["totals"]}
    lines.append(f"- {'В целом' if group else 'Итого'}: "
                 + ", ".join(f"{v} — {_val(metric, total.get(v), currency, nums)}" for v in values))
    text = head + "\n" + "\n".join(lines)
    scored = [(total[v], v) for v in values if _is_num(total.get(v))]
    if len(values) == 2 and len(scored) == 2 and scored[0][0] != scored[1][0]:
        (hi, a), (lo, b) = sorted(scored, reverse=True)
        diff = float(hi) - float(lo)
        gap = (format_value(diff, "pct").replace(" %", " п.п.") if metric == "margin_pct"
               else _val(metric, diff, currency, nums))
        summary = [f"В целом выше — {a}: на {gap}"]
        if group and wins:
            # Группы, где значение есть только у одного из сравниваемых, в счёт не идут
            n = sum(wins.values())
            summary.append("По группам: " + ", ".join(f"{v} выше в {wins.get(v, 0)} из {n}" for v in values))
        text += "\n\n" + " ".join(s.rstrip(".") + "." for s in summary)
    return text


def _leaders_answer(lv: dict, views: QuestionViews, currency: str) -> str:
    rows, metric = lv["rows"], lv["metric"]
    nums = [r["best"] for r in rows] + [r["total"] for r in rows if r["total"] is not None]
    head = (f"{_cap(_label(lv['item']))} с наибольшим показателем «{_label(metric)}» в каждой группе "
            f"«{_label(lv['group'])}»{_views_scope(views)}:")
    lines = []
    for r in rows:
        line = f"- {r['g']}: {r['leader']} — {_val(metric, r['best'], currency, nums)}"
        if r["total"] is not None:
            line += f" (всего по группе {_val(metric, r['total'], currency, nums)})"
        lines.append(line)
    return head + "\n" + "\n".join(_capped(lines))


def views_answer(views: Optional[QuestionViews], question: str, currency: str,
                 rows: Optional[list] = None) -> Optional[str]:
    """Текст ответа без модели, если код посчитал все распознанные части вопроса.

    Рассказчик получал эти же числа в пояснении и всё равно путал лидеров («Мебель: Лебедева»
    при лидере Иванове) и писал неверный вывод о том, какой город впереди. Так же, как готовые
    расчёты (plan_answer), однозначный ответ собирает код; «почему», «оцени» и т. п. пишет модель.
    rows — строки SQL под ответом: если они в другом разрезе, об этом последняя строка ответа.
    """
    if not views or not views.complete or _OPEN_QUESTION_RE.search(question.lower()):
        return None
    parts = [_comparison_text(c, views, currency) for c in views.comparisons]
    if views.leaders:
        parts.append(_leaders_answer(views.leaders, views, currency))
    labels = [k for k, v in rows[0].items() if isinstance(v, str)] if rows and isinstance(rows[0], dict) else []
    if labels:
        parts.append(f"Таблица под ответом — строки запроса в разрезе «{' × '.join(_label(k) for k in labels)}».")
    return "\n\n".join(parts)


def _question_values(ctx: Optional[insights.TableCtx], question: str) -> dict[str, list]:
    """Значения колонок, названные в вопросе: {"region": ["Астана", "Алматы"]} — как их находит роутер."""
    from app.domain.ai.question_parser import detect_filters

    if ctx is None or not ctx.values:
        return {}
    try:
        return detect_filters(question, ctx.values)
    except Exception as e:  # noqa: BLE001 — проверка необязательна
        logger.warning(f"Question values failed: {e}")
        return {}


def pooled_complaint(col: str, groups: dict[str, list]) -> str:
    """Текст для исправления SQL: вопрос сравнивает группы значений, а запрос сложил их вместе."""
    def literal(v) -> str:
        return "'" + str(v).replace("'", "''") + "'"

    cases = " ".join(f"WHEN {col} IN ({', '.join(map(literal, vals))}) THEN {literal(name)}" for name, vals in groups.items())
    return (f"Запрос выполнился, но не отвечает на вопрос: вопрос сравнивает {', '.join(groups)}, а запрос складывает их "
            f"в одну сумму. Добавь в SELECT и GROUP BY выражение CASE {cases} END AS группа, чтобы у каждой группы были "
            f"свои строки. Остальные условия, показатели и разрезы сохрани.")


def ignored_note(ignored: list[tuple[str, list]]) -> str:
    cols = "; ".join(f"{_label(col)} ({', '.join(map(_fmt_value, vals))})" for col, vals in ignored)
    return (f"Запрос не учёл значения из вопроса — {cols}: строки посчитаны без этого условия. Скажи об этом "
            f"прямо и не выдавай строки за ответ именно по этим значениям.")


def ignored_complaint(ignored: list[tuple[str, list]], compare: bool) -> str:
    """Текст для исправления SQL: в вопросе названы значения, а запрос их не касается."""
    col, vals = ignored[0]
    listed = ", ".join(f"'{v}'" for v in vals)
    split = (f" Вопрос сравнивает эти значения — добавь {col} и в SELECT и GROUP BY, чтобы они не сложились."
             if compare and len(vals) > 1 else "")
    return (f"Запрос выполнился, но не отвечает на вопрос: в вопросе названы значения колонки {col} ({listed}), "
            f"а в запросе нет ни этой колонки, ни этих значений. Добавь условие WHERE {col} IN ({listed}).{split} "
            f"Остальные условия, показатели и разрезы сохрани.")


def unsplit_note(merged: list[tuple[str, list]]) -> str:
    cols = "; ".join(f"{_label(col)} ({', '.join(map(_fmt_value, vals))})" for col, vals in merged)
    return (f"Запрос не разделил значения {cols}: в строках они сложены вместе, сравнения между ними нет — "
            f"скажи об этом прямо и не придумывай различий.")


def unsplit_complaint(merged: list[tuple[str, list]]) -> str:
    """Текст для исправления SQL: запрос выполнился, но не отвечает на сравнение."""
    col, vals = merged[0]
    listed = ", ".join(map(_fmt_value, vals))
    return (f"Запрос выполнился, но не отвечает на вопрос: вопрос сравнивает значения колонки {col} ({listed}), "
            f"а запрос складывает их в одну сумму — {col} нет ни в SELECT, ни в GROUP BY. Добавь {col} в SELECT и "
            f"GROUP BY (или посчитай показатели отдельно для каждого значения: SUM(...) FILTER (WHERE {col} = ...)). "
            f"Остальные условия, показатели и разрезы сохрани.")


_SUPERLATIVE_RE = re.compile(r"самы|больше всего|меньше всего|лучш|худш|наибол|наимен|лидер|лидир|популярн")


_RELATIVE_PERIOD_RE = re.compile(
    r"(за\s+)?(прошл\w*|предыдущ\w*|последн\w*|эт\w+|текущ\w*)\s+(месяц\w*|квартал\w*|год\w*|недел\w*)"
    r"|(за\s+)?последни\w*\s+\d+\s+\w+", re.IGNORECASE)


def concrete_question(question: str, plan: router_mod.Plan) -> Optional[str]:
    """«Выручка за прошлый месяц» → «Выручка за октябрь 2026»: модель 7B считала «прошлым месяцем»
    сентябрь (по своему представлению о дате) и отвечала, что данных нет."""
    period = plan.kwargs.get("period")
    periods = plan.kwargs.get("periods")
    if period:
        label = period.label.split(" (")[0]
        if period.kind == "days":
            label = f"период {period.start:%d.%m.%Y}–{period.end_inclusive:%d.%m.%Y}"
        replaced, n = _RELATIVE_PERIOD_RE.subn(f"за {label}", question, count=1)
        return replaced if n else f"{question} (период: {label})"
    if periods:
        return f"{question} (периоды: {'; '.join(p.label for p in periods)})"
    return None


def direct_answer(question: str, plan: router_mod.Plan, rows: list[dict], value_key: Optional[str]) -> str:
    """Готовый ответ для однозначных вопросов. Модель 7B при верном рейтинге в промпте
    всё равно называла не того лидера (отвлекалась на соседнюю колонку) и писала
    «за прошлый месяц данных нет» при выручке за октябрь в данных."""
    if not rows or not isinstance(rows[0], dict):
        return ""
    if plan.kind == "totals" and plan.show_metrics and len(rows) == 1:
        r = rows[0]
        parts = [f"{KEY_LABELS.get(k, k)} — {format_value(r.get(k), kind_of(k, [r.get(k)]))}"
                 for k in plan.show_metrics if k in r]
        period = plan.kwargs.get("period")
        when = f" за {period.label} (это и есть запрошенный период)" if period else ""
        return f"ОТВЕТ НА ВОПРОС{when}: {'; '.join(parts)}." if parts else ""
    if plan.kind == "timeline" and re.search(r"рост|измен|менял|месяц к месяцу|динамик|по месяц|квартал", question.lower()):
        # Полный ряд: на «рост месяц к месяцу» модель перечисляла только месяцы с ростом
        if len(rows) > 40:
            return ""  # по дням за год — сотни периодов: в пояснение не помещаются, хватит таблицы
        metric = plan.kwargs.get("metric", "revenue")
        ch_key = "revenue_change_pct" if metric == "revenue" else ("change_pp" if "change_pp" in rows[0] else "change_pct")
        unit = "п.п." if ch_key == "change_pp" else "%"
        kind = kind_of(metric, [r.get(metric) for r in rows])
        parts = []
        for i, r in enumerate(rows):
            ch = r.get(ch_key)
            val = format_value(r.get(metric), kind)
            delta = f"{ch:+.1f}".replace(".", ",").replace("-", "−") if ch is not None else None
            # Пустое изменение — неполный период или его сосед: модель досчитывала его сама («−0,8 п.п.»)
            suffix = f" ({delta} {unit})" if delta else " (изменение не считаем)" if i else ""
            parts.append(f"{r['period']} — {val}{suffix}")
        return ("ОТВЕТ НА ВОПРОС (все периоды по порядку, перечисли каждый; где изменение не считаем — "
                "не вычисляй его сам): " + "; ".join(parts) + ".")
    if plan.kind == "abc" and "abc_class" in rows[0]:
        label = next(k for k, v in rows[0].items() if isinstance(v, str) and k != "abc_class")
        groups = {c: [r for r in rows if r["abc_class"] == c] for c in "ABC"}
        total = sum(r.get("revenue") or 0 for r in rows) or None
        parts = []
        for c, rs in groups.items():
            if not rs:
                continue
            # Из выручки, а не суммой округлённых долей: длинный хвост по 0,0 % давал «класс C — 0,0 %»
            share = sum(r.get("revenue") or 0 for r in rs) * 100.0 / total if total else 0.0
            names = ", ".join(str(r[label]) for r in rs[:8])
            more = f" и ещё {len(rs) - 8}" if len(rs) > 8 else ""
            parts.append(f"класс {c} — {len(rs)} поз., {f'{share:.1f}'.replace('.', ',')} % выручки ({names}{more})")
        return "ОТВЕТ НА ВОПРОС: " + "; ".join(parts) + "."
    if plan.kind == "churned_customers":
        return ""  # общее число и правило — уже в пояснении первой фразой
    if plan.kind == "breakdown" and value_key and _SUPERLATIVE_RE.search(question.lower()):
        labels = [k for k, v in rows[0].items() if isinstance(v, str)]
        if len(labels) != 1:
            return ""
        asc = plan.kwargs.get("ascending", False)
        vals = [r for r in rows if _is_num(r.get(value_key))]
        if not vals:
            return ""
        best = (min if asc else max)(vals, key=lambda r: r[value_key])
        kind = kind_of(value_key, [r[value_key] for r in vals])
        return (f"ОТВЕТ НА ВОПРОС: {best[labels[0]]} — {format_value(best[value_key], kind)} "
                f"(показатель «{KEY_LABELS.get(value_key, value_key)}»).")
    return ""


def _select_columns(rows: list[dict], show: list[str], value_key: Optional[str]) -> Optional[list[dict]]:
    """Оставить для модели подписи, нужные показатели и доли."""
    if not rows or not isinstance(rows[0], dict):
        return None
    labels = [k for k, v in rows[0].items() if isinstance(v, str)]
    if len(labels) >= 2:
        # Разрез из двух измерений: доля от общей выручки у пары «регион × менеджер» модель
        # принимала за долю внутри группы и выводила бессмысленные сравнения. Итоги групп — в пояснении
        rows = [{k: v for k, v in r.items() if not k.endswith("_share_pct")} for r in rows]
    if not show:
        return rows if len(labels) >= 2 else None
    keep = set(show) | ({value_key} if value_key else set())
    keys = [k for k, v in rows[0].items()
            if not _is_num(v) or k in keep or (k.endswith("_share_pct") and k.split("_share")[0] in keep)]
    return [{k: r.get(k) for k in keys} for r in rows]


_DQ_RE = re.compile(r"несостыков|(?<![а-яё])дубл(?:и|ей|ь|ям|ями|ях|ир|икат)|качеств\w* данн|ошибк\w* в данн|противореч\w* в данн|некорректн\w* данн|"
                    r"проверь данн|пропуск\w* в данн|аномали\w* в данн|неполн\w* данн|расхожден")


def _data_quality(db_conn, group: list[dict], question: str) -> Prepared:
    from app.domain.ai.column_roles import column_stems

    tables = [{"name": g.get("name"), "table_name": g.get("table_name")} for g in group if g.get("table_name")]
    ql = question.lower()
    named = [t for t in tables
             if any(re.search(r"(?<![a-zа-яё])" + re.escape(st[:5]), ql) for st in column_stems(str(t["name"])))]
    if named:
        tables = named
    rels = []
    try:
        raw = group[0].get("relationships") if group else None
        rels = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception:
        pass
    rows, note = insights.data_quality(db_conn, tables, rels)
    return Prepared(intent="sql", data=rows, note=note, chart_type=None,
                    answer=insights.data_quality_answer(rows), extra={"plan": "data_quality"})


#: Предлоги, союзы и единицы — не аббревиатуры («по» в «отсрочка_по_договору» совпадало с каждым вопросом)
_SHORT_WORDS = {"по", "на", "во", "со", "до", "от", "за", "из", "не", "но", "ли", "или", "для", "при", "без", "под",
                "над", "kzt", "rub", "usd", "eur", "руб", "шт", "id", "no", "num", "the", "of", "and", "ед", "изм"}

_SALES_Q_RE = re.compile(r"выруч|продаж|продал|прода[её]т|продав|оборот|\bчек")


#: Расчёты, которые применяют фильтры: неузнанное название в вопросе для них — повод уйти в SQL
_FILTERABLE = {"totals", "breakdown", "compare", "timeline", "returns_overview", "abc", "loss_items",
               "churned_customers", "customers_overview", "discount_effect", "change_by_dimension", "group_top"}


def resolve_entities(conn, ctx: insights.TableCtx, question: str) -> tuple[dict[str, list[str]], list[str]]:
    """Найти в данных названия, которых нет в списке значений: город среди 80 городов, бренд среди сотен.

    Возвращает ({колонка: значения} — фильтры для роутера, [слова, которых в данных нет]).
    """
    from app.domain.ai.question_parser import unresolved_words, word_value_regex

    words = unresolved_words(question, ctx.values, ctx.roles, ctx.columns)
    if not words:
        return {}, []
    text_cols = [c for c, t in ctx.col_types.items() if str(t).upper().startswith("VARCHAR")]
    # Порядок поиска: колонки с ролью разреза — раньше прочих
    role_cols = [ctx.roles[r] for r in ("region", "customer", "product", "brand", "manager", "warehouse", "channel",
                                        "category", "sku") if r in ctx.roles and ctx.roles[r] in text_cols]
    order = role_cols + [c for c in text_cols if c not in role_cols]
    extra: dict[str, list[str]] = {}
    left = []
    for w in words:
        rx = word_value_regex(w)
        hit = None
        for col in order:
            if col in ctx.values:
                vals = [v for v in ctx.values[col] if v is not None and re.search(rx, str(v).lower())]
            else:
                try:
                    vals = [r[0] for r in conn.execute(
                        f'SELECT DISTINCT CAST("{col}" AS VARCHAR) FROM {ctx.table} '
                        f'WHERE regexp_matches(lower(CAST("{col}" AS VARCHAR)), ?) LIMIT 50', [rx]).fetchall()]
                except Exception:
                    vals = []
            if vals:
                hit = (col, vals)
                break
        if hit:
            extra.setdefault(hit[0], [])
            extra[hit[0]] += [v for v in hit[1] if v not in extra[hit[0]]]
        else:
            left.append(w)
    return extra, left


def _select_tables(db_conn, group: list[dict], question: str):
    """Какие таблицы группы нужны вопросу.

    Возвращает (ctx, id, манифест, sql_tables): ctx главной таблицы (продажи) — если вопрос про неё,
    иначе None и список из 1–2 таблиц для SQL. Раньше модели давали все листы сразу (10 таблиц
    выгрузки 1С) — она путала листы и колонки, и ни один такой запрос не выполнялся.
    """
    from app.domain.ai.column_roles import column_stems, infer_roles, tokens
    from app.domain.ai.question_parser import (
        EXCLUDED_RE, _stem, _value_tokens, column_mentions, detect_filters_detailed,
    )

    built = []
    for gd in group:
        m = load_manifest(db_conn, gd.get("id"))
        c = insights.build_ctx(db_conn, gd.get("id"), m)
        if c and "date" in c.roles:
            built.append(((sales_score(gd, c), (m or {}).get("row_count") or 0), gd, c, m))
    if not built:
        return None, None, None, None
    # Главная таблица — по признакам продаж, и только при равенстве — по числу строк: лист «Поступления»
    # на 900 строк с «датой» и «суммой» раньше считался продажами вместо «Продаж» на 300 строк
    _, primary, ctx, m = max(built, key=lambda x: x[0])
    ql = question.lower()
    # Слова, уже узнанные как значения главной таблицы («онлайн-канал» — точка продаж), из поиска убираем:
    # иначе «канал» находил колонку «канал» листа возвратов
    for col, matched in detect_filters_detailed(question, ctx.values).items():
        for v in matched:
            # Все слова значения, включая служебные («канал» в «Онлайн-канал»)
            for t in re.split(r"[^a-zа-яё0-9]+", str(v).lower()):
                if len(t) >= 4:
                    ql = re.sub(r"(?<![a-zа-яё])" + re.escape(_stem(t)) + r"[a-zа-яё]*", " ", ql)
    # Исключённое из расчёта — не повод брать лист: «без учёта возвратов» добавляло к вопросу о марже
    # лист «Возвраты»
    ql = EXCLUDED_RE.sub(" ", ql)
    own_stems = {_stem(t) for vs in ctx.values.values() for v in vs for t in _value_tokens(str(v))}
    own_stems |= {st for c in ctx.columns for st in column_stems(c)}

    scores: list[tuple[int, dict]] = []
    for gd in group:
        if gd.get("id") == primary.get("id"):
            continue
        score = 0
        # Название листа в вопросе: «остатки», «поступления», «поставщики»
        if any(re.search(r"(?<![a-zа-яё])" + re.escape(st[:4]), ql) for st in column_stems(str(gd.get("name", "")))):
            score += 5
        # Колонки, которых нет в главной таблице: «дней хранения», «причина», «банк»
        try:
            cols = json.loads(gd["columns"]) if isinstance(gd.get("columns"), str) else (gd.get("columns") or [])
        except Exception:
            cols = []
        other = []
        for col in cols:
            key = col.get("key")
            if not key or key in ctx.columns:
                continue
            # «склад» поступлений — тот же смысл, что «торговая точка» продаж: не признак другого листа
            kind = {"numeric": "DOUBLE", "date": "TIMESTAMP"}.get(col.get("type"), "VARCHAR")
            if set(infer_roles([(key, kind)])) & set(ctx.roles):
                continue
            other.append(key)
        strict = column_mentions(ql, other)
        loose = [c for c in column_mentions(ql, other, loose=True) if c not in strict]
        score += 2 * len(strict) + len(loose)
        # Аббревиатура целым словом («ДДС» в «статья_ддс», «ОСВ») — сильный признак листа
        acr = {t for c in other + [str(gd.get("name", ""))] for t in tokens(c)
               if 2 <= len(t) <= 3 and t.isalpha() and t not in _SHORT_WORDS}
        score += 3 * sum(1 for t in acr if re.search(r"(?<![a-zа-яё])" + re.escape(t) + r"(?![a-zа-яё])", ql))
        # Значения только этого листа: «приход / расход», «не проведён»
        try:
            types = dict(db_conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ?",
                [gd.get("table_name")]).fetchall())
            values = insights.categorical_values(db_conn, gd.get("table_name"), types)
        except Exception:
            values = {}
        if _mentions_foreign_values(ql, values, own_stems):
            score += 2
        if score:
            scores.append((score, gd))
    if not scores:
        return ctx, primary.get("id"), m, None
    best = max(scores, key=lambda x: x[0])[1]
    # «Выручка по брендам» (бренд — в номенклатуре), «процент возвратов от продаж» — две таблицы.
    # Так же — показатель продаж, которого на другом листе не посчитать: «маржа за вычетом возвратов»
    # уходила в SQL без листа продаж, и модель выдумывала колонки
    tables = [primary, best] if _SALES_Q_RE.search(question.lower()) or _needs_primary(db_conn, ql, ctx, best) else [best]
    return None, None, None, with_related(group, tables)


def _sheet_roles(db_conn, gd: dict) -> dict[str, str]:
    """Роли колонок листа, который не главная таблица: по именам и типам, без статистики."""
    from app.domain.ai.column_roles import infer_roles

    try:
        return infer_roles(db_conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ?",
            [gd.get("table_name")]).fetchall())
    except Exception:
        return {}


def _needs_primary(db_conn, ql: str, ctx: insights.TableCtx, other: dict) -> bool:
    """Просит ли вопрос показатель, который есть в продажах и которого нет на другом листе: маржа, прибыль."""
    from app.domain.ai.question_parser import METRIC_REQUIRES, detect_metrics

    # Только прибыль и маржа: «количество» и «скидка» у других листов свои («сколько штук на остатках»),
    # даже когда роль колонки на них не распознана
    if "profit" not in ctx.roles or not any(METRIC_REQUIRES.get(m) == "profit" for m in detect_metrics(ql)):
        return False
    return "profit" not in _sheet_roles(db_conn, other)


def _useful_related(db_conn, ctx: insights.TableCtx, question: str, tables: list[dict]) -> list[dict]:
    """Оставить из справочников главной таблицы те, что дают вопросу недостающее: разрез («по производителям»,
    когда бренд — в номенклатуре) или колонку для показателя (себестоимость для прибыли).

    Справочник «на всякий случай» превращал вопрос о продажах в запрос по двум таблицам с одинаковыми
    колонками (категория, наименование) — без определений показателей и без проверки значений из вопроса.
    """
    from app.domain.ai.question_parser import EXCLUDED_RE, METRIC_REQUIRES, detect_metrics, unresolved_words

    q = EXCLUDED_RE.sub(" ", question.lower())
    if unresolved_words(q, ctx.values, ctx.roles, ctx.columns):
        return tables  # неузнанное название («выручка Bally») может быть значением справочника
    lacking = set(router_mod.missing_dimensions(q, ctx.roles, ctx.values))
    lacking |= {METRIC_REQUIRES[m] for m in detect_metrics(q) if m in METRIC_REQUIRES} - set(ctx.roles)
    if "profit" in lacking:
        lacking.add("cost")
    if "product" not in ctx.roles:
        lacking.add("product")  # в продажах только артикул: «сколько продано курток» — название в справочнике
    return [t for t in tables if t.get("table_name") == ctx.table or lacking & set(_sheet_roles(db_conn, t))]


_SALES_NAME_RE = re.compile(r"продаж|реализац|выручк|sales|orders|заказ|чек|транзакц")
_NOT_SALES_NAME_RE = re.compile(r"поступлен|закуп|приход|поставщик|ддс|движени|денежн|касс|банк|плат[её]ж|остат|"
                                r"расход|списан|инвентар|purchase|supplier|stock|inventory|cash|payment")
_NOT_SALES_COL_RE = re.compile(r"поставщик|supplier|закуп|purchase|статья|ддс|контрагент_поставщик")


def sales_score(gd: dict, ctx: insights.TableCtx) -> int:
    """Насколько таблица похожа на продажи: название листа, роли товара, клиента, заказа; минус — закупки и деньги."""
    name = str(gd.get("name") or "").lower()
    score = 4 if _SALES_NAME_RE.search(name) else 0
    if _NOT_SALES_NAME_RE.search(name):
        score -= 4
    if any(_NOT_SALES_COL_RE.search(c.lower()) for c in ctx.columns):
        score -= 2
    return score + sum(1 for r in ("product", "customer", "order_id", "quantity", "manager", "channel") if r in ctx.roles)


def with_related(group: list[dict], tables: list[dict], limit: int = 3) -> list[dict]:
    """Добавить к таблицам вопроса связанные справочники (по связям, найденным при загрузке).

    Без них в SQL уходила одна таблица продаж: «выручка по категориям», когда категория — в справочнике
    товаров, отвечалась только по артикулам. Не больше трёх таблиц: со всеми листами выгрузки 1С
    модель путалась.
    """
    try:
        raw = group[0].get("relationships") if group else None
        rels = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception:
        rels = []
    out = list(tables)
    asked = {t.get("name") for t in out}
    names = set(asked)
    for r in rels:
        for a, b, forward in ((r.get("from_table"), r.get("to_table"), True), (r.get("to_table"), r.get("from_table"), False)):
            if len(out) >= limit:
                return out
            # К справочнику его таблицы-«факты» добавляем, только если он спрошен один: Продажи → Номенклатура →
            # Остатки приводило в вопрос о марже и в «выручку по брендам» лист остатков со своими
            # «категорией» и «себестоимостью»
            if a in names and b not in names and (forward or asked == {a}):
                gd = next((g for g in group if g.get("name") == b), None)
                if gd:
                    out.append(gd)
                    names.add(b)
    return out


#: Лексика продаж: эти слова встречаются в значениях других листов («Выручка розница» в статьях ДДС),
#: но вопрос с ними — про продажи
_SALES_WORDS = ("выруч", "прода", "оплат", "сумм", "товар", "клиен", "заказ", "прибы", "марж", "скидк",
                "катег", "бренд", "город", "регио", "магаз", "точк", "чек", "покуп", "розни")


def _mentions_foreign_values(question: str, values: dict[str, list], own_stems: set[str]) -> bool:
    """Есть ли в вопросе слово из значений другого листа, которого нет в главной таблице."""
    from app.domain.ai.question_parser import _GENERIC_VALUE_WORDS, _stem, _value_tokens

    ql = question.lower()
    for vs in values.values():
        if len(vs) > 20:
            continue  # свободный текст (назначение платежа) — слишком шумно
        for v in vs:
            for t in _value_tokens(str(v)):
                st = _stem(t)
                if len(t) < 5 or t in _GENERIC_VALUE_WORDS or st in own_stems or st.startswith(_SALES_WORDS):
                    continue
                if re.search(r"(?<![a-zа-яё])" + re.escape(st), ql):
                    return True
    return False


_GROWTH_RE = re.compile(r"(?<![а-яё])рост(?!ов)|прирост|изменени|изменил|месяц к месяцу|неделя к неделе|м/м|mom\b")


def _pct(v: float) -> str:
    return f"{v:+.1f} %".replace(".", ",").replace("-", "−")


_QUESTION_WORDS_RE = re.compile(r"^\s*(какой|какая|какое|какие|каков[аоы]?|сколько|чему равн\w+|покажи|посчитай|найди)\s+",
                                re.IGNORECASE)


_RETURNS_WORDS_RE = re.compile(r"возврат|возвращ|return|refund|списан|сторно")
_MONEY_KEY_RE = re.compile(r"revenue|sum|amount|total|price|cost|profit|check|сумм|выручк|прибыл|себест|стоим|чек|цен|оборот|"
                           r"доход|сальдо|оплат|выплат|расход|затрат", re.IGNORECASE)
_COUNT_Q_RE = re.compile(r"сколько\s+(?:всего\s+)?(?:строк|запис|заказ|чек|штук|единиц|клиент|покупател|товар|позици|"
                         r"документ|дней|раз|сделок|транзакц)")


def single_value_answer(question: str, row: dict, currency: str = "") -> str:
    """«Какой процент возвратов от продаж?» + {pct: −2,69} → «Процент возвратов от продаж: 2,7 %».

    Знак сохраняется: убыток −1,25 млн — это убыток, а не «прибыль 1,25 млн». По модулю показываем
    только возвраты и списания, которые учётные системы пишут со знаком минус.
    """
    key, value = next(iter(row.items()))
    value = float(value) if isinstance(value, Decimal) else value
    subject = _QUESTION_WORDS_RE.sub("", question.strip()).rstrip("?. ").strip()
    subject = subject[:1].upper() + subject[1:] if subject else KEY_LABELS.get(key, key)
    kind = kind_of(key, [value])
    if kind == "plain" and re.search(r"процент|доля|%", question.lower()):
        kind = "pct"
    if kind == "money" and _COUNT_Q_RE.search(question.lower()) and not _MONEY_KEY_RE.search(key):
        kind = "count"  # «сколько строк в таблице» — число, а не «25 тыс. тенге»
    returns_sign = value < 0 and bool(_RETURNS_WORDS_RE.search(f"{question} {key}".lower()))
    shown = abs(value) if returns_sign else value
    text = f"{subject}: {format_value(shown, kind)}"
    if kind == "money" and currency and (_MONEY_KEY_RE.search(key) or _MONEY_KEY_RE.search(question)):
        text += f" {currency}"
    if returns_sign:
        text += " (в данных эти суммы записаны со знаком минус)"
    return text + "."


def list_answer(rows: list[dict], total: Optional[int] = None, show: int = 20) -> str:
    """Ответ-список: сколько найдено и первые позиции."""
    n = total or len(rows)
    lines = []
    for r in rows[:show]:
        vals = [format_value(v, "plain") for v in r.values() if v is not None and str(v).strip()]
        lines.append("- " + " — ".join(vals))
    more = f"\n… и ещё {n - len(lines)}" if n > len(lines) else ""
    return f"Найдено: {n}.\n" + "\n".join(lines) + more


def growth_answer(rows: list[dict], metric: str = "revenue") -> str:
    """Изменение показателя по периодам — все периоды подряд, с самым сильным ростом и падением.

    Для выручки — revenue_change_pct, для другого показателя — change_pp (п.п.) или change_pct из timeline.
    """
    if metric == "revenue":
        ch_key, kind = "revenue_change_pct", "money"
    else:
        ch_key = "change_pp" if rows and "change_pp" in rows[0] else "change_pct"
        kind = kind_of(metric, [r.get(metric) for r in rows])
    fmt = _pct if ch_key != "change_pp" else (lambda v: f"{v:+.1f}".replace(".", ",").replace("-", "−") + " п.п.")
    lines, changes = [], []
    for r in rows:
        ch = r.get(ch_key)
        val = format_value(r.get(metric), kind)
        if ch is None:
            if "неполный" in str(r.get("period")):
                note = " — неполный период, изменение не считаем"
            elif lines:
                note = " — предыдущий период неполный, сравнивать с ним некорректно"
            else:
                note = ""
            lines.append(f"- {r['period']}: {val}{note}")
        else:
            lines.append(f"- {r['period']}: {val} ({fmt(ch)} к периоду «{r.get('compared_to')}»)")
            changes.append((ch, r["period"]))
    what = "выручки" if metric == "revenue" else f"показателя «{_label(metric)}»"
    text = f"Изменение {what} к предыдущему периоду:\n" + "\n".join(lines)
    if changes:
        up, down = max(changes), min(changes)
        # «Выросла» — только при росте: при одном снижении было «выросла: октябрь (−16,3 %)»
        if metric == "revenue":
            grew, fell = "Сильнее всего выручка выросла", "Сильнее всего снизилась"
        else:
            # Без глагола: род у показателей разный («средний чек», «скидка», «заказы»)
            grew, fell = "Самый сильный рост", "Самое сильное снижение"
        if up[0] > 0:
            text += f"\n\n{grew}: {up[1]} ({fmt(up[0])})."
        if down[0] < 0:
            text += f"{chr(10) * 2 if up[0] <= 0 else ' '}{fell}: {down[1]} ({fmt(down[0])})."
    return text


# ── Ответ шаблоном ────────────────────────────────────────────────────────────
# Числа, порядок и изменения считает код; модель на «быстром» пути только пересказывала их —
# 5–10 секунд на вопрос. Для однозначных расчётов текст собирается здесь. Режим «подробно»,
# «почему» и открытые вопросы (сводка, рекомендации) по-прежнему пишет модель.

#: Расчёты, ответ на которые однозначен и собирается из строк
#: timeline — только ряд другого показателя («как менялась средняя скидка»): модель досчитывала изменения
#: к неполным периодам, которые код намеренно не считает. Ряд выручки по-прежнему пересказывает модель
_TEMPLATE_KINDS = {"totals", "breakdown", "compare", "customers_overview", "churned_customers", "group_top", "timeline"}
#: Вопрос просит рассуждения, а не цифры — пишет модель
_OPEN_QUESTION_RE = re.compile(r"почему|объясни|проанализ|подробн|рекомендац|вывод|оцени|совет|"
                               r"как\s+(?:увелич|повыс|улучш|исправ)|что\s+делать")
#: Денежные показатели: к ним дописывается валюта
_MONEY_KEYS = {"revenue", "profit", "avg_check", "revenue_per_customer", "revenue_per_day"}
_ROW_LIMIT = 20


def _label(key: str) -> str:
    from app.domain.ai.question_parser import METRIC_LABELS

    # «маржинальность, %» → «маржинальность»: значение и так с «%»
    label = METRIC_LABELS.get(key) or KEY_LABELS.get(key) or key.replace("_", " ")
    return re.sub(r",\s*%$", "", label)


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _val(key: str, v, currency: str, values: list | None = None) -> str:
    text = format_value(v, kind_of(key, values if values is not None else [v]))
    return f"{text} {currency}" if currency and key in _MONEY_KEYS and _is_num(v) else text


def _when(plan: router_mod.Plan, data_range: tuple) -> str:
    period = plan.kwargs.get("period")
    if period:
        return f"за {period.label}"
    start, end = data_range
    return f"за всё время ({start:%d.%m.%Y}–{end:%d.%m.%Y})" if start and end else "за всё время"


def _filters_text(filters: dict | None) -> str:
    vals = [", ".join(map(str, v)) for v in (filters or {}).values() if v]
    return f" ({'; '.join(vals)})" if vals else ""


def _totals_text(plan, rows, currency, data_range) -> str | None:
    if len(rows) != 1:
        return None
    r = rows[0]
    keys = [k for k in plan.show_metrics if k in r] or [k for k, v in r.items() if _is_num(v)]
    if not keys:
        return None
    where = f"{_when(plan, data_range)}{_filters_text(plan.kwargs.get('filters'))}"
    if len(keys) == 1:
        k = keys[0]
        return f"{_cap(_label(k))} {where} — {_val(k, r.get(k), currency)}."
    lines = [f"- {_label(k)} — {_val(k, r.get(k), currency)}" for k in keys]
    return f"Показатели {where}:\n" + "\n".join(lines)


def _breakdown_text(question, plan, rows, value_key, note, currency, data_range) -> str | None:
    labels = [k for k, v in rows[0].items() if isinstance(v, str)]
    if len(labels) != 1 or not value_key:
        return None  # два измерения — пусть пересказывает модель
    lk = labels[0]
    asc = plan.kwargs.get("ascending", False)
    nums = [r.get(value_key) for r in rows]
    extra = [m for m in plan.show_metrics if m != value_key and m in rows[0]]
    share_key = f"{value_key}_share_pct" if f"{value_key}_share_pct" in rows[0] else (
        "revenue_share_pct" if value_key == "revenue" and "revenue_share_pct" in rows[0] else None)
    head = (f"{_cap(_label(value_key))} в разрезе «{_label(lk)}» "
            f"{_when(plan, data_range)}{_filters_text(plan.kwargs.get('filters'))}, "
            f"{'от меньшего к большему' if asc else 'от большего к меньшему'}:")
    lines = []
    for i, r in enumerate(rows[:_ROW_LIMIT], 1):
        line = f"{i}. {r[lk]} — {_val(value_key, r.get(value_key), currency, nums)}"
        if share_key and r.get(share_key) is not None:
            line += f" ({format_value(r[share_key], 'pct')})"
        if extra:
            line += "; " + "; ".join(f"{_label(m)} — {_val(m, r.get(m), currency, [x.get(m) for x in rows])}"
                                     for m in extra)
        lines.append(line)
    if len(rows) > _ROW_LIMIT:
        lines.append(f"… и ещё {len(rows) - _ROW_LIMIT} — полный список в таблице.")
    parts = []
    if _SUPERLATIVE_RE.search(question.lower()):
        vals = [r for r in rows if _is_num(r.get(value_key))]
        if vals:
            best = (min if asc else max)(vals, key=lambda r: r[value_key])
            parts.append(f"{'Меньше всего' if asc else 'Больше всего'} — {best[lk]}: "
                         f"{_val(value_key, best[value_key], currency, nums)}.")
    parts.append(head + "\n" + "\n".join(lines))
    # Отношение двух групп и число групп — уже посчитаны в пояснении расчёта
    m = re.search(r"«[^»]+» больше «[^»]+» по показателю[^.]*?раза \(на [^)]*\)\.", note or "")
    if m:
        parts.append(m.group(0))
    m = re.search(r"Всего групп: (\d+)", note or "")
    if m:
        parts.append(f"Показаны первые {len(rows)} из {m.group(1)}.")
    return "\n\n".join(parts)


def _group_top_text(plan, rows, currency, data_range) -> str | None:
    """«Топ-3 «товар» по выручке в каждой группе «регион»: — Актобе: 1. … ; 2. …» — места и ничьи считает код."""
    kw = plan.kwargs
    metric, limit = kw["metric"], kw["limit"]
    labels = [k for k, v in rows[0].items() if isinstance(v, str)]
    if len(labels) != 2 or metric not in rows[0]:
        return None
    g_key, i_key = labels
    nums = [r.get(metric) for r in rows]
    groups: dict = {}
    for r in rows:
        groups.setdefault(r[g_key], {}).setdefault(r["place"], []).append(r)
    what = "Лидер" if limit == 1 else f"Топ-{limit}"
    order = ", меньшие значения" if kw.get("ascending") else ""
    head = (f"{what} «{_label(i_key)}» по показателю «{_label(metric)}» в каждой группе «{_label(g_key)}» "
            f"{_when(plan, data_range)}{_filters_text(kw.get('filters'))}{order}:")
    lines = []
    for g, places in groups.items():
        items = []
        for place, rs in places.items():
            names = " и ".join(str(r[i_key]) for r in rs)
            share = " (делят место)" if len(rs) > 1 else ""
            value = _val(metric, rs[0].get(metric), currency, nums)
            items.append(f"{names} — {value}{share}" if limit == 1 else f"{place}. {names} — {value}{share}")
        lines.append(f"- {g}: " + "; ".join(items))
    return head + "\n" + "\n".join(_capped(lines))


def _compare_text(plan, rows, note, currency) -> str | None:
    if len(rows) != 2 or not all("period" in r for r in rows):
        return None
    a, b = rows
    main = plan.value_key or "revenue"
    keys = [k for k in dict.fromkeys([main, "revenue", "profit", "orders", "avg_check", "margin_pct"]) if k in a]
    lines = []
    for k in keys:
        va, vb = a.get(k), b.get(k)
        line = f"- {_label(k)}: {_val(k, va, currency, [va, vb])} → {_val(k, vb, currency, [va, vb])}"
        if _is_num(va) and _is_num(vb) and va:
            if k == "margin_pct":
                line += f" ({_pct(float(vb) - float(va)).replace(' %', ' п.п.')})"
            else:
                line += f" ({_pct((float(vb) - float(va)) * 100.0 / abs(float(va)))})"
        lines.append(line)
    text = f"«{a['period']}» → «{b['period']}»{_filters_text(plan.kwargs.get('filters'))}:\n" + "\n".join(lines)
    if "ВНИМАНИЕ" in (note or ""):
        text += "\n\nПериоды покрыты данными не полностью — суммы напрямую сравнивать некорректно."
        m = re.search(r"Корректнее сравнивать среднедневную выручку:[^.]*?\)\.", note)
        if m:
            text += " " + m.group(0)
    return text


def _customers_text(question, plan, rows, note, currency, data_range) -> str | None:
    if len(rows) != 1:
        return None
    r = rows[0]
    ql = question.lower()
    n = r.get("customers")
    lead = ""
    if re.search(r"один\s+раз|разов", ql) and r.get("one_time_customers") is not None:
        lead = f"Купили только один раз: {_val('one_time_customers', r['one_time_customers'], '')} из {n} клиентов."
    elif r.get("repeat_customers") is not None:
        lead = (f"Повторных клиентов: {_val('repeat_customers', r['repeat_customers'], '')} из {n} "
                f"({format_value(r.get('repeat_share_pct'), 'pct')}).")
    rest = [f"- {_label(k)} — {_val(k, v, currency)}" for k, v in r.items()
            if _is_num(v) and k not in ("customers", "repeat_customers", "repeat_share_pct")]
    defs = " ".join(re.findall(r"Повторный клиент — [^.]*\.|Отток — [^()]*\([\d.]+\)\.", note or ""))
    return "\n\n".join(p for p in (lead, f"Всего клиентов {_when(plan, data_range)}: {n}.\n" + "\n".join(rest), defs) if p)


def plan_answer(question: str, plan: router_mod.Plan, rows: list[dict], value_key: str | None, note: str,
                currency: str, data_range: tuple = (None, None)) -> str | None:
    """Текст ответа без модели для однозначного расчёта или None — тогда текст пишет модель."""
    if plan.kind not in _TEMPLATE_KINDS or plan.extended or _OPEN_QUESTION_RE.search(question.lower()):
        return None
    if not rows or not isinstance(rows[0], dict):
        return None
    if plan.kind == "totals":
        return _totals_text(plan, rows, currency, data_range)
    if plan.kind == "breakdown":
        return _breakdown_text(question, plan, rows, value_key, note, currency, data_range)
    if plan.kind == "compare":
        return _compare_text(plan, rows, note, currency)
    if plan.kind == "group_top":
        return _group_top_text(plan, rows, currency, data_range)
    if plan.kind == "timeline":
        metric = plan.kwargs.get("metric", "revenue")
        # По дням за год — сотни строк: такой ряд в ответ не помещается, хватит таблицы
        return growth_answer(rows, metric) if metric != "revenue" and metric in rows[0] and len(rows) <= 40 else None
    if plan.kind == "customers_overview":
        return _customers_text(question, plan, rows, note, currency, data_range)
    if plan.kind == "churned_customers" and (note or "").startswith("ОТВЕТ НА ВОПРОС: "):
        return _cap(note.replace("ОТВЕТ НА ВОПРОС: ", "", 1))
    return None


def ready_answer(prep: Prepared, extended: bool = False) -> str | None:
    """Ответ без генерации: готовый (уточнение, ошибка, одно число) или шаблон однозначного расчёта.

    В режиме «подробно» шаблон не используется — развёрнутый текст пишет модель.
    """
    if prep.answer is not None:
        return _with_absent(prep.answer, prep)
    if not extended and prep.extra.get("template"):
        return _with_absent(prep.extra["template"], prep)
    return None


def _prev_user_question(history_rows: list[tuple] | None) -> Optional[str]:
    for role, content in reversed(history_rows or []):
        if role == "user" and content:
            return content
    return None


# ── SQL-путь ──────────────────────────────────────────────────────────────────

def _known_columns(conn, tables: list[dict], single_table: Optional[str]) -> list[str]:
    names = [single_table] if single_table else [t.get("table_name") for t in tables]
    cols: list[str] = []
    for n in names:
        try:
            cols += [r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ?", [n]).fetchall()]
        except Exception:
            pass
    return cols


def _column_keys(gd: dict) -> list[str]:
    try:
        cols = json.loads(gd["columns"]) if isinstance(gd.get("columns"), str) else (gd.get("columns") or [])
        return [c["key"] for c in cols]
    except Exception:
        return []


def _values_ctx(conn, gd: dict, ctx: Optional[insights.TableCtx], table_name: Optional[str] = None):
    """Контекст со значениями текстовых колонок для схемы любой таблицы (не только продаж)."""
    table = table_name or gd.get("table_name")
    if ctx and ctx.table == table:
        return ctx
    try:
        types = dict(conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ?", [table]).fetchall())
    except Exception:
        return None
    return insights.TableCtx(table=table, roles={}, columns=list(types), col_types=types,
                             values=insights.categorical_values(conn, table, types))


#: Разрезы «где продано»: город часто записан в названии торговой точки, а точка — в канале. Если есть
#: хоть один из них, остальные не считаем отсутствующими — модель отберёт по подстроке
_PLACE_ROLES = ("region", "warehouse", "channel")


def _absent_concepts(question: str, ctxs: list[Optional[insights.TableCtx]]) -> list[str]:
    """Чего вопрос просит, а ни в одной таблице запроса нет: «менеджер», «статус заказа»."""
    from app.domain.ai.column_roles import infer_roles

    if not ctxs or any(c is None for c in ctxs):
        return []
    roles: dict[str, str] = {}
    values: dict[str, list] = {}
    for c in ctxs:
        for role, col in (c.roles or infer_roles(list(c.col_types.items()))).items():
            roles.setdefault(role, col)
        for col, vals in c.values.items():
            values.setdefault(col, vals)
    place = next((roles[r] for r in _PLACE_ROLES if r in roles), None)
    if place:
        roles = {**{r: place for r in _PLACE_ROLES}, **roles}
    try:
        return router_mod.absent_concepts(question, roles, values)
    except Exception as e:  # noqa: BLE001 — проверка необязательна
        logger.warning(f"Absent concepts check failed: {e}")
        return []


def _quoted(names: list[str]) -> str:
    return ", ".join(f"«{n}»" for n in names)


def absent_rule(absent: list[str]) -> str:
    """Правило для модели, пишущей SQL: чего в таблицах нет и что с этим делать."""
    return (f"\n\nВ этих таблицах НЕТ колонок для: {_quoted(absent)}. Не подменяй их другими колонками, даже похожими "
            f"по смыслу, и не придумывай новых. Если без них в вопросе остаётся, что посчитать, — посчитай это, "
            f"не добавляя для них ни колонок, ни условий.")


def absent_note(absent: list[str]) -> str:
    return (f"В данных нет колонки для: {_quoted(absent)}. Не называй их и не выдавай за них другие колонки — "
            f"об этом пользователю уже сказано отдельной строкой.")


def absent_lead(absent: list[str], answered: bool = True) -> str:
    """Строка для пользователя: ответ неполный, и почему."""
    lead = f"В данных нет колонки для: {_quoted(absent)}"
    return f"{lead} — эта часть вопроса не учтена, ответ дан по остальным данным." if answered else f"{lead}."


_PART_SPLIT_RE = re.compile(r"\s*[,;]\s*|\s+(?=(?:и|а\s+также|а)\s+(?:покажи|назови|скажи|определи|выведи|укажи|какой|какая|какие|кто)"
                            r"(?![а-яё]))", re.IGNORECASE)
#: Часть вопроса со своим вопросом: её можно убрать целиком, не задев остальное
_SUBQUESTION_RE = re.compile(r"(?<![а-яё])(?:какой|какая|какое|какие|каков[а-яё]*|кто|сколько|покажи|назови|скажи|определи|"
                             r"выведи|укажи)(?![а-яё])", re.IGNORECASE)
#: Обрывок без содержания, оставшийся от убранной части: «и покажи», «только заказы»
_STUB_RE = re.compile(r"^(?:(?:и|а\s+также|а|только|лишь|по|среди)\s+)*(?:покажи|назови|скажи|определи|выведи|укажи|заказ[а-яё]*|"
                      r"продаж[а-яё]*|сдел[а-яё]*|чек[а-яё]*|покуп[а-яё]*)?[\s.?!]*$", re.IGNORECASE)


#: Перечисление разрезов: «по категориям, брендам и менеджерам»
_ENUM_RE = re.compile(r"(?<![а-яё])(по\s+)([а-яё]+(?:(?:\s*,\s*|\s+и\s+)(?:по\s+)?[а-яё]+)+)", re.IGNORECASE)


def answerable_part(question: str, absent: list[str]) -> Optional[str]:
    """Вопрос без частей о том, чего в данных нет: «…, и покажи, какой менеджер дал наибольшую прибыль» —
    без этой части. None — отделить нечего или нельзя: понятие стоит в главной части («прибыль по менеджерам»)
    и другого разреза рядом нет.
    """
    from app.domain.ai.question_parser import STATUS_FILTER_RE

    patterns = router_mod.concept_patterns(absent)
    status = any(p.search("статус") for p in patterns)
    kept, dropped = [], False

    def shorter(m: re.Match) -> str:
        # «по категориям, брендам и менеджерам» → «по категориям и брендам»: из перечисления уходит только то, чего нет
        nonlocal dropped
        items = re.split(r"\s*,\s*(?:по\s+)?|\s+и\s+(?:по\s+)?", m.group(2))
        left = [w for w in items if not any(p.search(w.lower()) for p in patterns)]
        if not left or len(left) == len(items):
            return m.group(0)
        dropped = True
        return m.group(1) + (", ".join(left[:-1]) + " и " + left[-1] if len(left) > 1 else left[0])

    question = _ENUM_RE.sub(shorter, question.strip())
    for i, part in enumerate(p for p in _PART_SPLIT_RE.split(question) if p and p.strip()):
        if status and STATUS_FILTER_RE.search(part.lower()):
            # Условие по статусу убираем, существительное оставляем: «сколько завершённых заказов» → «сколько заказов»
            part = re.sub(STATUS_FILTER_RE.pattern, lambda m: m.group(0)[len(m.group(1)):].lstrip(), part, flags=re.IGNORECASE)
            dropped = True
        if any(p.search(part.lower()) for p in patterns):
            if i == 0 or not _SUBQUESTION_RE.search(part):
                return None
            dropped = True
            continue
        kept.append(part.strip())
    # Обрывки («и покажи», «только заказы») — только после главной части: «Сколько заказов» обрывком не считаем
    kept = kept[:1] + [p for p in kept[1:] if not _STUB_RE.match(p)]
    if not dropped or not kept or len(kept[0].split()) < 2:
        return None
    return ", ".join(kept).rstrip(" .?!,")


def _with_absent(text: str, prep: Prepared) -> str:
    """Ответ с первой строкой о том, чего в данных нет. Уточнение модели и ошибка говорят об этом сами."""
    absent = prep.extra.get("absent")
    if not absent or not text or prep.error or not prep.data:
        return text
    lead = absent_lead(absent)
    return text if text.startswith(lead) else f"{lead}\n\n{text}"


def substitute_complaint(cols: list[str], absent: list[str]) -> str:
    return (f"Запрос выполнился, но колонка результата {_quoted(cols)} выдаёт другую колонку за то, чего в данных нет "
            f"({_quoted(absent)}). Убери её из SELECT, GROUP BY и ORDER BY. Остальные условия, показатели и разрезы сохрани.")


def substitute_note(cols: list[str]) -> str:
    return (f"Колонка {_quoted(cols)} в строках — подмена: такого в данных нет, под этим именем стоит другая колонка. "
            f"Не называй её значения и не делай по ней выводов.")


def _columns_text(columns: dict[str, list[str]]) -> str:
    if len(columns) == 1:
        return ", ".join(next(iter(columns.values())))
    return "; ".join(f"{name}: {', '.join(cols)}" for name, cols in columns.items())


def unknown_column_complaint(col: str, columns: dict[str, list[str]]) -> str:
    """Дополнение к ошибке DuckDB для модели: каких колонок нет и какие есть."""
    return (f"Колонки «{col}» в данных нет. Есть только такие колонки — {_columns_text(columns)}. Если одна из них значит "
            f"то же самое, используй её точное имя. Другую по смыслу не подставляй и новых не придумывай: если нужного нет, "
            f"убери это из SELECT, WHERE и GROUP BY и ответь на остальную часть вопроса.")


def sql_failure_answer(sql: str, error: str, columns: dict[str, list[str]]) -> str:
    """Текст для пользователя, когда запрос так и не выполнился: какого поля не нашлось и какие есть."""
    col = unknown_column(sql, error, [c for cols in columns.values() for c in cols]) if columns else None
    if not col:
        return "Не получилось построить запрос к данным. Попробуйте переформулировать вопрос."
    return (f"Не получилось построить запрос к данным: для ответа понадобилась колонка «{col.split('.')[-1]}», а её в данных нет. "
            f"Есть колонки — {_columns_text(columns)}. Переформулируйте вопрос, опираясь на них.")


def _schema_lines(manifest: Optional[dict], ctx: Optional[insights.TableCtx], conn, table_name: str) -> str:
    """Схема для модели: тип, диапазон и — для текстовых колонок — все значения."""
    lines = []
    values = ctx.values if ctx else {}
    if manifest and manifest.get("columns"):
        cols = [(c["name"], c["type"]) for c in manifest["columns"]]
        profiles = manifest.get("profiles", {})
    else:
        try:
            cols = conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ?", [table_name]
            ).fetchall()
        except Exception:
            cols = []
        profiles = {}
    # Общий бюджет на списки значений: широкий лист 1С (40 справочных колонок) давал промпт в 56 тыс.
    # символов при контексте модели 8192 токена — начало промпта с правилами обрезалось
    budget = 6000
    per_col = 30 if len(values) <= 8 else 12
    for name, typ in cols:
        if ctx and name in ctx.col_types:
            typ = ctx.col_types[name]
        stats = profiles.get(name, {}).get("stats", {}) or {}
        extra = ""
        if stats.get("min") is not None and stats.get("max") is not None:
            extra = f" [{stats['min']}..{stats['max']}]"
        if name in values and budget > 0:
            vals = values[name]
            shown = ", ".join("'" + (str(v)[:40] + "…" if len(str(v)) > 40 else str(v)) + "'" for v in vals[:per_col])
            shown = shown[:budget]
            budget -= len(shown)
            extra += f" значения: {shown}{' …' if len(vals) > per_col else ''}"
        elif profiles.get(name, {}).get("sample_values") and typ == "VARCHAR":
            extra += " примеры: " + ", ".join(f"'{v}'" for v in profiles[name]["sample_values"][:3])
        lines.append(f"- {name} {typ}{extra}")
    return "\n".join(lines) if lines else "- (schema could not be loaded)"


_TO_CHAR_RE = re.compile(r"\bTO_CHAR\s*\(\s*([^,()]+(?:\([^()]*\))?)\s*,\s*'([^']*)'\s*\)", re.IGNORECASE)
#: Шаблоны Postgres/Oracle → strftime. Длинные — раньше коротких: «YYYY» до «YY», «MM» после «MON»
_PG_FORMAT = [("YYYY", "%Y"), ("YY", "%y"), ("Month", "%B"), ("MONTH", "%B"), ("Mon", "%b"), ("MON", "%b"),
              ("MM", "%m"), ("DD", "%d"), ("HH24", "%H"), ("HH", "%I"), ("MI", "%M"), ("SS", "%S"), ("Day", "%A"),
              ("DAY", "%A"), ("Dy", "%a"), ("Q", "%Q")]


def _pg_to_strftime(fmt: str) -> Optional[str]:
    out, i = "", 0
    while i < len(fmt):
        for pg, st in _PG_FORMAT:
            if fmt.startswith(pg, i):
                if st == "%Q":
                    return None  # квартала в strftime нет — пусть модель перепишет по ошибке
                out += st
                i += len(pg)
                break
        else:
            if fmt[i].isalpha():
                return None  # неизвестный шаблон: подставлять его буквами — тихо неверный результат
            out += fmt[i]
            i += 1
    return out


def deterministic_sql_fixes(sql: str, ctx: Optional[insights.TableCtx] = None) -> str:
    """Правки известных ошибок модели до выполнения: TO_CHAR (нет в DuckDB) → strftime с переводом формата.

    Раньше заменялось только имя функции: strftime(дата, 'YYYY-MM') возвращал строку «YYYY-MM» для
    каждой строки, и все месяцы сливались в одну группу без ошибки.
    """
    if not sql:
        return sql

    def repl(m: re.Match) -> str:
        fmt = _pg_to_strftime(m.group(2))
        return m.group(0) if fmt is None else f"strftime({m.group(1).strip()}, '{fmt}')"

    return _TO_CHAR_RE.sub(repl, sql)


_OUTER_LIMIT_RE = re.compile(r"\s+LIMIT\s+(\d+)\s*;?\s*$", re.IGNORECASE)


async def _total_rows(db_conn, sql: Optional[str], shown: int) -> Optional[int]:
    """Сколько строк было бы без внешнего LIMIT — если результат упёрся в лимит."""
    if not sql or not shown:
        return None
    m = _OUTER_LIMIT_RE.search(sql)
    if not m or int(m.group(1)) != shown:
        return None
    try:
        # С потолком: без него SQL модели (например, перекрёстное соединение листов) выполнялся целиком
        rows = await _run_sql(db_conn, f"SELECT COUNT(*) AS n FROM (SELECT * FROM ({sql[:m.start()]}) AS _q LIMIT 100001) AS _c")
        n = rows[0]["n"] if rows else None
        return n if n and n > shown else None
    except Exception:
        return None


async def _run_sql(db_conn, sql: str) -> list[dict]:
    """Выполнить SQL модели в отдельном потоке; при отмене прервать запрос в DuckDB."""
    def clean(v):
        # Деление на ноль: DuckDB возвращает inf/NaN, а в JSON это «NaN» — браузер не разбирал ответ
        return None if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))) else v

    def run() -> list[dict]:
        rel = db_conn.execute(sql)
        cols = [d[0] for d in rel.description] if rel.description else []
        return [{c: clean(v) for c, v in zip(cols, row)} for row in rel.fetchall()]

    try:
        return await asyncio.to_thread(run)
    except asyncio.CancelledError:
        try:
            db_conn.interrupt()
        except Exception:
            pass
        raise


async def _sql_path(question: str, contextual_question: str, db_conn, dataset_id, manifest,
                    ctx: Optional[insights.TableCtx], status: Status, ollama_client,
                    few_shot_history: list[dict], tables: Optional[list[dict]] = None) -> Prepared:
    prep = Prepared(intent=classify_intent(question))
    if callable(few_shot_history):
        # Примеры из прошлых ответов нужны только SQL-пути: на готовые расчёты запрос к истории не тратим
        few_shot_history = few_shot_history() or []
    # tables — уже выбранные для вопроса таблицы группы (1–2); без них — набор данных как есть
    group_datasets = tables if tables else analytics_svc.get_group_datasets(db_conn, dataset_id)
    is_group = len(group_datasets) > 1
    group_manifests: dict = {}
    name_map: dict = {}
    date_expr = None
    no_relation = False
    value_ctxs: list[Optional[insights.TableCtx]] = []

    if is_group:
        relationships = []
        try:
            rel_json = group_datasets[0].get("relationships")
            if rel_json:
                relationships = json.loads(rel_json) if isinstance(rel_json, str) else rel_json
        except Exception:
            pass
        blocks = []
        for gd in group_datasets:
            m = load_manifest(db_conn, gd.get("id")) if gd.get("id") else None
            if m:
                group_manifests[gd["id"]] = m
            value_ctxs.append(_values_ctx(db_conn, gd, ctx))
            blocks.append((gd["name"], _schema_lines(m, value_ctxs[-1], db_conn, gd["table_name"])))
        names = {gd["name"] for gd in group_datasets}
        joins = [f'{r["from_table"]}.{r["from_col"]} = {r["to_table"]}.{r["to_col"]}' for r in relationships
                 if r.get("from_table") in names and r.get("to_table") in names]
        shared_note = ""
        no_relation = not joins
        if not joins:
            # Прямой связи нет: JOIN по общему артикулу размножает строки («100 % возвратов от продаж»).
            # Общую колонку подсказываем только для IN / NOT IN
            shared = set.intersection(*[set(_column_keys(gd)) for gd in group_datasets])
            keys = [c for c in sorted(shared) if any(w in c for w in ("артикул", "код", "id", "sku", "номер"))]
            if keys:
                shared_note = (f"Общая колонка {', '.join(keys)} — только для IN / NOT IN (например, «есть в одной таблице, "
                               f"но нет в другой»), НЕ для JOIN: строки размножатся")
        sys_prompt = get_tables_system_prompt(blocks, joins, shared_note)
        schema_str = "\n\n".join(f"{n}:\n{b}" for n, b in blocks)
        table_name = group_datasets[0]["name"]
        name_map = {gd["name"]: gd["table_name"] for gd in group_datasets}
        examples = few_shot_history
    else:
        one = group_datasets[0] if group_datasets else {"id": dataset_id}
        if one.get("id") and one.get("id") != dataset_id:
            manifest = load_manifest(db_conn, one["id"])
            dataset_id = one["id"]
        table_name = manifest["table_name"] if manifest else analytics_svc._get_dataset_meta(db_conn, dataset_id)
        # Определения и эталонные примеры — только для таблицы продаж (ctx); для листа остатков
        # «выручка = SUM(розничная стоимость)» ввела бы модель в заблуждение
        own_ctx = ctx if ctx and ctx.table == table_name else None
        date_expr = own_ctx.date_expr if own_ctx else None
        value_ctxs.append(own_ctx or _values_ctx(db_conn, one, None, table_name))
        schema_str = _schema_lines(manifest, value_ctxs[0], db_conn, table_name)
        col_names = [c["name"] for c in manifest["columns"]] if manifest and manifest.get("columns") else []
        roles = own_ctx.roles if own_ctx else {}
        sys_prompt = get_system_prompt(table_name, schema_str, col_names, date_expr=date_expr,
                                       definitions=build_definitions(roles) if roles else None)
        ref = select_examples(question, build_examples(table_name, roles, date_expr)) if roles else []
        examples = few_shot_history + [{"question": q, "sql": s} for q, s in ref]

    # Чего вопрос просит, а в таблицах нет («менеджер», «только завершённые заказы»): модель 7B выдумывала
    # колонку («t2.канал AS менеджер») и после неудачных исправлений пользователь видел общую ошибку.
    # Правило — в системном промпте: его получают и генерация, и все исправления
    absent = _absent_concepts(question, value_ctxs)
    if absent:
        sys_prompt += absent_rule(absent)
        prep.extra["absent"] = absent

    await status("Формирую SQL-запрос...")
    sql = await ollama_client.generate_sql(_trim_history(contextual_question), sys_prompt, table_name, schema_str, examples,
                                           is_multi_table=is_group, date_expr=None if is_group else date_expr)

    def post(s: str) -> str:
        if is_group:
            s = remap_table_names(s, name_map)
            s = fix_current_date(s, group_manifests)
        elif manifest:
            s = fix_current_date(s, {dataset_id: manifest})
            s = fix_filter_values(s, db_conn, table_name, manifest)
        return deterministic_sql_fixes(s, ctx)

    if sql and sql.strip().upper().startswith("CLARIFY:"):
        prep.answer = sql.split(":", 1)[1].strip()
        prep.data = []
        return prep

    sql = post(sql)
    await status("Выполняю запрос к базе данных...")
    last_error = None
    table_cols = {gd["name"]: _known_columns(db_conn, [gd], None) for gd in group_datasets} if is_group \
        else {table_name: _known_columns(db_conn, [], table_name)}
    known_cols = [c for cols in table_cols.values() for c in cols]
    for attempt in range(SQL_FIX_ATTEMPTS + 1):
        ok, err = full_validate(sql)
        if ok and is_group and no_relation and re.search(r"\bJOIN\b", sql, re.IGNORECASE):
            # Две таблицы без связи: JOIN по общему артикулу размножает строки («−80 % возвратов от продаж»)
            ok, err = False, ("Таблицы не связаны: JOIN размножает строки и искажает суммы. Перепиши без JOIN — "
                              "доли и проценты через два независимых подзапроса (SELECT SUM(...) FROM A) / (SELECT SUM(...) FROM B), "
                              "«есть в одной, нет в другой» — через NOT IN (SELECT ... FROM B)")
        if ok:
            try:
                # Показываем тот SQL, что выполнен: с добавленным LIMIT 1000 — иначе обрезка строк была не видна
                executed = sanitize_sql(sql)
                prep.data = await _run_sql(db_conn, executed)
                prep.sql = executed
                last_error = None
                break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                err = str(e)
                # Искажённое имя колонки («brand» вместо «бренд») чиним сами, без новой попытки модели
                repaired = sql
                for _ in range(5):
                    fixed_col = fix_unknown_column(repaired, err, known_cols)
                    if not fixed_col or not full_validate(fixed_col)[0]:
                        break
                    repaired = fixed_col
                    try:
                        executed = sanitize_sql(repaired)
                        prep.data = await _run_sql(db_conn, executed)
                        prep.sql, sql, last_error, err = executed, repaired, None, None
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as e2:
                        err = str(e2)
                if err is None:
                    break
                # Частичный ремонт сохраняем: модели — исправленный SQL вместе с ЕГО ошибкой, а не исходный
                sql = repaired
        last_error = err
        prep.sql = sql
        if attempt == SQL_FIX_ATTEMPTS:
            break
        logger.info(f"SQL attempt {attempt + 1} failed: {err[:200]}")
        complaint = err
        missing_col = unknown_column(sql, err, known_cols)
        if missing_col:
            # Имя из ошибки DuckDB модель заменяла другим выдуманным («город» → «канал AS менеджер»):
            # даём настоящие колонки и запрет подменять одно другим
            complaint = f"{err}\n\n{unknown_column_complaint(missing_col.split('.')[-1], table_cols)}"
        try:
            fixed = await ollama_client.fix_sql(_trim_history(contextual_question), sql, complaint, sys_prompt, is_group)
        except Exception as e:
            logger.error(f"SQL fix request failed: {e}")
            break
        if not fixed or fixed.strip() == sql.strip():
            break
        if fixed.strip().upper().startswith("CLARIFY:"):
            # Модель поняла, что нужной колонки нет: её объяснение полезнее общего «не получилось»
            prep.answer = fixed.split(":", 1)[1].strip()
            prep.data, prep.sql = [], None
            return prep
        sql = post(fixed)

    if last_error is not None:
        prep.error = last_error
        ok, _ = full_validate(prep.sql or "")
        prep.answer = ("Не могу выполнить запрос из-за ограничений безопасности." if not ok
                       else sql_failure_answer(prep.sql or "", last_error, table_cols))
        return prep

    own_table = bool(ctx and ctx.table == table_name)
    repair = functools.partial(_repair_sql, contextual_question=contextual_question, sys_prompt=sys_prompt,
                               is_group=is_group, ollama_client=ollama_client, db_conn=db_conn, post=post)
    substituted = _named_after_absent(prep.data, absent)
    if substituted:
        # «канал AS менеджер» выполняется без ошибки и выглядит как ответ. Одна попытка убрать подмену
        await status("Уточняю запрос: убираю колонку, которой нет в данных...")
        fixed = await repair(prep.sql, substitute_complaint(substituted, absent),
                             lambda _, rows: not _named_after_absent(rows, absent))
        if fixed:
            prep.sql, prep.data = fixed
            substituted = []
    known_values: dict[str, list] = {}
    if own_table:
        known_values = ctx.values
    elif is_group and all(value_ctxs):
        # Несколько таблиц: значения из вопроса («в Алматы» — часть названия торговой точки) ищем по всем
        for vc in value_ctxs:
            for col, vals in vc.values.items():
                known_values.setdefault(col, vals)
    values_question = question
    if not own_table and is_group:
        # Название листа — не значение: «сколько возвратов» находило «Возврат денег» в колонке «решение»,
        # и модель фильтровала одно решение вместо разбивки по причинам
        from app.domain.ai.column_roles import column_stems
        for gd in group_datasets:
            for st in column_stems(str(gd.get("name", ""))):
                values_question = re.sub(r"(?<![a-zа-яё])" + re.escape(st) + r"[a-zа-яё]*", " ", values_question,
                                         flags=re.IGNORECASE)
    wanted = _question_values(insights.TableCtx(table="", roles={}, columns=[], col_types={}, values=known_values),
                              values_question)
    ignored = sql_shape.ignored_values(prep.sql or "", wanted)
    if ignored:
        # «Между Астаной и Алматы», а в SQL города нет: строки по всем городам. Одна попытка исправить
        await status("Уточняю запрос: добавляю условия из вопроса...")
        fixed = await repair(prep.sql, ignored_complaint(ignored, prep.intent == "comparison"),
                             lambda s, _: not sql_shape.ignored_values(s, wanted))
        if fixed:
            prep.sql, prep.data = fixed
            ignored = []
    merged = sql_shape.merged_values(prep.sql or "") if prep.intent == "comparison" else []
    if merged:
        # «Сравни … в Алматы и Астане», а SQL сложил города в одну сумму. Одна попытка исправить;
        # не вышло — оставляем строки, но говорим рассказчику, что сравнения в них нет
        await status("Уточняю запрос: разделяю сравниваемые значения...")
        split = await repair(prep.sql, unsplit_complaint(merged), lambda s, _: not sql_shape.merged_values(s))
        if split:
            prep.sql, prep.data = split
            merged = []
    elif prep.intent == "comparison" and wanted and not ignored:
        # Сравниваемое — не значения, а их группы («Алматы» — семь торговых точек), и условие — LIKE:
        # merged_values такого не читает. Сверяем с вопросом: колонка групп должна быть в результате
        from app.domain.ai.question_parser import value_groups

        groups = {col: value_groups(question, known_values, col) for col in wanted}
        names = {col: list(g) for col, g in groups.items()}
        merged = sql_shape.pooled_groups(prep.sql or "", names)
        if merged:
            await status("Уточняю запрос: разделяю сравниваемые значения...")
            split = await repair(prep.sql, pooled_complaint(merged[0][0], groups[merged[0][0]]),
                                 lambda s, _: not sql_shape.pooled_groups(s, names))
            if split:
                prep.sql, prep.data = split
                merged = []

    prep.note = insights.DEFINITIONS_NOTE if own_table else ""
    scope = conditions_note(prep.sql, ctx.data_start if own_table else None, ctx.data_end if own_table else None)
    try:
        # Запрос не учёл значения из вопроса — его условия не те, и точные расчёты по ним были бы не о том
        views = None if ignored else await asyncio.to_thread(question_views, db_conn, ctx if own_table else None,
                                                             question, prep.sql or "")
    except Exception as e:  # noqa: BLE001 — расчёт частей вопроса необязателен: остаются строки SQL
        logger.warning(f"Question views failed: {e}")
        views = None
    missing_leaders = ""
    if not (views and views.leaders) and _EACH_RE.search(question.lower()) and _SUPERLATIVE_RE.search(question.lower()):
        missing_leaders = ("Лидеры внутри каждой группы кодом не посчитаны: назови лидера, только если он прямо виден "
                           "в строках по нужному показателю, иначе скажи, что эта часть не посчитана.")
    prep.note = " ".join(p for p in (views_note(views), scope, ignored_note(ignored) if ignored else "",
                                     unsplit_note(merged) if merged else "", missing_leaders,
                                     absent_note(absent) if absent else "",
                                     substitute_note(substituted) if substituted else "",
                                     grain_note(prep.data or []), prep.note) if p)
    prep.extra["views"] = bool(views and views.any)
    composed = views_answer(views, question, answer_currency(prep, db_conn), prep.data) if views else None
    if composed:
        # Все распознанные части вопроса посчитаны кодом — текст собирается из них (в «подробно» пишет модель)
        prep.extra["template"] = composed
    total = await _total_rows(db_conn, prep.sql, len(prep.data or []))
    if total:
        prep.note = f"Всего строк по запросу: {total}; ниже показаны первые {len(prep.data)}. " + prep.note
    if prep.data and len(prep.data) == 1 and isinstance(prep.data[0], dict) \
            and not re.search(r"измен|рост|сниж|(?<![а-яё])упал|вырос|сравн", question.lower()):
        nums = [v for v in prep.data[0].values() if _is_num(v)]
        if nums and all(v < 0 for v in nums):
            # Возвраты в выгрузках 1С — отрицательные суммы: «−2,69 %» модель читала как «снизился на 2,7 %»
            prep.note = ("Знак минус — свойство данных (суммы возвратов/списаний записаны отрицательными), "
                         "а не снижение: называй значение по модулю и не говори о росте или падении. " + prep.note)
    # Строки — готовый ответ на вопрос: модель писала «нет информации», получив список артикулов
    prep.note = ("Строки ниже — результат запроса, составленного именно по этому вопросу: это и есть ответ, "
                 "перескажи или обобщи их. " + prep.note).strip()
    prep.chart_type = detect_chart_type(prep.intent, question, prep.data)
    single = prep.data[0] if prep.data and len(prep.data) == 1 and isinstance(prep.data[0], dict) else None
    if single and len(single) == 1 and _is_num(next(iter(single.values()))):
        # Одно число: модель дописывала «снизился на 2,7 %» к доле возвратов. Ответ собирает код
        prep.answer = single_value_answer(question, single, answer_currency(prep, db_conn))
        return prep
    if prep.data and isinstance(prep.data[0], dict) and not any(_is_num(v) for v in prep.data[0].values()):
        # Список без чисел (товары, документы): модель отвечала «таких нет», получив 100 строк
        prep.answer = list_answer(prep.data, total)
        return prep
    ranking = sql_ranking_note(prep.data or [], prep.sql or "", question)
    if ranking:
        prep.note = f"{ranking} {prep.note}".strip()
    return prep


def _named_after_absent(rows: Optional[list], absent: list[str]) -> list[str]:
    """Колонки результата, названные тем, чего в данных нет: «канал AS менеджер»."""
    if not absent or not rows or not isinstance(rows[0], dict):
        return []
    return router_mod.named_after(list(rows[0]), absent)


async def _repair_sql(sql: str, complaint: str, accept: Callable[[str, list], bool], contextual_question: str,
                     sys_prompt: str, is_group: bool, ollama_client, db_conn, post) -> Optional[tuple[str, list]]:
    """Одна попытка исправить SQL, который выполнился, но не отвечает на вопрос.

    (SQL, строки), если исправленный запрос выполнился, вернул строки и accept его принял; иначе None —
    остаются исходные строки.
    """
    try:
        fixed = await ollama_client.fix_sql(_trim_history(contextual_question), sql, complaint, sys_prompt, is_group)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 — исправление необязательно: остаются исходные строки
        logger.warning(f"Repair request failed: {e}")
        return None
    if not fixed or fixed.strip().upper().startswith("CLARIFY:"):
        return None
    candidate = post(fixed)
    if not full_validate(candidate)[0]:
        return None
    try:
        executed = sanitize_sql(candidate)
        rows = await _run_sql(db_conn, executed)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.info(f"Repaired SQL failed, keeping original rows: {str(e)[:200]}")
        return None
    if not rows or not accept(executed, rows):
        return None
    return executed, rows


# ── Точка входа ───────────────────────────────────────────────────────────────

async def prepare(question: str, contextual_question: str, db_conn, dataset_id: Optional[str],
                  status: Status | None = None, history_rows: list[tuple] | None = None,
                  ollama_client=None, few_shot_history: list[dict] | None = None) -> Prepared:
    """Получить данные для ответа: готовый расчёт или SQL от модели."""
    prep = await _prepare(question, contextual_question, db_conn, dataset_id, status, history_rows,
                          ollama_client, few_shot_history)
    if "source_columns" not in prep.extra:
        prep.extra["source_columns"] = _known_columns(db_conn, analytics_svc.get_group_datasets(db_conn, dataset_id), None)
    make_template = prep.extra.pop("_template", None)
    if make_template:
        try:
            template = make_template(answer_currency(prep, db_conn))
        except Exception as e:  # noqa: BLE001 — любой сбой шаблона: текст напишет модель
            logger.warning(f"Template answer failed, model will write the text: {e}")
            template = None
        if template:
            prep.extra["template"] = template
    return prep


async def _prepare(question: str, contextual_question: str, db_conn, dataset_id: Optional[str],
                   status: Status | None = None, history_rows: list[tuple] | None = None,
                   ollama_client=None, few_shot_history: list[dict] | None = None) -> Prepared:
    status = status or _noop
    if ollama_client is None:
        from app.services.llm import get_llm
        ollama_client = get_llm(db_conn)
    question = question.strip()

    await status("Анализирую запрос...")
    manifest = load_manifest(db_conn, dataset_id)
    group = analytics_svc.get_group_datasets(db_conn, dataset_id)
    calc_id, calc_manifest = dataset_id, manifest
    sql_tables = None
    if _DQ_RE.search(question.lower()):
        # «Найди несостыковки» — проверки качества по всем таблицам (листам) или по названной
        return _data_quality(db_conn, group, question)
    if len(group) <= 1:
        ctx = insights.build_ctx(db_conn, dataset_id, manifest)
    else:
        # Группа таблиц (листы книги 1С, таблицы .db): типовые вопросы о продажах — по главной
        # таблице с выручкой и датой; вопросы про другие листы (остатки, поступления) — в SQL
        ctx, calc_id, calc_manifest, sql_tables = _select_tables(db_conn, group, question)
        if ctx is not None:
            # Вопрос про продажи: если готового расчёта не найдётся, SQL — по главной таблице и её
            # справочникам (товары, магазины): «выручка по категориям», когда категория — в справочнике
            sql_tables = _useful_related(db_conn, ctx, question,
                                         with_related(group, [g for g in group if g.get("id") == calc_id]))

    if len(group) > 1 and sql_tables:
        # Вопрос просит и то, чего в листах нет («…и какой менеджер дал наибольшую прибыль»): отвечаем на
        # остальную часть и говорим, чего нет. С целым вопросом модель выдумывала колонку или отказывалась
        absent = _absent_concepts(question, [_values_ctx(db_conn, t, ctx) for t in sql_tables])
        part = answerable_part(question, absent) if absent else None
        if part:
            logger.info(f"Absent in data: {absent} — answering the rest: {part}")
            rest = contextual_question[: len(contextual_question) - len(question)] + part \
                if contextual_question.endswith(question) else part
            prep = await _prepare(part, rest, db_conn, dataset_id, status, history_rows, ollama_client, few_shot_history)
            prep.extra["absent"] = absent + [c for c in prep.extra.get("absent", []) if c not in absent]
            if prep.data:
                prep.note = f"{prep.note} {absent_note(absent)}".strip()
                # Рассказчику — та часть вопроса, на которую есть данные
                prep.summary_question = prep.summary_question or part
            elif prep.answer:
                prep.answer = f"{absent_lead(absent, answered=False)}\n\n{prep.answer}"
            return prep

    await status("Определяю тип запроса...")
    plan = None
    if ctx:
        try:
            extra, unresolved = resolve_entities(db_conn, ctx, question)
            plan = router_mod.route(question, ctx.roles, ctx.values, ctx.data_start, ctx.data_end,
                                    prev_question=_prev_user_question(history_rows), extra_filters=extra)
            if plan and unresolved and plan.kind in _FILTERABLE:
                # «Выручка в Караганде», а такого значения в данных нет: готовый расчёт ответил бы итогом
                # по всем данным. SQL-путь честно вернёт «подходящих записей нет»
                logger.info(f"Unresolved words {unresolved} — plan '{plan.kind}' skipped")
                plan = None
        except Exception as e:
            logger.warning(f"Router failed, falling back to SQL: {e}")

    if plan and plan.kind == "missing" and len(group) > 1:
        plan = None  # в группе нужная колонка может быть на другом листе — пусть разбирается SQL
    if plan and plan.kind == "missing":
        concepts = ", ".join(f"«{c}»" for c in plan.kwargs["concepts"])
        cols = ", ".join(ctx.columns)
        return Prepared(intent="sql", data=[], answer=(
            f"В загруженных данных нет колонки для: {concepts}, поэтому точно ответить на этот вопрос нельзя. "
            f"Есть колонки: {cols}. Если нужные данные лежат в колонке с другим названием, укажите её в вопросе."))

    if plan:
        await status("Извлекаю данные...")
        try:
            # В отдельном потоке: сводка — десяток запросов по всей таблице, и всё это время
            # остальные клиенты WebSocket и кнопка «Стоп» ждали
            rows, note = await asyncio.to_thread(_run_plan, db_conn, ctx, plan, calc_id, calc_manifest)
        except Exception as e:
            logger.exception(f"Insight '{plan.kind}' failed, falling back to SQL: {e}")
            rows, note = [], ""
        if not rows and note and plan.kind in ("churned_customers", "returns_overview"):
            # Посчитано, но строк нет: «перестали покупать 0 клиентов», возвраты только по статусу.
            # Это ответ, а не повод отдавать вопрос модели писать SQL
            return Prepared(intent=plan.intent, data=[], note=note,
                            answer=note.replace("ОТВЕТ НА ВОПРОС: ", "", 1), extra={"plan": plan.kind})
        if rows:
            value_key = plan.value_key if plan.value_key and plan.value_key in rows[0] else None
            chart = plan.chart_type
            if chart and len(rows) < 2:
                chart = None
            if value_key and plan.kind in _RANKED:
                # Изменения по разрезу — по умолчанию сначала падения; «кто вырос сильнее» — сначала рост
                asc = plan.kwargs.get("ascending", plan.kind == "change_by_dimension")
                # «Сравни каналы: выручка, средний чек, маржа» — рейтинг по каждому показателю, иначе
                # модель переносила порядок по среднему чеку на выручку
                metrics = [value_key] + [m for m in plan.show_metrics if m != value_key and m in rows[0]]
                ranks = [ranking_note(rows, m, asc if m == value_key else False) for m in metrics]
                ranking = " ".join(r for r in ranks if r)
                note = f"{ranking} {note}".strip()
            else:
                ranking = ""
            direct = direct_answer(question, plan, rows, value_key)
            if direct:
                note = f"{direct} {note}"
            if plan.kind == "timeline" and _GROWTH_RE.search(question.lower()) \
                    and plan.kwargs.get("metric", "revenue") == "revenue":
                # Полный ряд пишет код: модель на «рост месяц к месяцу» перечисляла только месяцы с ростом
                return Prepared(intent=plan.intent, data=rows, note=note, chart_type=chart,
                                chart_value_key=value_key, answer=growth_answer(rows),
                                extra={"plan": plan.kind})
            data_range = (ctx.data_start, ctx.data_end)
            return Prepared(intent=plan.intent, data=rows, note=note, chart_type=chart,
                            chart_value_key=value_key, extended=plan.extended,
                            extra={"plan": plan.kind, "direct": direct, "ranking": ranking,
                                   # Валюта известна только после source_columns — шаблон собирает prepare()
                                   "_template": lambda cur: plan_answer(question, plan, rows, value_key, note, cur,
                                                                        data_range)},
                            prompt_rows=_select_columns(rows, plan.show_metrics, value_key),
                            summary_question=concrete_question(question, plan))

    return await _sql_path(question, contextual_question, db_conn, dataset_id, manifest, ctx, status,
                           ollama_client, few_shot_history or [], tables=sql_tables)  # список или функция


def build_summary_request(prep: Prepared, contextual_question: str, db_conn, extended: bool = False) -> tuple[str, str]:
    """Промпт и системное сообщение для текстового ответа по данным."""
    rows = prep.prompt_rows or (prep.data if isinstance(prep.data, list) else [prep.data])
    table = format_rows_for_prompt(rows)
    if len(table) > 8000:
        # 40 строк по 25 колонок — 33 тыс. символов: с правилами и историей это больше контекста модели
        table = table[:8000].rsplit("\n", 1)[0] + "\n… остальные строки не показаны"
    data_block = f"Пояснение к данным: {prep.note}\n\n{table}" if prep.note else table
    currency = get_local_currency(db_conn)
    template = SUMMARY_PROMPT_EXTENDED if (extended or prep.extended) else SUMMARY_PROMPT
    question = _trim_history(contextual_question)
    if prep.summary_question:
        # В контексте диалога вопрос идёт последним — заменяем только его
        question = question[: len(question) - len(question.split("ТЕКУЩИЙ ВОПРОС: ")[-1])] \
            + prep.summary_question if "ТЕКУЩИЙ ВОПРОС: " in question else prep.summary_question
    if currency != answer_currency(prep, db_conn):
        currency = answer_currency(prep, db_conn)
    prompt = template.format(currency_rule=currency_rule(currency), question=question, data=data_block)
    system_msg = summary_system_message(currency)
    try:
        instructions = db_conn.execute("SELECT category, content FROM assistant_instructions").fetchall()
        if instructions:
            system_msg += "\n\nПОЛЬЗОВАТЕЛЬСКИЕ ИНСТРУКЦИИ:\n" + "".join(
                f"- [{cat.upper()}]: {content}\n" for cat, content in instructions)
    except Exception:
        pass
    return prompt, system_msg


def _trim_history(contextual_question: str, per_message: int = 500) -> str:
    """Укоротить реплики истории в контексте: ответ-список или отчёт о несостыковках занимал тысячи
    символов и шёл в каждый следующий промпт. Текущий вопрос не трогаем."""
    if "ТЕКУЩИЙ ВОПРОС: " not in contextual_question:
        return contextual_question
    head, current = contextual_question.rsplit("ТЕКУЩИЙ ВОПРОС: ", 1)
    lines = []
    for ln in head.split("\n"):
        lines.append(ln if len(ln) <= per_message else ln[:per_message] + " …")
    return "\n".join(lines) + "ТЕКУЩИЙ ВОПРОС: " + current


def _source_text(prep: Prepared) -> dict:
    """Строки и источник данных для проверки валюты: имена исходных колонок («сумма_руб») в строках
    готового расчёта переименованы в revenue — без них рубли в данных не находились."""
    return {"rows": prep.data, "sql": prep.sql, "columns": prep.extra.get("source_columns")}


def answer_currency(prep: Prepared, db_conn) -> str:
    """Валюта ответа: из данных, если она в них указана (рубли), иначе — из настроек."""
    from app.domain.ai.response_builder import _RUB_IN_DATA_RE

    local = get_local_currency(db_conn)
    if "руб" not in local.lower():
        try:
            text = json.dumps(_source_text(prep), ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(_source_text(prep))
        if _RUB_IN_DATA_RE.search(text):
            return "руб."
    return local


def finalize_answer(raw: str, prep: Prepared, db_conn) -> str:
    """Постобработка ответа: служебные теги, разряды чисел, валюта."""
    rows = prep.data if isinstance(prep.data, list) else []
    answer = clean_answer(raw)
    answer = fix_magnitudes(answer, rows, _note_numbers(prep.note) + _note_humanized(prep.note))
    return _with_absent(normalize_currency(answer, _source_text(prep), get_local_currency(db_conn)), prep)


# Не годы из дат («01.01.2025–15.11.2026»): иначе 2025 считался «известной суммой» и «2,02 млн» → «2 025»
_NOTE_NUM_RE = re.compile(r"(?<![\d.])\d[\d ]{3,}(?:[.,]\d+)?(?![.\d]*\.\d{4})(?!–\d)")


_NOTE_HUMAN_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(млрд|млн|тыс)")
_UNITS = {"млрд": 1e9, "млн": 1e6, "тыс": 1e3}


def _note_humanized(note: str) -> list[float]:
    """Числа из пояснения вида «27,00 млн»: итоги групп и рейтинги, которых нет в строках данных.
    Без них страховка разрядов «исправляла» верный итог «27,00 млн» на значение ячейки «2,70 млн»."""
    out = []
    for m in _NOTE_HUMAN_RE.finditer(note or ""):
        try:
            out.append(float(m.group(1).replace(",", ".")) * _UNITS[m.group(2)])
        except ValueError:
            pass
    return out


def _note_numbers(note: str) -> list[float]:
    out = []
    for m in _NOTE_NUM_RE.finditer(note or ""):
        try:
            v = float(m.group().replace(" ", "").replace(",", "."))
        except ValueError:
            continue
        if 1900 <= v <= 2100 and v.is_integer():
            continue  # год, а не сумма
        out.append(v)
    return out






def template_answer(prep: Prepared) -> str:
    """Ответ без модели — по пояснению и данным. Крайний случай, когда модель дважды ушла в китайский."""
    if prep.extra.get("template"):
        return prep.extra["template"]
    note = prep.note or ""
    direct = prep.extra.get("direct") or ""
    if direct:
        lead = direct.split(":", 1)[1].strip()
    else:
        lead = note.split(". ")[0].rstrip(".") + "." if note else ""
    parts = [lead[:1].upper() + lead[1:]] if lead else []
    ranking = prep.extra.get("ranking") or ""
    if ranking:
        parts.append("Рейтинг: " + ranking.split("посчитан точно:", 1)[-1].strip())
    else:
        rows = prep.prompt_rows or (prep.data if isinstance(prep.data, list) else [])
        lines = format_rows_for_prompt(rows, max_rows=5).splitlines()
        parts.append("\n".join("- " + ln.split(". ", 1)[-1] if ln[:1].isdigit() else ln for ln in lines))
    return "\n\n".join(p for p in parts if p).strip()


async def regenerate_if_needed(answer: str, prompt: str, system_msg: str, ollama_client,
                               prep: Optional[Prepared] = None) -> str:
    """Иероглифы в ответе (qwen2.5 иногда переходит на китайский) — одна повторная генерация."""
    if not has_cjk(answer):
        return answer
    logger.warning("CJK characters in answer — regenerating")
    strict = system_msg + "\nОтвет пиши ТОЛЬКО кириллицей на русском языке. Ни одного китайского символа."
    try:
        again = await ollama_client.generate(prompt, system=strict, num_predict=SUMMARY_NUM_PREDICT)
    except Exception as e:
        logger.error(f"Regeneration failed: {e}")
        again = answer
    if has_cjk(again) and prep is not None:
        # Вырезать иероглифы нельзя — остаются обрывки («VIP- 1,33»). Отвечаем по данным без модели
        return template_answer(prep)
    return again
