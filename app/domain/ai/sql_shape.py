"""Что делает SQL модели: условия отбора, порядок строк, слитые значения сравнения.

Разбор — деревом самого DuckDB (json_serialize_sql), без регулярных выражений по тексту запроса.
Форму, которую не узнали (OR, JOIN, UNION), не описываем: лучше промолчать, чем сказать неправду
о том, какие строки отобраны.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

from app.domain.ai.sql_utils import _walk_refs
from app.utils.sql_safety import parse_sql_tree

#: Сравнения в дереве DuckDB → знак для пояснения
_OPS = {
    "COMPARE_EQUAL": "=", "COMPARE_NOTEQUAL": "≠", "COMPARE_GREATERTHAN": ">", "COMPARE_GREATERTHANOREQUALTO": "≥",
    "COMPARE_LESSTHAN": "<", "COMPARE_LESSTHANOREQUALTO": "≤",
}
#: Зеркальный знак, когда константа слева: «'2026-01-01' <= date» — то же, что «date >= '2026-01-01'»
_FLIP = {"COMPARE_GREATERTHAN": "COMPARE_LESSTHAN", "COMPARE_LESSTHAN": "COMPARE_GREATERTHAN",
         "COMPARE_GREATERTHANOREQUALTO": "COMPARE_LESSTHANOREQUALTO",
         "COMPARE_LESSTHANOREQUALTO": "COMPARE_GREATERTHANOREQUALTO"}
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?.*)?$")
_MAX_CHAIN = 20


@dataclass
class Condition:
    column: str
    op: str            # «=», «≠», «>», «≥», «<», «≤», «IN», «NOT IN»
    values: list


@dataclass
class Filters:
    """Условия, которые SQL применил к строкам результата."""
    period: Optional[tuple[Optional[date], Optional[date]]] = None  # включительно; None — без ограничения
    conditions: list[Condition] = field(default_factory=list)
    complete: bool = True  # False — есть условия, которые не разобрали


def _root(sql: str) -> Optional[dict]:
    tree = parse_sql_tree(sql or "")
    stmts = (tree or {}).get("statements") or []
    if len(stmts) != 1:
        return None
    node = (stmts[0] or {}).get("node")
    return node if isinstance(node, dict) else None


def _cte_nodes(node: dict) -> dict[str, dict]:
    out = {}
    for e in ((node.get("cte_map") or {}).get("map") or []):
        q = (((e or {}).get("value") or {}).get("query") or {}).get("node")
        if isinstance(q, dict):
            out[str(e.get("key", "")).lower()] = q
    return out


def _chain(root: dict) -> Optional[list[dict]]:
    """SELECT-узлы от внешнего к источнику строк: FROM — таблица, CTE или подзапрос.

    None — источник не один (JOIN, перечисление через запятую) или узел не SELECT (UNION).
    """
    nodes: list[dict] = []
    ctes: dict[str, dict] = {}
    node: Optional[dict] = root
    seen: set[int] = set()
    while node is not None:
        if node.get("type") != "SELECT_NODE" or id(node) in seen or len(nodes) >= _MAX_CHAIN:
            return None
        seen.add(id(node))
        nodes.append(node)
        ctes.update(_cte_nodes(node))
        src = node.get("from_table") or {}
        kind = src.get("type")
        if kind == "BASE_TABLE":
            name = str(src.get("table_name") or "").lower()
            node = ctes.get(name) if not src.get("schema_name") else None
        elif kind == "SUBQUERY":
            node = ((src.get("subquery") or {}).get("node"))
        elif kind in (None, "EMPTY_FROM", "EMPTY"):
            node = None
        else:
            return None
    return nodes


def _strip(node: Any) -> Any:
    """Узел без позиций в тексте: одинаковые выражения в разных местах запроса становятся равны."""
    if isinstance(node, dict):
        return {k: _strip(v) for k, v in node.items() if k != "query_location"}
    if isinstance(node, list):
        return [_strip(v) for v in node]
    return node


def _column(node: Any) -> Optional[str]:
    """Имя колонки у «колонка» или «CAST(колонка AS …)»; иначе None."""
    while isinstance(node, dict) and node.get("class") == "CAST":
        node = node.get("child")
    if isinstance(node, dict) and node.get("class") == "COLUMN_REF" and node.get("column_names"):
        return str(node["column_names"][-1])
    return None


def _constant(node: Any) -> tuple[bool, Any]:
    """(True, значение) для константы или CAST(константы AS …)."""
    while isinstance(node, dict) and node.get("class") == "CAST":
        node = node.get("child")
    if isinstance(node, dict) and node.get("class") == "CONSTANT":
        v = node.get("value") or {}
        return (False, None) if v.get("is_null") else (True, v.get("value"))
    return False, None


def _as_date(value: Any) -> Optional[tuple[date, bool]]:
    """(дата, есть ли время после полуночи) для строки вида 2026-01-01 или 2026-01-01 10:00."""
    m = _ISO_DATE_RE.match(str(value)) if isinstance(value, str) else None
    if not m:
        return None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    after_midnight = any(int(g) for g in m.groups()[3:] if g)
    return d, after_midnight


#: Части даты в YEAR(), MONTH(), QUARTER(), EXTRACT(… FROM), date_part('…', …)
_DATE_PARTS = {"year": "year", "yy": "year", "yyyy": "year", "y": "year", "years": "year",
               "quarter": "quarter", "qq": "quarter", "q": "quarter", "quarters": "quarter",
               "month": "month", "mm": "month", "mon": "month", "months": "month"}


def _part_of(node: Any) -> Optional[tuple[str, str]]:
    """(колонка, часть даты) у YEAR(колонка), EXTRACT(MONTH FROM колонка), date_part('quarter', колонка)."""
    if not isinstance(node, dict) or node.get("class") != "FUNCTION":
        return None
    name = str(node.get("function_name") or "").lower()
    args = node.get("children") or []
    if name in ("year", "quarter", "month") and len(args) == 1:
        col = _column(args[0])
        return (col, name) if col else None
    if name in ("date_part", "datepart", "extract") and len(args) == 2:
        ok, part = _constant(args[0])
        col = _column(args[1])
        part = _DATE_PARTS.get(str(part).lower()) if ok else None
        return (col, part) if col and part else None
    return None


def _conjuncts(where: dict) -> Optional[list[dict]]:
    """Условия, соединённые AND. None — в условии есть OR: что отобрано, сказать нельзя."""
    if where.get("type") == "CONJUNCTION_AND":
        out = []
        for ch in where.get("children") or []:
            sub = _conjuncts(ch)
            if sub is None:
                return None
            out += sub
        return out
    if where.get("type") == "CONJUNCTION_OR":
        return None
    return [where]


class _Bounds:
    def __init__(self):
        self.columns: set[str] = set()
        self.lo: Optional[date] = None
        self.hi: Optional[date] = None
        #: (колонка, часть даты) → [от, до] включительно: «EXTRACT(MONTH FROM date) < 7» → [None, 6]
        self.parts: dict[tuple[str, str], list] = {}

    def add_part(self, col: str, part: str, op: str, n: int) -> None:
        lo, hi = self.parts.setdefault((col, part), [None, None])
        if op in ("COMPARE_GREATERTHANOREQUALTO", "COMPARE_GREATERTHAN", "COMPARE_EQUAL"):
            start = n + 1 if op == "COMPARE_GREATERTHAN" else n
            lo = start if lo is None else max(lo, start)
        if op in ("COMPARE_LESSTHANOREQUALTO", "COMPARE_LESSTHAN", "COMPARE_EQUAL"):
            end = n - 1 if op == "COMPARE_LESSTHAN" else n
            hi = end if hi is None else min(hi, end)
        self.parts[(col, part)] = [lo, hi]

    def resolve_parts(self) -> bool:
        """Части даты → период. False — период не назвать: месяц без года, пустой диапазон."""
        for col in {c for c, _ in self.parts}:
            y_lo, y_hi = self.parts.get((col, "year"), [None, None])
            m_lo, m_hi = self.parts.get((col, "month"), [None, None])
            q_lo, q_hi = self.parts.get((col, "quarter"), [None, None])
            if q_lo is not None:
                m_lo = max(m_lo or 1, (q_lo - 1) * 3 + 1)
            if q_hi is not None:
                m_hi = min(m_hi or 12, q_hi * 3)
            months = m_lo is not None or m_hi is not None
            m_lo, m_hi = m_lo or 1, m_hi or 12
            if not (1 <= m_lo <= m_hi <= 12) or (y_lo is not None and y_hi is not None and y_lo > y_hi):
                return False
            if months and (m_lo, m_hi) != (1, 12) and (y_lo is None or y_lo != y_hi):
                return False  # «месяц < 7» за несколько лет — это не один период
            if y_lo is None and y_hi is None:
                continue
            last = None
            if y_hi is not None:
                last = date(y_hi, 12, 31) if m_hi == 12 else date(y_hi, m_hi + 1, 1) - timedelta(days=1)
            if y_lo is not None:
                self.add(col, "COMPARE_GREATERTHANOREQUALTO", date(y_lo, m_lo, 1), False)
            if last is not None:
                self.add(col, "COMPARE_LESSTHANOREQUALTO", last, False)
        return True

    def add(self, col: str, op: str, d: date, timed: bool) -> None:
        self.columns.add(col.lower())
        if op in ("COMPARE_GREATERTHANOREQUALTO", "COMPARE_GREATERTHAN"):
            start = d + timedelta(days=1) if op == "COMPARE_GREATERTHAN" and not timed else d
            self.lo = start if self.lo is None else max(self.lo, start)
        elif op in ("COMPARE_LESSTHAN", "COMPARE_LESSTHANOREQUALTO"):
            # «< 2026-07-01» — по 30.06 включительно; «< 2026-07-01 12:00» — 01.07 частично
            end = d - timedelta(days=1) if op == "COMPARE_LESSTHAN" and not timed else d
            self.hi = end if self.hi is None else min(self.hi, end)
        elif op == "COMPARE_EQUAL":
            self.add(col, "COMPARE_GREATERTHANOREQUALTO", d, False)
            self.add(col, "COMPARE_LESSTHANOREQUALTO", d, False)


def _read(cond: dict, bounds: _Bounds, out: list[Condition]) -> bool:
    """Разобрать одно условие. False — форма незнакомая."""
    cls, typ = cond.get("class"), cond.get("type")
    if cls == "BETWEEN":
        col = _column(cond.get("input"))
        (ok_lo, lo), (ok_hi, hi) = _constant(cond.get("lower")), _constant(cond.get("upper"))
        part = _part_of(cond.get("input"))
        if part and ok_lo and ok_hi and str(lo).isdigit() and str(hi).isdigit():
            bounds.add_part(*part, "COMPARE_GREATERTHANOREQUALTO", int(lo))
            bounds.add_part(*part, "COMPARE_LESSTHANOREQUALTO", int(hi))
            return True
        dlo, dhi = (_as_date(lo) if ok_lo else None), (_as_date(hi) if ok_hi else None)
        if col and dlo and dhi:
            bounds.add(col, "COMPARE_GREATERTHANOREQUALTO", dlo[0], dlo[1])
            bounds.add(col, "COMPARE_LESSTHANOREQUALTO", dhi[0], dhi[1])
            return True
        if col and ok_lo and ok_hi:
            out += [Condition(col, "≥", [lo]), Condition(col, "≤", [hi])]
            return True
        return False
    if typ in ("COMPARE_IN", "COMPARE_NOT_IN"):
        children = cond.get("children") or []
        col = _column(children[0]) if children else None
        consts = [_constant(c) for c in children[1:]]
        part = _part_of(children[0]) if children else None
        if part and typ == "COMPARE_IN" and consts and all(ok and str(v).isdigit() for ok, v in consts):
            nums = sorted({int(v) for _, v in consts})
            if nums != list(range(nums[0], nums[-1] + 1)):
                return False  # «месяц IN (1, 3)» — не сплошной период
            bounds.add_part(*part, "COMPARE_GREATERTHANOREQUALTO", nums[0])
            bounds.add_part(*part, "COMPARE_LESSTHANOREQUALTO", nums[-1])
            return True
        if col and consts and all(ok for ok, _ in consts):
            out.append(Condition(col, "IN" if typ == "COMPARE_IN" else "NOT IN", [v for _, v in consts]))
            return True
        return False
    if cls == "COMPARISON" and typ in _OPS:
        left, right = cond.get("left"), cond.get("right")
        if _constant(left)[0] and not _constant(right)[0]:
            left, right, typ = right, left, _FLIP.get(typ, typ)
        ok, value = _constant(right)
        if not ok:
            return False
        part = _part_of(left)
        if part:
            if typ == "COMPARE_NOTEQUAL" or not str(value).isdigit():
                return False
            bounds.add_part(*part, typ, int(value))
            return True
        col = _column(left)
        if not col:
            return False
        as_date = _as_date(value)
        if as_date and typ != "COMPARE_NOTEQUAL":
            bounds.add(col, typ, as_date[0], as_date[1])
            return True
        out.append(Condition(col, _OPS[typ], [value]))
        return True
    return False


def applied_filters(sql: str) -> Optional[Filters]:
    """Условия WHERE на пути строк от источника до результата. None — форму запроса не узнали."""
    root = _root(sql)
    chain = _chain(root) if root else None
    if chain is None:
        return None
    bounds, conds, complete = _Bounds(), [], True
    for node in chain:
        where = node.get("where_clause")
        if not where:
            continue
        parts = _conjuncts(where)
        if parts is None:
            return None
        for p in parts:
            complete = _read(p, bounds, conds) and complete
    complete = bounds.resolve_parts() and complete
    period = None
    if bounds.columns and len(bounds.columns) == 1 and (bounds.lo or bounds.hi):
        period = (bounds.lo, bounds.hi)
    elif len(bounds.columns) > 1:
        complete = False  # условия на разные даты: один период не назвать
    unique: list[Condition] = []
    for c in conds:
        if c not in unique:
            unique.append(c)
    return Filters(period=period, conditions=unique, complete=complete)


def _output_name(item: dict) -> Optional[str]:
    if item.get("alias"):
        return str(item["alias"])
    return _column(item) if item.get("class") == "COLUMN_REF" else None


def order_items(sql: str) -> Optional[list[tuple[Optional[str], bool]]]:
    """Внешний ORDER BY: [(колонка результата или None, по убыванию)]. None — сортировки нет."""
    root = _root(sql)
    if not root:
        return None
    orders = next((m.get("orders") for m in root.get("modifiers") or [] if m.get("type") == "ORDER_MODIFIER"), None)
    if not orders:
        return None
    select = root.get("select_list") or []
    out: list[tuple[Optional[str], bool]] = []
    for o in orders:
        expr = o.get("expression") or {}
        desc = o.get("type") == "DESCENDING"
        name = None
        ok, pos = _constant(expr)
        if ok and isinstance(pos, int) and 1 <= pos <= len(select):
            name = _output_name(select[pos - 1])
        elif expr.get("class") == "COLUMN_REF":
            name = _column(expr)
        else:
            target = _strip({k: v for k, v in expr.items() if k != "alias"})
            name = next((_output_name(s) for s in select
                         if _strip({k: v for k, v in s.items() if k != "alias"}) == target), None)
        out.append((name, desc))
    return out


def _mentions(node: dict, column: str) -> bool:
    refs: list[str] = []
    _walk_refs([node.get("select_list"), node.get("group_expressions")], refs, set())
    return column.lower() in {r.lower() for r in refs}


def _has_star(node: dict) -> bool:
    return any((s or {}).get("class") == "STAR" for s in node.get("select_list") or [])


def merged_values(sql: str) -> list[tuple[str, list]]:
    """Колонки, отфильтрованные по двум и более значениям, которых нет в результате.

    «WHERE region IN ('Алматы', 'Астана')» без region в SELECT и GROUP BY: два города сложены
    в одну сумму, и сравнить их по строкам нельзя.
    """
    root = _root(sql)
    chain = _chain(root) if root else None
    f = applied_filters(sql) if chain else None
    if not f:
        return []
    out = []
    for c in f.conditions:
        if c.op != "IN" or len(set(map(str, c.values))) < 2:
            continue
        if not _in_result(chain, c.column):
            out.append((c.column, c.values))
    return out


def _in_result(chain: list[dict], column: str) -> bool:
    """Видна ли колонка в результате: от внешнего узла — там, где её выбирают или группируют."""
    for node in chain:
        if _mentions(node, column):
            return True
        if not _has_star(node):
            break
    return False


def pooled_groups(sql: str, groups: dict[str, list]) -> list[tuple[str, list]]:
    """Колонки, группы значений которых вопрос сравнивает, а в результате колонки нет.

    «Сравни … в Алматы и Астане», город — часть названия торговой точки: запрос с
    «LIKE '%Алматы%' OR … LIKE '%Астана%'» и разрезом только по категории складывает города вместе,
    а merged_values такое условие не читает. groups — {колонка: названия групп из вопроса}.
    """
    root = _root(sql)
    chain = _chain(root) if root else None
    if not chain:
        return []
    return [(col, list(names)) for col, names in groups.items() if len(names) >= 2 and not _in_result(chain, col)]


def _strings(node: Any, out: list[str]) -> None:
    if isinstance(node, dict):
        if node.get("class") == "CONSTANT":
            ok, value = _constant(node)
            if ok and isinstance(value, str):
                out.append(value.lower())
        for v in node.values():
            _strings(v, out)
    elif isinstance(node, list):
        for v in node:
            _strings(v, out)


def ignored_values(sql: str, wanted: dict[str, list]) -> list[tuple[str, list]]:
    """Значения из вопроса, которых запрос не касается: ни колонки, ни самих значений в нём нет.

    «Сопоставь рентабельность … между Астаной и Алматы» — модель написала SQL без города, и строки
    были по всем городам. Проверка мягкая: колонка где угодно в запросе (условие, разрез, CASE) или
    значение строкой («LIKE '%Алмат%'», другая колонка с тем же значением) — запрос его учёл.
    """
    root = _root(sql)
    if root is None or not wanted:
        return []
    refs: list[str] = []
    _walk_refs(root, refs, set())
    columns = {r.lower() for r in refs}
    strings: list[str] = []
    _strings(root, strings)
    out = []
    for col, values in wanted.items():
        if col.lower() in columns:
            continue
        stems = [str(v).lower()[:max(4, len(str(v)) - 2)] for v in values]
        if any(st in s for st in stems for s in strings):
            continue
        out.append((col, list(values)))
    return out
