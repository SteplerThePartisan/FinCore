"""Клиенты LLM: Gemini (облако) и Ollama (локально). Единый интерфейс generate_json."""
import json
import re
import time
import urllib.request


class LLMError(RuntimeError):
    pass


_LIST_KEYS = ("requirements", "empty_sections", "reviews", "issues", "missing_requirements",
              "checklist_review", "questions", "top_fixes", "verdicts")


def salvage_json(text: str):
    """Достаёт целые элементы списков из оборванного/зациклившегося JSON-ответа."""
    dec = json.JSONDecoder()
    out = {}
    for key in _LIST_KEYS:
        m = re.search(r'"%s"\s*:\s*\[' % key, text)
        if not m:
            continue
        pos, items = m.end(), []
        while True:
            while pos < len(text) and text[pos] in " \t\r\n,":
                pos += 1
            if pos >= len(text) or text[pos] != "{":
                break
            try:
                obj, pos = dec.raw_decode(text, pos)
            except json.JSONDecodeError:
                break
            items.append(obj)
        if items:
            out[key] = items
    m = re.search(r'"rationale"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    if m:
        out["rationale"] = json.loads('"' + m.group(1) + '"')
    if not out:
        raise ValueError("ответ модели не содержит разборчивого JSON")
    out["_salvaged"] = True
    return out


def parse_json(text: str):
    t = (text or "").strip()
    t = re.sub(r"<think>.*?</think>", "", t, flags=re.S).strip()  # рассуждения Qwen
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"[\{\[].*[\}\]]", t, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        return salvage_json(t)


class BaseLLM:
    name = "base"

    def __init__(self, delay: float = 0.0, retries: int = 5):
        self.delay = delay
        self.retries = retries
        self.calls = 0

    def _call(self, system: str, user: str) -> str:  # pragma: no cover
        raise NotImplementedError

    def generate_json(self, agent: str, system: str, user: str):
        last = None
        for attempt in range(self.retries):
            try:
                raw = self._call(system, user)
                data = parse_json(raw)
                self.calls += 1
                if self.delay:
                    time.sleep(self.delay)
                return data
            except Exception as e:  # лимиты, 5xx, битый JSON - повторяем с паузой
                last = e
                msg = str(e)
                limited = any(x in msg for x in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "500"))
                wait = min(60, 5 * 2 ** attempt) if limited else 2 * (attempt + 1)
                print(f"  ! [{agent}] попытка {attempt + 1}/{self.retries} не удалась: {msg[:160]}. Жду {wait} с")
                time.sleep(wait)
        raise LLMError(f"Агент «{agent}»: не удалось получить ответ модели: {last}")


class GeminiLLM(BaseLLM):
    def __init__(self, api_key: str, model: str, **kw):
        super().__init__(**kw)
        if not api_key:
            raise LLMError("Не задан GEMINI_API_KEY. Скопируйте .env.example в .env и вставьте ключ.")
        from google import genai
        from google.genai import types

        self._types = types
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.name = f"gemini:{model}"

    def _call(self, system: str, user: str) -> str:
        cfg = self._types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.1,
            response_mime_type="application/json",
            max_output_tokens=32768,
        )
        r = self.client.models.generate_content(model=self.model, contents=user, config=cfg)
        if not r.text:
            raise ValueError("пустой ответ модели")
        return r.text


class OllamaLLM(BaseLLM):
    def __init__(self, host: str, model: str, **kw):
        super().__init__(**kw)
        self.host = host.rstrip("/")
        self.model = model
        self.name = f"ollama:{model}"

    def _call(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "stream": False,
            "think": False,
            "format": "json",
            # num_predict - потолок длины ответа: защита от «зацикливания» модели
            "options": {"temperature": 0.1, "num_ctx": 32768, "num_predict": 8192},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }).encode("utf-8")
        req = urllib.request.Request(f"{self.host}/api/chat", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as resp:
            return json.loads(resp.read().decode("utf-8"))["message"]["content"]


class FallbackLLM(BaseLLM):
    """Основная модель + резервная. Резерв вызывается ТОЛЬКО для того запроса, на котором
    основная модель исчерпала попытки (сбой сервера, битый JSON и т.п.)."""

    def __init__(self, primary: BaseLLM, backup: BaseLLM, log=print):
        super().__init__()
        self.primary, self.backup, self.log = primary, backup, log
        self.fallback_agents = []

    @property
    def name(self):
        used = f", использован {len(self.fallback_agents)} раз" if self.fallback_agents else ", не понадобился"
        return f"{self.primary.name} (резерв: {self.backup.name}{used})"

    @property
    def calls(self):
        return self.primary.calls + self.backup.calls

    @calls.setter
    def calls(self, v):  # BaseLLM.__init__ присваивает calls = 0
        pass

    def generate_json(self, agent, system, user):
        try:
            return self.primary.generate_json(agent, system, user)
        except LLMError as e:
            self.log(f"  ↪ [{agent}] основная модель не справилась ({str(e)[:80]}), отвечает резерв {self.backup.name}")
            self.fallback_agents.append(agent)
            return self.backup.generate_json(agent, system, user)


def _single(cfg, provider, retries=5):
    if provider == "ollama":
        return OllamaLLM(cfg.ollama_host, cfg.ollama_model, delay=0.0, retries=retries)
    if provider == "gemini":
        return GeminiLLM(cfg.gemini_api_key, cfg.gemini_model, delay=cfg.delay, retries=retries)
    raise LLMError(f"Неизвестный провайдер: {provider}")


def make_llm(cfg) -> BaseLLM:
    fb = (getattr(cfg, "fallback", "") or "").lower()
    if not fb or fb == cfg.provider:
        return _single(cfg, cfg.provider)
    # с резервом основной модели даём меньше попыток: дальше быстрее ответит резерв
    primary = _single(cfg, cfg.provider, retries=3)
    try:
        backup = _single(cfg, fb, retries=4)
    except LLMError as e:  # нет ключа для резерва - работаем без него, а не падаем
        print(f"Резервная модель недоступна ({e}); работаю без резерва.")
        return primary
    return FallbackLLM(primary, backup)
