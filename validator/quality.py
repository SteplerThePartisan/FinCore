"""Контроль качества ответов модели (детерминированный, без LLM).

Небольшие локальные модели (Qwen 9B) склонны «зацикливаться» и повторять
одно и то же замечание, ссылаться на несуществующие требования и т.п.
Здесь это вычищается кодом, чтобы статистика и вердикт были честными.
"""
import re

_WORD = re.compile(r"[a-zа-яё0-9]+", re.I)


def _tokens(text):
    return {w for w in _WORD.findall((text or "").lower()) if len(w) > 2}


def _similar(a, b, threshold=0.6):
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


def is_duplicate(issue, kept):
    """Дубль = то же место в документе и почти тот же текст проблемы."""
    for k in kept:
        same_place = (issue.get("line") and issue.get("line") == k.get("line")) or (
            issue.get("quote") and issue.get("quote") == k.get("quote"))
        if not same_place:
            continue
        if issue["problem"] == k["problem"] or _similar(issue["problem"], k["problem"]):
            return True
        # то же место, тот же критерий и те же связанные требования - одна и та же проблема
        if (issue.get("criterion") == k.get("criterion") and issue.get("related_req_ids")
                and sorted(issue["related_req_ids"]) == sorted(k.get("related_req_ids") or [])):
            return True
    return False


def dedupe_issues(issues, kept=None):
    """Возвращает (уникальные, число_удалённых). kept - уже принятые замечания других агентов."""
    pool = list(kept or [])
    out, removed = [], 0
    for it in issues:
        if is_duplicate(it, pool):
            removed += 1
            continue
        out.append(it)
        pool.append(it)
    return out, removed


def dedupe_by_text(items, key, threshold=0.75):
    out, removed = [], 0
    for it in items:
        if any(_similar(it[key], o[key], threshold) or it[key] == o[key] for o in out):
            removed += 1
            continue
        out.append(it)
    return out, removed


def filter_related(ids, valid_ids):
    """Оставляет только реальные id требований (R-xx) и замечаний; выдуманные R-55 отбрасываются."""
    res = []
    for x in ids:
        x = str(x).strip()
        if re.match(r"^R-\d+$", x) and x not in valid_ids:
            continue
        if re.match(r"^L\d+$", x):  # номер строки - не id требования
            continue
        if x and x not in res:
            res.append(x)
    return res


def is_confirmed(issue):
    """Замечание подтверждено, если его цитата найдена в документе."""
    return issue.get("quote_status") in ("exact", "fuzzy")


def norm_eq(a, b):
    """Одна и та же цитата (с точностью до пробелов и регистра)."""
    return " ".join((a or "").lower().split()) == " ".join((b or "").lower().split())
