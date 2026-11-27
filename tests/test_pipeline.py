"""Тест конвейера без обращения к реальной модели (FakeLLM)."""
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main as cli  # noqa: E402
from validator import pipeline, report  # noqa: E402
from validator.config import Config  # noqa: E402
from validator.document import load_document  # noqa: E402
from validator.llm import BaseLLM, parse_json  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "sample_requirements.md"


class FakeLLM(BaseLLM):
    name = "fake:test"

    def generate_json(self, agent, system, user):
        self.calls += 1
        if agent == "extractor":
            return {"document_title": "Уведомление о расходах по карте", "requirements": [
                {"doc_id": "Ф-3", "section": "Функциональные требования", "type": "functional",
                 "quote": "На карту приходится максимум один такой push за календарный месяц.", "summary": "Один push в месяц"},
                {"doc_id": "Ф-4", "section": "Функциональные требования", "type": "functional",
                 "quote": "следующее достижение вызывает push независимо от истории предыдущей настройки", "summary": "Push после смены порога"},
                {"doc_id": None, "section": "Нефункциональные требования", "type": "non_functional",
                 "quote": "Сервис передаёт push на отправку в течение минуты", "summary": "SLA минута"},
            ], "empty_sections": [{"section": "Тестирование требований", "quote": "заполняются тестировщиками"}]}
        if agent == "req_reviewer":
            ids = re.findall(r'"id": "(R-\d+)"', user)
            return {"reviews": [{"req_id": i, "issues": (
                [{"criterion": "unambiguous", "severity": "critical", "quote": "независимо от истории предыдущей настройки",
                  "problem": "Противоречит Ф-3", "recommendation": "Уточнить"}] if i == "R-02" else
                [{"criterion": "verifiable", "severity": "major", "quote": "ЭТОЙ ЦИТАТЫ НЕТ В ДОКУМЕНТЕ ВООБЩЕ",
                  "problem": "Нет метрики", "recommendation": "Добавить p95"}] if i == "R-03" else [])} for i in ids]}
        if agent == "set_reviewer":
            return {"issues": [{"criterion": "consistent", "severity": "critical", "related_req_ids": ["R-01", "R-02"],
                                "quote": "максимум один такой push за календарный месяц", "problem": "Конфликт Ф-3 и Ф-4", "recommendation": "Привести к одному правилу"}],
                    "missing_requirements": [{"topic": "Откат решения", "why_needed": "Нет схемы отката", "severity": "major"}],
                    "checklist_review": [{"item": "Требование может быть протестировано", "status": "partial", "comment": "см. R-03"}]}
        if agent in ("interface_reviewer", "fintech_reviewer"):
            return {"issues": [{"criterion": "correct", "severity": "major", "quote": "REST type | GET",
                                "problem": "GET меняет состояние", "recommendation": "Использовать PUT"}]}
        if agent == "contradiction_hunter":
            return {"issues": [
                # повтор уже найденного набором - должен быть отброшен
                {"criterion": "consistent", "severity": "critical", "related_req_ids": ["R-02", "R-01"],
                 "quote": "максимум один такой push за календарный месяц",
                 "quote2": "следующее достижение вызывает push", "problem": "Повтор", "recommendation": "-"},
                # настоящее противоречие с двумя реальными цитатами - принимается
                {"criterion": "consistent", "severity": "critical", "related_req_ids": ["R-03", "R-99"],
                 "quote": "Сервис передаёт push на отправку в течение минуты",
                 "quote2": "следующее достижение вызывает push независимо от истории предыдущей настройки",
                 "problem": "Сценарий: ...", "recommendation": "Вариант 1 / Вариант 2"},
                # второй цитаты нет в документе - отбрасывается
                {"criterion": "consistent", "severity": "critical", "quote": "Сервис передаёт push",
                 "quote2": "выдуманная фраза которой нет", "problem": "Ложное", "recommendation": "-"}]}
        if agent == "critic":
            # снимаем выдуманное замечание I-01 и понижаем R-02#1
            return {"verdicts": [{"id": "I-01", "action": "drop", "reason": "ответ есть в документе"},
                                 {"id": "R-02#1", "action": "downgrade", "new_severity": "major", "reason": "завышено"}]}
        if agent == "clarifier":
            return {"questions": [{"question": "Один push в месяц или после смены порога?", "addressed_to": "Product owner",
                                   "priority": "high", "why": "Блокирует Ф-3/Ф-4", "options": ["один", "после смены"], "related": ["S-01"]}]}
        if agent == "verdict":
            return {"rationale": "Есть противоречие.", "top_fixes": [{"action": "Согласовать Ф-3 и Ф-4", "refs": ["R-02"]}]}
        raise AssertionError(agent)


class PipelineTest(unittest.TestCase):
    def test_document_numbering_and_quotes(self):
        doc = load_document(str(FIXTURE))
        self.assertTrue(doc.numbered.startswith("[L1] "))
        self.assertEqual(doc.verify_quote("максимум один такой PUSH за календарный месяц"), "exact")
        self.assertEqual(doc.verify_quote("совсем другая выдуманная цитата про блокчейн"), "missing")
        self.assertIsNotNone(doc.locate("следующее достижение вызывает push"))

    def test_parse_json_with_fences(self):
        self.assertEqual(parse_json('```json\n{"a": 1}\n```'), {"a": 1})

    def test_full_run_and_report(self):
        doc = load_document(str(FIXTURE))
        result = pipeline.run(doc, FakeLLM(), Config(batch_size=2), log=lambda *_: None)
        s = result["summary"]
        self.assertEqual(s["requirements_total"], 3)
        self.assertEqual(s["readiness"], "not_ready")
        self.assertEqual(s["quotes"]["missing"], 1)  # выдуманная цитата поймана
        md = report.render(result)
        for heading in ("## 1. Паспорт прогона", "## 2. Как агент нарезал", "## 3. Проверка каждого",
                        "## 4. Проверка набора", "## 6. Сводка", "## 7. Итог"):
            self.assertIn(heading, md)
        self.assertIn("цитата не найдена в документе", md)
        self.assertIn("присвоен агентом", md)
        # агент-критик: снятое замечание ушло из статистики и показано в разделе 4.5
        self.assertEqual([d["id"] for d in result["critic"]["dropped"]], ["I-01"])
        self.assertEqual(result["set_findings"]["interface"]["issues"], [])
        self.assertIn("Перепроверка агентом-критиком", md)
        self.assertEqual(result["req_reviews"]["R-02"]["issues"][0]["severity"], "major")
        # охотник: принят только подтверждённый двумя цитатами и не повторяющий набор
        hunted = [i for i in result["set_findings"]["set"]["issues"] if i.get("evidence") == "two_quotes"]
        self.assertEqual(len(hunted), 1)
        self.assertEqual(hunted[0]["related_req_ids"], ["R-03"])

    def test_cli_with_fake(self):
        import main as m
        orig = m.make_llm
        m.make_llm = lambda cfg: FakeLLM()
        try:
            with tempfile.TemporaryDirectory() as d:
                out = Path(d) / "r.md"
                self.assertEqual(m.main([str(FIXTURE), str(out)]), 0)
                self.assertTrue(out.exists() and out.with_suffix(".json").exists())
        finally:
            m.make_llm = orig


if __name__ == "__main__":
    unittest.main()


class SkippingLLM(BaseLLM):
    """Модель, которая в пакете «забывает» последнее требование и путает формат id."""
    name = "fake:skipping"

    def generate_json(self, agent, system, user):
        self.calls += 1
        ids = re.findall(r'"id": "(R-\d+)"', user)
        if len(ids) > 1:
            return {"reviews": [{"req_id": "R-" + str(int(i[2:])), "issues": []} for i in ids[:-1]]}
        return {"issues": []}  # одиночный ответ без обёртки "reviews"


class RetryMissedTest(unittest.TestCase):
    def test_missed_requirements_are_rechecked_one_by_one(self):
        from validator import agents
        doc = load_document(str(FIXTURE))
        reqs = [{"id": f"R-0{i}", "doc_id": None, "type": "functional", "quote": "q"} for i in range(1, 5)]
        reviews = agents.review_requirements(SkippingLLM(), doc, reqs, 4, log=lambda *a: None)
        self.assertTrue(all(rv["reviewed"] for rv in reviews.values()), reviews)

    def test_think_block_is_stripped(self):
        self.assertEqual(parse_json('<think>hmm {"a":0}</think>\n{"a": 1}'), {"a": 1})


class QualityTest(unittest.TestCase):
    def _issue(self, line, problem, status="exact", sev="critical"):
        return {"line": line, "quote": "q" + line, "problem": problem, "quote_status": status,
                "severity": sev, "criterion": "feasible", "related_req_ids": []}

    def test_looping_duplicates_removed(self):
        from validator import quality
        a = self._issue("L120", "В спецификации API не указано, какие именно сообщения ошибок допустимы.")
        b = self._issue("L107", "Не указано, какие форматы идентификатора карты допустимы.")
        issues = [a, b, dict(a), dict(b), dict(a)]  # модель повторила цикл
        out, removed = quality.dedupe_issues(issues)
        self.assertEqual((len(out), removed), (2, 3))

    def test_bogus_related_ids_dropped(self):
        from validator import quality
        self.assertEqual(quality.filter_related(["R-01", "R-55", "L48", "S-02"], {"R-01"}), ["R-01", "S-02"])

    def test_unconfirmed_not_counted_and_incomplete_readiness(self):
        res = {"requirements": [{"id": "R-01"}, {"id": "R-02"}],
               "req_reviews": {"R-01": {"reviewed": True, "issues": [self._issue("L1", "x", status="missing")]},
                               "R-02": {"reviewed": False, "issues": []}},
               "set_findings": {k: {"issues": [], "missing": []} for k in ("set", "interface", "fintech")}}
        s = pipeline.build_summary(res)
        self.assertEqual(s["counts"]["critical"], 0)
        self.assertEqual(s["unconfirmed_total"], 1)
        self.assertEqual(s["readiness"], "incomplete")


class RobustnessTest(unittest.TestCase):
    def test_model_text_has_no_double_quotes_but_quotes_verify(self):
        import tempfile as tf
        with tf.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write('**404**\n{"message":"Карта не найдена"}\n')
        doc = load_document(f.name)
        self.assertNotIn('"', doc.numbered)
        self.assertEqual(doc.verify_quote("{'message':'Карта не найдена'}"), "exact")

    def test_truncated_issue_downgraded(self):
        from validator import agents
        doc = load_document(str(FIXTURE))
        it = agents._clean_issue(doc, {"severity": "critical", "criterion": "complete", "quote": "x",
                                       "problem": "В примере указано: `{", "recommendation": ""},
                                 ("complete",), "complete", "requirement")
        self.assertEqual(it["severity"], "major")
        self.assertIn("оборван", it["problem"])


class PdfTest(unittest.TestCase):
    def test_pdf_is_read_and_quotes_verify(self):
        doc = load_document(str(Path(__file__).parent / "fixtures" / "sample_requirements.pdf"))
        self.assertGreater(len(doc.lines), 5)
        self.assertEqual(doc.verify_quote("Сервис передаёт push на отправку в течение минуты"), "exact")


class SalvageTest(unittest.TestCase):
    def test_looping_clarifier_output_is_salvaged(self):
        broken = '{"questions": [' + ", ".join('{"question": "Q%d"}' % i for i in range(5)) + ', {"question": "Q5", "opt'
        data = parse_json(broken)
        self.assertEqual(len(data["questions"]), 5)


class CriticVotingTest(unittest.TestCase):
    def test_disagreeing_passes_change_nothing(self):
        from validator import agents

        class Flaky(BaseLLM):
            name = "fake:flaky"

            def generate_json(self, agent, system, user):
                self.calls += 1  # первый проход хочет снять, второй - оставить
                act = "drop" if self.calls == 1 else "keep"
                return {"verdicts": [{"id": "S-01", "action": act}, {"id": "Q1", "action": act}]}

        doc = load_document(str(FIXTURE))
        issue = {"id": "S-01", "severity": "critical", "criterion": "consistent", "line": "L1",
                 "quote": "q", "quote_status": "exact", "problem": "p", "related_req_ids": []}
        result = {"req_reviews": {}, "questions": [{"question": "?", "related": []}],
                  "set_findings": {"set": {"issues": [issue]}, "interface": {"issues": []}, "fintech": {"issues": []}}}
        cr = agents.critic_review(Flaky(), doc, result, log=lambda *a: None)
        self.assertEqual(cr["dropped"], [])
        self.assertEqual(len(result["set_findings"]["set"]["issues"]), 1)
        self.assertEqual(len(result["questions"]), 1)


class FallbackTest(unittest.TestCase):
    def test_backup_answers_only_when_primary_fails(self):
        from validator.llm import FallbackLLM, LLMError

        class Broken(BaseLLM):
            name = "ollama:broken"

            def generate_json(self, agent, system, user):
                if agent == "clarifier":
                    raise LLMError("битый JSON")
                return FakeLLM().generate_json(agent, system, user)

        class Backup(FakeLLM):
            name = "gemini:backup"

        llm = FallbackLLM(Broken(), Backup(), log=lambda *a: None)
        doc = load_document(str(FIXTURE))
        result = pipeline.run(doc, llm, Config(batch_size=2), log=lambda *_: None)
        self.assertEqual(llm.fallback_agents, ["clarifier"])
        self.assertIn("резерв: gemini:backup", result["meta"]["model"])
        self.assertTrue(result["questions"])


class ExtractorLoopTest(unittest.TestCase):
    def test_repeated_requirements_are_collapsed(self):
        from validator import agents

        class Looping(BaseLLM):
            name = "fake:loop"

            def generate_json(self, agent, system, user):
                one = [{"doc_id": "Ф-3", "quote": "максимум один такой push за календарный месяц"},
                       {"doc_id": None, "quote": "Сервис передаёт push на отправку в течение минуты"}]
                return {"requirements": one * 3, "_salvaged": True}  # модель повторила список трижды

        ex = agents.extract_requirements(Looping(), load_document(str(FIXTURE)))
        self.assertEqual(len(ex["requirements"]), 2)


class StrictQuoteTest(unittest.TestCase):
    def test_glued_table_row_is_not_a_requirement(self):
        import tempfile as tf
        from validator import agents
        with tf.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write("| `amount` | string | При успехе | Порог в тенге | `limit_kzt` |\n"
                    "| `message` | string | При ошибке | Описание ошибки | — |\n")
        doc = load_document(f.name)

        class Fab(BaseLLM):
            name = "fake"

            def generate_json(self, agent, system, user):
                return {"requirements": [
                    {"quote": "| `amount` | string | При успехе | Порог в тенге | `limit_kzt` |"},
                    {"quote": "| `message` | string | При успехе | Порог в тенге | `limit_kzt` |"}]}

        ex = agents.extract_requirements(Fab(), doc)
        self.assertEqual(len(ex["requirements"]), 1)
