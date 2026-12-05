"""Контекст модели: прогрев с рабочими параметрами, примеры из истории, подсказка о смысле колонок."""
import asyncio
import json
import unittest
from unittest import mock

import duckdb
import httpx

from app.services import llm
from app.shared.prompts.templates import get_sql_prompt, get_system_prompt


class WarmupOptionsTest(unittest.TestCase):
    """Ollama перезагружает модель при смене num_ctx (3–4 с) и сбрасывает кеш промпта: прогрев с 4096
    при рабочих вызовах с 8192 не прогревал ничего."""

    def capture(self, call):
        sent = []

        def handler(req):
            sent.append(json.loads(req.content))
            return httpx.Response(200, json={"response": "ok", "done": True})

        async def go():
            client = llm.OllamaClient()
            with mock.patch.object(client, "_get_client", return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler))):
                await call(client)
        asyncio.run(go())
        return sent[0]

    def test_warmup_uses_working_context(self):
        warm = self.capture(lambda c: c.warmup())
        work = self.capture(lambda c: c.generate("q"))
        self.assertEqual(warm["options"]["num_ctx"], work["options"]["num_ctx"])
        self.assertEqual(warm["keep_alive"], work["keep_alive"])


def _history_conn():
    conn = duckdb.connect()
    conn.execute("CREATE TABLE chat_sessions (id VARCHAR, dataset_id VARCHAR)")
    conn.execute("CREATE TABLE chat_messages (id VARCHAR, session_id VARCHAR, role VARCHAR, content TEXT, "
                 "data_summary TEXT, sql_query VARCHAR, intent VARCHAR, feedback VARCHAR, created_at TIMESTAMP)")
    conn.execute("INSERT INTO chat_sessions VALUES ('s1', 'd1')")
    return conn


class FewShotHistoryTest(unittest.TestCase):
    """Пример из истории подписывался началом ответа ассистента («Вопрос: Выручка за октябрь составила…»)."""

    def test_example_carries_the_question(self):
        conn = _history_conn()
        summary = json.dumps({"question": "Сколько заказов с доставкой?", "sql": "SELECT 1"}, ensure_ascii=False)
        conn.execute("INSERT INTO chat_messages VALUES ('m1', 's1', 'assistant', 'Заказов с доставкой — 42.', ?, "
                     "'SELECT COUNT(*) FROM t WHERE доставка', 'sql', 'positive', now())", [summary])
        ex = llm._get_few_shot_examples(conn, "d1", "sql")
        self.assertEqual(ex[0]["question"], "Сколько заказов с доставкой?")
        prompt = get_sql_prompt("t", "доставка", "Сколько заказов без доставки?", ex)
        self.assertIn("Вопрос: Сколько заказов с доставкой?", prompt)
        self.assertNotIn("Заказов с доставкой — 42", prompt)

    def test_example_without_question_is_skipped(self):
        prompt = get_sql_prompt("t", "x", "Вопрос?", [{"answer": "Выручка составила 5 млн.", "sql": "SELECT 1"}])
        self.assertNotIn("Выручка составила", prompt)
        self.assertNotIn("SELECT 1", prompt)


class ColumnMeaningHintTest(unittest.TestCase):
    """Русским колонкам подсказка дописывала английские имена («бренд = brand», «количество = count») —
    приглашение написать в SQL несуществующую колонку."""

    def test_russian_columns_get_no_english_names(self):
        cols = ["дата", "наименование", "артикул", "город", "количество", "цена", "себестоимость", "бренд"]
        head = get_system_prompt("t", "схема", cols).split("Правила:")[0]  # схема, подсказки, определения
        for en in ("date", "name", "article", "city", "count", "price", "cost", "brand"):
            self.assertNotRegex(head, rf"(?<![a-z_]){en}(?![a-z_])", en)

    def test_english_columns_keep_russian_meaning(self):
        prompt = get_system_prompt("t", "схема", ["revenue", "qty", "brand"])
        self.assertIn("revenue = выручка", prompt)
        self.assertIn("qty = количество", prompt)
        self.assertNotIn("(quantity)", prompt)


if __name__ == "__main__":
    unittest.main()
