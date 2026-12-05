"""Страж покрытия вопроса: готовый расчёт не отвечает на наполовину понятый вопрос.

Кейсы — из раздела 5 разбора конвейера от 05.12.2026 (номер кейса в комментарии). Ожидание «None» —
вопрос уходит в SQL-путь: это не верный ответ, но и не уверенно неверный.
"""
import unittest
from datetime import date

from app.domain.ai.router import route

START, END = date(2025, 11, 15), date(2026, 11, 15)
ROLES = {"date": "date", "revenue": "revenue", "profit": "profit", "quantity": "quantity", "order_id": "order_id",
         "discount": "discount", "product": "product", "category": "category", "region": "region",
         "manager": "manager", "channel": "channel", "brand": "brand", "warehouse": "warehouse",
         "status": "status", "customer": "customer_id", "returns": "returns"}
VALUES = {"region": ["Актау", "Алматы", "Астана", "Атырау", "Шымкент"],
          "channel": ["VIP-клиенты", "Бутик", "Онлайн-магазин"],
          "category": ["Аксессуары", "Брендовые вещи", "Парфюмерия", "Ювелирные изделия", "Часы"],
          "status": ["cancelled", "completed", "returned"]}

# Выгрузка «как из 1С»: русские заголовки, данные за июль 2026
C1_ROLES = {"date": "дата", "revenue": "сумма_со_скидкой_kzt", "quantity": "количество", "product": "номенклатура",
            "category": "группа_товаров", "region": "город", "warehouse": "торговая_точка", "manager": "продавец",
            "customer": "контрагент"}
C1_VALUES = {"город": ["Алматы", "Астана"], "тип_оплаты": ["Карта", "Наличные", "Kaspi QR"],
             "направление": ["Розница", "Опт"], "группа_товаров": ["Обувь", "Сумки", "Аксессуары"]}
C1_START, C1_END = date(2026, 7, 1), date(2026, 7, 31)
# Точки, в названиях которых есть город: «Алматы» — и город, и часть названия точки
STORE_VALUES = {**C1_VALUES, "торговая_точка": ["Склад Алматы", "ТРЦ Мега Алматы", "Склад Астана", "Онлайн-магазин"]}


def plan(q, prev=None):
    return route(q, ROLES, VALUES, START, END, prev_question=prev)


def plan_1c(q, prev=None):
    return route(q, C1_ROLES, C1_VALUES, C1_START, C1_END, prev_question=prev)


class MeaningWordsTest(unittest.TestCase):
    """Слова, меняющие смысл: готовый расчёт их не применит — значит, ответ был бы не на тот вопрос."""

    def test_goes_to_sql(self):
        for q in [
            "Какая медианная сумма заказа?",                       # 27
            "Средняя выручка в день",                              # 29
            "Средние продажи на магазин",                          # 30
            "Выручка нетто без возвратов и отмен",                 # 51
            "Выручка год к году",                                  # 76
            "Рост год к году по месяцам",                          # 77
            "Продажи в сравнении с аналогичным периодом прошлого года",  # 78
            "Накопительная выручка по месяцам",                    # 69
            "Скользящее среднее продаж за 7 дней",                 # 70
            "Сколько новых клиентов в октябре?",                   # 90
            "Средний чек новых и постоянных клиентов",             # 91
            "Когортный анализ по месяцу первой покупки",           # 92
            "Какие товары покупают вместе?",                       # 93
            "Какие товары не продавались в октябре?",              # 94
            "Какие дни были аномально успешными?",                 # 96
            "Что такое маржинальность?",                           # 100
            "Покажи все заказы за 15.10.2026",                     # 55
            "Сколько продадим в декабре?",                         # 80
            "Выполним ли план продаж?",
        ]:
            with self.subTest(q=q):
                self.assertIsNone(plan(q))


class ResidualWordsTest(unittest.TestCase):
    """Содержательное слово, которое разбор не узнал, — не повод считать выручку по умолчанию."""

    def test_unknown_word_goes_to_sql(self):
        for q in [
            "Наценка по брендам",                 # 52: не «выручка по брендам»
            "Выручка по подразделениям",          # 53: не общая выручка
            "XYZ-анализ товаров",                 # 87
            "Продажи Ким",                        # 48: не выручка компании
            "Выручка в Караганде",                # 49: не итог по всем городам
            "отсортируй по марже",                # 108 ← Выручка по категориям
            "Покажи заказ 12345",
        ]:
            with self.subTest(q=q):
                self.assertIsNone(plan(q, prev="Выручка по категориям" if q.startswith("отсорт") else None))

    def test_no_totals_by_default(self):
        # Лидер одним значением без названного разреза: раньше — общая выручка или итог прибыли
        for q in ["Кто продал больше всех?", "Что продаётся хуже всего?",       # 39, 40
                  "Какой месяц был самым прибыльным?"]:                         # 68
            with self.subTest(q=q):
                self.assertIsNone(plan(q))
        p = plan_1c("Какой контрагент купил больше всего?")                               # 60
        self.assertTrue(p is None or p.kwargs.get("dims") == ["customer"], p)

    def test_reference_to_previous_result(self):
        self.assertIsNone(plan("по ним же средний чек", prev="Топ-5 менеджеров по выручке"))  # 109
        self.assertIsNone(plan("а почему?", prev="Выручка за октябрь"))                       # 110


class SlotAcceptedTest(unittest.TestCase):
    """Слот разобран, но выбранный расчёт его не принимает — ответ был бы без него."""

    def test_dropped_slot_goes_to_sql(self):
        for q in [
            "Сравни март и апрель по регионам",          # 72: compare теряет разрез
            "ABC анализ клиентов по прибыли",            # 86: ABC только по выручке
            "Выручка по годам",                          # 65
            "Почему упала выручка в октябре?",           # 95: слабые места без периода
            "Прогноз продаж на квартал",                 # 81: горизонт — один месяц
            "Сводка за октябрь",                         # сводка не принимает период
            "Какую долю занимает Алматы в выручке?",     # 83: итог по фильтру без доли
            "Сколько процентов выручки даёт онлайн?",    # 84
        ]:
            with self.subTest(q=q):
                self.assertIsNone(plan(q))

    def test_dropped_value_filter_goes_to_sql(self):
        # 46: «категории» делало колонку разрезом, и значение «Часы» выбрасывалось — число товаров без фильтра
        p = plan("Сколько товаров в категории Часы?")
        self.assertTrue(p is None or p.kwargs.get("filters") == {"category": ["Часы"]}, p)
        for q in ["Выручка в категории Часы", "Топ-5 товаров в категории Часы"]:
            with self.subTest(q=q):
                p = plan(q)
                self.assertTrue(p is None or p.kwargs.get("filters") == {"category": ["Часы"]}, p)
        p = plan_1c("Продажи по типу оплаты Карта")
        self.assertTrue(p is None or p.kwargs.get("filters") == {"тип_оплаты": ["Карта"]}, p)
        # «по типу оплаты»: «оплат» есть и в имени колонки, и в значении — это разрез, а не фильтр
        self.assertEqual(plan_1c("Продажи по типу оплаты").kind, "breakdown")
        self.assertEqual(plan_1c("Выручка по типам оплаты").kind, "breakdown")


class StillRoutedTest(unittest.TestCase):
    """Типовые вопросы, которые готовый расчёт понимает целиком, страж не трогает."""

    def test_kinds(self):
        cases = {
            "Какая общая выручка?": "totals",                       # 1
            "Выручка за март 2026": "totals",                       # 2
            "Выручка за май": "totals",                             # 3
            "Оборот за Q1 2026": "totals",                          # 4
            "Выручка за III квартал": "totals",                     # 5
            "Выручка с января по март": "totals",                   # 15
            "Выручка за последние 90 дней": "totals",               # 21
            "Средний чек за октябрь в бутиках": "totals",           # 22
            "Сколько заработали в марте?": "totals",                # 23
            "Выручка по филиалам за март": "breakdown",             # 31
            "Топ-10 товаров": "breakdown",                          # 32
            "топ 5 менеджеров по прибыли за 3 квартал": "breakdown",  # 33
            "10 худших товаров по марже": "breakdown",              # 34
            "Сравни продажи Алматы и Астаны": "breakdown",          # 54
            "Динамика выручки по месяцам": "timeline",              # 61
            "Сравни Q1 и Q2": "compare",                            # 71
            "На сколько выросла выручка в октябре?": "compare",     # 75
            "Доля выручки по каналам": "breakdown",                 # 82
            "Доля повторных клиентов": "customers_overview",        # 88
            "Какие клиенты перестали покупать?": "churned_customers",  # 98
            # 89: разовые клиенты — строка one_time_customers того же расчёта, а не число всех клиентов
            "Сколько клиентов купили только один раз?": "customers_overview",
            # Отчёт QA от 15.11.2026: эти вопросы отвечали верно и должны остаться готовыми расчётами
            "Покажи ключевые показатели": "totals",
            "Выручка за прошлый месяц": "totals",
            "Какой регион приносит больше всего выручки?": "breakdown",
            "Какой средний чек?": "totals",
            "Маржинальность по категориям": "breakdown",
            "Лучший менеджер по выручке": "breakdown",
            "Сколько заказов за последние 30 дней?": "totals",
            "Топ-10 клиентов по сумме покупок": "breakdown",
            "Средняя скидка по категориям": "breakdown",
            "Выручка по брендам": "breakdown",
            "Сравни выручку 2025 и 2026 года": "compare",
            "В какой день недели больше всего продаж?": "breakdown",
            "Найди просадки по регионам": "change_by_dimension",
            "Какие категории падают в последнем квартале?": "change_by_dimension",
            "ABC-анализ товаров": "abc",
            "Продажи по складам": "breakdown",
            "Какой канал самый прибыльный?": "breakdown",
            "Сколько отменённых заказов?": "breakdown",
            "Распределение заказов по статусам": "breakdown",
            "Сколько штук продано за сентябрь?": "totals",
            "Выручка по регионам и категориям": "breakdown",
            "Самый популярный товар в Алматы?": "breakdown",
            "Прогноз выручки на следующий месяц": "forecast",
            "Рост выручки месяц к месяцу": "timeline",
            "Выручка за последнюю неделю": "totals",
            "Сколько клиентов купили больше одного раза?": "customers_overview",
            "Средняя скидка в бутиках и онлайн": "breakdown",
            "Сводка для руководства": "summary_pack",
            "Рекомендации для увеличения продаж": "summary_pack",
            "Сравни эффективность каналов": "breakdown",
            "Какие товары продаются в убыток?": "loss_items",
            "Какой процент возвратов?": "returns_overview",
            "Как скидка влияет на прибыль?": "discount_effect",
        }
        for q, kind in cases.items():
            with self.subTest(q=q):
                p = plan(q)
                self.assertIsNotNone(p)
                self.assertEqual(p.kind, kind)

    def test_follow_ups(self):
        p = plan("а в Астане?", prev="Топ-5 товаров в Алматы")                             # 106
        self.assertEqual((p.kind, p.kwargs["dims"], p.kwargs["limit"]), ("breakdown", ["product"], 5))
        self.assertEqual(p.kwargs["filters"], {"region": ["Астана"]})
        p = plan("а по прибыли?", prev="Сравни продажи Алматы и Астаны")                   # перечисление из прошлого
        self.assertEqual((p.kwargs["dims"], p.kwargs["metric"]), (["region"], "profit"))
        p = plan("а по прибыли?", prev="Топ-10 товаров по выручке")                        # 104
        self.assertEqual((p.kind, p.kwargs["metric"], p.kwargs["limit"]), ("breakdown", "profit", 10))
        p = plan("а за сентябрь?", prev="Выручка по регионам за октябрь")                  # 105
        self.assertEqual((p.kind, p.kwargs["dims"], p.kwargs["period"].start), ("breakdown", ["region"], date(2026, 9, 1)))

    def test_1c_schema(self):
        p = plan_1c("Продажи по типу оплаты")                                               # 57
        self.assertEqual((p.kind, p.kwargs["dims"]), ("breakdown", ["тип_оплаты"]))
        self.assertEqual(plan_1c("Выручка по городам за июль").kind, "breakdown")
        p = plan_1c("ABC по контрагентам")                                                  # 59: в 1С клиент — контрагент
        self.assertEqual((p.kind, p.kwargs["dim"]), ("abc", "customer"))
        for q in ["Сколько контрагентов?", "Сколько контрагентов купили в июле?"]:
            with self.subTest(q=q):
                p = plan_1c(q)
                self.assertTrue(p is None or p.kind in ("totals", "customers_overview"), p)

    def test_product_group_is_a_category(self):
        # «Группа товаров» — категория: «товаров» в ней давало разрез «номенклатура» и ответ по товарам
        for q in ["Выручка по группам товаров", "Выручка по товарным группам", "Топ-3 группы товаров по выручке"]:
            with self.subTest(q=q):
                p = plan_1c(q)
                self.assertEqual((p.kind, p.kwargs["dims"]), ("breakdown", ["category"]))
        p = plan_1c("Топ-2 товара в каждой группе товаров")
        self.assertEqual((p.kind, p.kwargs["group"], p.kwargs["item"]), ("group_top", "category", "product"))
        self.assertEqual(plan_1c("Выручка по товарам").kwargs["dims"], ["product"])
        self.assertEqual(plan("Выручка по группам товаров").kwargs["dims"], ["category"])

    def test_order_number_column_is_not_a_dimension(self):
        # «номер_заказа» назван словом «заказов», но это показатель «число заказов», а не разрез по номерам
        roles = {**C1_ROLES, "order_id": "номер_заказа"}
        values = {**C1_VALUES, "номер_заказа": ["o1", "o2", "o3"]}
        p = route("Сколько заказов в июле?", roles, values, C1_START, C1_END)
        self.assertEqual((p.kind, p.show_metrics), ("totals", ["orders"]))


class LimitAndDirectionTest(unittest.TestCase):
    def test_limit_in_words_and_before_noun(self):
        p = plan("Три лучших региона")                                                     # 35
        self.assertEqual((p.kwargs["dims"], p.kwargs["limit"]), (["region"], 3))
        p = plan("Какие 5 клиентов купили больше всего?")                                   # 36
        self.assertEqual((p.kwargs["dims"], p.kwargs["limit"]), (["customer"], 5))

    def test_anti_rating_and_quantity(self):
        p = plan("Антирейтинг менеджеров")                                                  # 37
        self.assertEqual((p.kwargs["dims"], p.kwargs["ascending"]), (["manager"], True))
        p = plan("Топ товаров по количеству")                                               # 38
        self.assertEqual((p.kwargs["dims"], p.kwargs["metric"]), (["product"], "quantity"))

    def test_counts(self):
        p = plan("Сколько всего товаров продано?")                                          # 24
        self.assertEqual(p.kind, "totals")
        self.assertNotIn("count_dims", {k for k, v in p.kwargs.items() if v})
        self.assertIn("quantity", p.show_metrics)
        p = plan("Сколько SKU?")                                                            # 25
        self.assertEqual((p.kind, p.kwargs["count_dims"]), ("totals", ["product"]))


class ValueInTwoColumnsTest(unittest.TestCase):
    """Город есть и в колонке «город», и в названиях точек: «в Алматы» — фильтр по городу, без AND по точкам.

    Раньше «Выручка в Алматы» считалась как город = Алматы AND точка IN (точки со словом «Алматы»):
    продажи города через «Онлайн-магазин» или центральный склад выпадали (кейсы 44, 45, 54, 106).
    """
    def plan(self, q, prev=None):
        return route(q, C1_ROLES, STORE_VALUES, C1_START, C1_END, prev_question=prev)

    def test_city_word_filters_only_city(self):
        p = self.plan("Выручка в Алматы")                                                   # 45
        self.assertEqual(p.kwargs["filters"], {"город": ["Алматы"]})
        p = self.plan("Продажи обуви в Астане")                                             # 44
        self.assertEqual(p.kwargs["filters"], {"группа_товаров": ["Обувь"], "город": ["Астана"]})

    def test_enumeration_is_one_dimension(self):
        p = self.plan("Сравни продажи Алматы и Астаны")                                     # 54
        self.assertEqual(p.kind, "breakdown")
        self.assertEqual(p.kwargs["dims"], ["город"])
        self.assertEqual(p.kwargs["filters"], {"город": ["Алматы", "Астана"]})  # только эти два города

    def test_follow_up_city(self):
        p = self.plan("а в Астане?", prev="Топ-5 товаров в Алматы")                        # 106
        self.assertEqual((p.kind, p.kwargs["dims"], p.kwargs["limit"]), ("breakdown", ["product"], 5))
        self.assertEqual(p.kwargs["filters"], {"город": ["Астана"]})

    def test_store_named_by_its_own_words_stays(self):
        # «Мега Алматы» названа больше чем городом: точка остаётся фильтром
        p = self.plan("Выручка Мега Алматы")
        self.assertEqual(p.kwargs["filters"].get("торговая_точка"), ["ТРЦ Мега Алматы"])


if __name__ == "__main__":
    unittest.main()
