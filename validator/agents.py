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
        "quote_status": doc.verify_quote(quote),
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
    reqs = []
    for r in raw:
        if not isinstance(r, dict) or not str(r.get("quote") or "").strip():
            continue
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


def review_interfaces(llm, doc, reqs, kept=None):
    allowed = ("consistent", "complete", "unambiguous", "correct", "verifiable", "feasible")
    return _set_level(llm, doc, reqs, "interface_reviewer", prompts.INTERFACE_REVIEWER, allowed, "correct", "integration", "I", kept)


def review_fintech(llm, doc, reqs, kept=None):
    allowed = ("complete", "correct", "feasible", "consistent")
    return _set_level(llm, doc, reqs, "fintech_reviewer", prompts.FINTECH_REVIEWER, allowed, "complete", "money", "F", kept)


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
    qs, _ = quality.dedupe_by_text(qs, "question", threshold=0.7)
    return qs[:15]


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
