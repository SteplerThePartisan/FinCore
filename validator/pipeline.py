"""Оркестратор: последовательно запускает агентов и собирает общий результат."""
import datetime
import re
import subprocess
from pathlib import Path

from . import __version__, agents, quality


def _git_commit():
    root = Path(__file__).resolve().parent.parent
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], cwd=root,
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    # git не установлен в PATH (частая ситуация на Windows) - читаем .git напрямую
    try:
        head = (root / ".git" / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref = head.split(" ", 1)[1].strip()
            f = root / ".git" / ref
            if f.exists():
                return f.read_text(encoding="utf-8").strip()[:7]
            packed = root / ".git" / "packed-refs"
            if packed.exists():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line.endswith(" " + ref):
                        return line.split()[0][:7]
            return ""
        return head[:7]
    except Exception:
        return ""


def build_summary(result):
    counts = {"critical": 0, "major": 0, "minor": 0}
    unconfirmed = {"critical": 0, "major": 0, "minor": 0}
    by_criterion = {}
    reqs_with_issues = 0
    quotes = {"exact": 0, "fuzzy": 0, "missing": 0}

    def tally(it):
        quotes[it["quote_status"]] += 1
        if not quality.is_confirmed(it):
            # цитата не найдена в документе - не считаем доказанным дефектом
            unconfirmed[it["severity"]] += 1
            return
        counts[it["severity"]] += 1
        by_criterion[it["criterion"]] = by_criterion.get(it["criterion"], 0) + 1

    for rv in result["req_reviews"].values():
        if any(quality.is_confirmed(it) for it in rv["issues"]):
            reqs_with_issues += 1
        for it in rv["issues"]:
            tally(it)
    for key in ("set", "interface", "fintech"):
        for it in result["set_findings"][key]["issues"]:
            tally(it)
    for m in result["set_findings"]["set"]["missing"]:
        counts[m["severity"]] += 1

    not_reviewed = [rid for rid, rv in result["req_reviews"].items() if not rv["reviewed"]]
    if counts["critical"] > 0:
        readiness = "not_ready"
    elif not_reviewed:
        readiness = "incomplete"  # нельзя говорить «готово», если часть требований не проверена
    elif counts["major"] > 0:
        readiness = "conditional"
    else:
        readiness = "ready"
    dups = sum(result["set_findings"][k].get("duplicates_removed", 0) for k in ("set", "interface", "fintech"))
    return {
        "requirements_total": len(result["requirements"]),
        "requirements_with_issues": reqs_with_issues,
        "counts": counts,
        "violations_total": sum(counts.values()),
        "by_criterion": by_criterion,
        "quotes": quotes,
        "readiness": readiness,
        "not_reviewed": not_reviewed,
        "unconfirmed": unconfirmed,
        "unconfirmed_total": sum(unconfirmed.values()),
        "duplicates_removed": dups,
    }


def run(doc, llm, cfg, log=print):
    started = datetime.datetime.now()
    log("[1/9] Агент-нарезчик: выделяю отдельные требования…")
    ex = agents.extract_requirements(llm, doc)
    reqs = ex["requirements"]
    if not reqs:
        raise RuntimeError("Не удалось выделить ни одного требования. Проверьте документ и модель.")
    log(f"      найдено требований: {len(reqs)}")

    log("[2/9] Агент-ревьюер: проверяю каждое требование по критериям ISO 29148…")
    req_reviews = agents.review_requirements(llm, doc, reqs, cfg.batch_size, log)

    result = {
        "meta": {
            "document": doc.name,
            "document_title": ex["title"],
            "source_path": doc.source_path,
            "lines": len(doc.lines),
            "date": started.strftime("%Y-%m-%d %H:%M"),
            "model": llm.name,
            "agent_version": __version__,
            "commit": _git_commit(),
        },
        "requirements": reqs,
        "empty_sections": ex["empty_sections"],
        "req_reviews": req_reviews,
        "set_findings": {},
    }

    log("[3/9] Агент-ревьюер набора: непротиворечивость, полнота, трассируемость…")
    result["set_findings"]["set"] = agents.review_set(llm, doc, reqs)
    # Ревьюер набора иногда повторяет проверку ОТДЕЛЬНЫХ требований шаблонными «не указано, что
    # делать, если…». Замечание о полноте/реализуемости/понятности ОДНОГО требования, у которого уже
    # есть замечания поревьюера требований, - повтор; набору оставляем межтребовательные проблемы.
    sset0 = result["set_findings"]["set"]
    single = ("complete", "feasible", "comprehensible")
    keep, dropped_n = [], 0
    for it in sset0["issues"]:
        rel = it.get("related_req_ids") or []
        own = {rel[0]} | {r["doc_id"] for r in reqs if rel and r["id"] == rel[0] and r["doc_id"]}
        mentioned = set(re.findall(r"\b(?:R-\d+|Ф-\d+)", it["problem"]))
        cross = bool(mentioned - own)  # ссылается на другое требование - это уже проблема набора
        if (it["criterion"] in single and len(rel) == 1 and rel[0] in req_reviews
                and req_reviews[rel[0]]["issues"] and not cross):
            dropped_n += 1
            continue
        keep.append(it)
    for n, it in enumerate(keep, 1):
        it["id"] = f"S-{n:02d}"
    sset0["issues"] = keep
    sset0["duplicates_removed"] = sset0.get("duplicates_removed", 0) + dropped_n
    log("[4/9] Агент-охотник за противоречиями (каждое - с двумя проверенными цитатами)…")
    try:
        extra, removed = agents.hunt_contradictions(llm, doc, reqs, result["set_findings"]["set"]["issues"])
    except Exception as e:  # отдельный агент не должен ронять весь прогон
        log(f"    ! охотник не ответил: {str(e)[:100]}")
        extra, removed = [], 0
    sset = result["set_findings"]["set"]
    for c in extra:
        c["id"] = f"S-{len(sset['issues']) + 1:02d}"
        sset["issues"].append(c)
    sset["duplicates_removed"] = sset.get("duplicates_removed", 0) + removed
    log(f"      подтверждённых противоречий: {len(extra)}")
    log("[5/9] Агент-ревьюер интеграций и API…")
    kept = list(sset["issues"])
    result["set_findings"]["interface"] = agents.review_interfaces(llm, doc, reqs, kept)
    kept += result["set_findings"]["interface"]["issues"]
    log("[6/9] Агент отраслевых рисков финтеха…")
    result["set_findings"]["fintech"] = agents.review_fintech(llm, doc, reqs, kept)

    log("[7/9] Агент уточняющих вопросов…")
    result["questions"] = agents.ask_clarifying_questions(llm, result, doc)

    log("[8/9] Финальный агент-критик: проверяю замечания и вопросы всех агентов (2 независимых прохода)…")
    result["critic"] = agents.critic_review(llm, doc, result, log)
    log(f"      снято замечаний: {len(result['critic']['dropped'])}, понижено: {len(result['critic']['downgraded'])}, "
        f"снято вопросов: {len(result['critic'].get('questions_dropped', []))}")

    result["summary"] = build_summary(result)
    log("[9/9] Агент итогового заключения…")
    result["verdict"] = agents.final_verdict(llm, result["summary"], result)
    result["meta"]["model"] = llm.name  # в конце: видно, понадобился ли резервный провайдер
    result["meta"]["llm_calls"] = llm.calls
    result["meta"]["seconds"] = round((datetime.datetime.now() - started).total_seconds())
    return result
