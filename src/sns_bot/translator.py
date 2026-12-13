"""Optional AI translation via Gemini REST API with transient retry."""

import logging

import httpx
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


class TransientGeminiError(RuntimeError):
    """Retryable Gemini API error (429 / 5xx)."""


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, (TransientGeminiError, httpx.TimeoutException, httpx.NetworkError))


@retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=6),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _call_gemini(
    http_client: httpx.Client,
    url: str,
    api_key: str,
    payload: dict,
) -> dict:
    resp = http_client.post(
        url,
        headers={"x-goog-api-key": api_key},
        json=payload,
        timeout=20.0,
    )
    if resp.status_code == 429 or resp.status_code >= 500:
        raise TransientGeminiError(f"Gemini HTTP {resp.status_code}")
    resp.raise_for_status()
    return resp.json()


def translate_text(
    text: str,
    api_key: str | None,
    model: str,
    target_lang: str,
    http_client: httpx.Client,
) -> str | None:
    """Translate text into target_lang using Gemini, returning None on skip or error."""
    cleaned = text.strip()
    if not cleaned or not api_key:
        return None

    prompt = (
        f"Translate the following K-pop idol SNS post naturally into {target_lang}. "
        "Keep the tone warm/casual, preserve line breaks and emojis. "
        "Return ONLY the translated text. If it is already in the target language or only "
        "emojis/numbers/punctuation, reply with exactly: SKIP\n\n"
        f"{cleaned}"
    )

    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2},
    }

    try:
        data = _call_gemini(http_client, url, api_key, payload)
        candidates = data.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        translated = "".join(p.get("text", "") for p in parts).strip()
        if not translated or translated.upper() == "SKIP":
            return None
        return translated
    except (TransientGeminiError, httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("Gemini translation failed (falling back to original text): %s", exc)
        return None
