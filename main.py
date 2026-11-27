#!/usr/bin/env python3
"""FinCore Requirements Validator: ИИ-агент проверки качества требований (финтех).

Запуск:  python main.py docs/requirements.md report.md
         (или просто python main.py, пути по умолчанию те же)
"""
import argparse
import json
import sys
from pathlib import Path

from validator import pipeline, report
from validator.config import load_config
from validator.document import load_document
from validator.llm import LLMError, make_llm


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Проверка качества документа с требованиями (ТЗ) с помощью LLM-агентов.")
    ap.add_argument("input", nargs="?", default="docs/requirements.md",
                    help="путь к документу требований: PDF, DOCX, MD, TXT (по умолчанию docs/requirements.md)")
    ap.add_argument("output", nargs="?", default="report.md", help="путь к отчёту (по умолчанию report.md)")
    ap.add_argument("--provider", choices=["gemini", "ollama"], help="провайдер LLM (по умолчанию из .env)")
    ap.add_argument("--model", help="имя модели (по умолчанию из .env)")
    ap.add_argument("--batch-size", type=int, help="сколько требований проверять за один запрос")
    ap.add_argument("--delay", type=float, help="пауза между запросами, сек")
    ap.add_argument("--no-json", action="store_true", help="не сохранять машиночитаемый <отчёт>.json")
    ap.add_argument("--fallback", choices=["gemini", "ollama", "none"],
                    help="резервный провайдер: отвечает только если основная модель не справилась (по умолчанию из .env FALLBACK_PROVIDER)")
    args = ap.parse_args(argv)

    fb = None if args.fallback is None else ("" if args.fallback == "none" else args.fallback)
    cfg = load_config(args.provider, args.model, args.delay, args.batch_size, fb)
    try:
        doc = load_document(args.input)
        llm = make_llm(cfg)
    except (FileNotFoundError, ValueError, LLMError) as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 2

    print(f"Документ: {doc.name} ({len(doc.lines)} строк) · модель: {llm.name}")
    try:
        result = pipeline.run(doc, llm, cfg)
    except (LLMError, RuntimeError) as e:
        print(f"Ошибка прогона: {e}", file=sys.stderr)
        return 1

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.render(result), encoding="utf-8")
    if not args.no_json:
        out.with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    s = result["summary"]
    print(f"\nГотово: {out}  ·  требований {s['requirements_total']}, нарушений {s['violations_total']} "
          f"(critical {s['counts']['critical']}, major {s['counts']['major']}, minor {s['counts']['minor']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
