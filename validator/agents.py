"""Агенты: каждый - отдельная роль со своим промптом и схемой ответа."""
import json
import re

from . import prompts, quality
from .criteria import REQ_CRITERIA, REQ_TYPES, SET_CRITERIA, SEVERITIES

_LINE_RE = re.compile(r"^L\d+$")


def _as_list(data, key):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        v = data.get(key)
        return v if isinstance(v, list) else []
    return []


def _strict_status(doc, quote):
    st = doc.verify_quote(quote)
    # строка таблицы, найденная лишь «похоже», - типичная склейка двух строк моделью: не подтверждаем
    if st == "fuzzy" and quote.lstrip().startswith("|") and not doc.verify_strict(quote):
        return "missing"
    return st


def _clean_issue(doc, it, allowed, default_crit, category_default):
    if not isinstance(it, dict):
        return None
    sev = it.get("severity") if it.get("severity") in SEVERITIES else "major"
    crit = it.get("criterion") if it.get("criterion") in allowed else default_crit
    quote = str(it.get("quote") or "").strip()
    line = doc.locate(quote)
    if not line and isinstance(it.get("line"), str) and _LINE_RE.match(it["line"].strip()):
        line = it["line"].strip()
    problem = _dedupe_sentences(str(it.get("problem") or "").strip())
    rec = str(it.get("recommendation") or "").strip()
    if problem and not rec and problem.rstrip().endswith(("{", "`{", ":")):
        # ответ модели оборвался посередине - не выдаём обрывок за critical
        problem = problem.rstrip("`{: ") + " … (ответ модели оборван)"
        if sev == "critical":
            sev = "major"
    related = it.get("related_req_ids") or []
    if not isinstance(related, list):
        related = [str(related)]
    return {
        "criterion": crit,
        "category": str(it.get("category") or category_default),
        "severity": sev,
        "related_req_ids": [str(x) for x in related],
        "quote": quote,
        "quote_status": _strict_status(doc, quote),
        "line": line,
        "problem": problem,
        "recommendation": rec,
    }


def _dedupe_sentences(text, limit=1500):
    """Модель иногда повторяет одни и те же предложения внутри одного замечания."""
    seen, out = set(), []
    for sent in re.split(r"(?<=[.!?])\s+", text):
        key = sent.strip().lower()
        if key and key in seen:
            continue
        seen.add(key)
        out.append(sent)
    res = " ".join(out)
    return res if len(res) <= limit else res[:limit].rsplit(" ", 1)[0] + " …"


# ---------- Агент 1: нарезка требований ----------
def extract_requirements(llm, doc):
    data = llm.generate_json(
        "extractor", prompts.EXTRACTOR,
        f"Документ «{doc.name}». Строки пронумерованы как [L<номер>].\n\n{doc.numbered}",
    )
    raw = _as_list(data, "requirements")
    reqs, seen = [], set()
    for r in raw:
        if not isinstance(r, dict) or not str(r.get("quote") or "").strip():
            continue
        # модель может «зациклиться» и выписать список повторно - одно место документа = одно требование
        key = " ".join(str(r["quote"]).lower().split())
        if key in seen:
            continue
        q = str(r["quote"])
        if not doc.verify_strict(q):
            st = doc.verify_quote(q)
            # не берём: цитаты нет в документе вовсе, либо это «похожая» строка таблицы
            # (склейка двух строк моделью, как выдуманный R-24 в v1.7). Обычный текст с мелкими
            # отличиями (пробелы, кавычки, перенос) оставляем - иначе теряются настоящие требования.
            if st == "missing" or q.lstrip().startswith("|"):
                continue
        seen.add(key)
        rid = f"R-{len(reqs) + 1:02d}"
        quote = str(r["quote"]).strip()
        doc_id = r.get("doc_id")
        doc_id = str(doc_id).strip() if doc_id not in (None, "", "null") else None
        reqs.append({
            "id": rid,
            "doc_id": doc_id,
            "own_id": doc_id is None,
            "section": str(r.get("section") or "").strip(),
            "type": r.get("type") if r.get("type") in REQ_TYPES else "other",
            "quote": quote,
            "quote_status": doc.verify_quote(quote),
            "line": doc.locate(quote) or (r.get("line") if isinstance(r.get("line"), str) else None),
            "summary": str(r.get("summary") or quote[:100]).strip(),
        })
    empty = []
    if isinstance(data, dict):
        for e in _as_list(data, "empty_sections"):
            if isinstance(e, dict):
                q = str(e.get("quote") or "")
                empty.append({"section": str(e.get("section") or ""), "quote": q, "line": doc.locate(q) or e.get("line")})
    title = data.get("document_title") if isinstance(data, dict) else None
    if not title or title == doc.name:
        title = next((ln.lstrip("# ").strip() for ln in doc.lines if ln.startswith("# ")), None)
    return {"title": title or doc.name, "requirements": reqs, "empty_sections": empty}


def _reqs_json(reqs):
    return "\n".join(
        json.dumps({"id": r["id"], "doc_id": r["doc_id"], "type": r["type"], "quote": r["quote"]}, ensure_ascii=False)
        for r in reqs
    )


# ---------- Агент 2: проверка каждого требования ----------
def _match_req_id(raw_id, batch):
    """Сопоставляет id из ответа модели с требованием пакета.

    Небольшие локальные модели пишут «R-1», «r01», «Ф-2» вместо «R-01» -
    такие ответы не должны теряться."""
    s = str(raw_id or "").strip()
    if not s:
        return None
    for r in batch:
        if s == r["id"]:
            return r["id"]
    m = re.search(r"(\d+)", s)
    if s.upper().startswith("R") and m:
        cand = f"R-{int(m.group(1)):02d}"
        if any(r["id"] == cand for r in batch):
            return cand
    for r in batch:
        if r["doc_id"] and s.replace(" ", "").lower() == r["doc_id"].replace(" ", "").lower():
            return r["id"]
    return None


def _review_batch(llm, doc, batch, reviews):
    user = (
        f"ПОЛНЫЙ ДОКУМЕНТ (для контекста):\n{doc.numbered}\n\n"
        f"ПАКЕТ ТРЕБОВАНИЙ ДЛЯ ПРОВЕРКИ (по одному JSON на строку). "
        f"В ответе ОБЯЗАТЕЛЬНО {len(batch)} элемент(ов) в \"reviews\" - по одному на каждый id: "
        f"{', '.join(r['id'] for r in batch)}. Если нарушений нет - \"issues\": [].\n{_reqs_json(batch)}"
    )
    data = llm.generate_json("req_reviewer", prompts.REQ_REVIEWER, user)
    raw = _as_list(data, "reviews")
    # Ответ на одно требование модель иногда отдаёт без обёртки "reviews"
    if not raw and len(batch) == 1 and isinstance(data, dict) and "issues" in data:
        raw = [{"req_id": batch[0]["id"], "issues": data["issues"]}]
    for rv in raw:
        if not isinstance(rv, dict):
            continue
        rid = _match_req_id(rv.get("req_id") or rv.get("id"), batch)
        if not rid and len(batch) == 1:
            rid = batch[0]["id"]
        if not rid:
            continue
        issues = [_clean_issue(doc, it, REQ_CRITERIA, "correct", "requirement") for it in _as_list(rv, "issues")]
        reviews[rid] = {"issues": [x for x in issues if x and x["problem"]], "reviewed": True}


def review_requirements(llm, doc, reqs, batch_size, log=print):
    reviews = {r["id"]: {"issues": [], "reviewed": False} for r in reqs}
    batch_size = max(1, batch_size)
    total = (len(reqs) + batch_size - 1) // batch_size
    for i in range(0, len(reqs), batch_size):
        batch = reqs[i:i + batch_size]
        log(f"    пакет {i // batch_size + 1}/{total}: {batch[0]['id']}..{batch[-1]['id']}")
        try:
            _review_batch(llm, doc, batch, reviews)
        except Exception as e:  # пакет упал целиком - его требования перепроверим по одному ниже
            log(f"    ! пакет не обработан: {str(e)[:120]}")

    # Второй проход: всё, что модель пропустила, проверяем строго по одному требованию
    missed = [r for r in reqs if not reviews[r["id"]]["reviewed"]]
    if missed:
        log(f"    повторная проверка по одному: {', '.join(r['id'] for r in missed)}")
        for r in missed:
            try:
                _review_batch(llm, doc, [r], reviews)
            except Exception as e:
                log(f"    ! {r['id']} не проверено: {str(e)[:120]}")
    return reviews


# ---------- Агенты 3-5: набор, интерфейсы, отраслевые риски ----------
def _set_level(llm, doc, reqs, agent, system, allowed, default_crit, category_default, prefix, kept=None):
    user = (
        f"ПОЛНЫЙ ДОКУМЕНТ:\n{doc.numbered}\n\n"
        f"ВЫДЕЛЕННЫЕ ТРЕБОВАНИЯ (id в отчёте, по одному JSON на строку):\n{_reqs_json(reqs)}"
    )
    data = llm.generate_json(agent, system, user)
    valid = {r["id"] for r in reqs}
    cleaned = []
    for it in _as_list(data, "issues"):
        c = _clean_issue(doc, it, allowed, default_crit, category_default)
        if c and c["problem"]:
            c["related_req_ids"] = quality.filter_related(c["related_req_ids"], valid)
            cleaned.append(c)
    # модель может зациклиться и повторить одно замечание много раз - убираем повторы,
    # в том числе повторы замечаний, уже найденных предыдущими агентами набора
    issues, removed = quality.dedupe_issues(cleaned, kept)
    for n, c in enumerate(issues, 1):
        c["id"] = f"{prefix}-{n:02d}"
    out = {"issues": issues, "missing": [], "checklist": [], "duplicates_removed": removed}
    if isinstance(data, dict):
        for m in _as_list(data, "missing_requirements"):
            if isinstance(m, dict) and m.get("topic"):
                out["missing"].append({
                    "topic": str(m["topic"]),
                    "why_needed": str(m.get("why_needed") or ""),
                    "severity": m.get("severity") if m.get("severity") in SEVERITIES else "major",
                })
        for c in _as_list(data, "checklist_review"):
            if isinstance(c, dict) and c.get("item"):
                st = c.get("status") if c.get("status") in ("covered", "partial", "not_covered", "not_required") else "partial"
                out["checklist"].append({"item": str(c["item"]), "status": st, "comment": str(c.get("comment") or "")})
    out["missing"], r1 = quality.dedupe_by_text(out["missing"], "why_needed")
    out["missing"], r2 = quality.dedupe_by_text(out["missing"], "topic", threshold=0.9)
    out["duplicates_removed"] += r1 + r2
    return out


def review_set(llm, doc, reqs):
    return _set_level(llm, doc, reqs, "set_reviewer", prompts.SET_REVIEWER, SET_CRITERIA, "consistent", "set", "S")


def hunt_contradictions(llm, doc, reqs, kept):
    """Узкий агент: только противоречия, каждое с ДВУМЯ цитатами; обе проверяются кодом."""
    user = (f"ПОЛНЫЙ ДОКУМЕНТ:\n{doc.numbered}\n\n"
            f"ВЫДЕЛЕННЫЕ ТРЕБОВАНИЯ (id в отчёте):\n{_reqs_json(reqs)}")
    data = llm.generate_json("contradiction_hunter", prompts.CONTRADICTION_HUNTER, user)
    valid = {r["id"] for r in reqs}
    found = []
    for it in _as_list(data, "issues"):
        if not isinstance(it, dict):
            continue
        q2 = str(it.get("quote2") or "").strip()
        c = _clean_issue(doc, it, ("consistent",), "consistent", "set")
        if not c or not c["problem"] or not q2:
            continue
        st2 = doc.verify_quote(q2)
        if c["quote_status"] == "missing" or st2 == "missing" or quality.norm_eq(c["quote"], q2):
            continue  # противоречие без двух реальных разных мест - не принимаем
        if c["severity"] == "minor":
            c["severity"] = "major"
        line2 = doc.locate(q2)
        c["problem"] = (f"{c['problem']} Второе место{(' (строка ' + line2 + ')') if line2 else ''}: «{q2[:200]}».")
        c["related_req_ids"] = quality.filter_related(c["related_req_ids"], valid)
        c["evidence"] = "two_quotes"
        found.append(c)
    issues, removed = quality.dedupe_issues(found, kept)
    return issues, removed


def review_interfaces(llm, doc, reqs, kept=None):
    allowed = ("consistent", "complete", "unambiguous", "correct", "verifiable", "feasible")
    return _set_level(llm, doc, reqs, "interface_reviewer", prompts.INTERFACE_REVIEWER, allowed, "correct", "integration", "I", kept)


def review_fintech(llm, doc, reqs, kept=None):
    allowed = ("complete", "correct", "feasible", "consistent")
    return _set_level(llm, doc, reqs, "fintech_reviewer", prompts.FINTECH_REVIEWER, allowed, "complete", "money", "F", kept)


# ---------- Агент-критик: перепроверка найденных замечаний ----------
def _all_issue_refs(result):
    """Пары (id, issue) для всех подтверждённых замечаний: R-03#1, S-02, I-01, F-05..."""
    refs = []
    for rid, rv in result["req_reviews"].items():
        for n, it in enumerate(rv["issues"], 1):
            refs.append((f"{rid}#{n}", it))
    for key in ("set", "interface", "fintech"):
        for it in result["set_findings"][key]["issues"]:
            refs.append((it["id"], it))
    return [(i, it) for i, it in refs if quality.is_confirmed(it)]


def _critic_vote(llm, doc, payload_issues, payload_q):
    user = (f"ДОКУМЕНТ:\n{doc.numbered}\n\nЗАМЕЧАНИЯ ДЛЯ ПРОВЕРКИ (JSON):\n"
            + json.dumps(payload_issues, ensure_ascii=False)
            + "\n\nВОПРОСЫ АВТОРУ ДЛЯ ПРОВЕРКИ (JSON):\n" + json.dumps(payload_q, ensure_ascii=False))
    data = llm.generate_json("critic", prompts.CRITIC, user)
    out = {}
    for v in _as_list(data, "verdicts"):
        if isinstance(v, dict) and v.get("id"):
            out[str(v["id"]).strip()] = v
    return out


def critic_review(llm, doc, result, log=print, limit=40):
    """Финальный агент-критик: проверяет ВСЁ, что сделали остальные (замечания и вопросы).

    Надёжность: два независимых прохода (прямой и обратный порядок). Изменение применяется,
    только если ОБА прохода согласны. Критик может только снять или понизить - добавить
    новое или повысить важность он не может, поэтому не способен внести новую галлюцинацию.
    При сбое или подозрительно массовом отклонении всё остаётся как было."""
    empty = {"dropped": [], "downgraded": [], "questions_dropped": []}
    refs = [(i, it) for i, it in _all_issue_refs(result) if it["severity"] != "minor"]
    order = {"critical": 0, "major": 1}
    refs.sort(key=lambda x: order[x[1]["severity"]])
    refs = refs[:limit]
    qs = result.get("questions") or []
    qrefs = [(f"Q{n}", q) for n, q in enumerate(qs, 1)]
    if not refs and not qrefs:
        return empty
    p_issues = [{"id": i, "severity": it["severity"], "criterion": it["criterion"], "line": it["line"],
                 "quote": it["quote"][:200], "problem": it["problem"][:600]} for i, it in refs]
    p_q = [{"id": i, "question": q["question"][:400]} for i, q in qrefs]
    votes = []
    for n, (pi, pq) in enumerate(((p_issues, p_q), (p_issues[::-1], p_q[::-1])), 1):
        try:
            votes.append(_critic_vote(llm, doc, pi, pq))
        except Exception as e:
            log(f"    ! проход критика {n} не удался: {str(e)[:100]}")
    if len(votes) < 2:
        log("    ! нет двух согласованных проходов - критик ничего не меняет")
        return dict(empty, skipped=True)
    v1, v2 = votes
    by_id = dict(refs)
    agreed_drop = [i for i in by_id if v1.get(i, {}).get("action") == "drop" and v2.get(i, {}).get("action") == "drop"]
    if len(agreed_drop) > max(3, len(refs) // 2):
        log(f"    ! критик хотел снять {len(agreed_drop)} из {len(refs)} - решения отклонены как ненадёжные")
        return dict(empty, skipped=True)
    rank = {"critical": 0, "major": 1, "minor": 2}
    dropped, downgraded = [], []
    for i, it in by_id.items():
        a, b = v1.get(i, {}), v2.get(i, {})
        reason = str(a.get("reason") or b.get("reason") or "").strip()[:300]
        if i in agreed_drop:
            it["rejected"] = True
            dup = str(a.get("duplicate_of") or b.get("duplicate_of") or "").strip()
            dropped.append({"id": i, "severity": it["severity"], "problem": it["problem"][:200],
                            "reason": reason, "duplicate_of": dup if dup in by_id else ""})
        elif a.get("action") in ("downgrade", "drop") and b.get("action") in ("downgrade", "drop"):
            # оба прохода считают важность завышенной - берём более мягкое понижение
            cands = [x.get("new_severity") for x in (a, b) if x.get("new_severity") in ("major", "minor")] or ["major"]
            new = min(cands, key=lambda x: rank[x])
            if rank[new] > rank[it["severity"]]:
                downgraded.append({"id": i, "from": it["severity"], "to": new, "reason": reason})
                it["severity"] = new
    for rv in result["req_reviews"].values():
        rv["issues"] = [x for x in rv["issues"] if not x.get("rejected")]
    for key in ("set", "interface", "fintech"):
        sf = result["set_findings"][key]
        sf["issues"] = [x for x in sf["issues"] if not x.get("rejected")]
    # вопросы: снимаем, если оба прохода согласны (ответ уже есть в документе / повтор),
    # и вопросы, которые закрывали только снятые замечания
    dropped_ids = {d["id"] for d in dropped}
    q_dropped, kept_q = [], []
    for qid, q in qrefs:
        a, b = v1.get(qid, {}), v2.get(qid, {})
        rel = [r for r in q.get("related", []) if r]
        orphan = rel and all(r in dropped_ids for r in rel)
        if (a.get("action") == "drop" and b.get("action") == "drop") or orphan:
            q_dropped.append({"question": q["question"][:200],
                              "reason": "закрывает только снятые замечания" if orphan else
                              str(a.get("reason") or b.get("reason") or "")[:200]})
        else:
            kept_q.append(q)
    if len(q_dropped) > max(3, len(qrefs) // 2):  # та же защита для вопросов
        q_dropped, kept_q = [], [q for _, q in qrefs]
    result["questions"] = kept_q
    return {"dropped": dropped, "downgraded": downgraded, "questions_dropped": q_dropped}


# ---------- Агент 6: уточняющие вопросы ----------
def _compact_findings(result_so_far):
    items = []
    for rid, rv in result_so_far["req_reviews"].items():
        for n, it in enumerate(rv["issues"], 1):
            if not quality.is_confirmed(it):
                continue
            items.append({"id": f"{rid}#{n}", "severity": it["severity"], "criterion": it["criterion"],
                          "problem": it["problem"][:300], "quote": it["quote"][:120]})
    for key in ("set", "interface", "fintech"):
        for it in result_so_far["set_findings"][key]["issues"]:
            if not quality.is_confirmed(it):
                continue
            items.append({"id": it["id"], "severity": it["severity"], "criterion": it["criterion"],
                          "related": it["related_req_ids"], "problem": it["problem"][:300], "quote": it["quote"][:120]})
    order = {"critical": 0, "major": 1, "minor": 2}
    items.sort(key=lambda x: order[x["severity"]])
    return items


def ask_clarifying_questions(llm, result_so_far, doc=None):
    items = _compact_findings(result_so_far)[:60]
    missing = [m for m in result_so_far["set_findings"]["set"]["missing"]][:15]
    doc_part = f"ДОКУМЕНТ (проверь, что ответа на вопрос в нём ещё НЕТ):\n{doc.numbered}\n\n" if doc else ""
    user = (doc_part + "ЗАМЕЧАНИЯ РЕВЬЮЕРОВ (JSON):\n" + json.dumps(items, ensure_ascii=False)
            + "\n\nОТСУТСТВУЮЩИЕ ТРЕБОВАНИЯ:\n" + json.dumps(missing, ensure_ascii=False))
    data = llm.generate_json("clarifier", prompts.CLARIFIER, user)
    qs = []
    for q in _as_list(data, "questions"):
        if isinstance(q, dict) and q.get("question"):
            qs.append({
                "question": str(q["question"]),
                "addressed_to": str(q.get("addressed_to") or "Аналитик"),
                "priority": q.get("priority") if q.get("priority") in ("high", "medium", "low") else "medium",
                "why": str(q.get("why") or ""),
                "options": [str(o) for o in (q.get("options") or []) if o][:4],
                "related": [str(x) for x in (q.get("related") or [])],
            })
    order = {"high": 0, "medium": 1, "low": 2}
    qs.sort(key=lambda x: order[x["priority"]])
    qs, _ = quality.dedupe_by_text(qs, "question", threshold=0.6)
    seen_opts, seen_rel, uniq = set(), set(), []
    for q in qs:  # одинаковые варианты ответа или те же закрываемые замечания = тот же вопрос
        key = tuple(sorted(o.strip().lower() for o in q["options"]))
        rel = tuple(sorted(q["related"]))
        if (key and key in seen_opts) or (rel and rel in seen_rel):
            continue
        seen_opts.add(key)
        seen_rel.add(rel)
        uniq.append(q)
    return uniq[:15]


# ---------- Агент 7: итоговое заключение ----------
def final_verdict(llm, summary, result_so_far):
    top = [i for i in _compact_findings(result_so_far) if i["severity"] != "minor"][:25]
    user = ("СВОДКА (JSON):\n" + json.dumps(summary["counts"], ensure_ascii=False)
            + f"\nГОТОВНОСТЬ (решение кода): {summary['readiness']}\n\nГЛАВНЫЕ ЗАМЕЧАНИЯ:\n"
            + json.dumps(top, ensure_ascii=False))
    data = llm.generate_json("verdict", prompts.VERDICT, user)
    fixes = []
    if isinstance(data, dict):
        for f in _as_list(data, "top_fixes")[:7]:
            if isinstance(f, dict) and f.get("action"):
                fixes.append({"action": str(f["action"]), "refs": [str(x) for x in (f.get("refs") or [])]})
    rationale = str(data.get("rationale") or "") if isinstance(data, dict) else ""
    return {"rationale": rationale, "top_fixes": fixes}
