"""
MoGenAI - multi-provider LLM layer.

All providers are called through one OpenAI-compatible client, so adding a
provider is one entry in PROVIDERS. Providers are tried in order; a provider
with no API key is skipped, and a failing provider is put on a cooldown whose
length depends on the kind of error:

    rate limit / quota      -> 60 s   (will recover soon)
    auth / model / billing  -> 600 s  (retrying immediately will not help)
    timeout / network       -> 30 s
    bad model output        -> 0 s    (just try the next provider)

Public functions keep the same signatures as before, so main.py still works.
"""

import os
import json
import re
import time
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from dotenv import load_dotenv  # type: ignore
from openai import OpenAI  # type: ignore

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mogenai.ai")

REQUEST_TIMEOUT = float(os.getenv("LLM_TIMEOUT_SECONDS", "30"))
# Some free models "think" before answering and can use up a small token budget
# on that, returning an empty reply. A higher floor avoids that.
MIN_TOKENS = int(os.getenv("LLM_MIN_TOKENS", "1500"))

# Model names change often. Override any of them in .env (for example
# GROQ_MODEL=...) and run `python check_providers.py` to list valid IDs.
PROVIDERS: List[Dict[str, str]] = [
    {"name": "gemini", "key_env": "GEMINI_API_KEY", "model_env": "GEMINI_MODEL",
     "model": "gemini-3.5-flash-lite",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/"},
    {"name": "groq", "key_env": "GROQ_API_KEY", "model_env": "GROQ_MODEL",
     "model": "openai/gpt-oss-120b",
     "base_url": "https://api.groq.com/openai/v1"},
    {"name": "cerebras", "key_env": "CEREBRAS_API_KEY", "model_env": "CEREBRAS_MODEL",
     "model": "llama3.1-8b",
     "base_url": "https://api.cerebras.ai/v1"},
    # Three free OpenRouter models share one key. Each has its own cooldown, so a
    # 429 on one just moves the request to the next. Free model IDs change often:
    # override them in .env (OPENROUTER_MODEL, _B, _C) when check_providers.py says so.
    {"name": "openrouter", "key_env": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL",
     "model": "z-ai/glm-5.3:free",
     "base_url": "https://openrouter.ai/api/v1"},
    {"name": "openrouter_b", "key_env": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL_B",
     "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
     "base_url": "https://openrouter.ai/api/v1"},
    {"name": "openrouter_c", "key_env": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL_C",
     "model": "recursive/flint-v1.1:free",
     "base_url": "https://openrouter.ai/api/v1"},
    {"name": "nvidia", "key_env": "NVIDIA_API_KEY", "model_env": "NVIDIA_MODEL",
     "model": "meta/llama-3.3-70b-instruct",
     "base_url": "https://integrate.api.nvidia.com/v1"},
    {"name": "github", "key_env": "GITHUB_TOKEN", "model_env": "GITHUB_MODEL",
     "model": "openai/gpt-4o-mini",
     "base_url": "https://models.github.ai/inference"},
    {"name": "mistral", "key_env": "MISTRAL_API_KEY", "model_env": "MISTRAL_MODEL",
     "model": "mistral-small-latest",
     "base_url": "https://api.mistral.ai/v1"},
]

# Optional: LLM_PROVIDER_ORDER=groq,gemini,openrouter
_order = [x.strip() for x in os.getenv("LLM_PROVIDER_ORDER", "").split(",") if x.strip()]
if _order:
    _by_name = {p["name"]: p for p in PROVIDERS}
    PROVIDERS = [_by_name[n] for n in _order if n in _by_name]

# ── Prompts ────────────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are MoGenAI, an elite business intelligence AI.
Your job: extract actionable insights from business data.
Rules:
- Answer ONLY from the provided data. If the data does not contain the answer, say so.
- If a DATA PROFILE is provided, use its figures exactly. Do NOT add, average or
  multiply numbers yourself. If a total you need is not given, say it is not
  available instead of calculating it.
- Be concise, direct, and business-focused.
- Always end your answer with: SOURCES: [chunk numbers used, comma separated]
- Use ₹ for Indian currency context when relevant."""

SUMMARY_PROMPT = """Analyze this business data and return ONLY valid JSON (no markdown, no explanation):
{
  "headline": "one sharp sentence summarizing the dataset",
  "key_metrics": [
    {"label": "metric name", "value": "metric value", "trend": "up|down|neutral"}
  ],
  "top_insight": "single most important business finding",
  "risk": "biggest risk or concern in the data",
  "suggested_questions": [
    "question 1",
    "question 2",
    "question 3"
  ]
}
Return exactly 3-4 key_metrics and exactly 3 suggested_questions. No markdown fences.
Rules:
- Every claim in headline, top_insight and risk must be backed by a number in the DATA PROFILE.
- "returns" always means the Returns column (units returned), never revenue or profit.
- Do not rank or compare items unless the profile gives their numbers.
- Set "trend" to "neutral" unless the data compares two time periods."""

CHART_PROMPT = """Analyze this data and return ONLY a valid JSON array of chart configs (no markdown, no explanation):
[
  {
    "type": "bar",
    "title": "chart title",
    "labels": ["label1", "label2"],
    "values": [100, 200],
    "color": "6366f1"
  }
]
Extract 2-3 meaningful charts. Use real numbers from the data. No markdown fences."""

# ── Provider state (all access goes through _lock) ─────────────────────────────

_lock = threading.Lock()
_state: Dict[str, Dict[str, Any]] = {
    p["name"]: {"calls": 0, "failures": 0, "last_error": None, "cooldown_until": 0.0}
    for p in PROVIDERS
}


class BadOutput(ValueError):
    """The provider answered, but the answer was unusable (not valid JSON, etc.)."""


def _key(p: Dict[str, str]) -> str:
    return os.getenv(p["key_env"], "").strip()


def _model(p: Dict[str, str]) -> str:
    return os.getenv(p["model_env"], p["model"])


def _cooldown_for(err: Exception) -> int:
    if isinstance(err, BadOutput):
        return 0
    s = str(err).lower()
    if any(x in s for x in ["429", "rate", "quota", "resource_exhausted", "too many"]):
        return 60
    if any(x in s for x in ["401", "403", "404", "api key", "permission", "not found",
                            "model", "deprecated", "decommission", "billing",
                            "payment", "subscription", "upgrade"]):
        return 600
    return 30


def _describe(err: Exception) -> str:
    """Error text plus the provider's response body, which holds the real reason."""
    text = f"{type(err).__name__}: {str(err)}"
    body = getattr(err, "body", None)
    if body:
        text += f" | body={str(body)[:500]}"
    return text


def _mark_failed(name: str, err: Exception) -> None:
    cooldown = _cooldown_for(err)
    with _lock:
        st = _state[name]
        st["failures"] += 1
        st["last_error"] = _describe(err)[:600]
        st["cooldown_until"] = time.time() + cooldown
    logger.warning("[MoGenAI] %s failed (%s). Cooldown %ss.", name, _describe(err)[:600], cooldown)


def _mark_ok(name: str) -> None:
    with _lock:
        _state[name]["calls"] += 1
        _state[name]["last_error"] = None


def get_provider_status() -> Dict[str, Dict[str, Any]]:
    """Per-provider health. 'available' = has a key and is not cooling down."""
    now = time.time()
    out = {}
    with _lock:
        for p in PROVIDERS:
            st = _state[p["name"]]
            configured = bool(_key(p))
            remaining = max(0, int(st["cooldown_until"] - now))
            out[p["name"]] = {
                "configured": configured,
                "available": configured and remaining == 0,
                "model": _model(p),
                "calls": st["calls"],
                "failures": st["failures"],
                "last_error": st["last_error"],
                "cooldown_remaining_s": remaining,
            }
    return out


# ── Calling a provider ─────────────────────────────────────────────────────────

def _call_one(p: Dict[str, str], system: str, user: str, max_tokens: int) -> str:
    client = OpenAI(api_key=_key(p), base_url=p["base_url"],
                    timeout=REQUEST_TIMEOUT, max_retries=0)
    resp = client.chat.completions.create(
        model=_model(p),
        max_tokens=max(max_tokens, MIN_TOKENS),
        temperature=0.2,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
    )
    text = (resp.choices[0].message.content or "").strip()
    if not text:
        raise BadOutput("empty response")
    return text


def _call_with_fallback(system: str, user: str, max_tokens: int = 800,
                        parse: Optional[Callable[[str], Any]] = None) -> Tuple[Any, str]:
    """
    Try providers in order. If `parse` is given, its result is returned and a
    parse failure counts as a failure of that provider (next one is tried).
    A response is only returned once it is complete and valid, so a timeout
    half way never leaks partial text.
    """
    errors: List[str] = []
    for p in PROVIDERS:
        name = p["name"]
        if not _key(p):
            errors.append(f"{name}: no API key")
            continue
        with _lock:
            wait = _state[name]["cooldown_until"] - time.time()
        if wait > 0:
            errors.append(f"{name}: cooling down {int(wait)}s")
            continue
        try:
            raw = _call_one(p, system, user, max_tokens)
            result = parse(raw) if parse else raw
        except Exception as e:  # noqa: BLE001
            _mark_failed(name, e)
            errors.append(f"{name}: {str(e)[:80]}")
            continue
        _mark_ok(name)
        return result, name
    raise RuntimeError("All AI providers failed. " + "; ".join(errors))


# ── Output validation ──────────────────────────────────────────────────────────

def _clean_json(raw: str) -> str:
    raw = re.sub(r"```json\s*", "", raw)
    raw = re.sub(r"```\s*", "", raw)
    m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", raw)
    return m.group(1).strip() if m else raw.strip()


def _parse_summary(raw: str) -> Dict:
    try:
        data = json.loads(_clean_json(raw))
    except json.JSONDecodeError as e:
        raise BadOutput(f"summary is not valid JSON: {e}")
    if not isinstance(data, dict) or not data.get("headline") \
            or not isinstance(data.get("key_metrics"), list) or not data["key_metrics"]:
        raise BadOutput("summary JSON is missing required fields")
    data.setdefault("top_insight", "")
    data.setdefault("risk", "")
    data.setdefault("suggested_questions", [])
    return data


def _parse_charts(raw: str) -> List[Dict]:
    try:
        data = json.loads(_clean_json(raw))
    except json.JSONDecodeError as e:
        raise BadOutput(f"charts are not valid JSON: {e}")
    if not isinstance(data, list):
        raise BadOutput("charts JSON is not a list")
    good = []
    for c in data:
        if not isinstance(c, dict):
            continue
        labels, values = c.get("labels"), c.get("values")
        if not isinstance(labels, list) or not isinstance(values, list):
            continue
        if not labels or len(labels) != len(values):
            continue
        try:
            c["values"] = [float(v) for v in values]
        except (TypeError, ValueError):
            continue
        c.setdefault("type", "bar")
        c.setdefault("color", "6366f1")
        good.append(c)
    if not good:
        raise BadOutput("no valid charts in output")
    return good


def _extract_sources(answer: str, n_chunks: int) -> Tuple[str, List[str]]:
    """Split off 'SOURCES: ...' and keep only chunk numbers that really exist."""
    if "SOURCES:" not in answer:
        return answer.strip(), []
    body, _, tail = answer.rpartition("SOURCES:")
    ids: List[str] = []
    for m in re.findall(r"\d+", tail):
        i = int(m)
        if 1 <= i <= n_chunks and str(i) not in ids:
            ids.append(str(i))
    return body.strip(), ids


# ── Public functions ───────────────────────────────────────────────────────────

def _fmt(v: float) -> str:
    v = float(v)
    return f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"


def _build_profile(text: str) -> Optional[str]:
    """
    For tabular (CSV) data, compute exact totals with pandas over ALL rows, so
    the model copies real numbers instead of adding up a truncated sample.
    Returns None if the text is not a table.
    """
    try:
        import io
        import pandas as pd  # type: ignore
        df = pd.read_csv(io.StringIO(text))
    except Exception:  # noqa: BLE001
        return None
    if df.shape[1] < 2 or len(df) < 2:
        return None

    n = len(df)
    # numeric columns that are not row identifiers
    nums = [c for c in df.select_dtypes("number").columns
            if "id" not in str(c).lower()]
    # biggest columns first, so money/quantity columns win over ratings or codes
    nums.sort(key=lambda c: abs(float(df[c].sum())), reverse=True)
    cats = [c for c in df.columns
            if c not in df.select_dtypes("number").columns and 2 <= df[c].nunique() <= 40
            and df[c].nunique() < n and "id" not in str(c).lower()]
    # quantity / money columns make sense to add up; prices, ratings and unit costs do not
    skip = ("price", "rating", "per_", "per ", "score", "percent", "pct", "rate")
    sums = [c for c in nums if not any(k in str(c).lower() for k in skip)]

    lines = [f"TOTAL ROWS: {n}", f"COLUMNS: {', '.join(map(str, df.columns))}"]
    if nums:
        lines.append("NUMERIC COLUMNS (computed over ALL rows):")
        for c in nums[:8]:
            lines.append(f"  {c}: sum={_fmt(df[c].sum())}, mean={_fmt(df[c].mean())}, "
                         f"min={_fmt(df[c].min())}, max={_fmt(df[c].max())}")
    for cat in cats[:6]:
        for num in sums[:4]:
            top = df.groupby(cat)[num].sum().sort_values(ascending=False).head(10)
            lines.append(f"SUM OF {num} BY {cat}: "
                         + "; ".join(f"{k}={_fmt(v)}" for k, v in top.items()))
    lines.append("FIRST ROWS:\n" + df.head(8).to_csv(index=False))
    return "\n".join(lines)


build_profile = _build_profile


def _prompt_data(text: str, filename: str, limit: int) -> str:
    profile = _build_profile(text)
    if profile:
        return (f"Filename: {filename}\n\nDATA PROFILE (exact figures computed from every row; "
                f"use these numbers as they are and do not recompute totals):\n{profile[:limit * 2]}")
    return f"Filename: {filename}\n\nData (first {limit} characters only):\n{text[:limit]}"


def generate_summary(text: str, filename: str) -> Dict:
    user = _prompt_data(text, filename, 4000)
    try:
        data, provider = _call_with_fallback(SUMMARY_PROMPT, user, 800, _parse_summary)
        logger.info("[MoGenAI] Summary generated via %s", provider)
        data["generated_by"] = provider
        return data
    except Exception as e:  # noqa: BLE001
        logger.error("[MoGenAI] Summary failed: %s", e)
        return {
            "headline": f"Data from {filename} loaded successfully",
            "key_metrics": [{"label": "Records", "value": str(len(text.splitlines())), "trend": "neutral"}],
            "top_insight": "Upload complete. AI analysis is temporarily unavailable.",
            "risk": "Automated analysis could not run.",
            "suggested_questions": [
                "What are the key trends in this data?",
                "Which category has the highest value?",
                "What is the overall performance summary?",
            ],
            "generated_by": "fallback-default",
            "error": str(e)[:300],
        }


def generate_charts(text: str, filename: str) -> List[Dict]:
    user = _prompt_data(text, filename, 3000)
    try:
        charts, provider = _call_with_fallback(CHART_PROMPT, user, 600, _parse_charts)
        logger.info("[MoGenAI] Charts generated via %s", provider)
        return charts
    except Exception as e:  # noqa: BLE001
        logger.error("[MoGenAI] Charts failed: %s", e)
        return []


def ask_question(chunks: List[str], question: str, profile: Optional[str] = None) -> Tuple[str, List[str]]:
    if not chunks:
        return "No relevant data found for this question.", []
    context = "\n---\n".join(f"[Chunk {i + 1}]: {c}" for i, c in enumerate(chunks))
    prefix = (f"DATA PROFILE (exact figures over all rows):\n{profile[:6000]}\n\n") if profile else ""
    user = f"{prefix}Data chunks:\n{context}\n\nQuestion: {question}"
    try:
        raw, provider = _call_with_fallback(SYSTEM_PROMPT, user, 600)
        logger.info("[MoGenAI] Answer generated via %s", provider)
        return _extract_sources(raw, len(chunks))
    except Exception as e:  # noqa: BLE001
        return (f"The AI providers are unavailable right now. Please try again shortly. "
                f"({str(e)[:160]})"), []