"""Чтение документа (PDF / DOCX / MD / TXT), нумерация строк и проверка цитат."""
import re
from pathlib import Path


def norm(s: str) -> str:
    """Нормализация для сравнения цитат: регистр, кавычки, тире, markdown-символы."""
    s = s.lower().replace("ё", "е").replace("\u00a0", " ")
    s = re.sub(r"[«»“”„\"']", '"', s)
    s = s.replace("—", "-").replace("–", "-")
    s = re.sub(r"[`*_|#>\\]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _trigrams(words):
    return {" ".join(words[i:i + 3]) for i in range(len(words) - 2)}


class Document:
    def __init__(self, name: str, text: str, source_path: str = ""):
        self.name = name
        self.source_path = source_path
        self.lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        self.line_norms = [norm(ln) for ln in self.lines]
        # Нумерованный текст: модель ссылается на строки как L12
        # Текст для модели: двойные кавычки заменены на одинарные. Иначе модель, цитируя
        # JSON-примеры из документа ({"message":...}), рвёт свой JSON-ответ и теряет
        # остаток вывода. Проверка цитат (norm) считает ' и " одинаковыми.
        self.numbered = "\n".join(f"[L{i + 1}] {ln.replace(chr(34), chr(39))}" for i, ln in enumerate(self.lines))
        self.norm_text = " ".join(x for x in self.line_norms if x)
        self._tri = _trigrams(self.norm_text.split())

    def verify_quote(self, quote: str) -> str:
        """exact / fuzzy / missing: есть ли цитата в документе (защита от галлюцинаций)."""
        q = norm(quote or "")
        if len(q) < 3:
            return "missing"
        if q in self.norm_text:
            return "exact"
        words = q.split()
        if len(words) >= 4:
            tri = _trigrams(words)
            if tri and sum(1 for t in tri if t in self._tri) / len(tri) >= 0.8:
                return "fuzzy"
        # модель склеила несколько строк/ячеек таблицы в одну цитату:
        # засчитываем, если каждая часть дословно есть в документе
        parts = [norm(p) for p in re.split(r"\n|\.\.\.|…", quote or "")]
        parts = [p for p in parts if len(p) >= 8]
        if len(parts) >= 2:
            found = sum(1 for p in parts if p in self.norm_text)
            if found == len(parts) or (found >= 2 and found / len(parts) >= 0.75):
                return "fuzzy"
        return "missing"

    def verify_strict(self, quote: str) -> bool:
        """Строгая проверка: цитата целиком или КАЖДАЯ её строка дословно есть в документе.
        Нечёткое совпадение по триграммам сюда не входит - так ловятся «склеенные» строки таблиц."""
        q = norm(quote or "")
        if len(q) >= 3 and q in self.norm_text:
            return True
        parts = [norm(p) for p in re.split(r"\n|\.\.\.|…", quote or "")]
        parts = [p for p in parts if len(p) >= 8]
        return len(parts) >= 2 and all(p in self.norm_text for p in parts)

    def locate(self, quote: str):
        """Номер строки (L12), где начинается цитата."""
        q = norm(quote or "")
        if not q:
            return None
        head = q[:50]
        for i, ln in enumerate(self.line_norms):
            if ln and head in ln:
                return f"L{i + 1}"
        for i, ln in enumerate(self.line_norms):  # цитата охватывает несколько строк
            if len(ln) >= 20 and ln in q:
                return f"L{i + 1}"
        return None


def _read_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = [f"[Страница {n}]\n{p.extract_text() or ''}" for n, p in enumerate(reader.pages, start=1)]
    text = "\n\n".join(pages)
    if len(text.strip()) < 50:
        raise ValueError(
            "В PDF не найден текстовый слой (возможно, это скан). "
            "Нужен PDF с выделяемым текстом или файл в формате MD/DOCX/TXT."
        )
    return text


def _read_docx(path: Path) -> str:
    import docx  # python-docx

    d = docx.Document(str(path))
    out = [p.text for p in d.paragraphs]
    for t in d.tables:
        for row in t.rows:
            out.append(" | ".join(c.text.strip() for c in row.cells))
    return "\n".join(out)


def load_document(path: str) -> Document:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Файл не найден: {path}")
    ext = p.suffix.lower()
    if ext == ".pdf":
        text = _read_pdf(p)
    elif ext == ".docx":
        text = _read_docx(p)
    elif ext in (".md", ".txt", ".markdown", ""):
        text = p.read_text(encoding="utf-8", errors="replace")
    else:
        raise ValueError(f"Неподдерживаемый формат: {ext}. Поддерживаются PDF, DOCX, MD, TXT.")
    if not text.strip():
        raise ValueError("Документ пустой.")
    return Document(name=p.name, text=text, source_path=str(p))
