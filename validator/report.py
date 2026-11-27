"""Формирование отчёта (Markdown, на русском)."""
from .criteria import REQ_CRITERIA, SET_CRITERIA, SEVERITY_RU, TYPE_RU

SEV_ICON = {"critical": "🔴", "major": "🟠", "minor": "🟡"}
READINESS_RU = {
    "not_ready": "❌ НЕЛЬЗЯ начинать разработку и тестирование: есть критичные дефекты.",
    "conditional": "⚠️ Начинать можно только с оговорками: критичных дефектов нет, но есть существенные.",
    "incomplete": "⚠️ ПРОВЕРКА НЕПОЛНАЯ: часть требований модель не проверила, вывод о готовности сделать нельзя. Перезапустите прогон.",
    "ready": "✅ Можно начинать разработку и тестирование: существенных дефектов не найдено.",
}
CHECK_RU = {"covered": "✅ выполнено", "partial": "⚠️ частично", "not_covered": "❌ не выполнено", "not_required": "➖ не требуется"}
QUOTE_FLAG = {"exact": "", "fuzzy": " _(цитата найдена с небольшими отличиями)_", "missing": " ⚠️ _(цитата не найдена в документе - проверьте вручную)_"}


def _c(text):  # безопасно для ячейки таблицы
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _crit_name(key):
    if key in REQ_CRITERIA:
        return REQ_CRITERIA[key][0]
    if key in SET_CRITERIA:
        return SET_CRITERIA[key][0]
    return key


def _where(line):
    return f" (строка {line})" if line else ""


def _issue_md(it, idx=None):
    head = f"{SEV_ICON[it['severity']]} **{_crit_name(it['criterion'])}** · {SEVERITY_RU[it['severity']]}"
    if it.get("id"):
        head = f"`{it['id']}` " + head
    if it.get("related_req_ids"):
        head += " · требования: " + ", ".join(it["related_req_ids"])
    out = [f"- {head}"]
    if it["quote"]:
        out.append(f"  - Место{_where(it['line'])}: «{it['quote']}»{QUOTE_FLAG[it['quote_status']]}")
    out.append(f"  - Проблема: {it['problem']}")
    if it["recommendation"]:
        out.append(f"  - Рекомендация: {it['recommendation']}")
    return "\n".join(out)


def render(result) -> str:
    m, s = result["meta"], result["summary"]
    reqs, reviews = result["requirements"], result["req_reviews"]
    sf = result["set_findings"]
    L = []

    L.append(f"# Отчёт о проверке качества требований\n\n_Документ: {m['document_title']}_\n")

    # 1. Паспорт
    q = s["quotes"]
    q_total = sum(q.values())
    ver = m["agent_version"] + (f" (коммит {m['commit']})" if m["commit"] else "")
    L.append("## 1. Паспорт прогона\n")
    L.append("| Поле | Значение |\n|---|---|")
    L += [
        f"| Документ | {_c(m['document'])} («{_c(m['document_title'])}») |",
        f"| Дата и время прогона | {m['date']} |",
        f"| Модель | {_c(m['model'])} |",
        f"| Версия агента | {_c(ver)} |",
        f"| Объём документа | {m['lines']} непустых строк |",
        f"| Запросов к модели / время | {m.get('llm_calls', '-')} / {m.get('seconds', '-')} с |",
        f"| Проверка цитат | дословно найдено {q['exact']} из {q_total}, с отличиями {q['fuzzy']}, не найдено {q['missing']} |",
        f"| Контроль качества | удалено повторов: {s.get('duplicates_removed', 0)}; замечаний без подтверждённой цитаты (не входят в статистику): {s.get('unconfirmed_total', 0)}; снято критиком: {len((result.get('critic') or {}).get('dropped', []))}, понижено: {len((result.get('critic') or {}).get('downgraded', []))}, снято вопросов: {len((result.get('critic') or {}).get('questions_dropped', []))} |",
        "| Критерии | ISO/IEC/IEEE 29148:2018 (п. 5.2.5, 5.2.6), IEEE Std 830-1998 (п. 4.3) |",
    ]
    L.append("")

    # 2. Нарезка
    L.append("## 2. Как агент нарезал требования\n")
    L.append("Идентификатор `R-xx` присвоен агентом. Если в документе у требования нет номера, это отмечено.\n")
    L.append("| ID в отчёте | ID в документе | Раздел | Тип | Краткая формулировка | Строка |\n|---|---|---|---|---|---|")
    for r in reqs:
        did = r["doc_id"] if r["doc_id"] else "- (номера нет, присвоен агентом)"
        L.append(f"| {r['id']} | {_c(did)} | {_c(r['section'])} | {TYPE_RU[r['type']]} | {_c(r['summary'])} | {r['line'] or '-'} |")
    L.append("")
    if result["empty_sections"]:
        L.append("**Разделы-заглушки (требований в них нет, но они обязательны для готового документа):**\n")
        for e in result["empty_sections"]:
            L.append(f"- {e['section']}{_where(e['line'])}: «{e['quote']}»")
        L.append("")

    # 3. Проверка каждого требования
    L.append("## 3. Проверка каждого требования\n")
    L.append("| Требование | Результат | critical | major | minor |\n|---|---|---|---|---|")
    for r in reqs:
        iss = reviews[r["id"]]["issues"]
        cnt = {k: sum(1 for i in iss if i["severity"] == k) for k in ("critical", "major", "minor")}
        res = "не проверено" if not reviews[r["id"]]["reviewed"] else ("✅ без замечаний" if not iss else "❌ есть замечания")
        L.append(f"| {r['id']} ({_c(r['doc_id'] or 'без номера')}) | {res} | {cnt['critical']} | {cnt['major']} | {cnt['minor']} |")
    L.append("")
    for r in reqs:
        rv = reviews[r["id"]]
        did = f" · {r['doc_id']}" if r["doc_id"] else ""
        L.append(f"### {r['id']}{did} · {TYPE_RU[r['type']]}\n")
        L.append(f"> {r['quote']}\n")
        L.append(f"Раздел: {r['section'] or '-'}{_where(r['line'])}{QUOTE_FLAG[r['quote_status']]}\n")
        if not rv["reviewed"]:
            L.append("⚠️ Агент не вернул проверку этого требования. Перезапустите прогон.\n")
            continue
        failed = {i["criterion"] for i in rv["issues"]}
        ok = [REQ_CRITERIA[k][0] for k in REQ_CRITERIA if k not in failed]
        bad = [REQ_CRITERIA[k][0] for k in REQ_CRITERIA if k in failed]
        if bad:
            L.append(f"**Нарушены:** {', '.join(bad)}. **Пройдены:** {', '.join(ok) or '-'}.\n")
        else:
            L.append(f"**Пройдены все критерии:** {', '.join(ok)}.\n")
        for it in rv["issues"]:
            L.append(_issue_md(it))
        L.append("")

    # 4. Набор целиком
    L.append("## 4. Проверка набора требований целиком\n")
    L.append("### 4.1. Свойства набора (полнота, непротиворечивость, трассируемость и др.)\n")
    L += [_issue_md(i) for i in sf["set"]["issues"]] or ["Замечаний нет."]
    L.append("\n### 4.2. Отсутствующие требования\n")
    if sf["set"]["missing"]:
        for mi in sf["set"]["missing"]:
            L.append(f"- {SEV_ICON[mi['severity']]} **{mi['topic']}**: {mi['why_needed']}")
    else:
        L.append("Пропусков не найдено.")
    L.append("\n### 4.3. Интеграции и API\n")
    L += [_issue_md(i) for i in sf["interface"]["issues"]] or ["Замечаний нет."]
    L.append("\n### 4.4. Отраслевые риски финтеха\n")
    L += [_issue_md(i) for i in sf["fintech"]["issues"]] or ["Замечаний нет."]
    cr = result.get("critic") or {}
    if cr.get("dropped") or cr.get("downgraded") or cr.get("questions_dropped"):
        L.append("\n### 4.5. Перепроверка агентом-критиком\n")
        L.append("Финальный агент-критик в двух независимых проходах сверил critical- и major-замечания и вопросы с текстом документа; изменение применялось только при согласии обоих проходов. "
                 "Снятые замечания в статистику не входят и приведены здесь для прозрачности.\n")
        for d in cr.get("dropped", []):
            dup = f" (повтор {d['duplicate_of']})" if d.get("duplicate_of") else ""
            L.append(f"- ✂️ Снято `{d['id']}`{dup}: {_c(d['problem'])} — _причина: {_c(d['reason'])}_")
        for d in cr.get("downgraded", []):
            L.append(f"- ↘️ `{d['id']}`: {SEVERITY_RU.get(d['from'], d['from'])} → {SEVERITY_RU.get(d['to'], d['to'])} — _{_c(d['reason'])}_")
        for d in cr.get("questions_dropped", []):
            L.append(f"- ❔ Снят вопрос «{_c(d['question'])}» — _{_c(d['reason'])}_")
    if sf["set"]["checklist"]:
        L.append("\n### 4.6. Чек-лист ревью из документа (оценка по фактическому содержимому)\n")
        L.append("| Пункт чек-листа | Оценка агента | Комментарий |\n|---|---|---|")
        for c in sf["set"]["checklist"]:
            L.append(f"| {_c(c['item'])} | {CHECK_RU[c['status']]} | {_c(c['comment'])} |")
    L.append("")

    # 5. Вопросы
    L.append("## 5. Уточняющие вопросы к автору документа\n")
    if result["questions"]:
        for n, qn in enumerate(result["questions"], 1):
            pr = {"high": "🔴 высокий", "medium": "🟠 средний", "low": "🟡 низкий"}[qn["priority"]]
            L.append(f"**{n}. {qn['question']}**  \nКому: {qn['addressed_to']} · приоритет: {pr}"
                     + (f" · закрывает: {', '.join(qn['related'])}" if qn["related"] else ""))
            if qn["why"]:
                L.append(f"\nЧто блокируется без ответа: {qn['why']}")
            if qn["options"]:
                L.append("\nВарианты ответа: " + "; ".join(qn["options"]))
            L.append("")
    else:
        L.append("Вопросов не сформировано.\n")

    # 6. Сводка
    c = s["counts"]
    L.append("## 6. Сводка\n")
    L.append("| Показатель | Значение |\n|---|---|")
    L += [
        f"| Выделено требований | {s['requirements_total']} |",
        f"| Требований с замечаниями | {s['requirements_with_issues']} |",
        f"| Всего нарушений | {s['violations_total']} (🔴 {c['critical']} · 🟠 {c['major']} · 🟡 {c['minor']}) |",
    ]
    L.append("")
    if s["by_criterion"]:
        L.append("**Нарушения по критериям:** " + ", ".join(
            f"{_crit_name(k)} - {v}" for k, v in sorted(s["by_criterion"].items(), key=lambda x: -x[1])) + "\n")
    crit_list = []
    for r in reqs:
        for it in reviews[r["id"]]["issues"]:
            if it["severity"] == "critical" and it["quote_status"] != "missing":
                crit_list.append((f"{r['id']}" + (f" ({r['doc_id']})" if r["doc_id"] else ""), it))
    for key in ("set", "interface", "fintech"):
        for it in sf[key]["issues"]:
            if it["severity"] == "critical" and it["quote_status"] != "missing":
                crit_list.append((it["id"], it))
    L.append("**Критичные дефекты** (непроверяемые, противоречивые, неполные формулировки и риски):\n")
    if crit_list:
        for ref, it in crit_list:
            L.append(f"- `{ref}` · {_crit_name(it['criterion'])}{_where(it['line'])}: {it['problem']}")
    else:
        L.append("Критичных дефектов не найдено.")
    if s["not_reviewed"]:
        L.append(f"\n⚠️ Не вернулась проверка для: {', '.join(s['not_reviewed'])}.")
    L.append("")

    # 7. Итог
    L.append("## 7. Итог\n")
    L.append(READINESS_RU[s["readiness"]] + "\n")
    if result["verdict"]["rationale"]:
        L.append(result["verdict"]["rationale"] + "\n")
    if result["verdict"]["top_fixes"]:
        L.append("**Что исправить в первую очередь:**\n")
        for n, f in enumerate(result["verdict"]["top_fixes"], 1):
            refs = f" ({', '.join(f['refs'])})" if f["refs"] else ""
            L.append(f"{n}. {f['action']}{refs}")
    L.append("\n---\n_Отчёт сформирован автоматически агентом FinCore Requirements Validator. Решение о готовности принимается кодом по правилу: есть подтверждённые critical - нельзя; не все требования проверены - проверка неполная; есть major - с оговорками. Замечания без найденной в документе цитаты в статистику не входят._\n")
    return "\n".join(L)
