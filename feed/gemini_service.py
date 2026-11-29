"""
Сервісний модуль для взаємодії з Google Gemini API.
Забезпечує автоматичний аналіз та попереднє оцінювання робіт учнів за критеріями НУШ.
Підтримує читання файлів без розширення, Word/PDF документів, коду, електронних таблиць,
презентацій, зображень, архівів та інтернет-посилань.
"""

import os
import math
import json
import base64
import mimetypes
import urllib.request
import urllib.error
from urllib.parse import urlparse
import html
from html.parser import HTMLParser
import re
import time
import random
import zipfile
import tarfile
import xml.etree.ElementTree as ET
import subprocess
import tempfile
import glob
import shutil
import logging
from django.utils import timezone
from .models import (AISettings, Submission, DEFAULT_NUS_SYSTEM_PROMPT,
                     DEFAULT_NUS_GR_SYSTEM_PROMPT, DEFAULT_TRADITIONAL_SYSTEM_PROMPT,
                     AICriteriaPreset)
from .duplicate_detector import check_submission_duplicates, get_normalized_file_content
from .document_parsers import parse_drawingml_chart_xml, format_python_pptx_chart_info

from .ai_privacy import private_assessment
from .ai_transport import guarded_http, configured_call, retry_after
from .ai_metrics import timed
from . import ai_prompting
from .ai_diff import build_line_diff

logger = logging.getLogger(__name__)

GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
OPENAI_API_BASE_URL = "https://api.openai.com/v1"
DEEPSEEK_API_BASE_URL = "https://api.deepseek.com"
GROQ_API_BASE_URL = "https://api.groq.com/openai/v1"
OPENROUTER_API_BASE_URL = "https://openrouter.ai/api/v1"
CLOUDFLARE_API_BASE_URL = "https://api.cloudflare.com/client/v4/accounts"

DEFAULT_MODELS_BY_PROVIDER = {
    'gemini': ['gemini-3.6-flash', 'gemini-3.1-flash-lite', 'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-flash-latest', 'gemini-3.1-pro-preview'],
    'openai': ['gpt-4o-mini', 'gpt-4o', 'gpt-4-turbo', 'o3-mini'],
    'deepseek': ['deepseek-flash', 'deepseek-v4-pro'],
    'groq': ['openai/gpt-oss-120b', 'openai/gpt-oss-20b'],
    'openrouter': ['google/gemini-2.5-flash', 'deepseek/deepseek-chat', 'openai/gpt-4o-mini', 'anthropic/claude-3.5-sonnet'],
    'cloudflare': ['@cf/meta/llama-3.3-70b-instruct', '@cf/meta/llama-3.1-8b-instruct', '@cf/meta/llama-3.2-11b-vision-instruct', '@cf/deepseek-ai/deepseek-r1-distill-qwen-32b'],
    'custom': ['llama3.2', 'mistral', 'qwen2.5'],
}


def get_default_model_for_provider(provider):
    """Повертає рекомендовану модель за замовчуванням для обраного провайдера."""
    prov = (provider or 'gemini').lower().strip()
    models = DEFAULT_MODELS_BY_PROVIDER.get(prov, [])
    return models[0] if models else 'gemini-3.6-flash'


def get_ai_settings():
    """Повертає глобальні налаштування ШІ."""
    return AISettings.get_solo()


_HTTP_POOL = None


def _get_http_pool():
    global _HTTP_POOL
    if _HTTP_POOL is None:
        try:
            import urllib3
            _HTTP_POOL = urllib3.PoolManager(
                num_pools=10,
                maxsize=20,
                headers={'Accept-Encoding': 'gzip, deflate'}
            )
        except Exception:
            _HTTP_POOL = False
    return _HTTP_POOL


def _read_api_body(response, deadline):
    """Read available bytes so whitespace keepalives cannot extend a job forever."""
    parts = []
    if hasattr(response, 'read1'):
        def chunks():
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    return
                yield chunk
        incoming = chunks()
    else:
        incoming = response.stream(amt=65536, decode_content=True)
    for chunk in incoming:
        if time.monotonic() >= deadline:
            raise TimeoutError('Перевищено загальний час очікування відповіді API; повторний POST не здійснювався.')
        parts.append(chunk)
    if time.monotonic() >= deadline:
        raise TimeoutError('Перевищено загальний час очікування відповіді API; повторний POST не здійснювався.')
    return b''.join(parts)


@guarded_http
def _http_post_json(url, payload_dict, headers=None, timeout=30):
    """
    Виконує HTTP POST запит із JSON тілом через пул з'єднань urllib3 (з Keep-Alive та gzip)
    або fallback на вбудований urllib з підтримкою кастомних заголовків.
    Повертає (status_code: int, response_data: dict | None, response_text: str).
    """
    from .ai_payload import encode_payload
    from .changelog import SITE_VERSION
    json_bytes = encode_payload(payload_dict)
    deadline = time.monotonic() + float(timeout)
    from .ai_payload import OPENROUTER_MAX_REQUEST_BYTES
    if urlparse(url).hostname == 'openrouter.ai' and len(json_bytes) > OPENROUTER_MAX_REQUEST_BYTES:
        message = (f'Повний запит після стиснення має {len(json_bytes)/1_000_000:.2f} МБ; '
                   f'безпечна межа OpenRouter — {OPENROUTER_MAX_REQUEST_BYTES/1_000_000:.2f} МБ. '
                   'Сторінки та об’єкти не вилучено. Використайте наступну модель іншого постачальника '
                   'у черзі або розділіть матеріал на окремі завдання.')
        return 413, {'error': {'message': message}, '_schoolnet_local_preflight': True}, message
    req_headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'Accept': 'application/json',
        'User-Agent': f'SchoolNet/{SITE_VERSION}'
    }
    if headers:
        req_headers.update(headers)

    pool = _get_http_pool()
    if pool:
        try:
            resp = pool.request(
                'POST',
                url,
                body=json_bytes,
                headers=req_headers,
                timeout=float(timeout),
                retries=False,
                preload_content=False
            )
            try:
                status = resp.status
                body_text = _read_api_body(resp, deadline).decode('utf-8', errors='replace')
            except Exception:
                resp.close()
                raise
            finally:
                resp.release_conn()
            _capture_quota_headers(getattr(resp, 'headers', {}), status)
            try:
                data = json.loads(body_text)
                if status == 429:
                    data = retry_after(data, getattr(resp, 'headers', {}))
                return status, data, body_text
            except json.JSONDecodeError:
                return status, None, body_text
        except Exception as exc:
            # A timeout may follow a processed request. Do not resend it through
            # another transport; the model queue owns the next attempt.
            raise Exception(f'Мережева помилка підключення: {exc}') from exc

    req = urllib.request.Request(
        url,
        data=json_bytes,
        headers=req_headers,
        method='POST'
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            _capture_quota_headers(getattr(resp, 'headers', {}), status)
            body_bytes = _read_api_body(resp, deadline)
            body_text = body_bytes.decode('utf-8', errors='replace')
            try:
                data = json.loads(body_text)
                if status == 429:
                    data = retry_after(data, getattr(resp, 'headers', {}))
                return status, data, body_text
            except json.JSONDecodeError:
                return status, None, body_text
    except urllib.error.HTTPError as e:
        status = e.code
        _capture_quota_headers(e.headers, status)
        err_bytes = _read_api_body(e, deadline)
        err_text = err_bytes.decode('utf-8', errors='replace')
        try:
            err_data = json.loads(err_text)
            if status == 429:
                err_data = retry_after(err_data, e.headers)
            return status, err_data, err_text
        except json.JSONDecodeError:
            return status, None, err_text
    except urllib.error.URLError as e:
        raise Exception(f"Мережева помилка підключення: {e.reason}")


def _normalize_chat_error(status, data):
    """OpenRouter can return HTTP 200 with an upstream error, even partial JSON."""
    if not isinstance(data, dict):
        return status, data
    error = data.get('error')
    choices = data.get('choices') or []
    if not error and choices and isinstance(choices[0], dict):
        error = choices[0].get('error')
        if not error and choices[0].get('finish_reason') == 'error':
            error = {'code': 502, 'message': 'Постачальник перервав формування відповіді.'}
    if not error:
        return status, data
    if not isinstance(error, dict):
        error = {'message': str(error)}
    try:
        effective = int(error.get('code'))
    except (ValueError, TypeError):
        effective = 502 if status == 200 else status
    if not 400 <= effective <= 599:
        effective = 502 if status == 200 else status
    return effective, dict(data, error=error, _schoolnet_http_status=status)


def clean_model_name(name, provider='gemini'):
    """Очищує та нормалізує назву моделі."""
    if not name:
        return get_default_model_for_provider(provider)
    name = name.strip()
    if (provider or 'gemini').lower() == 'gemini':
        if name.startswith('models/'):
            name = name[7:]
    return name


def get_provider_endpoint(provider, model_name=None, api_key=None, custom_url=None):
    """
    Повертає (url: str, headers: dict, actual_model: str) для обраного ШІ-провайдера.
    """
    headers = {}
    provider = (provider or 'gemini').lower().strip()
    model = clean_model_name(model_name or get_default_model_for_provider(provider), provider=provider)

    if provider == 'gemini':
        url = f"{GEMINI_API_BASE_URL}/{model}:generateContent?key={api_key}"
        return url, headers, model

    # OpenAI-сумісні провайдери
    if api_key:
        headers['Authorization'] = f"Bearer {api_key.strip()}"

    if provider == 'openai':
        url = f"{OPENAI_API_BASE_URL}/chat/completions"
    elif provider == 'deepseek':
        url = f"{DEEPSEEK_API_BASE_URL}/chat/completions"
    elif provider == 'groq':
        url = f"{GROQ_API_BASE_URL}/chat/completions"
    elif provider == 'openrouter':
        url = f"{OPENROUTER_API_BASE_URL}/chat/completions"
        headers['HTTP-Referer'] = 'https://schoolnet.local'
        headers['X-Title'] = 'SchoolNet Education AI'
    elif provider == 'cloudflare':
        account_id = ''
        c_url = (custom_url or '').strip()
        if c_url:
            if c_url.startswith(('http://', 'https://')):
                base = c_url.rstrip('/')
                if not base.endswith('/chat/completions'):
                    url = f"{base}/chat/completions" if base.endswith('/v1') else f"{base}/v1/chat/completions"
                else:
                    url = base
                return url, headers, model
            else:
                account_id = c_url
        if not account_id and api_key and ':' in api_key:
            account_id, api_key = api_key.split(':', 1)
            headers['Authorization'] = f"Bearer {api_key.strip()}"
        if not account_id:
            account_id = os.environ.get('CLOUDFLARE_ACCOUNT_ID', '').strip()
        url = f"{CLOUDFLARE_API_BASE_URL}/{account_id}/ai/v1/chat/completions"
    elif provider == 'custom':
        base = (custom_url or 'http://localhost:11434/v1').strip().rstrip('/')
        if not base.endswith('/chat/completions'):
            url = f"{base}/v1/chat/completions" if not urlparse(base).path else f"{base}/chat/completions"
        else:
            url = base
    else:
        url = f"{GEMINI_API_BASE_URL}/{model}:generateContent?key={api_key}"

    return url, headers, model


def log_ai_request_metric(model_name, provider='gemini', action='evaluation', status_code=200, is_success=True, data=None, latency_ms=0, connection_id=None):
    """
    Фіксує кожен виклик API ШІ у AIRequestLog разом із лічильниками токенів
    (Prompt, Candidates/Completion, Total) для точного розрахунку RPM, RPD та аналітики за період.
    """
    try:
        from .models import AIRequestLog
        from .ai_request_metadata import parse_usage
        usage = parse_usage(data)

        AIRequestLog.objects.create(
            model_name=str(model_name or '')[:100],
            provider=str(provider or 'gemini')[:50],
            connection_id=str(connection_id or '')[:64],
            action=str(action or 'evaluation')[:100],
            status_code=int(200 if status_code is None else status_code),
            is_success=bool(is_success),
            prompt_tokens=usage['prompt_tokens'] or 0,
            completion_tokens=usage['completion_tokens'] or 0,
            total_tokens=usage['total_tokens'] or 0,
            usage_reported=usage['total_tokens'] is not None,
            latency_ms=int(latency_ms or 0)
        )
    except Exception:
        pass


def _capture_quota_headers(headers, status):
    """Optional quota metadata hook; must not break an assessment."""
    try:
        from .ai_transport import capture_quota_headers
        capture_quota_headers(headers, status)
    except (ImportError, AttributeError):
        return


def _raw_call_ai_api(prompt_text, system_prompt="", inline_media=None, provider="gemini", api_key="", model_name="", custom_url="", temperature=0.2, max_output_tokens=3500, timeout=35, json_mode=False, thinking_budget=None, seed=None, manifest=None, image_px=None):
    provider = (provider or 'gemini').lower().strip()
    from django.conf import settings as django_settings
    from .ai_privacy import outbound, PrivacyBlocked
    if provider not in django_settings.AI_PRIVACY_ALLOWED_PROVIDERS:
        return 0, None, 'Постачальник не дозволений політикою приватності.', {'_schoolnet_local_preflight': True}
    try:
        prompt_text, system_prompt, inline_media = outbound(prompt_text, system_prompt or '', inline_media)
    except PrivacyBlocked as error:
        return 0, None, str(error), {'_schoolnet_local_preflight': True, '_schoolnet_privacy_blocked': True}
    system_prompt = system_prompt or ''
    # A readable text extract does not prove that diagrams, examples and
    # formatting in teacher/rubric media are redundant. Only exact evidence
    # deduplication below may remove a visual copy.
    _text_only_groq = ('openai/gpt-oss-120b', 'openai/gpt-oss-20b')
    if provider == 'groq' and inline_media and clean_model_name(model_name, provider) in _text_only_groq:
        return 415, None, 'Модель не підтримує потрібні візуальні докази; оберіть мультимодальну модель.', {'_schoolnet_local_preflight': True}
    upload_media = [item for item in (inline_media or [])
                    if isinstance(item, dict) and item.get('upload_path')]
    inline_media = [item for item in (inline_media or [])
                    if not (isinstance(item, dict) and item.get('upload_path'))]
    if upload_media and provider != 'gemini':
        return 415, None, ('Медіа завелике для цього провайдера; потрібен Gemini File API. '
                           'Докази збережено.'), {'_schoolnet_local_preflight': True}
    if upload_media:
        from .ai_files import validate_upload_media
        violation = validate_upload_media(upload_media)
        if violation:
            return violation[0], None, violation[1], {'_schoolnet_local_preflight': True}
    from .ai_context import media_for_provider
    from .ai_payload import optimize_media
    try:
        # The free router selects vision models from image input. Native PDF
        # processing unnecessarily restricts that pool; send actual page images.
        media_provider = 'openai' if provider == 'openrouter' and clean_model_name(model_name, provider) == 'openrouter/free' else provider
        inline_media = media_for_provider(inline_media or [], media_provider)
        inline_media = optimize_media(inline_media, provider, image_px)
    except Exception:
        return 0, None, 'Не вдалося прочитати всі візуальні матеріали для цього провайдера. Спробуйте PDF-сумісну модель.', None
    if manifest is not None:
        from .ai_payload import payload_manifest
        manifest.update(payload_manifest(prompt_text, system_prompt, inline_media, provider, model_name))
        manifest['uploads'] = len(upload_media)
    # Final guard after PDF/Office adaptation and image optimization. The
    # evaluation loop also preflights, but this layer must be independently
    # safe: a wrong count here used to produce Cloudflare 400 "too many images"
    # and text-only 400 "not a multimodal model".
    from .ai_payload import media_guard_error
    guard = media_guard_error(inline_media, provider, model_name)
    if guard:
        status, message = guard
        return status, None, message, {'_schoolnet_local_preflight': True}
    # Never drop visual evidence to fit a model's image limit.
    if provider == 'groq' and clean_model_name(model_name, provider) == 'qwen/qwen3.8-27b' and len(inline_media) > 3:
        return 413, None, 'Модель допускає лише 3 зображення; усі докази збережено для іншої моделі.', {'_schoolnet_local_preflight': True}

    if provider == 'groq':
        from .ai_payload import groq_output_budget
        max_output_tokens = groq_output_budget(clean_model_name(model_name, provider),
                                               prompt_text, system_prompt or '', inline_media, max_output_tokens)

    url, headers, model = get_provider_endpoint(provider, model_name=model_name, api_key=api_key, custom_url=custom_url)

    if provider == 'gemini':
        from .ai_files import delete_gemini_file
        uploaded_names = []

        def _perform_gemini_request():
            # Збільшений таймаут для Gemini для запобігання read timeouts (рекомендація: >= 50с)
            gemini_timeout = max(timeout, 60) if timeout <= 35 else max(timeout, 60)

            parts = []
            if prompt_text and str(prompt_text).strip():
                parts.append({"text": str(prompt_text).strip()})

            _GEMINI_ALLOWED_MIMES = {
                'image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif',
                'application/pdf', 'audio/mp3', 'audio/mpeg', 'audio/wav', 'audio/ogg',
                'audio/mp4', 'audio/aac', 'audio/flac', 'audio/aiff',
                'video/mp4', 'video/webm', 'video/quicktime', 'video/3gpp', 'video/ogg',
                'text/plain', 'text/csv', 'text/html'
            }

            if inline_media:
                for item in inline_media:
                    if not isinstance(item, dict):
                        continue
                    if item.get("source") and str(item["source"]).strip():
                        parts.append({"text": str(item["source"]).strip()})
                    m_type = (item.get("mime_type") or '').lower().strip()
                    b64_data = (item.get("data") or '').strip()
                    if b64_data.startswith('data:'):
                        b64_data = re.sub(r'^data:[^;]+;base64,', '', b64_data)

                    # Перевіряємо валідність MIME-типу та наявність даних перед додаванням
                    if m_type in _GEMINI_ALLOWED_MIMES and b64_data:
                        parts.append({
                            "inlineData": {
                                "mimeType": m_type,
                                "data": b64_data
                            }
                        })

            if upload_media:
                from .ai_files import (FileApiError, delete_gemini_file, upload_gemini_file,
                                       wait_gemini_file)
                try:
                    for item in upload_media:
                        info = upload_gemini_file(item['upload_path'], item['mime_type'], api_key,
                                                  item.get('source', ''))
                        wait_gemini_file(info['name'], api_key)
                        uploaded_names.append(info['name'])
                        parts.append({'file_data': {'mime_type': info['mime_type'],
                                                    'file_uri': info['uri']}})
                except FileApiError as error:
                    for name in uploaded_names:
                        delete_gemini_file(name, api_key)
                    return 503, None, f'Не вдалося завантажити медіа у Gemini File API: {error}', {
                        '_schoolnet_local_preflight': True}

            # Gemini API вимагає непорожній список parts у contents
            if not parts:
                parts = [{"text": (prompt_text or "").strip() or "Оціни надані матеріали."}]

            generation_config = {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens
            }
            if seed is not None:
                generation_config["seed"] = seed
            if thinking_budget is not None:
                generation_config["thinkingConfig"] = {"thinkingBudget": thinking_budget}
            if json_mode:
                generation_config["responseMimeType"] = "application/json"

            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": parts
                    }
                ],
                "generationConfig": generation_config
            }
            if system_prompt and str(system_prompt).strip():
                payload["systemInstruction"] = {
                    "parts": [{"text": str(system_prompt).strip()}]
                }

            from .ai_compatibility import GeminiOptions
            api_options = GeminiOptions(url, model)
            api_options.apply(payload)

            def _log_gemini_400(err_text, cur_payload):
                try:
                    debug_payload = {
                        "contents_count": len(cur_payload.get("contents", [])),
                        "parts_types": [
                            "text" if "text" in p else f"inlineData({p.get('inlineData', {}).get('mimeType')})"
                            for p in cur_payload.get("contents", [{}])[0].get("parts", [])
                        ],
                        "has_system": bool(cur_payload.get("systemInstruction")),
                        "gen_config": cur_payload.get("generationConfig"),
                    }
                    logger.warning("Gemini 400 Invalid Argument | Payload structure: %s", debug_payload)
                except Exception:
                    pass

            try:
                status_code, data, text = _http_post_json(url, payload, headers=headers, timeout=gemini_timeout)

                # Каскадне відновлення при 400 (Invalid argument).
                # Gemini часто повертає загальне "Request contains an invalid argument."
                # без назви поля, або скаржиться на конкретну опцію ("thinkingConfig is
                # not supported"). У таких випадках має сенс прибрати необов'язкові
                # опції (thinkingConfig / responseMimeType / systemInstruction).
                # Але помилки, що стосуються самої моделі, ключа чи квоти (invalid model,
                # not found, permission, api key, quota, billing, location), НЕ пов'язані
                # з формою запиту — повтор із видозміненим payload лише марнує квоту й
                # час, тому їх не чіпаємо.
                _err_lower = (text or "").lower()

                def _recoverable_400(err_text):
                    """True, якщо 400 можна спробувати виправити зміною опцій запиту."""
                    low = (err_text or "").lower()
                    # Помилки про модель/ключ/квоту — не лікуються зміною опцій.
                    if any(w in low for w in (
                        "invalid model", "model not found", "model_not_found",
                        "does not exist", "permission", "forbidden", "api key",
                        "api_key", "unauthenticated", "quota", "billing",
                        "location", "unsupported model", "deprecated",
                    )):
                        return False
                    # Порожнє або загальне повідомлення — пробуємо відновлення.
                    if not low.strip():
                        return True
                    # Явна скарга на опцію запиту — пробуємо відновлення.
                    if any(w in low for w in (
                        "invalid argument", "invalid_argument", "bad request",
                        "invalid request", "malformed", "not supported",
                        "unsupported", "unknown field", "unknown name",
                        "thinkingconfig", "responsemimetype", "systeminstruction",
                    )):
                        return True
                    return False

                _generic_invalid = status_code == 400 and _recoverable_400(text)

                # 1. Повтор без seed, якщо конкретна Gemini-модель його не приймає.
                if _generic_invalid and "seed" in payload.get("generationConfig", {}):
                    _log_gemini_400(text, payload)
                    api_options.remember("seed", payload["generationConfig"]["seed"])
                    del payload["generationConfig"]["seed"]
                    status_code, data, text = _http_post_json(url, payload, headers=headers, timeout=gemini_timeout)
                    _generic_invalid = status_code == 400 and _recoverable_400(text)

                # 2. Повтор без thinkingConfig (thinkingBudget=0 часто відхиляється
                #    моделями, що вимагають мінімальний бюджет міркувань).
                if _generic_invalid and "thinkingConfig" in payload.get("generationConfig", {}):
                    _log_gemini_400(text, payload)
                    api_options.remember("thinkingConfig", payload["generationConfig"]["thinkingConfig"])
                    del payload["generationConfig"]["thinkingConfig"]
                    status_code, data, text = _http_post_json(url, payload, headers=headers, timeout=gemini_timeout)
                    _generic_invalid = status_code == 400 and _recoverable_400(text)

                # 2. Повтор без responseMimeType, якщо модель не підтримує JSON mode
                if _generic_invalid and "responseMimeType" in payload.get("generationConfig", {}):
                    _log_gemini_400(text, payload)
                    api_options.remember("responseMimeType", payload["generationConfig"]["responseMimeType"])
                    del payload["generationConfig"]["responseMimeType"]
                    status_code, data, text = _http_post_json(url, payload, headers=headers, timeout=gemini_timeout)
                    _generic_invalid = status_code == 400 and _recoverable_400(text)

                # 3. Повтор без окремого systemInstruction (вбудовуємо в user prompt)
                if _generic_invalid and "systemInstruction" in payload:
                    _log_gemini_400(text, payload)
                    api_options.remember("systemInstruction", None)
                    sys_text = payload.pop("systemInstruction", {}).get("parts", [{}])[0].get("text", "")
                    if sys_text and payload.get("contents") and payload["contents"][0].get("parts"):
                        first_part = payload["contents"][0]["parts"][0]
                        if "text" in first_part:
                            first_part["text"] = f"[SYSTEM INSTRUCTION]\n{sys_text}\n\n[USER REQUEST]\n{first_part['text']}"
                        else:
                            payload["contents"][0]["parts"].insert(0, {"text": f"[SYSTEM INSTRUCTION]\n{sys_text}"})
                    status_code, data, text = _http_post_json(url, payload, headers=headers, timeout=gemini_timeout)

                if status_code == 400:
                    _log_gemini_400(text, payload)

                if status_code == 200 and data:
                    candidates = data.get('candidates', [])
                    if candidates:
                        cand = candidates[0]
                        if cand.get('finishReason') == 'MAX_TOKENS':
                            return status_code, '', 'MAX_TOKENS: відповідь неповна; оцінку не збережено.', data
                        c_parts = cand.get('content', {}).get('parts', [])
                        if c_parts:
                            # Фільтруємо частини роздумів ШІ (thinking)
                            text_parts = [p.get('text', '') for p in c_parts if not p.get('thought')]
                            if not text_parts:
                                text_parts = [p.get('text', '') for p in c_parts]
                            raw_reply = "\n".join([t for t in text_parts if t]).strip()
                            if raw_reply:
                                return status_code, raw_reply, None, data

                        finish_reason = cand.get('finishReason', '')
                        if finish_reason == 'MAX_TOKENS':
                            return status_code, "", "Модель досягла ліміту токенів (MAX_TOKENS) під час формування відповіді. Збільште ліміт вихідних токенів.", data
                        elif finish_reason == 'SAFETY':
                            return status_code, "", "Відповідь заблоковано фільтром безпеки Gemini (SAFETY)", data
                    return status_code, "", "Порожня відповідь від Gemini", data
                else:
                    err_data = data or {}
                    err_msg = api_error_message(err_data, text, api_key)
                    return status_code, None, err_msg, data
            except Exception as e:
                return 0, None, str(e), None

        try:
            return _perform_gemini_request()
        finally:
            for _uploaded_name in uploaded_names:
                delete_gemini_file(_uploaded_name, api_key)

    else:
        # OpenAI Chat Completions формат
        def post_chat(payload):
            status, data, text = _http_post_json(url, payload, headers=headers, timeout=timeout)
            status, data = _normalize_chat_error(status, data)
            return status, data, text

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        user_content = []
        if prompt_text:
            user_content.append({"type": "text", "text": prompt_text})

        if inline_media:
            for item in inline_media:
                if item.get("source"):
                    user_content.append({"type": "text", "text": item["source"]})
                if provider == 'openrouter' and item['mime_type'] == 'application/pdf':
                    user_content.append({'type':'file','file':{
                        'filename':f'document-{len(user_content)}.pdf',
                        'file_data':f"data:application/pdf;base64,{item['data']}"}})
                else:
                    raw_b64 = str(item.get('data') or '').strip()
                    if raw_b64.startswith('data:'):
                        raw_b64 = raw_b64.split(',', 1)[-1].strip()
                    user_content.append({
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{item['mime_type']};base64,{raw_b64}"
                        }
                    })

        # Якщо немає зображень, передаємо простий рядок для максимальної сумісності
        if not inline_media:
            messages.append({"role": "user", "content": prompt_text})
        else:
            messages.append({"role": "user", "content": user_content})

        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_output_tokens,
        }
        if seed is not None and provider in ('openai', 'groq', 'openrouter', 'deepseek', 'custom'):
            payload['seed'] = seed
        if provider == 'groq':
            payload['max_completion_tokens'] = payload.pop('max_tokens')
            if thinking_budget == 0:
                if model == 'qwen/qwen3.8-27b':
                    payload['reasoning_effort'] = 'none'
                elif model in _text_only_groq:
                    payload['reasoning_effort'] = 'low'
        if provider == 'openrouter' and thinking_budget == 0 and model not in ('openrouter/free', 'openrouter/auto'):
            # Dynamic routers may select a backend with mandatory reasoning.
            # Let that backend choose its defaults instead of forcing a 400.
            payload['reasoning'] = {'enabled': False}
        if provider == 'openrouter' and any(item['mime_type'] == 'application/pdf' for item in inline_media):
            # OCR fallback can silently omit graphics. Require the complete file.
            payload['plugins'] = [{'id':'file-parser','pdf':{'engine':'native'}}]

        # Спроба з response_format, якщо ввімкнено json_mode
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        try:
            status_code, data, text = post_chat(payload)

            # An explicit model may also require reasoning. A rejected 400 has
            # no assessment to save; retry once with the backend's defaults.
            if (status_code == 400 and provider == 'openrouter'
                    and payload.get('reasoning', {}).get('enabled') is False):
                error_text = api_error_message(data or {}, text, api_key).lower()
                if 'reasoning' in error_text and any(term in error_text for term in ('mandatory', 'cannot be disabled', 'required')):
                    payload.pop('reasoning')
                    status_code, data, text = post_chat(payload)

            # Якщо провайдер не приймає seed, повторюємо без нього (не для помилок ліміту контексту).
            from .ai_concurrency import is_context_limit_error as _is_ctx_err
            if status_code == 400 and 'seed' in payload and not _is_ctx_err(status_code, text):
                payload.pop('seed', None)
                status_code, data, text = post_chat(payload)

            # Якщо endpoint не підтримує response_format (400), пробуємо повторити без нього
            if status_code == 400 and json_mode and ('response_format' in text or 'json_object' in text):
                del payload["response_format"]
                status_code, data, text = post_chat(payload)

            # Якщо OpenRouter або провайдер моделі не підтримує native PDF type: 'file' (400/501),
            # конвертуємо PDF у візуальні зображення сторінок і повторюємо
            if status_code in (400, 501) and provider == 'openrouter' and any(item.get('mime_type') == 'application/pdf' for item in (inline_media or [])):
                if any(kw in text.lower() for kw in ('unknown part type: file', 'part type', 'file-parser', 'pdf', 'did not match any variant')):
                    from .ai_context import media_for_provider
                    converted_media = media_for_provider(inline_media, 'groq')
                    retry_user_content = []
                    if prompt_text:
                        retry_user_content.append({"type": "text", "text": prompt_text})
                    for item in converted_media:
                        if item.get("source"):
                            retry_user_content.append({"type": "text", "text": item["source"]})
                        retry_user_content.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{item['mime_type']};base64,{item['data']}"}
                        })
                    payload["messages"] = [{"role": "system", "content": system_prompt}] if system_prompt else []
                    payload["messages"].append({"role": "user", "content": retry_user_content})
                    payload.pop('plugins', None)
                    status_code, data, text = post_chat(payload)

            if status_code == 200 and data:
                choices = data.get('choices', [])
                if choices:
                    if choices[0].get('finish_reason') == 'length':
                        usage = data.get('usage') or {}
                        reasoning = (usage.get('completion_tokens_details') or {}).get('reasoning_tokens')
                        detail = f' Модель {data.get("model") or model}.'
                        if reasoning is not None:
                            detail += f' Токени міркувань: {reasoning}.'
                        return status_code, '', 'MAX_TOKENS: відповідь неповна; оцінку не збережено.' + detail, data
                    msg = choices[0].get('message', {})
                    if choices[0].get('finish_reason') == 'content_filter' or msg.get('refusal'):
                        return 403, '', 'Постачальник відмовив у відповіді або заблокував її фільтром вмісту; оцінку не збережено.', data
                    raw_reply = msg.get('content', '')
                    if isinstance(raw_reply, list):
                        raw_reply = '\n'.join(p.get('text', '') for p in raw_reply
                                              if isinstance(p, dict) and p.get('type') == 'text')
                    raw_reply = raw_reply.strip() if isinstance(raw_reply, str) else ''
                    if not raw_reply:
                        return status_code, '', 'Порожня кінцева відповідь від моделі (міркування не є результатом оцінювання).', data
                    return status_code, raw_reply, None, data
                return status_code, "", "Порожня відповідь від моделі", data
            else:
                err_data = data or {}
                err_msg = api_error_message(err_data, text, api_key)
                return status_code, None, err_msg, data
        except Exception as e:
            return 0, None, str(e), None


@configured_call
def call_ai_api(prompt_text, system_prompt="", inline_media=None, provider="gemini", api_key="", model_name="", custom_url="", temperature=0.2, max_output_tokens=3500, timeout=35, json_mode=False, thinking_budget=None, action="evaluation", connection_id=None, seed=None, manifest=None, image_px=None):
    """
    Універсальна функція для звернення до будь-якого ШІ-провайдера
    (Google Gemini, OpenAI, DeepSeek, Groq, OpenRouter, Custom/Ollama).
    Автоматично фіксує метрики запитів та використання токенів (RPM, RPD, токени).
    Повертає (status_code: int, response_text: str | None, error_message: str | None, raw_data: dict | None).
    """
    t_start = time.time()
    status_code, reply_text, err_msg, raw_data = _raw_call_ai_api(
        prompt_text=prompt_text,
        system_prompt=system_prompt,
        inline_media=inline_media,
        provider=provider,
        api_key=api_key,
        model_name=model_name,
        custom_url=custom_url,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        timeout=timeout,
        json_mode=json_mode,
        thinking_budget=thinking_budget,
        seed=seed,
        manifest=manifest,
        image_px=image_px
    )
    latency_ms = int((time.time() - t_start) * 1000)

    prov_norm = (provider or 'gemini').lower().strip()
    try:
        _, _, resolved_model = get_provider_endpoint(prov_norm, model_name=model_name, api_key=api_key, custom_url=custom_url)
    except Exception:
        resolved_model = model_name

    if not (isinstance(raw_data, dict) and raw_data.get('_schoolnet_local_preflight')):
        log_ai_request_metric(
            model_name=resolved_model or model_name or 'unknown',
            provider=prov_norm,
            action=action,
            status_code=status_code,
            is_success=(status_code == 200 and bool(reply_text) and not err_msg),
            data=raw_data,
            latency_ms=latency_ms,
            connection_id=connection_id
        )

    return status_code, reply_text, err_msg, raw_data


def log_ai_error(teacher=None, submission=None, assignment=None, action='evaluation',
                 provider='', model_name='', status_code=None, error_type='',
                 error_message='', prompt_preview='', raw_response='', failover_triggered=False,
                 connection_id=None):
    """Фіксує збій або помилку ШІ у базі даних (AIErrorLog) для журналу помилок ШІ."""
    try:
        from .models import AIErrorLog
        if submission and not assignment:
            assignment = submission.assignment
        if submission and not teacher:
            teacher = submission.teacher or (submission.assignment.teacher if submission.assignment else None)
        elif assignment and not teacher:
            teacher = assignment.teacher

        from .ai_privacy import diagnostic
        error_message = diagnostic(error_message)
        prompt_preview = ''
        raw_response = ''
        AIErrorLog.objects.create(
            teacher=teacher,
            submission=submission,
            assignment=assignment,
            action=action or 'evaluation',
            provider=str(provider or '')[:50],
            model_name=str(model_name or '')[:100],
            connection_id=str(connection_id or '')[:64],
            status_code=status_code,
            error_type=str(error_type or '')[:150],
            error_message=str(error_message)[:4000],
            prompt_preview=str(prompt_preview)[:2000] if prompt_preview else '',
            raw_response=str(raw_response)[:3000] if raw_response else '',
            failover_triggered=bool(failover_triggered),
        )
    except Exception:
        pass


def api_error_message(data, text='', api_key=''):
    """Preserve provider diagnostics, including gateway problem JSON, without secrets."""
    data = data if isinstance(data, dict) else {}
    error = data.get('error') or {}
    message = (error.get('message') or error.get('code')) if isinstance(error, dict) else str(error)
    message = message or data.get('detail') or data.get('title') or text or 'API не надав пояснення.'
    message = str(message)
    if api_key:
        message = message.replace(api_key, '[ключ приховано]')
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', message)).strip()[:700]


def test_ai_connection(provider=None, api_key=None, model_name=None, custom_url=None):
    """
    Перевіряє коректність API ключа та доступність вибраної моделі для вказаного або активного провайдера.
    Повертає (success: bool, message: str, model_used: str, provider_used: str).
    """
    settings = get_ai_settings()
    active_provider = settings.get_active_config()[0]
    prov = (provider or active_provider or 'gemini').lower().strip()
    config = settings.get_provider_config(prov)
    key = api_key.strip() if api_key is not None else (config['api_key'] if config else '')
    raw_model = (model_name or (config['model'] if config else '') or get_default_model_for_provider(prov)).strip()
    model = clean_model_name(raw_model, provider=prov)
    url = custom_url.strip() if custom_url is not None else (config['custom_url'] if config else '')
    if prov == 'custom' and not url:
        return False, 'Вкажіть Base URL власного API.', model, prov
    if prov == 'cloudflare' and not (url or os.environ.get('CLOUDFLARE_ACCOUNT_ID', '') or (key and ':' in key)):
        return False, 'Вкажіть Cloudflare Account ID або Base URL у налаштуваннях підключення.', model, prov

    if prov != 'custom' and not key:
        return False, f"API Key для {prov.title()} не вказано.", model, prov

    test_prompt = "Тест з'єднання. Напиши коротку відповідь: 'З'єднання зі SchoolNet AI успішне!'"
    status_code, reply_text, err_msg, _ = call_ai_api(
        prompt_text=test_prompt,
        provider=prov,
        api_key=key,
        model_name=model,
        custom_url=url,
        temperature=0.1,
        max_output_tokens=2048 if prov == 'custom' else 1000,
        timeout=90 if prov == 'custom' else 15,
        thinking_budget=0,
        action='test_connection'
    )

    if status_code == 200 and reply_text:
        return True, f"Успішно підключено! Відповідь моделі ({model}): {reply_text}", model, prov
    elif status_code == 401:
        return False, f"API відхилив автентифікацію (401). Перевірте ключ цього підключення. Причина: {api_error_message({}, err_msg, key)}", model, prov
    elif status_code == 403:
        return False, f"Доступ заборонено (403). Причина: {api_error_message({}, err_msg, key)}. Перевірте дозволи моделі/проєкту або блокування шлюзом; цей код сам по собі не означає недійсний ключ.", model, prov
    elif status_code == 429:
        return False, f"Перевищено ліміт запитів (429 Rate Limit) для {model}. Зачекайте або оберіть інше підключення в черзі.", model, prov
    elif status_code == 404:
        return False, f"Модель {model} не знайдена в API ({status_code}): {err_msg}", model, prov
    elif status_code == 400:
        return False, f"Помилка запиту API (400): {err_msg}", model, prov
    else:
        msg = err_msg or f"HTTP {status_code}"
        return False, f"Помилка підключення до {prov.title()} ({model}): {msg}", model, prov


def test_gemini_connection(api_key=None, model_name=None):
    """
    Перевіряє коректність API ключа та доступність вибраної моделі Google Gemini.
    (Збережено для зворотної сумісності).
    """
    success, message, model_used, _ = test_ai_connection(provider='gemini', api_key=api_key, model_name=model_name)
    return success, message, model_used


# ═══════════════════════════════════════════════════════════════════════════════
# УТИЛІТИ ДЛЯ ЧИТАННЯ ТА ВИДОБУВАННЯ КОНТЕНТУ З ФАЙЛІВ ТА ІНТЕРНЕТ-ПОСИЛАНЬ
# ═══════════════════════════════════════════════════════════════════════════════

class CleanHTMLTextExtractor(HTMLParser):
    """Видобуває структурований чистий текст із HTML, відкидаючи скрипти, стилі та службові теги."""
    def __init__(self):
        super().__init__()
        self.text_parts = []
        self.skip_tags = {'script', 'style', 'noscript', 'svg', 'head', 'meta', 'link', 'style'}
        self.current_tag_stack = []
        self.page_title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        self.current_tag_stack.append(t)
        if t == 'title':
            self._in_title = True
        if t in {'p', 'div', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'tr', 'blockquote', 'article', 'section'}:
            self.text_parts.append('\n')

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == 'title':
            self._in_title = False
        if self.current_tag_stack and self.current_tag_stack[-1] == t:
            self.current_tag_stack.pop()
        elif t in self.current_tag_stack:
            self.current_tag_stack.remove(t)
        if t in {'p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'tr', 'blockquote', 'article', 'section'}:
            self.text_parts.append('\n')

    def handle_data(self, data):
        if self._in_title:
            self.page_title += data.strip() + " "
        if any(tag in self.skip_tags for tag in self.current_tag_stack):
            return
        cleaned = data.strip()
        if cleaned:
            self.text_parts.append(data)

    def get_clean_text(self):
        full = ''.join(self.text_parts)
        # Очищення від надлишкових порожніх рядків
        lines = [line.strip() for line in full.splitlines() if line.strip()]
        return '\n'.join(lines)


def is_text_file(file_path, sample_size=16384):
    """
    Визначає, чи є файл текстовим (навіть якщо файл не має розширення).
    Перевіряє відсутність нульових байтів та коректність декодування в текст.
    """
    if not os.path.exists(file_path):
        return False
    try:
        file_size = os.path.getsize(file_path)
        if file_size == 0:
            return True

        with open(file_path, 'rb') as f:
            sample = f.read(sample_size)

        if not sample:
            return True

        # Наявність байта 0x00 зазвичай вказує на бінарний файл
        if b'\x00' in sample:
            return False

        # Спроба декодування в поширені текстові кодування
        for enc in ['utf-8', 'utf-8-sig', 'cp1251', 'windows-1251', 'latin-1']:
            try:
                decoded = sample.decode(enc)
                # Перевіряємо відсоток друкованих або пробільних символів
                printable_count = sum(1 for c in decoded if c.isprintable() or c in '\n\r\t ')
                if printable_count / max(len(decoded), 1) > 0.85:
                    return True
            except (UnicodeDecodeError, UnicodeError):
                continue

        return False
    except Exception:
        return False


def read_text_file(file_path, max_chars=60000):
    """
    Надійно зчитує вміст текстового файлу з автоматичним підбором кодування (UTF-8, CP1251 тощо).
    """
    for enc in ['utf-8-sig', 'utf-8', 'cp1251', 'windows-1251', 'cp866', 'iso-8859-5', 'latin-1']:
        try:
            with open(file_path, 'r', encoding=enc) as f:
                content = f.read(max_chars)
                return content
        except (UnicodeDecodeError, UnicodeError):
            continue
        except Exception:
            break

    try:
        with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read(max_chars)
    except Exception as e:
        return f"[Помилка читання файлу: {str(e)}]"


def extract_text_from_doc(file_path, max_chars=50000):
    """
    Видобуває текстовий вміст зі старого бінарного або RTF формату Word (.doc).
    """
    try:
        with open(file_path, 'rb') as f:
            data = f.read()

        # 1. Перевірка RTF формату
        if data.startswith(b'{\\rtf'):
            text = re.sub(r'\\\w+\s?', ' ', data.decode('latin-1', errors='ignore'))
            text = re.sub(r'[{}]', '', text)
            clean_lines = [l.strip() for l in text.splitlines() if l.strip()]
            return '\n'.join(clean_lines)[:max_chars]

        # 2. Видобування послідовностей UTF-16LE (OLE Compound Document)
        utf16_matches = re.findall(b'(?:[\x20-\x7e\x0a\x0d\x09\x04\x00-\xff]\x00){4,}', data)
        text_chunks = []
        for m in utf16_matches:
            try:
                decoded = m.decode('utf-16le').strip()
                if len(decoded) > 3 and not decoded.startswith(('Normal', 'Default', 'Heading', 'Table', 'Title', 'Font', 'Times', 'Arial', 'Calibri')):
                    text_chunks.append(decoded)
            except Exception:
                pass

        if text_chunks:
            return '\n'.join(text_chunks)[:max_chars]

        # 3. Видобування послідовностей ASCII / CP1251
        ascii_matches = re.findall(b'[\x20-\x7e\t\n\r\xc0-\xff]{6,}', data)
        ascii_chunks = []
        for m in ascii_matches:
            for enc in ['utf-8', 'cp1251', 'latin-1']:
                try:
                    s = m.decode(enc).strip()
                    if s and len(s) > 5:
                        ascii_chunks.append(s)
                        break
                except Exception:
                    pass

        if ascii_chunks:
            return '\n'.join(ascii_chunks)[:max_chars]

        return "[Документ .doc не містить розпізнаваного тексту або має складний бінарний формат]"
    except Exception as e:
        return f"[Помилка читання .doc файлу: {str(e)}]"


def extract_text_from_pdf(file_path, max_pages=40, max_chars=60000):
    """
    Видобуває текст із PDF файлу за допомогою бібліотеки pypdf.
    """
    try:
        import pypdf
        reader = pypdf.PdfReader(file_path)
        num_pages = len(reader.pages)
        pages_to_read = min(num_pages, max_pages)

        extracted_text = []
        for i in range(pages_to_read):
            page_text = reader.pages[i].extract_text() or ""
            if page_text.strip():
                extracted_text.append(f"--- Сторінка {i+1} ---\n{page_text.strip()}")

        full_text = "\n\n".join(extracted_text)
        if len(full_text) > max_chars:
            full_text = full_text[:max_chars] + f"\n\n[... показано перші {max_chars} символів з PDF]"

        return full_text if full_text.strip() else None
    except Exception:
        return None


def extract_text_from_odp_presentation(file_path, max_slides=1000, max_chars=10000000):
    """
    Видобуває детальну структуру, слайди, текст, таблиці, зображення та нотатки
    із презентацій OpenDocument Presentation (.odp).
    Форматує кожен слайд аналогічно до PowerPoint: «📽️ Слайд X/N: «Заголовок»».
    """
    try:
        import zipfile
        import xml.etree.ElementTree as ET

        if not os.path.exists(file_path) or not zipfile.is_zipfile(file_path):
            return ""

        with zipfile.ZipFile(file_path, 'r') as zf:
            if 'content.xml' not in zf.namelist():
                return ""
            xml_bytes = zf.read('content.xml')

        root = ET.fromstring(xml_bytes)
        pages = [elem for elem in root.iter() if elem.tag.endswith('page')]
        if not pages:
            texts = []
            for elem in root.iter():
                if elem.tag.endswith(('}p', '}h', '}span', '}a', '}table-cell')):
                    t = ''.join(elem.itertext()).strip()
                    if t and t not in texts:
                        texts.append(t)
            return '\n'.join(texts)[:max_chars]

        total_slides = len(pages)
        slides_text = []

        for idx, page in enumerate(pages, 1):
            if idx > max_slides:
                break

            title_text = ""
            p_lines = []
            img_c = 0
            tbl_c = 0
            notes_text = ""

            for elem in page.iter():
                tag = elem.tag.rsplit('}', 1)[-1]
                if tag == 'image':
                    img_c += 1
                elif tag == 'table':
                    tbl_c += 1
                elif tag == 'notes':
                    n_parts = [''.join(p.itertext()).strip() for p in elem.iter() if p.tag.endswith(('}p', '}h'))]
                    notes_text = ' '.join(p for p in n_parts if p).strip()

            for child in page.iter():
                if child.tag.endswith('notes'):
                    continue
                if child.tag.endswith(('}p', '}h')):
                    pt = ''.join(child.itertext()).strip()
                    if pt and pt not in p_lines and (not notes_text or pt not in notes_text):
                        if not title_text:
                            title_text = pt
                        else:
                            p_lines.append(f"• {pt}")

            slide_header = f"📽️ Слайд {idx}/{total_slides}"
            if title_text:
                slide_header += f": «{title_text}»"
            else:
                slide_header += ":"

            slide_lines = [slide_header] + p_lines
            visuals = []
            if img_c > 0:
                visuals.append(f"{img_c} ілюстрацій/зображень")
            if tbl_c > 0:
                visuals.append(f"{tbl_c} таблиць")
            if visuals:
                slide_lines.append(f"  [Візуальне оформлення слайда: {', '.join(visuals)}]")
            if notes_text:
                slide_lines.append(f"  [Нотатки доповідача: {notes_text}]")

            slides_text.append("\n".join(slide_lines))

        overview = f"Всього слайдів у презентації: {total_slides}."
        if total_slides > max_slides:
            overview += f" (Опрацьовано перші {max_slides} слайдів)."

        body = overview + "\n\n" + "\n\n".join(slides_text)
        return body[:max_chars]
    except Exception as e:
        return f"[Помилка читання презентації ODP: {e}]"


def extract_text_from_opendocument(file_path, max_chars=50000):
    """
    Видобуває текст з файлів OpenDocument (.odt, .ods, .odp) через стандартний zipfile та XML.
    Для презентацій .odp використовує детальну покадрову екстракцію слайдів.
    """
    ext_lower = os.path.splitext(file_path)[1].lower() if file_path else ""
    if ext_lower == '.odp':
        return extract_text_from_odp_presentation(file_path, max_chars=max_chars)
    try:
        with zipfile.ZipFile(file_path, 'r') as zf:
            if 'content.xml' not in zf.namelist():
                return None
            xml_bytes = zf.read('content.xml')
            root = ET.fromstring(xml_bytes)
            pages = [elem for elem in root.iter() if elem.tag.endswith('page')]
            if pages:
                return extract_text_from_odp_presentation(file_path, max_chars=max_chars)
            texts = []
            for elem in root.iter():
                if elem.tag.endswith(('}p', '}h', '}span', '}a', '}table-cell')):
                    if elem.text and elem.text.strip():
                        texts.append(elem.text.strip())
            return '\n'.join(texts)[:max_chars]
    except Exception:
        return None



def extract_images_from_docx(file_path, max_images=4, max_bytes_per_img=8 * 1024 * 1024):
    """
    Видобуває вбудовані зображення (скриншоти, фотографії розв'язків тощо)
    із документа Word (.docx), які зберігаються у zip-папці word/media/.
    Повертає список словників: [{'name': filename, 'mime_type': mime, 'data': base64_str, 'size_kb': float}].
    """
    extracted = []
    try:
        with zipfile.ZipFile(file_path, 'r') as z:
            media_files = [f for f in z.namelist() if f.startswith('word/media/')]
            img_exts = {
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg',
                '.webp': 'image/webp',
                '.bmp': 'image/bmp',
                '.gif': 'image/gif'
            }
            media_files.sort()
            for mf in media_files:
                ext = os.path.splitext(mf)[1].lower()
                if ext in img_exts:
                    info = z.getinfo(mf)
                    if 0 < info.file_size <= max_bytes_per_img:
                        data = z.read(mf)
                        b64 = base64.b64encode(data).decode('utf-8')
                        extracted.append({
                            'name': os.path.basename(mf),
                            'mime_type': img_exts[ext],
                            'data': b64,
                            'size_kb': len(data) / 1024
                        })
                        if len(extracted) >= max_images:
                            break
    except Exception:
        pass
    return extracted


def extract_images_from_odt(file_path, max_images=3, max_bytes_per_img=8 * 1024 * 1024):
    """
    Видобуває вбудовані зображення з файлу OpenDocument (.odt), що зберігаються в папці Pictures/.
    """
    extracted = []
    try:
        with zipfile.ZipFile(file_path, 'r') as z:
            media_files = [f for f in z.namelist() if f.startswith('Pictures/')]
            img_exts = {
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg',
                '.webp': 'image/webp',
                '.bmp': 'image/bmp',
                '.gif': 'image/gif'
            }
            media_files.sort()
            for mf in media_files:
                ext = os.path.splitext(mf)[1].lower()
                if ext in img_exts:
                    info = z.getinfo(mf)
                    if 0 < info.file_size <= max_bytes_per_img:
                        data = z.read(mf)
                        b64 = base64.b64encode(data).decode('utf-8')
                        extracted.append({
                            'name': os.path.basename(mf),
                            'mime_type': img_exts[ext],
                            'data': b64,
                            'size_kb': len(data) / 1024
                        })
                        if len(extracted) >= max_images:
                            break
    except Exception:
        pass
    return extracted


def extract_images_from_pptx(file_path, max_images=6, max_bytes_per_img=8 * 1024 * 1024):
    """
    Видобуває вбудовані зображення (слайди, схеми, фотографії, графіки)
    із презентації PowerPoint (.pptx), які зберігаються у zip-папці ppt/media/.
    Якщо вбудованих зображень немає або у презентації є створені діаграми,
    автоматично візуально рендерить слайди через LibreOffice + pdftoppm,
    щоб ШІ Gemini міг безпосередньо оцінити діаграми та оформлення.
    Повертає список словників: [{'name': filename, 'mime_type': mime, 'data': base64_str, 'size_kb': float}].
    """
    extracted = []
    has_charts = False
    try:
        target_path = file_path
        ext_lower = os.path.splitext(file_path)[1].lower() if file_path else ""
        if ext_lower == '.ppt' or not zipfile.is_zipfile(file_path):
            from .document_parsers import convert_ppt_to_pptx
            converted = convert_ppt_to_pptx(file_path)
            if converted and os.path.exists(converted):
                target_path = converted
            else:
                return []

        with zipfile.ZipFile(target_path, 'r') as z:
            chart_files = [f for f in z.namelist() if f.startswith('ppt/charts/')]
            has_charts = len(chart_files) > 0

            media_files = [f for f in z.namelist() if f.startswith('ppt/media/')]
            img_exts = {
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg',
                '.webp': 'image/webp',
                '.bmp': 'image/bmp',
                '.gif': 'image/gif',
                '.svg': 'image/svg+xml',
            }
            media_files.sort()
            for mf in media_files:
                ext = os.path.splitext(mf)[1].lower()
                if ext in img_exts:
                    info = z.getinfo(mf)
                    if 0 < info.file_size <= max_bytes_per_img:
                        data = z.read(mf)
                        b64 = base64.b64encode(data).decode('utf-8')
                        extracted.append({
                            'name': os.path.basename(mf),
                            'mime_type': img_exts[ext],
                            'data': b64,
                            'size_kb': len(data) / 1024
                        })
                        if len(extracted) >= max_images:
                            break
    except Exception:
        pass

    # Якщо растрових медіа-зображень немає або у презентації є діаграми — рендеримо візуальні слайди у PNG
    if (len(extracted) == 0 or has_charts) and len(extracted) < max_images:
        try:
            rendered_slides = render_presentation_to_images(file_path, max_pages=min(4, max_images - len(extracted)))
            for rs in rendered_slides:
                extracted.append(rs)
                if len(extracted) >= max_images:
                    break
        except Exception:
            pass

    return extracted


def col_num_to_letter(col_idx):
    """Конвертує 0-індексований номер стовпця Excel у літерне позначення (0 -> A, 1 -> B, 26 -> AA тощо)."""
    letters = ''
    col_idx += 1
    while col_idx > 0:
        col_idx, remainder = divmod(col_idx - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def parse_excel_charts(file_path):
    """
    Аналізує структуру OpenXML книги Excel (.xlsx, .xlsm) та витягує повні метадані
    про всі створені учнем вбудовані діаграми, графіки та візуалізації.
    Повертає список словників з детальним описом кожної діаграми.
    """
    charts_info = []
    if not file_path or not os.path.exists(file_path):
        return charts_info

    try:
        if not zipfile.is_zipfile(file_path):
            return charts_info

        with zipfile.ZipFile(file_path, 'r') as z:
            names = set(z.namelist())

            # 1. Збираємо мапу аркушів (sheet file -> sheet name)
            sheet_name_map = {}
            if 'xl/workbook.xml' in names and 'xl/_rels/workbook.xml.rels' in names:
                try:
                    wb_root = ET.fromstring(z.read('xl/workbook.xml'))
                    rels_root = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))

                    wb_ns = {
                        'w': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
                        'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
                    }
                    pkg_ns = {'p': 'http://schemas.openxmlformats.org/package/2006/relationships'}

                    rid_to_target = {}
                    for rel in rels_root.findall('./p:Relationship', pkg_ns):
                        rid = rel.get('Id')
                        target = rel.get('Target', '').lstrip('/')
                        if not target.startswith('xl/'):
                            target = 'xl/' + target
                        rid_to_target[rid] = target

                    for sheet in wb_root.findall('.//w:sheet', wb_ns):
                        s_name = sheet.get('name')
                        rid = sheet.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                        if rid and rid in rid_to_target:
                            sheet_name_map[rid_to_target[rid]] = s_name
                except Exception:
                    pass

            # 2. Мапа зв'язків аркушів з кресленнями (drawing file -> sheet_name)
            drawing_to_sheet = {}
            chart_locations = {}

            for name in names:
                if name.startswith('xl/worksheets/_rels/') and name.endswith('.xml.rels'):
                    base_xml = name.replace('xl/worksheets/_rels/', 'xl/worksheets/').replace('.rels', '')
                    sheet_name = sheet_name_map.get(base_xml, 'Аркуш')
                    try:
                        rels_root = ET.fromstring(z.read(name))
                        for rel in rels_root.findall('.//{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'):
                            target = rel.get('Target', '').lstrip('/')
                            if 'drawings/' in target:
                                if not target.startswith('xl/'):
                                    target = 'xl/' + target.split('xl/')[-1] if 'xl/' in target else 'xl/drawings/' + target.split('/')[-1]
                                drawing_to_sheet[target] = sheet_name
                    except Exception:
                        pass

            # 3. Аналізуємо зв'язки креслень з діаграмами (xl/drawings/_rels/)
            drawing_rid_to_chart = {}
            for name in names:
                if name.startswith('xl/drawings/_rels/') and name.endswith('.xml.rels'):
                    dr_xml = name.replace('xl/drawings/_rels/', 'xl/drawings/').replace('.rels', '')
                    sheet_name = drawing_to_sheet.get(dr_xml, 'Таблиця')
                    try:
                        rels_root = ET.fromstring(z.read(name))
                        for rel in rels_root.findall('.//{http://schemas.openxmlformats.org/package/2006/relationships}Relationship'):
                            target = rel.get('Target', '').lstrip('/')
                            rid = rel.get('Id')
                            if 'charts/' in target:
                                chart_target = 'xl/charts/' + target.split('/')[-1]
                                drawing_rid_to_chart[(dr_xml, rid)] = (chart_target, sheet_name)
                    except Exception:
                        pass

            # 4. Аналізуємо координати комірок (anchor) у файлах креслень
            for name in names:
                if name.startswith('xl/drawings/drawing') and name.endswith('.xml'):
                    sheet_name = drawing_to_sheet.get(name, 'Таблиця')
                    try:
                        dr_root = ET.fromstring(z.read(name))
                        for anchor_elem in dr_root.findall('./*'):
                            col_elem = anchor_elem.find('.//{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}col')
                            row_elem = anchor_elem.find('.//{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}row')
                            chart_elem = anchor_elem.find('.//{http://schemas.openxmlformats.org/drawingml/2006/chart}chart')

                            anchor_str = ''
                            if col_elem is not None and row_elem is not None and col_elem.text and row_elem.text:
                                try:
                                    c_idx = int(col_elem.text)
                                    r_idx = int(row_elem.text) + 1
                                    anchor_str = f'{col_num_to_letter(c_idx)}{r_idx}'
                                except Exception:
                                    pass

                            if chart_elem is not None:
                                rid = chart_elem.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                                if rid and (name, rid) in drawing_rid_to_chart:
                                    ch_path, s_name = drawing_rid_to_chart[(name, rid)]
                                    chart_locations[ch_path] = {'sheet_name': s_name, 'anchor': anchor_str}
                    except Exception:
                        pass

            # 5. Парсимо самі файли діаграм xl/charts/chart*.xml
            chart_files = sorted([f for f in names if f.startswith('xl/charts/chart') and f.endswith('.xml')])
            if not chart_files:
                return charts_info

            chart_type_map = {
                'barChart': 'Стовпчаста / лінійчата діаграма (Bar/Column chart)',
                'bar3DChart': 'Об\'ємна стовпчаста діаграма (3D Bar/Column chart)',
                'lineChart': 'Лінійний графік (Line chart)',
                'line3DChart': 'Об\'ємний графік (3D Line chart)',
                'pieChart': 'Кругова секторна діаграма (Pie chart)',
                'pie3DChart': 'Об\'ємна кругова діаграма (3D Pie chart)',
                'doughnutChart': 'Кільцева діаграма (Doughnut chart)',
                'areaChart': 'Діаграма з областями (Area chart)',
                'area3DChart': 'Об\'ємна діаграма з областями (3D Area chart)',
                'scatterChart': 'Точкова діаграма / графік розсіювання (Scatter plot)',
                'radarChart': 'Пелюсткова / радіальна діаграма (Radar chart)',
                'bubbleChart': 'Бульбашкова діаграма (Bubble chart)',
                'stockChart': 'Біржова діаграма (Stock chart)',
                'surfaceChart': 'Поверхнева діаграма (Surface chart)',
                'surface3DChart': 'Об\'ємна поверхнева діаграма (3D Surface chart)'
            }

            ns = {
                'c': 'http://schemas.openxmlformats.org/drawingml/2006/chart',
                'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'
            }

            for idx, cf in enumerate(chart_files, 1):
                try:
                    xml_data = z.read(cf)
                    root = ET.fromstring(xml_data)
                except Exception:
                    continue

                # Заголовок діаграми
                title = ''
                title_elem = root.find('.//c:chart/c:title', ns)
                if title_elem is not None:
                    texts = [t.text for t in title_elem.findall('.//a:t', ns) if t.text]
                    if texts:
                        title = ''.join(texts).strip()
                    else:
                        v_elem = title_elem.find('.//c:v', ns)
                        if v_elem is not None and v_elem.text:
                            title = v_elem.text.strip()
                        else:
                            f_elem = title_elem.find('.//c:f', ns)
                            if f_elem is not None and f_elem.text:
                                title = f'Посилання: {f_elem.text.strip()}'

                # PlotArea
                plot_area = root.find('.//c:chart/c:plotArea', ns)
                found_types = []
                series_info = []
                axis_titles = []

                if plot_area is not None:
                    for child in plot_area:
                        tag_name = child.tag.split('}')[-1]
                        if tag_name in chart_type_map:
                            desc = chart_type_map[tag_name]
                            if tag_name == 'barChart':
                                bar_dir = child.find('./c:barDir', ns)
                                if bar_dir is not None:
                                    val = bar_dir.get('val')
                                    if val == 'col':
                                        desc = 'Вертикальна стовпчаста діаграма / гістограма (Column chart)'
                                    elif val == 'bar':
                                        desc = 'Горизонтальна лінійчата діаграма (Bar chart)'
                            found_types.append(desc)

                            # Серії (ряди даних)
                            for ser in child.findall('./c:ser', ns):
                                s_name = ''
                                tx = ser.find('./c:tx', ns)
                                if tx is not None:
                                    s_texts = [t.text for t in tx.findall('.//a:t', ns) if t.text]
                                    if s_texts:
                                        s_name = ''.join(s_texts).strip()
                                    else:
                                        v = tx.find('.//c:v', ns)
                                        if v is not None and v.text:
                                            s_name = v.text.strip()
                                        else:
                                            f = tx.find('.//c:f', ns)
                                            if f is not None and f.text:
                                                s_name = f.text.strip()

                                cat_ref = ''
                                cat_f = ser.find('.//c:cat//c:f', ns)
                                if cat_f is not None and cat_f.text:
                                    cat_ref = cat_f.text.strip()

                                val_ref = ''
                                val_f = ser.find('.//c:val//c:f', ns)
                                if val_f is not None and val_f.text:
                                    val_ref = val_f.text.strip()

                                s_parts = []
                                if s_name:
                                    s_parts.append(f'Серія: \"{s_name}\"')
                                if cat_ref:
                                    s_parts.append(f'Категорії (X): {cat_ref}')
                                if val_ref:
                                    s_parts.append(f'Значення (Y): {val_ref}')
                                if s_parts:
                                    series_info.append(' | '.join(s_parts))

                    # Осі
                    for ax_tag in ['./c:catAx', './c:valAx', './c:dateAx', './c:serAx']:
                        for ax in plot_area.findall(ax_tag, ns):
                            ax_t = ax.find('./c:title', ns)
                            if ax_t is not None:
                                ax_texts = [t.text for t in ax_t.findall('.//a:t', ns) if t.text]
                                if ax_texts:
                                    ax_str = ''.join(ax_texts).strip()
                                    if ax_str and ax_str not in axis_titles:
                                        axis_titles.append(ax_str)

                # Легенда
                has_legend = root.find('.//c:chart/c:legend', ns) is not None
                legend_pos_str = ''
                if has_legend:
                    leg_elem = root.find('.//c:chart/c:legend/c:legendPos', ns)
                    leg_val = leg_elem.get('val') if leg_elem is not None else 'r'
                    pos_dict = {'r': 'праворуч', 'l': 'ліворуч', 't': 'вгорі', 'b': 'знизу', 'tr': 'вгорі праворуч'}
                    legend_pos_str = pos_dict.get(leg_val, 'налаштована')

                loc = chart_locations.get(cf, {})
                s_name = loc.get('sheet_name') or 'Таблиця'
                anchor = loc.get('anchor')

                chart_type_str = ', '.join(dict.fromkeys(found_types)) if found_types else 'Вбудована діаграма'

                charts_info.append({
                    'index': idx,
                    'file': cf,
                    'sheet_name': s_name,
                    'anchor': anchor,
                    'type': chart_type_str,
                    'title': title or '(без назви)',
                    'axis_titles': axis_titles,
                    'series': series_info,
                    'has_legend': has_legend,
                    'legend_position': legend_pos_str
                })
    except Exception:
        pass

    return charts_info


def format_excel_charts_summary(charts_info):
    """
    Форматує структурований інформаційний опис виявлених у файлі діаграм для промпту ШІ.
    """
    if not charts_info:
        return ""

    lines = [
        "════════════════════════════════════════════════════════════════════",
        f"📊 ВИЯВЛЕНІ ВБУДОВАНІ ДІАГРАМИ ТА ГРАФІКИ У ФАЙЛІ EXCEL ({len(charts_info)} шт.):",
        "ШІ повинен обов'язково врахувати наявність та параметри цих діаграм при оцінюванні!"
    ]
    for c in charts_info:
        loc_str = f"на аркуші «{c['sheet_name']}»"
        if c.get('anchor'):
            loc_str += f" (розташована біля клітинки {c['anchor']})"
        lines.append(f"• Діаграма #{c['index']} {loc_str}:")
        lines.append(f"  - Тип діаграми: {c['type']}")
        lines.append(f"  - Назва (заголовок): {c['title']}")
        if c.get('axis_titles'):
            lines.append(f"  - Підписи осей: {', '.join(c['axis_titles'])}")
        if c.get('has_legend'):
            leg_info = f"наявна (позиція: {c.get('legend_position', 'налаштована')})"
            lines.append(f"  - Легенда: {leg_info}")
        if c.get('series'):
            lines.append("  - Ряди та діапазони даних:")
            for s in c['series']:
                lines.append(f"    * {s}")
    lines.append("════════════════════════════════════════════════════════════════════")
    return "\n".join(lines)


def parse_powerpoint_charts(file_path):
    """
    Аналізує структуру презентації (.pptx, .ppt) та витягує інформацію
    про всі вбудовані діаграми та графіки на слайдах.
    """
    charts_info = []
    if not file_path or not os.path.exists(file_path):
        return charts_info

    target_path = file_path
    ext_lower = os.path.splitext(file_path)[1].lower() if file_path else ""
    if ext_lower == '.ppt' or not zipfile.is_zipfile(file_path):
        from .document_parsers import convert_ppt_to_pptx
        converted = convert_ppt_to_pptx(file_path)
        if converted and os.path.exists(converted):
            target_path = converted

    # Спроба 1: через python-pptx
    try:
        from pptx import Presentation
        prs = Presentation(target_path)
        for s_idx, slide in enumerate(prs.slides, 1):
            def _find_charts_in_shapes(shapes):
                for shape in shapes:
                    if hasattr(shape, "shapes"):
                        _find_charts_in_shapes(shape.shapes)
                    elif hasattr(shape, "has_chart") and shape.has_chart:
                        try:
                            c_info = format_python_pptx_chart_info(shape.chart)
                            charts_info.append({
                                'slide_idx': s_idx,
                                'type': c_info['type'],
                                'title': c_info['title'],
                                'categories': c_info['categories'],
                                'series': c_info['series']
                            })
                        except Exception:
                            charts_info.append({
                                'slide_idx': s_idx,
                                'type': 'Вбудована діаграма',
                                'title': '(без назви)',
                                'categories': [],
                                'series': []
                            })
            _find_charts_in_shapes(slide.shapes)
        if charts_info:
            return charts_info
    except Exception:
        pass

    # Спроба 2: прямий аналіз OpenXML zip-архіву ppt/charts/
    try:
        if zipfile.is_zipfile(target_path):
            with zipfile.ZipFile(target_path, 'r') as z:
                chart_files = [f for f in z.namelist() if f.startswith('ppt/charts/chart') and f.endswith('.xml')]
                chart_files.sort()

                chart_to_slide = {}
                slide_rels = [f for f in z.namelist() if f.startswith('ppt/slides/_rels/slide') and f.endswith('.xml.rels')]
                for sr in slide_rels:
                    try:
                        m = re.search(r'slide(\d+)\.xml\.rels', sr)
                        slide_num = int(m.group(1)) if m else 1
                        rels_content = z.read(sr)
                        r_root = ET.fromstring(rels_content)
                        for r_elem in r_root:
                            target = r_elem.get('Target', '')
                            if 'chart' in target:
                                ch_name = os.path.basename(target)
                                chart_to_slide[ch_name] = slide_num
                    except Exception:
                        pass

                for cf in chart_files:
                    c_info = parse_drawingml_chart_xml(z.read(cf))
                    if c_info:
                        s_idx = chart_to_slide.get(os.path.basename(cf), 1)
                        charts_info.append({
                            'slide_idx': s_idx,
                            'type': c_info['type'],
                            'title': c_info['title'],
                            'categories': c_info['categories'],
                            'series': c_info['series']
                        })
    except Exception:
        pass

    return charts_info


def format_powerpoint_charts_summary(charts_info):
    """
    Форматує структурований інформаційний опис виявлених у презентації діаграм для промпту ШІ.
    """
    if not charts_info:
        return ""

    lines = [
        "════════════════════════════════════════════════════════════════════",
        f"📊 ВИЯВЛЕНІ ВБУДОВАНІ ДІАГРАМИ ТА ГРАФІКИ У ПРЕЗЕНТАЦІЇ ({len(charts_info)} шт.):",
        "Учень створив у презентації наступні діаграми/графіки (дані витягнуто безпосередньо зі структури слайдів):",
    ]
    for idx, c in enumerate(charts_info, 1):
        lines.append(f"• Діаграма #{idx} (Слайд {c['slide_idx']}):")
        lines.append(f"  - Тип діаграми: {c['type']}")
        lines.append(f"  - Назва (заголовок): {c['title']}")
        if c.get('categories'):
            lines.append(f"  - Категорії (осі X): {', '.join(str(cat) for cat in c['categories'][:10])}")
        if c.get('series'):
            lines.append("  - Ряди та значення даних:")
            for s in c['series']:
                lines.append(f"    * {s}")
    lines.append("════════════════════════════════════════════════════════════════════")
    return "\n".join(lines)


def render_presentation_to_images(file_path, max_pages=4):
    """
    Рендерить слайди презентації (.pptx, .ppt, .odp) у візуальні PNG зображення
    через headless LibreOffice та pdftoppm, щоб передати їх у мультимодальний зір ШІ Gemini.
    """
    rendered = []
    if not file_path or not os.path.exists(file_path):
        return rendered

    lo_bin = 'libreoffice' if shutil.which('libreoffice') else ('soffice' if shutil.which('soffice') else None)
    ppm_bin = shutil.which('pdftoppm')

    if not lo_bin or not ppm_bin:
        return rendered

    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            pdf_cmd = [
                lo_bin,
                '--headless',
                f'-env:UserInstallation=file://{tmp_dir}/lo_profile',
                '--convert-to', 'pdf',
                '--outdir', tmp_dir,
                file_path
            ]
            res = subprocess.run(pdf_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if res.returncode != 0:
                return rendered

            pdf_files = glob.glob(os.path.join(tmp_dir, '*.pdf'))
            if not pdf_files:
                return rendered
            pdf_file = pdf_files[0]

            page_prefix = os.path.join(tmp_dir, 'slide_page')
            ppm_cmd = [
                ppm_bin,
                '-png',
                '-r', '150',
                pdf_file,
                page_prefix
            ]
            subprocess.run(ppm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)

            png_files = sorted(glob.glob(os.path.join(tmp_dir, 'slide_page-*.png')))
            for idx, pf in enumerate(png_files[:max_pages]):
                try:
                    with open(pf, 'rb') as f:
                        data = f.read()
                    if 0 < len(data) <= 8 * 1024 * 1024:
                        b64 = base64.b64encode(data).decode('utf-8')
                        rendered.append({
                            'name': f'presentation_slide_{idx+1}.png',
                            'mime_type': 'image/png',
                            'data': b64,
                            'size_kb': len(data) / 1024
                        })
                except Exception:
                    pass
        except Exception:
            pass

    return rendered


def render_spreadsheet_to_images(file_path, max_pages=4):
    """
    Рендерить аркуші електронної таблиці (.xlsx, .xls, .ods) у візуальні PNG зображення
    через headless LibreOffice та pdftoppm, щоб передати їх у мультимодальний зір ШІ Gemini.
    """
    rendered = []
    if not file_path or not os.path.exists(file_path):
        return rendered

    lo_bin = 'libreoffice' if shutil.which('libreoffice') else ('soffice' if shutil.which('soffice') else None)
    ppm_bin = shutil.which('pdftoppm')

    if not lo_bin or not ppm_bin:
        return rendered

    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            pdf_cmd = [
                lo_bin,
                '--headless',
                f'-env:UserInstallation=file://{tmp_dir}/lo_profile',
                '--convert-to', 'pdf',
                '--outdir', tmp_dir,
                file_path
            ]
            res = subprocess.run(pdf_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if res.returncode != 0:
                return rendered

            pdf_files = glob.glob(os.path.join(tmp_dir, '*.pdf'))
            if not pdf_files:
                return rendered
            pdf_file = pdf_files[0]

            page_prefix = os.path.join(tmp_dir, 'sheet_page')
            ppm_cmd = [
                ppm_bin,
                '-png',
                '-r', '150',
                pdf_file,
                page_prefix
            ]
            subprocess.run(ppm_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)

            png_files = sorted(glob.glob(os.path.join(tmp_dir, 'sheet_page-*.png')))
            for idx, pf in enumerate(png_files[:max_pages]):
                try:
                    with open(pf, 'rb') as f:
                        data = f.read()
                    if 0 < len(data) <= 8 * 1024 * 1024:
                        b64 = base64.b64encode(data).decode('utf-8')
                        rendered.append({
                            'name': f'excel_chart_page_{idx+1}.png',
                            'mime_type': 'image/png',
                            'data': b64,
                            'size_kb': len(data) / 1024
                        })
                except Exception:
                    pass
        except Exception:
            pass

    return rendered


def extract_images_from_xlsx(file_path, max_images=4, max_bytes_per_img=8 * 1024 * 1024):
    """
    Видобуває графічні зображення, діаграми та сторінки з таблиці Excel (.xlsx, .xls, .ods):
    1. Растрові зображення, додані користувачем (зберігаються в xl/media/).
    2. Візуальний рендеринг сторінок з вбудованими діаграмами та графіками через LibreOffice + pdftoppm,
       щоб ШІ Gemini міг безпосередньо оцінити вигляд, кольори, підписи та оформлення діаграм.
    """
    extracted = []
    has_charts = False

    # 1. Перевіряємо вбудовані картинки та наявність діаграм у .xlsx
    try:
        if zipfile.is_zipfile(file_path):
            with zipfile.ZipFile(file_path, 'r') as z:
                all_names = z.namelist()
                chart_files = [f for f in all_names if f.startswith('xl/charts/chart') and f.endswith('.xml')]
                if chart_files:
                    has_charts = True

                media_files = [f for f in all_names if f.startswith('xl/media/')]
                img_exts = {
                    '.png': 'image/png',
                    '.jpg': 'image/jpeg',
                    '.jpeg': 'image/jpeg',
                    '.webp': 'image/webp',
                    '.bmp': 'image/bmp',
                    '.gif': 'image/gif',
                }
                media_files.sort()
                for mf in media_files:
                    ext = os.path.splitext(mf)[1].lower()
                    if ext in img_exts:
                        info = z.getinfo(mf)
                        if 0 < info.file_size <= max_bytes_per_img:
                            data = z.read(mf)
                            b64 = base64.b64encode(data).decode('utf-8')
                            extracted.append({
                                'name': os.path.basename(mf),
                                'mime_type': img_exts[ext],
                                'data': b64,
                                'size_kb': len(data) / 1024
                            })
                            if len(extracted) >= max_images:
                                break
    except Exception:
        pass

    # 2. Якщо є вбудовані діаграми (або це файл .xls/.ods, або в xl/media/ нічого не знайдено),
    # рендеримо сторінки таблиці у високій якості, щоб ШІ міг побачити діаграми на власні очі!
    remaining_slots = max_images - len(extracted)
    if remaining_slots > 0:
        ext = os.path.splitext(file_path)[1].lower()
        if has_charts or ext in ['.xls', '.ods'] or not extracted:
            rendered_pages = render_spreadsheet_to_images(file_path, max_pages=remaining_slots)
            for r_img in rendered_pages:
                extracted.append(r_img)
                if len(extracted) >= max_images:
                    break

    return extracted


def extract_images_from_zip(file_path, max_images=6, max_bytes_per_img=8 * 1024 * 1024):
    """
    Видобуває графічні файли (фотографії зошитів, скриншоти тощо) з zip-архіву учня або вчителя.
    """
    extracted = []
    try:
        with zipfile.ZipFile(file_path, 'r') as z:
            img_exts = {
                '.png': 'image/png',
                '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg',
                '.webp': 'image/webp',
                '.bmp': 'image/bmp',
                '.gif': 'image/gif',
            }
            names = [f for f in z.namelist() if not f.startswith('__MACOSX') and not os.path.basename(f).startswith('.')]
            names.sort()
            for mf in names:
                ext = os.path.splitext(mf)[1].lower()
                if ext in img_exts:
                    info = z.getinfo(mf)
                    if 0 < info.file_size <= max_bytes_per_img:
                        data = z.read(mf)
                        b64 = base64.b64encode(data).decode('utf-8')
                        extracted.append({
                            'name': os.path.basename(mf),
                            'mime_type': img_exts[ext],
                            'data': b64,
                            'size_kb': len(data) / 1024
                        })
                        if len(extracted) >= max_images:
                            break
    except Exception:
        pass
    return extracted


def extract_text_from_excel(file_path, max_rows=50, max_cols=20):
    """
    Видобуває дані, таблиці та метадані діаграм із файлу Excel (.xlsx, .xls).
    """
    sheet_summaries = []
    charts_summary = ""

    ext = os.path.splitext(file_path)[1].lower() if file_path else ""

    # 1. Витягуємо метадані діаграм для .xlsx
    if ext == '.xlsx' or zipfile.is_zipfile(file_path):
        try:
            charts_info = parse_excel_charts(file_path)
            if charts_info:
                charts_summary = format_excel_charts_summary(charts_info)
        except Exception:
            pass

    # 2. Витягуємо дані таблиць
    # 2.1. Якщо це застарілий .xls, спершу читаємо напряму через xlrd
    if ext == '.xls':
        try:
            import xlrd
            wb = xlrd.open_workbook(file_path)
            for sheetname in wb.sheet_names():
                sheet = wb.sheet_by_name(sheetname)
                sheet_lines = [f"📊 Аркуш: {sheetname}"]
                max_r = min(sheet.nrows, max_rows)
                max_c = min(sheet.ncols, max_cols)
                for r_idx in range(max_r):
                    row_vals = []
                    for c_idx in range(max_c):
                        cell = sheet.cell(r_idx, c_idx)
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            try:
                                dt = xlrd.xldate_as_datetime(cell.value, wb.datemode)
                                val = dt.strftime('%d.%m.%Y')
                            except Exception:
                                val = str(cell.value)
                        elif cell.ctype == xlrd.XL_CELL_NUMBER:
                            val = str(int(cell.value)) if cell.value.is_integer() else str(cell.value)
                        elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                            val = ""
                        else:
                            val = str(cell.value).strip() if cell.value is not None else ""
                        row_vals.append(val)
                    if any(v.strip() for v in row_vals):
                        sheet_lines.append(" | ".join(row_vals))
                if sheet.nrows > max_rows:
                    sheet_lines.append(f"[... ще рядки]")
                if len(sheet_lines) > 1:
                    sheet_summaries.append("\n".join(sheet_lines))
        except Exception:
            pass

    # 2.2. Якщо це .xlsx (або якщо xlrd не зміг прочитати), читаємо через openpyxl
    if not sheet_summaries:
        try:
            import openpyxl
            wb = openpyxl.load_workbook(file_path, data_only=False, read_only=True)
            cached_wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)

            for sheetname in wb.sheetnames:
                sheet = wb[sheetname]
                sheet_lines = [f"📊 Аркуш: {sheetname}"]
                rows_count = 0

                cached_rows = cached_wb[sheetname].iter_rows(values_only=True)
                for row in sheet.iter_rows(values_only=True):
                    cached_row = next(cached_rows, ())
                    rows_count += 1
                    if rows_count > max_rows:
                        sheet_lines.append(f"[... ще рядки]")
                        break
                    row_vals = []
                    for column, value in enumerate(row[:max_cols]):
                        text = str(value) if value is not None else ""
                        if isinstance(value, str) and value.startswith('='):
                            cached_value = cached_row[column] if column < len(cached_row) else None
                            text = f"{col_num_to_letter(column + 1)}{rows_count}: {value} → {cached_value if cached_value is not None else '[результат не кешований]'}"
                        row_vals.append(text)
                    if any(v.strip() for v in row_vals):
                        sheet_lines.append(" | ".join(row_vals))

                sheet_summaries.append("\n".join(sheet_lines))

            wb.close()
            cached_wb.close()
        except Exception as e:
            # Резервне читання для застарілих .xls або пошкоджених файлів через LibreOffice
            lo_bin = 'libreoffice' if shutil.which('libreoffice') else ('soffice' if shutil.which('soffice') else None)
            if lo_bin and ext in ['.xls', '.xlsx']:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    try:
                        res = subprocess.run([lo_bin, '--headless', f'-env:UserInstallation=file://{tmp_dir}/lo_profile', '--convert-to', 'xlsx', '--outdir', tmp_dir, file_path],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
                        if res.returncode == 0:
                            gen_files = glob.glob(os.path.join(tmp_dir, '*.xlsx'))
                            if gen_files:
                                return extract_text_from_excel(gen_files[0], max_rows=max_rows, max_cols=max_cols)
                    except Exception:
                        pass
            sheet_summaries.append(f"[Помилка читання Excel таблиці: {str(e)}]")

    res_parts = []
    if sheet_summaries:
        res_parts.append("\n\n".join(sheet_summaries))
    if charts_summary:
        res_parts.append(charts_summary)

    return "\n\n".join(res_parts) if res_parts else "[Порожня електронна таблиця]"


def extract_text_from_binary_presentation(file_path, max_chars=40000):
    """
    Резервне видобування тексту зі застарілих бінарних файлів PowerPoint (.ppt)
    шляхом пошуку юнікод-рядків (UTF-16LE, включаючи українську кирилицю \x04)
    та однобайтових послідовностей (CP1251/UTF-8) з фільтрацією службового сміття.
    """
    try:
        with open(file_path, 'rb') as f:
            data = f.read(8 * 1024 * 1024)

        text_chunks = []
        ignored_patterns = [
            'root entry', 'current user', 'powerpoint document', 'summaryinformation',
            'documentsummaryinformation', 'compobj', 'ole', 'pictures',
            'click to edit master', 'click to edit', 'клацніть для', 'другий рівень структури',
            'третій рівень структури', 'четвертий рівень', 'п\'ятий рівень',
            'times new roman', 'calibri', 'arial', 'tahoma', 'noto sans', 'courier new',
            'comic sans', 'georgia', 'trebuchet', 'verdana', 'impact', 'garamond'
        ]

        def _is_valid(s):
            s_clean = s.strip()
            if len(s_clean) < 4 or not any(c.isalnum() for c in s_clean):
                return False
            s_low = s_clean.lower()
            if any(p in s_low for p in ignored_patterns):
                return False
            return True

        # 1. Пошук UTF-16LE рядків (ASCII + українська кирилиця \x04 + знаки \x20)
        utf16_pat = rb'(?:(?:[\x20-\x7e\r\n\t]\x00)|(?:[\x00-\xff][\x04\x20]))+'
        for m in re.finditer(utf16_pat, data):
            raw = m.group(0)
            if len(raw) >= 8:
                try:
                    dec = raw.decode('utf-16le', errors='ignore').strip()
                    if _is_valid(dec) and dec not in text_chunks:
                        text_chunks.append(dec)
                except Exception:
                    pass

        # 2. Пошук однобайтових рядків CP1251 / UTF-8
        ascii_matches = re.findall(rb'[\x20-\x7e\t\n\r\xc0-\xff]{5,}', data)
        for m in ascii_matches:
            for enc in ['utf-8', 'cp1251']:
                try:
                    s = m.decode(enc).strip()
                    if _is_valid(s) and s not in text_chunks:
                        text_chunks.append(s)
                        break
                except Exception:
                    pass

        if text_chunks:
            return "Текст презентації (видобуто з бінарного формату .ppt):\n" + "\n".join(text_chunks)[:max_chars]
        return "[Документ .ppt не містить розпізнаваного тексту]"
    except Exception as e:
        return f"[Помилка читання .ppt файлу: {str(e)}]"


def extract_text_from_powerpoint(file_path, max_slides=40):
    """
    Видобуває детальну структуру, слайди, текст, ієрархію списків, таблиці та нотатки
    із презентацій PowerPoint (.pptx та .ppt).
    Для застарілих бінарних .ppt файлів виконує автоматичну конвертацію в .pptx через LibreOffice,
    а у разі відсутності — надійне бінарне видобування українського тексту.
    """
    try:
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE
    except Exception:
        MSO_SHAPE_TYPE = None

    actual_file_path = file_path
    ext_lower = os.path.splitext(file_path)[1].lower() if file_path else ""

    if ext_lower == '.ppt' or not zipfile.is_zipfile(file_path):
        from .document_parsers import convert_ppt_to_pptx
        converted = convert_ppt_to_pptx(file_path)
        if converted and os.path.exists(converted):
            actual_file_path = converted
        else:
            return extract_text_from_binary_presentation(file_path)

    try:
        prs = Presentation(actual_file_path)
        slides_text = []
        total_slides = len(prs.slides)

        def _process_shape(shape):
            lines = []
            img_c = 0
            tbl_c = 0
            chart_c = 0

            # Рекурсивна обробка груп фігур
            if hasattr(shape, "shapes"):
                for sub_sh in shape.shapes:
                    sub_lines, sub_img, sub_tbl, sub_ch = _process_shape(sub_sh)
                    lines.extend(sub_lines)
                    img_c += sub_img
                    tbl_c += sub_tbl
                    chart_c += sub_ch
                return lines, img_c, tbl_c, chart_c

            # Таблиця
            if hasattr(shape, "has_table") and shape.has_table:
                tbl_c += 1
                lines.append("[Таблиця на слайді:]")
                for row in shape.table.rows:
                    row_cells = [cell.text.strip().replace('\n', ' ') for cell in row.cells]
                    if any(row_cells):
                        lines.append(" | ".join(row_cells))
                return lines, img_c, tbl_c, chart_c

            # Діаграма / графік на слайді
            if hasattr(shape, "has_chart") and shape.has_chart:
                chart_c += 1
                try:
                    c_info = format_python_pptx_chart_info(shape.chart)
                    c_title = c_info.get('title') or '(без назви)'
                    c_type = c_info.get('type') or 'Діаграма'
                    lines.append(f"[Діаграма на слайді: {c_type}, назва: «{c_title}»]")
                    if c_info.get('categories'):
                        lines.append(f"  Категорії: {', '.join(str(c) for c in c_info['categories'][:8])}")
                    if c_info.get('series'):
                        for s in c_info['series'][:4]:
                            lines.append(f"  Ряд даних: {s}")
                except Exception:
                    lines.append("[Вбудована діаграма на слайді]")
                return lines, img_c, tbl_c, chart_c

            # Текстовий блок
            if hasattr(shape, "has_text_frame") and shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    pt = p.text.strip()
                    if pt:
                        level = getattr(p, 'level', 0) or 0
                        indent = "  " * level
                        bullet = "• " if level > 0 else ""
                        lines.append(f"{indent}{bullet}{pt}")
            elif hasattr(shape, "text") and shape.text and shape.text.strip():
                lines.append(shape.text.strip())

            # Зображення / медіа
            if hasattr(shape, "shape_type"):
                st = shape.shape_type
                if MSO_SHAPE_TYPE and st in [MSO_SHAPE_TYPE.PICTURE, 13]:
                    img_c += 1
                elif hasattr(shape, "image"):
                    img_c += 1

            return lines, img_c, tbl_c, chart_c

        # УВАГА: не використовувати зріз prs.slides[:max_slides], бо python-pptx викидає
        # AttributeError: 'list' object has no attribute 'rId'!
        for idx, slide in enumerate(prs.slides, 1):
            if idx > max_slides:
                break

            slide_header = f"📽️ Слайд {idx}/{total_slides}"
            title_text = ""
            try:
                if slide.shapes.title and slide.shapes.title.text.strip():
                    title_text = slide.shapes.title.text.strip().replace('\n', ' ')
            except Exception:
                pass

            if title_text:
                slide_header += f": «{title_text}»"
            else:
                slide_header += ":"

            slide_lines = [slide_header]
            slide_imgs = 0
            slide_tbls = 0
            slide_charts = 0

            for shape in slide.shapes:
                try:
                    if slide.shapes.title and shape == slide.shapes.title:
                        continue
                except Exception:
                    pass

                sh_lines, sh_img, sh_tbl, sh_ch = _process_shape(shape)
                slide_lines.extend(sh_lines)
                slide_imgs += sh_img
                slide_tbls += sh_tbl
                slide_charts += sh_ch

            visual_indicators = []
            if slide_imgs > 0:
                visual_indicators.append(f"{slide_imgs} ілюстрацій/зображень")
            if slide_tbls > 0:
                visual_indicators.append(f"{slide_tbls} таблиць")
            if slide_charts > 0:
                visual_indicators.append(f"{slide_charts} діаграм/графіків")
            if visual_indicators:
                slide_lines.append(f"  [Візуальне оформлення слайда: {', '.join(visual_indicators)}]")

            try:
                if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                    notes = slide.notes_slide.notes_text_frame.text.strip()
                    if notes:
                        slide_lines.append(f"  [Нотатки доповідача: {notes}]")
            except Exception:
                pass

            if len(slide_lines) > 1 or visual_indicators:
                slides_text.append("\n".join(slide_lines))
            elif title_text:
                slides_text.append(slide_header)

        overview = f"Всього слайдів у презентації: {total_slides}."
        if total_slides > max_slides:
            overview += f" (Опрацьовано перші {max_slides} слайдів)."

        body_text = overview + "\n\n" + "\n\n".join(slides_text) if slides_text else "[Презентація не містить тексту або порожня]"

        # Додаємо повний звіт про виявлені діаграми у файлі презентації
        charts_info = parse_powerpoint_charts(actual_file_path)
        charts_summary = format_powerpoint_charts_summary(charts_info)
        if charts_summary:
            body_text += "\n\n" + charts_summary

        return body_text
    except Exception as e:
        ext_lower = os.path.splitext(file_path)[1].lower()
        if ext_lower == '.ppt' or 'not a zip' in str(e).lower() or 'PackageNotFoundError' in str(e):
            return extract_text_from_binary_presentation(file_path)
        return f"[Помилка читання презентації: {str(e)}]"


def extract_text_from_archive(file_path, ext, max_files=8, max_file_chars=12000):
    """
    Інспектує структуру архіву (.zip, .tar, .gz) та зчитує ключові програмні/текстові файли зсередини.
    """
    try:
        file_tree = []
        extracted_files_content = []

        if ext == '.zip':
            with zipfile.ZipFile(file_path, 'r') as zf:
                infolist = zf.infolist()
                for info in infolist[:40]:
                    file_tree.append(f"• {info.filename} ({info.file_size / 1024:.1f} КБ)")

                # Шукаємо ключові файли з кодом або текстом для аналізу ШІ
                code_exts = {'.py', '.html', '.htm', '.css', '.js', '.ts', '.json', '.md', '.txt', '.c', '.cpp', '.h', '.java', '.pas', '.sql', '.sh'}
                read_count = 0

                for info in infolist:
                    if info.is_dir() or read_count >= max_files:
                        continue
                    fname = info.filename
                    f_ext = os.path.splitext(fname)[1].lower()

                    if f_ext in code_exts or not f_ext:
                        if info.file_size < 500 * 1024:  # до 500 КБ
                            try:
                                with zf.open(info) as subfile:
                                    raw_bytes = subfile.read(max_file_chars)
                                    # Перевірка чи текст
                                    if b'\x00' not in raw_bytes[:1024]:
                                        for enc in ['utf-8', 'cp1251', 'latin-1']:
                                            try:
                                                text = raw_bytes.decode(enc)
                                                extracted_files_content.append(f"📄 Файл з архіву: {fname}\n```\n{text}\n```")
                                                read_count += 1
                                                break
                                            except UnicodeDecodeError:
                                                continue
                            except Exception:
                                pass

        elif ext in ('.tar', '.gz', '.tgz'):
            with tarfile.open(file_path, 'r:*') as tf:
                members = tf.getmembers()
                for m in members[:40]:
                    file_tree.append(f"• {m.name} ({m.size / 1024:.1f} КБ)")

                code_exts = {'.py', '.html', '.htm', '.css', '.js', '.ts', '.json', '.md', '.txt', '.c', '.cpp', '.h', '.java', '.pas', '.sql', '.sh'}
                read_count = 0

                for m in members:
                    if m.isdir() or read_count >= max_files:
                        continue
                    fname = m.name
                    f_ext = os.path.splitext(fname)[1].lower()

                    if f_ext in code_exts or not f_ext:
                        if m.size < 500 * 1024:
                            try:
                                f_obj = tf.extractfile(m)
                                if f_obj:
                                    raw_bytes = f_obj.read(max_file_chars)
                                    if b'\x00' not in raw_bytes[:1024]:
                                        for enc in ['utf-8', 'cp1251', 'latin-1']:
                                            try:
                                                text = raw_bytes.decode(enc)
                                                extracted_files_content.append(f"📄 Файл з архіву: {fname}\n```\n{text}\n```")
                                                read_count += 1
                                                break
                                            except UnicodeDecodeError:
                                                continue
                            except Exception:
                                pass

        summary_parts = [f"📦 Вміст архіву ({len(file_tree)} файлів/папок):\n" + "\n".join(file_tree[:25])]
        if len(file_tree) > 25:
            summary_parts.append(f"... та ще {len(file_tree) - 25} елементів.")

        if extracted_files_content:
            summary_parts.append("\n🔍 Прочитаний вміст ключових файлів з архіву:")
            summary_parts.extend(extracted_files_content)

        return "\n\n".join(summary_parts)

    except Exception as e:
        return f"[Прикріплено архів ({ext}), помилка читання структури: {str(e)}]"


def fetch_url_content(url, timeout=10, max_chars=20000):
    """
    Завантажує вміст інтернет-посилання (веб-сторінки, YouTube oEmbed, GitHub)
    та повертає очищений текстовий контент для аналізу ШІ.
    """
    if not url:
        return None, None, "Посилання порожнє"

    from .safe_http import public_urlopen, validate_public_url
    url = url.strip()
    try:
        validate_public_url(url)
    except (ValueError, OSError) as error:
        return None, None, str(error)
    parsed = urlparse(url)
    if not parsed.scheme or parsed.scheme not in ('http', 'https'):
        return None, None, f"Непідтримуваний протокол URL: {url}"

    # 1. Спеціальна обробка YouTube
    if parsed.hostname in ('youtube.com', 'www.youtube.com', 'youtu.be', 'www.youtu.be'):
        try:
            oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(url)}&format=json"
            req = urllib.request.Request(oembed_url, headers={'User-Agent': 'SchoolNet-AI/2.0'})
            with public_urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                title = data.get('title', 'YouTube Video')
                author = data.get('author_name', '')
                text_info = f"🎬 Відео YouTube: «{title}» (Автор/Канал: {author})\nПосилання: {url}"
                return title, text_info, None
        except Exception:
            return "YouTube відео", f"🎬 Посилання на відео YouTube: {url}", None

    # 2. Спеціальна обробка посилань на файли GitHub (blob -> raw)
    fetch_url = url
    if parsed.hostname in ('github.com', 'www.github.com') and '/blob/' in parsed.path:
        fetch_url = url.replace('github.com', 'raw.githubusercontent.com').replace('/blob/', '/')

    # 3. Загальне завантаження веб-сторінки
    try:
        req = urllib.request.Request(
            fetch_url,
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml,text/plain;q=0.9,*/*;q=0.8',
                'Accept-Language': 'uk-UA,uk;q=0.9,en;q=0.8'
            }
        )
        with public_urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get('Content-Type', '').lower()
            raw_bytes = resp.read(500 * 1024)  # до 500 КБ
            if content_type.startswith(('image/', 'audio/', 'video/')) or content_type.startswith(('application/pdf', 'application/vnd.', 'application/msword', 'application/zip')):
                return None, None, 'За посиланням бінарний файл. Для змістової перевірки прикріпіть сам файл; його вміст не прочитано як вебсторінку.'

            # Визначаємо кодування
            charset = 'utf-8'
            if 'charset=' in content_type:
                charset = content_type.split('charset=')[-1].split(';')[0].strip()

            try:
                html_or_text = raw_bytes.decode(charset, errors='replace')
            except Exception:
                html_or_text = raw_bytes.decode('utf-8', errors='replace')

            # Якщо це чистий текст або JSON/код
            if 'text/plain' in content_type or 'application/json' in content_type:
                clean_text = html_or_text[:max_chars]
                if not clean_text.strip():
                    return None, None, 'Ресурс відкрився, але не містить доступного тексту; вміст роботи не прочитано.'
                return "Текстовий веб-ресурс", clean_text, None

            # Парсимо HTML
            parser = CleanHTMLTextExtractor()
            try:
                parser.feed(html_or_text)
                title = parser.page_title.strip() or "Веб-сторінка"
                clean_text = parser.get_clean_text()[:max_chars]
                if clean_text:
                    formatted_content = f"🌐 Вміст веб-сторінки («{title}» | {url}):\n{clean_text}"
                    return title, formatted_content, None
                else:
                    return title, None, 'Сторінка відкрилась, але не містить видимого статичного тексту. Вміст роботи не прочитано; потрібен доступний файл або ручна перевірка.'
            except Exception as pe:
                return "Веб-сторінка", None, f'Не вдалося прочитати HTML сторінки: {pe}'

    except urllib.error.HTTPError as e:
        return None, None, f"HTTP {e.code} при відкритті {url}"
    except urllib.error.URLError as e:
        return None, None, f"Помилка мережі при відкритті {url}: {e.reason}"
    except Exception as e:
        return None, None, f"Помилка завантаження {url}: {str(e)}"


def _optimize_image_for_ai(file_path_or_bytes, max_dim=1280, quality=80):
    """
    Оптимізує та масштабує фотозображення перед кодуванням у base64 для передачі до ШІ API.
    Зменшує 8-15 МБ фотографії з камер телефонів до 100-250 КБ без втрати читабельності рукописного тексту,
    зберігаючи вихідний MIME-тип (PNG для PNG, JPEG для JPEG).
    """
    try:
        from PIL import Image, ImageOps
        import io
        if isinstance(file_path_or_bytes, (bytes, bytearray)):
            orig_bytes = bytes(file_path_or_bytes)
            img = Image.open(io.BytesIO(orig_bytes))
        else:
            with open(file_path_or_bytes, 'rb') as f:
                orig_bytes = f.read()
            img = Image.open(io.BytesIO(orig_bytes))

        orig_fmt = (img.format or 'JPEG').upper()
        mime_type = 'image/png' if orig_fmt == 'PNG' else 'image/jpeg'

        w, h = img.size
        # Якщо розмір файлу менше 400 КБ і роздільна здатність у нормі — повертаємо як є без перетиснення
        if len(orig_bytes) <= 400 * 1024 and w <= max_dim and h <= max_dim:
            return orig_bytes, mime_type

        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass

        if w > max_dim or h > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        out = io.BytesIO()
        if orig_fmt == 'PNG':
            img.save(out, format='PNG', optimize=True)
            return out.getvalue(), 'image/png'
        else:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            img.save(out, format='JPEG', quality=quality, optimize=True)
            return out.getvalue(), 'image/jpeg'
    except Exception:
        fallback_mime = 'image/png' if (isinstance(file_path_or_bytes, str) and file_path_or_bytes.lower().endswith('.png')) else 'image/jpeg'
        if isinstance(file_path_or_bytes, (bytes, bytearray)):
            return bytes(file_path_or_bytes), fallback_mime
        try:
            with open(file_path_or_bytes, 'rb') as f:
                return f.read(), fallback_mime
        except Exception:
            return None, fallback_mime


# ═══════════════════════════════════════════════════════════════════════════════
# ОСНОВНА ФУНКЦІЯ ВИДОБУВАННЯ ВМІСТУ ЗДАЧІ РОБОТИ УЧНЯ
# ═══════════════════════════════════════════════════════════════════════════════

AUDIO_EVIDENCE_MIMES = {'.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg',
                        '.m4a': 'audio/mp4', '.aac': 'audio/aac', '.flac': 'audio/flac',
                        '.aiff': 'audio/aiff'}
AUDIO_EVIDENCE_LIMIT = 10 * 1024 * 1024
VIDEO_EVIDENCE_MIMES = {'.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime',
                        '.m4v': 'video/mp4', '.3gp': 'video/3gpp', '.ogv': 'video/ogg'}
VIDEO_EVIDENCE_LIMIT = 8 * 1024 * 1024
VIDEO_UPLOAD_LIMIT = 200 * 1024 * 1024


@timed('extract_submission')
def _video_container_recognized(path, ext):
    """Reject renamed binaries: only real containers go to the model."""
    try:
        with open(path, 'rb') as handle:
            head = handle.read(16)
    except OSError:
        return False
    if ext in ('.mp4', '.m4v', '.mov', '.3gp'):
        return len(head) >= 8 and head[4:8] == b'ftyp'
    if ext == '.webm':
        return head.startswith(b'\x1aE\xdf\xa3')
    if ext == '.ogv':
        return head.startswith(b'OggS')
    return False


# Formats whose whole content is text and therefore visible to the model. A
# failed passport for such a file is not a "hidden implementation" gap: the
# model can still read the code/text. Everything else (office binaries, PDF,
# images, archives, media, Access, legacy Office) hides its implementation
# behind the container and must receive an unverified stub instead. The check
# is extension-based on purpose: renaming a CSV to .xlsx must not bypass audit.
_VISIBLE_TEXT_EXTENSIONS = {
    '.txt', '.text', '.log', '.md', '.markdown', '.rst',
    '.html', '.htm', '.xhtml', '.css', '.scss', '.sass', '.less', '.xml',
    '.json', '.json5', '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.cfg',
    '.conf', '.env', '.csv', '.tsv', '.tex', '.properties', '.gradle',
    '.ipynb', '.sh', '.bash', '.zsh', '.bat', '.cmd', '.ps1',
    '.py', '.pyw', '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.vue',
    '.svelte', '.c', '.cpp', '.cxx', '.cc', '.h', '.hpp', '.cs', '.java',
    '.kt', '.kts', '.scala', '.groovy', '.pas', '.pp', '.dpr', '.inc',
    '.php', '.phtml', '.rb', '.go', '.rs', '.swift', '.lua', '.sql',
}


def _technical_unverified_stub(filename, ext, reason=''):
    """Passport placeholder for a file the deterministic audit cannot verify.

    The guard must distinguish "the element is provably absent" (a verified
    passport with ``absence`` flags) from "the format does not allow a
    deterministic audit at all" (this stub). Only the former can lower a grade;
    the stub may only downgrade claims about an unverifiable evidence family.
    """
    try:
        from .ai_file_passport import infer_file_kind
        kind = infer_file_kind(ext)
    except Exception:
        kind = 'unknown'
    return {
        'verified': False,
        'kind': kind,
        'extension': ext or '',
        'file': filename,
        'facts': {},
        'absence': [],
        'warnings': [],
        'limitations': [reason or 'Формат не підтримує детермінований аудит'],
    }


def _serialize_adjustment_value(value):
    """Lists/tuples must not reach the job payload as Python repr."""
    if isinstance(value, (list, tuple)):
        return '; '.join(str(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return value


def extract_submission_content(submission, path_overrides=None):
    """
    Видобуває текст та медіа-вміст із зданої учнем роботи:
    - Файли без розширення (детекція та відкриття як текст)
    - Word документи (.docx, .doc, .odt, .rtf)
    - PDF документи (multimodal base64 inlineData + локальний текст)
    - Всі інші текстові формати та вихідний код (.py, .js, .ts, .html, .css, .json, .csv, .cpp, .java, .sql, .sh тощо)
    - Електронні таблиці (.xlsx, .ods, .csv) та презентації (.pptx, .odp)
    - Зображення (мультимодальний зір Gemini)
    - Інтернет-посилання (завантаження та парсинг веб-сторінок, YouTube, GitHub)
    - Архіви (.zip, .tar, .gz) із видобуванням структури та вмісту вихідного коду всередині

    Повертає (text_parts: list[str], inline_media: list[dict], error: str|None).
    """
    text_parts = []
    inline_media = []
    inaccessible_materials = []
    technical_passports = []
    # Never reuse a passport from a previous extraction attempt for this object.
    setattr(submission, '_technical_passports', technical_passports)
    unreadable_files = []
    readable_links = 0

    # 1. Текстовий коментар учня (обов'язково читається ШІ)
    if submission.comment_student:
        text_parts.append(f"Коментар/пояснення учня до роботи:\n«{submission.comment_student.strip()}»")
        # Перевіряємо, чи учень не додав посилання у коментарі
        url_match = re.search(r'https?://[^\s<>"\']+', submission.comment_student)
        if url_match and not submission.link:
            u = url_match.group(0)
            u_title, u_content, u_err = fetch_url_content(u)
            if u_content:
                readable_links += 1
                text_parts.append(f"Вміст веб-сторінки за посиланням з коментаря:\n{u_content}")
            elif u_err:
                inaccessible_materials.append({
                    'type': 'url',
                    'target': u,
                    'error': str(u_err),
                    'reason': f"Не вдалося завантажити вміст сторінки за посиланням: {u_err}"
                })
                text_parts.append(f"[Примітка щодо посилання {u} з коментаря: не вдалося завантажити вміст сторінки ({u_err})]")

    # 2. Посилання на роботу (якщо є)
    if submission.link:
        link_url = submission.link.strip()
        text_parts.append(f"Посилання на виконаний проєкт/роботу:\n{link_url}")
        u_title, u_content, u_err = fetch_url_content(link_url)
        if u_content:
            readable_links += 1
            text_parts.append(f"Автоматично завантажений вміст сторінки ({link_url}):\n{u_content}")
        elif u_err:
            text_parts.append(f"[Примітка щодо посилання {link_url}: не вдалося завантажити вміст сторінки ({u_err})]")
            inaccessible_materials.append({
                'type': 'url',
                'target': link_url,
                'error': str(u_err),
                'reason': f"Не вдалося завантажити вміст сторінки за посиланням: {u_err}"
            })

    # 3. Прикріплені файли (один або декілька)
    submission_files = list(submission.files.all()) if hasattr(submission, 'files') else []
    if submission.file and not any(sf.file.name == submission.file.name for sf in submission_files):
        submission_files.insert(0, submission)

    overrides = path_overrides or {}
    for sf in submission_files:
        f_obj = getattr(sf, 'file', None)
        override_path = overrides.get(str(getattr(sf, 'pk', '')))
        if override_path and os.path.exists(override_path):
            file_path = override_path
        else:
            if f_obj and hasattr(f_obj, 'path') and not os.path.exists(f_obj.path):
                base_fname = os.path.basename(f_obj.path)
                orig_fname = getattr(sf, 'original_name', '') or base_fname
                for candidate_dir in ('/home/flinux/Документи', '/home/flinux/Завантажене'):
                    for name_variant in (base_fname, orig_fname, base_fname.replace('_', ' '), orig_fname.replace(' ', '_')):
                        c_path = os.path.join(candidate_dir, name_variant)
                        if os.path.isfile(c_path):
                            try:
                                os.makedirs(os.path.dirname(f_obj.path), exist_ok=True)
                                import shutil
                                shutil.copy2(c_path, f_obj.path)
                                break
                            except Exception:
                                pass
                    if os.path.exists(f_obj.path):
                        break
            if not f_obj or not hasattr(f_obj, 'path') or not os.path.exists(f_obj.path):
                filename = getattr(sf, 'original_name', '') or os.path.basename(getattr(f_obj, 'name', '') or 'файл')
                missing_ext = ''
                try:
                    missing_ext = sf.get_extension() or os.path.splitext(filename)[1].lower()
                except Exception:
                    missing_ext = os.path.splitext(filename)[1].lower()
                # Plain text needs no audit stub: there is nothing hidden behind
                # the format (and an inaccessible .txt must not become a false
                # "unverified implementation" for an essay requirement).
                if missing_ext not in {'.txt', '.text', '.log', '.md', '.markdown', '.rst'}:
                    technical_passports.append(_technical_unverified_stub(
                        filename, missing_ext,
                        'Файл недоступний на сервері; детермінований аудит неможливий.'))
                unreadable_files.append(filename)
                reason = 'Прикріплений файл недоступний на сервері; його вміст не перевірено.'
                inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': reason})
                text_parts.append(f'МЕЖІ ПРОЧИТАНОГО ({filename}): {reason}')
                continue
            file_path = f_obj.path
        filename = getattr(sf, 'original_name', '') or os.path.basename(file_path)
        ext = getattr(sf, 'get_extension', lambda: os.path.splitext(file_path)[1].lower())() or os.path.splitext(file_path)[1].lower()
        file_size_kb = os.path.getsize(file_path) / 1024

        from .ai_context import extract_file_evidence, OFFICE, IMAGES
        if ext in OFFICE | IMAGES | {'.pdf', '.sb3', '.hex', '.mdb', '.accdb'} or is_text_file(file_path):
            evidence = extract_file_evidence(file_path, ext)
            # Deterministic server audit travels separately from the model text;
            # the guard (Рівень 3) uses it to verify what the model claims.
            passport = evidence.get('technical_passport') if isinstance(evidence, dict) else None
            if isinstance(passport, dict):
                technical_passports.append(dict(passport, file=filename))
            else:
                # Text/code formats are fully visible to the model, so a failed
                # passport is not a hidden-implementation gap. The decision is
                # extension-based (not content-sniffed): a CSV renamed to .xlsx
                # previously looked like "plain text" and silently escaped the
                # audit entirely.
                plain_text = (ext in _VISIBLE_TEXT_EXTENSIONS
                              or (not ext and is_text_file(file_path)))
                # A file without an extension is still visible text/code:
                # FIX-3 treats it as readable evidence, not a hidden
                # implementation, so no unverified stub is added.
                if not plain_text or ext == '.hex':
                    if ext in IMAGES:
                        stub_reason = ('Зображення/скан: структуру файлу детерміновано не '
                                       'перевірено, доступний лише візуальний аналіз.')
                    else:
                        stub_reason = ((evidence.get('limitations') or [])
                                       if isinstance(evidence, dict) else [])
                        stub_reason = (stub_reason[0] if stub_reason else
                                       'Формат не підтримує детермінований аудит; вміст '
                                       'перевірено лише текстово/візуально.')
                    technical_passports.append(
                        _technical_unverified_stub(filename, ext, stub_reason))
            if not evidence['text'] and not evidence['media']:
                unreadable_files.append(filename)
            text_parts.append(f"Вміст роботи учня ({filename}):\n{evidence['text']}")
            inline_media.extend(dict(item, source=f"Робота учня: {filename} · {item.get('source', 'візуальні сторінки')}") for item in evidence['media'])
            for limitation in evidence['limitations']:
                inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': limitation})
                text_parts.append(f"МЕЖІ ПРОЧИТАНОГО ({filename}): {limitation}")
            continue

        # ── А. ФАЙЛИ БЕЗ РОЗШИРЕННЯ (Default to text file detection) ──────────
        if not ext:
            if is_text_file(file_path):
                content = read_text_file(file_path)
                text_parts.append(f"Вміст прикріпленого текстового файлу без розширення ({filename}):\n```\n{content}\n```")
            else:
                # Перевіряємо чи це зображення без розширення
                try:
                    from PIL import Image
                    with Image.open(file_path) as img:
                        fmt = (img.format or 'JPEG').lower()
                        mime = f"image/{fmt}"
                    with open(file_path, 'rb') as img_f:
                        b64_data = base64.b64encode(img_f.read()).decode('utf-8')
                        inline_media.append({
                            "mime_type": mime,
                            "data": b64_data
                        })
                        text_parts.append(f"[Прикріплено фотозображення ({filename}, {file_size_kb:.1f} КБ)]")
                except Exception:
                    text_parts.append(f"[Прикріплено бінарний файл без розширення ({filename}, {file_size_kb:.1f} КБ)]")

        # ── Б. ТЕКСТОВІ ФАЙЛИ ТА ВИХІДНИЙ КОД ──────────────────────────────────
        elif ext in [
            '.txt', '.text', '.log', '.md', '.markdown', '.rst', '.csv', '.tsv',
            '.json', '.json5', '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf', '.env',
            '.xml', '.html', '.htm', '.xhtml', '.css', '.scss', '.sass', '.less',
            '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.vue', '.svelte',
            '.py', '.pyw', '.ipynb',
            '.c', '.cpp', '.cxx', '.cc', '.h', '.hpp', '.cs',
            '.java', '.kt', '.kts', '.scala', '.groovy',
            '.pas', '.pp', '.dpr', '.inc',
            '.php', '.phtml', '.rb', '.go', '.rs', '.swift', '.lua',
            '.sql', '.sh', '.bash', '.zsh', '.bat', '.cmd', '.ps1',
            '.tex', '.properties', '.gradle'
        ]:
            code_text = read_text_file(file_path)
            lang_tag = ext.replace('.', '')
            text_parts.append(f"Вміст прикріпленого файлу ({filename}, {file_size_kb:.1f} КБ):\n```{lang_tag}\n{code_text}\n```")

        # ── В. PDF ДОКУМЕНТИ ─────────────────────────────────────────────────
        elif ext == '.pdf':
            pdf_read_success = False
            # 1. Мультимодальна передача в Gemini (Gemini natively parses PDF files!)
            try:
                # Якщо розмір PDF до 18 МБ — передаємо як inlineData
                if os.path.getsize(file_path) <= 18 * 1024 * 1024:
                    with open(file_path, 'rb') as pdf_f:
                        pdf_bytes = pdf_f.read()
                        b64_data = base64.b64encode(pdf_bytes).decode('utf-8')
                        inline_media.append({
                            "mime_type": "application/pdf",
                            "data": b64_data
                        })
                        pdf_read_success = True
            except Exception as e:
                text_parts.append(f"[Помилка читання байтів PDF: {e}]")

            # 2. Локальне видобування тексту через pypdf для текстового контексту
            local_pdf_text = extract_text_from_pdf(file_path)
            if local_pdf_text:
                text_parts.append(f"Текстовий вміст прикріпленого PDF документа ({filename}, {file_size_kb:.1f} КБ):\n{local_pdf_text}")
                pdf_read_success = True
            else:
                text_parts.append(f"[Прикріплено PDF документ ({filename}, {file_size_kb:.1f} КБ) — передано на візуальний мультимодальний аналіз ШІ]")

            if not pdf_read_success:
                text_parts.append(f"[Не вдалося обробити PDF документ {filename}]")

        # ── Г. WORD ДОКУМЕНТИ ТА ОФІСНІ ТЕКСТИ (.docx, .doc, .odt, .rtf) ──────
        elif ext == '.docx':
            try:
                import docx
                doc = docx.Document(file_path)
                doc_paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
                for table in doc.tables:
                    for row in table.rows:
                        row_cells = [cell.text.strip() for cell in row.cells]
                        if any(row_cells):
                            doc_paragraphs.append(" | ".join(row_cells))
                full_doc_text = "\n".join(doc_paragraphs[:400])
                if full_doc_text.strip():
                    text_parts.append(f"Вміст документа Word ({filename}, {file_size_kb:.1f} КБ):\n{full_doc_text}")
                else:
                    text_parts.append(f"Документ Word ({filename}) містить графічні елементи або текст відсутній.")
            except Exception as e:
                # Fallback to mammoth or XML
                try:
                    import mammoth
                    with open(file_path, "rb") as docx_file:
                        result = mammoth.extract_raw_text(docx_file)
                        if result.value.strip():
                            text_parts.append(f"Вміст документа Word ({filename}):\n{result.value.strip()[:50000]}")
                        else:
                            text_parts.append(f"[Не вдалося прочитати текст .docx: {e}]")
                except Exception:
                    text_parts.append(f"[Не вдалося прочитати текст .docx: {e}]")

            # 📸 Видобуваємо вбудовані зображення (скриншоти/фото), щоб передати на аналіз Gemini Vision
            docx_images = extract_images_from_docx(file_path)
            for d_img in docx_images:
                inline_media.append({
                    "mime_type": d_img['mime_type'],
                    "data": d_img['data']
                })
                text_parts.append(f"[У документі Word ({filename}) виявлено вбудоване зображення/скриншот: {d_img['name']} ({d_img['size_kb']:.1f} КБ) — передано на візуальний мультимодальний аналіз ШІ]")

            # 📊 Перевірка вбудованих діаграм у Word (.docx)
            try:
                if zipfile.is_zipfile(file_path):
                    with zipfile.ZipFile(file_path, 'r') as z:
                        chart_files = [f for f in z.namelist() if f.startswith('word/charts/chart') and f.endswith('.xml')]
                        if chart_files:
                            docx_charts_lines = [f"\n[У документі Word ({filename}) виявлено {len(chart_files)} вбудованих діаграм/графіків:]"]
                            for c_idx, cf in enumerate(sorted(chart_files), 1):
                                c_info = parse_drawingml_chart_xml(z.read(cf))
                                if c_info:
                                    c_desc = f"• Діаграма #{c_idx}: {c_info['type']}, назва: «{c_info['title']}»"
                                    if c_info.get('categories'):
                                        c_desc += f", категорії: {', '.join(str(c) for c in c_info['categories'][:6])}"
                                    docx_charts_lines.append(c_desc)
                            text_parts.append("\n".join(docx_charts_lines))
            except Exception:
                pass

        elif ext == '.doc':
            doc_text = extract_text_from_doc(file_path)
            text_parts.append(f"Вміст документа Word (.doc) ({filename}, {file_size_kb:.1f} КБ):\n{doc_text}")

        elif ext == '.odt':
            odt_text = extract_text_from_opendocument(file_path)
            if odt_text:
                text_parts.append(f"Вміст документа OpenDocument (.odt) ({filename}):\n{odt_text}")
            else:
                text_parts.append(f"[Документ .odt {filename} містить лише графічні елементи або порожній]")

            odt_images = extract_images_from_odt(file_path)
            for o_img in odt_images:
                inline_media.append({
                    "mime_type": o_img['mime_type'],
                    "data": o_img['data']
                })
                text_parts.append(f"[У документі OpenDocument ({filename}) виявлено вбудоване зображення: {o_img['name']} ({o_img['size_kb']:.1f} КБ) — передано на візуальний мультимодальний аналіз ШІ]")

        elif ext == '.rtf':
            rtf_text = extract_text_from_doc(file_path)
            text_parts.append(f"Вміст RTF документа ({filename}):\n{rtf_text}")

        # ── Д. ЕЛЕКТРОННІ ТАБЛИЦІ (.xlsx, .xls, .ods) ─────────────────────────
        elif ext in ['.xlsx', '.xls']:
            excel_text = extract_text_from_excel(file_path)
            text_parts.append(f"Вміст таблиці Excel ({filename}, {file_size_kb:.1f} КБ):\n{excel_text}")
            xlsx_imgs = extract_images_from_xlsx(file_path)
            for x_img in xlsx_imgs:
                inline_media.append({
                    "mime_type": x_img['mime_type'],
                    "data": x_img['data']
                })
                text_parts.append(f"[У таблиці Excel ({filename}) виявлено діаграму/сторінку з графіком: {x_img['name']} ({x_img['size_kb']:.1f} КБ) — передано на візуальний мультимодальний аналіз ШІ]")

        elif ext == '.ods':
            ods_text = extract_text_from_opendocument(file_path)
            text_parts.append(f"Вміст таблиці OpenDocument (.ods) ({filename}):\n{ods_text or '[Порожня таблиця]'}")
            ods_imgs = extract_images_from_xlsx(file_path)
            for o_img in ods_imgs:
                inline_media.append({
                    "mime_type": o_img['mime_type'],
                    "data": o_img['data']
                })
                text_parts.append(f"[У таблиці OpenDocument ({filename}) виявлено сторінку з графіком: {o_img['name']} ({o_img['size_kb']:.1f} КБ) — передано на візуальний мультимодальний аналіз ШІ]")

        # ── Е. ПРЕЗЕНТАЦІЇ (.pptx, .ppt, .odp, .pptm, .ppsx, .pps, .potx) ─────
        elif ext in ['.pptx', '.ppt', '.odp', '.pptm', '.ppsx', '.pps', '.potx']:
            if ext in ['.pptx', '.ppt', '.pptm', '.ppsx', '.pps', '.potx']:
                pptx_text = extract_text_from_powerpoint(file_path)
                text_parts.append(f"Вміст презентації PowerPoint ({filename}, {file_size_kb:.1f} КБ):\n{pptx_text}")
                pptx_imgs = extract_images_from_pptx(file_path)
                for p_img in pptx_imgs:
                    inline_media.append({
                        "mime_type": p_img['mime_type'],
                        "data": p_img['data']
                    })
                    text_parts.append(f"[У презентації PowerPoint ({filename}) виявлено вбудоване зображення/слайд: {p_img['name']} ({p_img['size_kb']:.1f} КБ) — передано на візуальний аналіз ШІ]")
            elif ext == '.odp':
                odp_text = extract_text_from_odp_presentation(file_path)
                text_parts.append(f"Вміст презентації OpenDocument (.odp) ({filename}, {file_size_kb:.1f} КБ):\n{odp_text or '[Порожня презентація]'}")
                odp_imgs = extract_images_from_odt(file_path)
                for o_img in odp_imgs:
                    inline_media.append({
                        "mime_type": o_img['mime_type'],
                        "data": o_img['data']
                    })
                    text_parts.append(f"[У презентації OpenDocument ({filename}) виявлено вбудоване зображення: {o_img['name']} ({o_img['size_kb']:.1f} КБ) — передано на візуальний аналіз ШІ]")


        # ── Є. ЗОБРАЖЕННЯ (ФОТО ЗОШИТІВ, СКРІНШОТИ, СХЕМИ) ───────────────────
        elif ext in ['.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.tiff', '.tif', '.svg', '.heic', '.heif']:
            try:
                b_data, mime_type = _optimize_image_for_ai(file_path)
                if b_data:
                    b64_data = base64.b64encode(b_data).decode('utf-8')
                    inline_media.append({
                        "mime_type": mime_type,
                        "data": b64_data
                    })
                    text_parts.append(f"[Прикріплено фотозображення зошита/роботи: {filename} ({file_size_kb:.1f} КБ, оптимізовано для ШІ)]")
            except Exception as e:
                text_parts.append(f"[Помилка обробки зображення: {e}]")

        # ── Й. АУДІО (голосові відповіді, усні пояснення) ─────────────────────
        elif ext in AUDIO_EVIDENCE_MIMES:
            technical_passports.append(_technical_unverified_stub(
                filename, ext,
                'Аудіо не підтримує детермінований аудит структури; оцінюється лише '
                'модельний аналіз запису.'))
            if os.path.getsize(file_path) <= AUDIO_EVIDENCE_LIMIT:
                with open(file_path, 'rb') as audio_file:
                    inline_media.append({
                        'mime_type': AUDIO_EVIDENCE_MIMES[ext],
                        'data': base64.b64encode(audio_file.read()).decode('utf-8'),
                        'source': f'Аудіо учня: {filename}',
                    })
                text_parts.append(f'[Аудіо ({filename}, {file_size_kb:.1f} КБ) передано на аналіз]')
            else:
                limitation = ('Аудіо завелике для передачі (понад 10 МБ); потрібна ручна перевірка '
                              'або коротший фрагмент.')
                inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': limitation})
                text_parts.append(f'МЕЖІ ПРОЧИТАНОГО ({filename}): {limitation}')

        # ── І. ВІДЕО (екранні записи, короткі демонстрації) ────────────────────
        elif ext in VIDEO_EVIDENCE_MIMES:
            technical_passports.append(_technical_unverified_stub(
                filename, ext,
                'Відео не підтримує детермінований аудит структури; оцінюється лише '
                'модельний аналіз запису.'))
            if not _video_container_recognized(file_path, ext):
                unreadable_files.append(filename)
                limitation = 'Контейнер відео не розпізнано; вміст не передано, потрібна ручна перевірка.'
                inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': limitation})
                text_parts.append(f'МЕЖІ ПРОЧИТАНОГО ({filename}): {limitation}')
            elif os.path.getsize(file_path) <= VIDEO_EVIDENCE_LIMIT:
                with open(file_path, 'rb') as video_file:
                    inline_media.append({
                        'mime_type': VIDEO_EVIDENCE_MIMES[ext],
                        'data': base64.b64encode(video_file.read()).decode('utf-8'),
                        'source': f'Відео учня: {filename}',
                    })
                text_parts.append(f'[Відео ({filename}, {file_size_kb:.1f} КБ) передано на аналіз]')
            elif os.path.getsize(file_path) <= VIDEO_UPLOAD_LIMIT:
                inline_media.append({
                    'mime_type': VIDEO_EVIDENCE_MIMES[ext],
                    'upload_path': file_path,
                    'source': f'Відео учня: {filename}',
                })
                text_parts.append(f'[Відео ({filename}, {file_size_kb:.1f} КБ) завелике для inline; '
                                  f'передається через Gemini File API]')
            else:
                limitation = ('Відео завелике для передачі (понад 8 МБ); потрібна ручна перевірка '
                              'або коротший фрагмент.')
                inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': limitation})
                text_parts.append(f'МЕЖІ ПРОЧИТАНОГО ({filename}): {limitation}')

        # ── Ж. АРХІВИ (.zip, .tar, .gz, .tgz, .rar, .7z) ───────────────────────
        elif ext in ['.zip', '.rar', '.7z', '.tar', '.gz', '.tgz']:
            technical_passports.append(_technical_unverified_stub(
                filename, ext,
                'Архів: вкладені файли не аудитуються детерміновано; потрібна '
                'окрема перевірка вмісту.'))
            archive_summary = extract_text_from_archive(file_path, ext)
            text_parts.append(f"Вміст прикріпленого архіву ({filename}, {file_size_kb:.1f} КБ):\n{archive_summary}")
            limitation = 'Архів: вибірковий витяг, до 8 текстових файлів і 6 зображень; інші вкладення не перевірено. Не вважай їх відсутніми.'
            inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': limitation})
            text_parts.append(f'МЕЖІ ПРОЧИТАНОГО ({filename}): {limitation}')
            if ext == '.zip':
                zip_imgs = extract_images_from_zip(file_path)
                for z_img in zip_imgs:
                    inline_media.append({
                        "mime_type": z_img['mime_type'],
                        "data": z_img['data']
                    })
                    text_parts.append(f"[В архіві ({filename}) знайдено зображення/фото розв'язку: {z_img['name']} ({z_img['size_kb']:.1f} КБ) — передано на візуальний аналіз ШІ]")

        # ── З. SCRATCH 3 ПРОЄКТИ (.sb3) ───────────────────────────────────────
        elif ext == '.sb3':
            try:
                from .scratch_utils import parse_scratch_sb3
                _, scratch_summary, scratch_err = parse_scratch_sb3(file_path)
                if scratch_summary:
                    text_parts.append(f"Розбір структури та коду Scratch 3 проєкту ({filename}, {file_size_kb:.1f} КБ):\n{scratch_summary}")
                elif scratch_err:
                    text_parts.append(f"[Помилка читання Scratch проєкту {filename}: {scratch_err}]")
            except Exception as e:
                text_parts.append(f"[Не вдалося розібрати Scratch проєкт {filename}: {e}]")

        # ── И. BBC MICRO:BIT ПРОЄКТИ (.hex) ───────────────────────────────────
        elif ext == '.hex':
            try:
                from .microbit_utils import parse_microbit_hex
                _, hex_summary, hex_err = parse_microbit_hex(file_path)
                if hex_summary:
                    text_parts.append(f"Вміст та вихідний код BBC micro:bit проєкту ({filename}, {file_size_kb:.1f} КБ):\n{hex_summary}")
                elif hex_err:
                    text_parts.append(f"[Помилка читання micro:bit файлу {filename}: {hex_err}]")
            except Exception as e:
                text_parts.append(f"[Не вдалося розібрати micro:bit проєкт {filename}: {e}]")

        # ── І. MICROSOFT ACCESS БАЗИ ДАНИХ (.mdb / .accdb) ──────────────────
        elif ext in ['.mdb', '.accdb']:
            try:
                from .access_utils import extract_access_text_for_ai
                access_text = extract_access_text_for_ai(file_path)
                if access_text:
                    text_parts.append(f"Вміст бази даних Microsoft Access ({filename}, {file_size_kb:.1f} КБ):\n{access_text}")
                else:
                    text_parts.append(f"[Прикріплено базу даних Microsoft Access ({filename}, {file_size_kb:.1f} КБ) — не вдалося вилучити вміст]")
            except Exception as e:
                text_parts.append(f"[Помилка читання Microsoft Access файлу {filename}: {e}]")

        # ── Ї. ІНШІ / НЕВІДОМІ РОЗШИРЕННЯ ─────────────────────────────────────
        else:
            # Спроба прочитати як текстовий файл
            if is_text_file(file_path):
                content = read_text_file(file_path)
                text_parts.append(f"Вміст прикріпленого файлу ({filename}, {file_size_kb:.1f} КБ):\n```\n{content}\n```")
            else:
                technical_passports.append(_technical_unverified_stub(
                    filename, ext,
                    'Формат потребує ручного перегляду; детермінований аудит недоступний.'))
                unreadable_files.append(filename)
                inaccessible_materials.append({'type': 'file', 'target': filename, 'reason': 'Цей формат потребує ручного перегляду; вміст не прочитано.'})
                text_parts.append(f"[Прикріплено файл формату {ext} ({filename}, {file_size_kb:.1f} КБ)]")

    setattr(submission, '_inaccessible_materials', inaccessible_materials)
    setattr(submission, '_technical_passports', technical_passports)
    readable_files = bool(submission_files) and len(unreadable_files) < len(submission_files)
    comment_without_urls = re.sub(r'https?://[^\s<>"\']+', '', submission.comment_student or '').strip()
    if (any(item.get('type') == 'url' for item in inaccessible_materials)
            and not readable_links and not readable_files and not inline_media and not comment_without_urls):
        # A URL and its fetch diagnostic are not evidence of the submitted work.
        # Do not spend a model request that could invent a budget or document.
        return [], [], ('Вміст роботи за посиланням не вдалося прочитати. '
                        'Надішліть доступний файл або відкрийте вміст для ручної перевірки. '
                        'Оцінку не сформовано; спробу самоперевірки не використано.')
    if submission_files and len(unreadable_files) == len(submission_files) and not submission.link:
        return [], [], 'Вміст прикріплених файлів не прочитано. Потрібна ручна перевірка; спробу самоперевірки не використано.'

    if not text_parts and not inline_media:
        return text_parts, inline_media, "Учень не додав жодного тексту, посилання чи придатного файлу для перевірки."

    return text_parts, inline_media, None


def repair_json_string(text):
    """
    Автоматично відновлює та балансує пошкоджений або обірваний JSON-рядок:
    - Витягує блок JSON або обрізає markdown-код ```json ... ```
    - Балансує незакриті лапки/рядки, квадратні [ ] та фігурні { } дужки
    - Виправляє висячі коми, невалідні екранування (\') та синтаксичні обриви
    Повертає розпарсений dict або None.
    """
    if not text:
        return None
    text = str(text).strip()

    first_brace = text.find('{')
    if first_brace == -1:
        return None

    candidate = text[first_brace:]
    code_end = candidate.rfind('```')
    if code_end != -1:
        candidate = candidate[:code_end].strip()

    def _sanitize(s):
        s = re.sub(r"(?<!\\)\\'", "'", s)
        s = re.sub(r',\s*([\]}])', r'\1', s)
        return s

    # 1. Спроба розпарсити безпосередньо
    try:
        res = json.loads(_sanitize(candidate), strict=False)
        if isinstance(res, dict):
            return res
    except Exception:
        pass

    # 2. Якщо є закриваюча дужка '}', спробуємо зріз до останньої '}'
    last_brace = candidate.rfind('}')
    if last_brace != -1 and last_brace > 0:
        try:
            res = json.loads(_sanitize(candidate[:last_brace + 1]), strict=False)
            if isinstance(res, dict):
                return res
        except Exception:
            pass

    # 3. Балансування через посимвольний стек
    stack = []
    in_string = False
    escape = False
    clean_chars = []

    for c in candidate:
        if in_string:
            if escape:
                clean_chars.append(c)
                escape = False
            elif c == '\\':
                clean_chars.append(c)
                escape = True
            elif c == '"':
                clean_chars.append(c)
                in_string = False
            elif c == '\n':
                clean_chars.append('\\n')
            elif c == '\r':
                pass
            elif c == '\t':
                clean_chars.append('\\t')
            else:
                clean_chars.append(c)
        else:
            if c == '"':
                in_string = True
                clean_chars.append(c)
            elif c in ('{', '['):
                stack.append('}' if c == '{' else ']')
                clean_chars.append(c)
            elif c in ('}', ']'):
                if stack and stack[-1] == c:
                    stack.pop()
                    clean_chars.append(c)
                elif stack and c in stack:
                    while stack and stack[-1] != c:
                        clean_chars.append(stack.pop())
                    if stack:
                        stack.pop()
                    clean_chars.append(c)
            else:
                clean_chars.append(c)

    if in_string:
        clean_chars.append('"')

    fixed_text = ''.join(clean_chars)
    fixed_text = re.sub(r',\s*$', '', fixed_text)
    fixed_text = re.sub(r',\s*"[^"]*"\s*:\s*$', '', fixed_text)
    fixed_text = re.sub(r':\s*"[^"]*$', ':"..."', fixed_text)
    fixed_text += ''.join(reversed(stack))
    fixed_text = _sanitize(fixed_text)

    try:
        res = json.loads(fixed_text, strict=False)
        if isinstance(res, dict):
            return res
    except Exception:
        pass

    # 4. Прогресивне скорочення обірваних ключів або незакритих елементів списку
    for cut in range(len(fixed_text), max(0, len(fixed_text) - 1200), -10):
        sub = fixed_text[:cut].rstrip()
        sub = re.sub(r',\s*$', '', sub)
        sub = re.sub(r',\s*"[^"]*"\s*:\s*$', '', sub)
        open_b = sub.count('{') - sub.count('}')
        open_sq = sub.count('[') - sub.count(']')
        if open_b >= 0 and open_sq >= 0:
            tail = (']' * open_sq) + ('}' * open_b)
            try:
                res = json.loads(_sanitize(sub + tail), strict=False)
                if isinstance(res, dict) and ('suggested_grade' in res or 'summary' in res or 'feedback_comment' in res):
                    return res
            except Exception:
                continue

    return None


@timed('validate_json')
def extract_json_from_text(text, allow_partial=True):
    """
    Надійно видобуває JSON-об'єкт із будь-якого тексту чи markdown-блоку відповіді Gemini.
    Підтримує виправлення невалідних escape-послідовностей (наприклад \'), незакритих лапок/дужок
    через обрив токенів, та автоматичний regex-парсинг окремих полів при пошкодженому JSON.
    """
    if not text:
        return None
    text = text.strip()

    # Допоміжна функція нормалізації тексту перед JSON-парсингом
    def _sanitize_json_str(s):
        # Виправлення невалідно екранованих одинарних лапок \' -> '
        s = re.sub(r"(?<!\\)\\'", "'", s)
        # Виправлення типових висячих ком перед закриваючими дужками
        s = re.sub(r',\s*([\]}])', r'\1', s)
        return s

    # 1. Пряма спроба парсингу нормалізованого тексту
    sanitized = _sanitize_json_str(text)
    try:
        return json.loads(sanitized, strict=False)
    except Exception:
        pass

    # 2. Пошук markdown блоку ```json ... ``` або ``` ... ```
    code_match = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', text)
    if code_match:
        cand = _sanitize_json_str(code_match.group(1).strip())
        try:
            return json.loads(cand, strict=False)
        except Exception:
            pass

    # 3. Пошук першої '{' та останньої '}'
    first_brace = text.find('{')
    last_brace = text.rfind('}')
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        candidate = _sanitize_json_str(text[first_brace:last_brace + 1].strip())
        try:
            return json.loads(candidate, strict=False)
        except Exception:
            pass

    if not allow_partial:
        return None

    # 3.5 Спроба автоматичного відновлення структури через repair_json_string
    repaired = repair_json_string(text)
    if isinstance(repaired, dict):
        return repaired

    # 4. Спроба відновлення обірваного/обрізаного JSON (наприклад через ліміт токенів)
    if first_brace != -1:
        cand = text[first_brace:]
        for r_pos in range(len(cand), max(0, len(cand) - 800), -1):
            sub = cand[:r_pos].rstrip()
            if sub.endswith(','):
                sub = sub[:-1].rstrip()
            open_braces = sub.count('{') - sub.count('}')
            open_brackets = sub.count('[') - sub.count(']')
            if open_braces > 0 or open_brackets > 0:
                closing = (']' * max(0, open_brackets)) + ('}' * max(0, open_braces))
                attempt = _sanitize_json_str(sub + closing)
                try:
                    res = json.loads(attempt, strict=False)
                    if isinstance(res, dict) and ('suggested_grade' in res or 'feedback_comment' in res or 'summary' in res):
                        return res
                except Exception:
                    continue

    # 5. Резервне пряме видобування полів через Regex (якщо JSON синтаксично пошкоджений)
    if first_brace != -1 or '"suggested_grade"' in text or '"feedback_comment"' in text:
        recovered = {}
        g_m = re.search(r'"suggested_grade"\s*:\s*["\']?([^"\',\s}]+)', text)
        if g_m: recovered['suggested_grade'] = g_m.group(1).strip()

        l_m = re.search(r'"level"\s*:\s*"([^"]+)"', text)
        if l_m: recovered['level'] = l_m.group(1).strip()

        fw_m = re.search(r'"format_warning"\s*:\s*(?:"((?:[^"\\]|\\.)*)"|null|None)', text)
        if fw_m and fw_m.group(1): recovered['format_warning'] = fw_m.group(1).strip()

        s_m = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        if s_m:
            try:
                recovered['summary'] = json.loads('"' + s_m.group(1) + '"')
            except Exception:
                recovered['summary'] = s_m.group(1).replace(r'\"', '"').replace(r'\n', '\n')

        fc_m = re.search(r'"feedback_comment"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        if fc_m:
            try:
                recovered['feedback_comment'] = json.loads('"' + fc_m.group(1) + '"')
            except Exception:
                recovered['feedback_comment'] = fc_m.group(1).replace(r'\"', '"').replace(r'\n', '\n')

        str_m = re.search(r'"strengths"\s*:\s*\[([\s\S]*?)\]', text)
        if str_m:
            items = re.findall(r'"((?:[^"\\]|\\.)*)"', str_m.group(1))
            recovered['strengths'] = [it.replace(r'\"', '"').replace(r'\n', '\n') for it in items]

        weak_m = re.search(r'"weaknesses"\s*:\s*\[([\s\S]*?)\]', text)
        if weak_m:
            items = re.findall(r'"((?:[^"\\]|\\.)*)"', weak_m.group(1))
            recovered['weaknesses'] = [it.replace(r'\"', '"').replace(r'\n', '\n') for it in items]

        if recovered.get('suggested_grade') or recovered.get('feedback_comment') or recovered.get('summary'):
            return recovered

    return None


# ═══════════════════════════════════════════════════════════════════════════════
# РОЗПІЗНАВАННЯ ТА ЗІСТАВЛЕННЯ ЗАПИТАНЬ ВЧИТЕЛЯ І ВІДПОВІДЕЙ УЧНІВ
# (ПІДСТАНОВКА ВІДПОВІДЕЙ У ФОРМАТІ «ПИТАННЯ-ВІДПОВІДЬ»)
# ═══════════════════════════════════════════════════════════════════════════════

def detect_expected_task_count(text: str) -> int:
    """
    Визначає очікувану кількість завдань, якщо вчитель явно зазначив її в інструкції:
    (наприклад: «виконати всі 3 завдання», «виконати всі 3 звадання», «виконати 4 завдання»,
    «3 практичні завдання», «виконати завдання 1-3», «виконати 3 вправи»).
    """
    if not text:
        return 0
    patterns = [
        # «виконати всі 3 завдання», «зробити всі 3 звадання», «виконати 3 завдання»
        r'(?:виконати|зробити|здати|опрацювати|написати)\s+(?:всі\s+|усі\s+)?(\d+)\s+(?:практичн\w*\s+)?(?:завдан|звадан|вправ|пункт)',
        # «всі 3 завдання», «усі 3 практичні завдання»
        r'(?:всі|усі)\s+(\d+)\s+(?:практичн\w*\s+)?(?:завдан|звадан|вправ|пункт)',
        # «3 завдання з презентації», «3 практичні завдання»
        r'(\d+)\s+(?:практичн\w+\s+)?(?:завдан|звадан|вправ|пункт)\w*\s+(?:з|із|із\s+презентації|у|в)',
        # «завдання 1-3», «завдання 1–3», «вправи 1-4»
        r'(?:завдання|вправи)\s*(?:№\s*)?1\s*[-–—]\s*(\d+)'
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            try:
                cnt = int(m.group(1))
                if 1 <= cnt <= 30:
                    return cnt
            except (ValueError, TypeError):
                pass
    return 0


def parse_teacher_specific_task_numbers(description: str) -> list[int]:
    """
    Розпізнає конкретні номери завдань, які вчитель задав у полі «Що потрібно зробити».
    Наприклад:
      «виконати завдання 1 з практичної»         → [1]
      «зробити завдання 1 та 2»                  → [1, 2]
      «виконати завдання 2 і 3 зі слайду»        → [2, 3]
      «завдання 3»                               → [3]
      «виконати вправу 2»                        → [2]
      «зробити завдання 1-2»                     → [1, 2]
      «виконати завдання 2, 4»                   → [2, 4]
      «виконати всі 3 завдання»                  → []  (не конкретні – лише загальна кількість)
      «опрацювати презентацію»                   → []  (загальна вказівка)

    Повертає список цілих чисел номерів завдань або порожній список,
    якщо вчитель не вказав конкретних номерів.
    """
    if not description or not description.strip():
        return []

    text = description.strip()
    found_nums: set[int] = set()

    # «завдання 4 бали» means four points, not task number four. Do not let
    # score/percentage/time units become an assigned task number. Also covers
    # decimal scores («8,5 балів») and the short form «8 б» without a dot.
    NUMBER_UNIT_PAT = re.compile(
        r'\s*(?:[.,]\d+)?\s*(?:бал(?:ів|и|а|ами|ах)?|очк(?:ів|и|а)?|%|відсотк\w*|хв(?:илин\w*)?|'
        r'год(?:ин\w*)?|стор(?:ін\w*|\.)?|клас(?:у|ів)?|грн|грив\w*|б(?![а-яіїєґa-z])\.?)', re.IGNORECASE)

    # Спершу обробляємо діапазони «завдання 1-3», «вправа 2-4», «№ 1-2»
    range_pat = re.compile(
        r'(?:\b(?:практичн[а-яіїє]*|лабораторн[а-яіїє]*)\s+)?(?:\b(?:завдан[а-яіїє]*|вправ[а-яіїє]*|пункт[а-яіїє]*|номер[а-яіїє]*)\b|(?:завд|впр|ном)\b\.?|\bп\.\s*|№)\s*(?:№\s*)?(\d+)\s*[-–—]\s*(\d+)',
        re.IGNORECASE
    )
    for m in range_pat.finditer(text):
        if NUMBER_UNIT_PAT.match(text, m.end()):
            # The number after hyphen is a score (e.g. «Завдання 1 - 8 балів»), not a task range.
            # Treat the first number as a single task number.
            found_nums.add(int(m.group(1)))
            continue
        start, end = int(m.group(1)), int(m.group(2))
        if start < end <= start + 15:
            for n in range(start, end + 1):
                found_nums.add(n)

    # Діапазон перед ключовим словом: «1-3 завдання», «2–4 вправи».
    leading_range_pat = re.compile(
        r'(?<![\w\d])(\d+)\s*[-–—]\s*(\d+)\s+(?:практичн[а-яіїє]*\s+|лабораторн[а-яіїє]*\s+)?'
        r'(?:завдан[а-яіїє]*|вправ[а-яіїє]*|пункт[а-яіїє]*)\b',
        re.IGNORECASE
    )
    for m in leading_range_pat.finditer(text):
        start, end = int(m.group(1)), int(m.group(2))
        if start < end <= start + 15:
            for n in range(start, end + 1):
                found_nums.add(n)

    # Ключові слова-якорі: завдання, вправа, номер, пункт, № (у всіх відмінках та скороченнях)
    KEYWORD_PAT = re.compile(
        r'(?:\b(?:практичн[а-яіїє]*|лабораторн[а-яіїє]*)\s+)?(?:\b(?:завдан[а-яіїє]*|вправ[а-яіїє]*|пункт[а-яіїє]*|номер[а-яіїє]*)\b|(?:завд|впр|ном)\b\.?|\bп\.\s*|№)',
        re.IGNORECASE
    )

    # Роздільники між числами після ключового слова
    # Дозволяємо: пробіли, коми, крапки з комою, «та», «і», «й», «та й», «і», «and», «№»
    SEP_PAT = re.compile(r'(?:\s*(?:,|;|та|і|й|and)\s*|\s+)(?:№\s*)?', re.IGNORECASE)
    NUM_PAT = re.compile(r'\d+')

    # Пара «N - M» після номера завдання: «1 - 8 балів» — це номер 1 і 8 балів,
    # а не діапазон завдань 1..8.
    SCORE_PAIR_PAT = re.compile(r'\s*[-–—]\s*(\d+)(?:[.,]\d+)?')

    # Потім шукаємо всі входження ключового слова та числа після нього
    for kw_match in KEYWORD_PAT.finditer(text):
        pos = kw_match.end()
        # Після ключового слова зчитуємо числа, розділені сепараторами
        while pos < len(text):
            sep_m = SEP_PAT.match(text, pos)
            if sep_m:
                after_sep = sep_m.end()
            else:
                after_sep = pos

            num_m = NUM_PAT.match(text, after_sep)
            if not num_m:
                break
            n = int(num_m.group(0))

            unit_m = NUMBER_UNIT_PAT.match(text, num_m.end())
            if unit_m:
                # «4 бали» — це оцінка/одиниця, а не номер завдання.
                pos = unit_m.end()
                continue

            pair_m = SCORE_PAIR_PAT.match(text, num_m.end())
            if pair_m:
                second_unit_m = NUMBER_UNIT_PAT.match(text, pair_m.end())
                if second_unit_m:
                    # «Завдання 1 - 8 балів»: перше число — номер завдання,
                    # друге — бали. Продовжуємо скан, щоб підхопити наступні
                    # пари «2 - 12 балів» навіть без повторного ключового слова.
                    if 1 <= n <= 50:
                        found_nums.add(n)
                    pos = second_unit_m.end()
                    continue
                # «Завдання 1-3» без одиниць — справжній діапазон номерів завдань.
                start, end = n, int(pair_m.group(1))
                if start < end <= start + 15:
                    for k in range(start, end + 1):
                        found_nums.add(k)
                elif 1 <= n <= 50:
                    found_nums.add(n)
                pos = pair_m.end()
                continue

            if 1 <= n <= 50:
                found_nums.add(n)
            pos = num_m.end()

    # Якщо вчитель вжив конструкцію «всі N завдань» — це ЗАГАЛЬНА кількість, не конкретні номери
    all_N_pattern = re.compile(
        r'(?:всі|усі)\s+\d+\s+(?:практичн\w+\s+)?(?:завдан|вправ|пункт)',
        re.IGNORECASE
    )
    if all_N_pattern.search(text) and not found_nums:
        return []

    return sorted(found_nums)


_HTML_KNOWN_TAG_RE = re.compile(
    r'</?(?:'
    r'a|abbr|article|aside|b|blockquote|br|caption|code|col|colgroup|dd|div|dl|dt|em|'
    r'figcaption|figure|font|h[1-6]|hr|i|img|iframe|li|main|mark|nav|ol|p|pre|s|section|'
    r'small|span|strike|strong|sub|sup|table|tbody|td|tfoot|th|thead|tr|u|ul|video|audio|'
    r'source|style|script|o:p|v:[a-z]+|w:[a-z]+|m:[a-z]+'
    r')\b[^>]*>',
    re.IGNORECASE | re.DOTALL,
)


def strip_html_tags(text: str) -> str:
    """
    Видаляє HTML-розмітку, стилі та сутності, зберігаючи звичайний текст.

    На відміну від старого `<[^>]+>`, видаляються лише відомі HTML-теги.
    Це захищає математичні та програмістські умови: `2 < 3 і 5 > 4`
    більше не перетворюється на `2 4`.

    1. Замінює блочні теги (<br>, </p>, </div>, </li>, </tr>, </h1>..</h6>) на переноси рядка.
    2. Видаляє скрипти та стилі разом із їхнім вмістом.
    3. Вирізає відомі HTML-теги: <span ...>, <b>, <u>, <em>, <o:p> тощо.
    4. Декодує HTML-сутності (&nbsp;, &quot;, &lt;, &gt;, &#39; тощо).
    5. Замінює нерозривні пробіли (\xa0, &nbsp;) та схлопує зайві пробіли.
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)

    # Коментарі та небезпечні блоки — повністю, разом із вмістом
    s = re.sub(r'<!--[\s\S]*?-->', '', text)
    s = re.sub(r'<(style|script)\b[^>]*>[\s\S]*?</\1\s*>', '', s, flags=re.IGNORECASE)
    # Блочні розділювачі -> переноси рядків, щоб слова не злипалися
    s = re.sub(r'<(?:br\s*/?|/p|/div|/li|/tr|/h[1-6])\s*>', '\n', s, flags=re.IGNORECASE)
    # Тільки відомі HTML-теги: не чіпаємо «<», «>» у математиці та коді
    s = _HTML_KNOWN_TAG_RE.sub('', s)
    s = html.unescape(s)
    s = s.replace('\xa0', ' ').replace('&nbsp;', ' ')
    s = re.sub(r'[ \t]+', ' ', s)
    s = re.sub(r'\n\s*\n\s*\n+', '\n\n', s)
    return s.strip()


def extract_task_questions(text: str, explicit_count: int = 0) -> list[str]:
    """
    Виявляє та видобуває формулювання запитань або практичних завдань
    із тексту завдання вчителя (опису або матеріалів).
    Розумно розрізняє теоретичні нумеровані списки на слайдах лекції
    та реальні практичні завдання (наприклад, Завдання 1..3 на фінальних слайдах).
    """
    if not text or not str(text).strip():
        return []

    # Очищуємо текст від HTML-розмітки та стилів (візуальний редактор вчителя, Word тощо)
    text = strip_html_tags(text)
    if not text:
        return []

    if explicit_count <= 0:
        explicit_count = detect_expected_task_count(text)

    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]

    # Патерн явної назви завдання («Завдання 1», «Практичне завдання 2», «Вправа 3»)
    task_named_pattern = re.compile(
        r'^(?:(?:📽️\s*)?(?:\[?\s*слайд\s*\d+\b[^\]\n\r]*\]?[\s\:\-]*)?)?(?:[•\-\*]?\s*(?:(?:практичн[еа]\s+)?(?:завдання|вправа|пункт)\s*(\d+)[\.\:\)\–\—\-]?))\s*(.*)',
        re.IGNORECASE
    )

    slide_header_pattern = re.compile(
        r'^(?:(?:📽️\s*)?\[?\s*слайд\s*\d+\b|практичн[еа]\s+завдання|практична\s+робота|домашнє\s+завдання|самостійна\s+робота|інструкційна\s+картка|тема\s*:|мета\s*:|обладнання\s*:|хід\s+роботи\s*:|[-=_]{3,})',
        re.IGNORECASE
    )

    practical_section_pattern = re.compile(
        r'^(?:\[?слайд\s*\d+\]?[\s\:\-]*)?(?:практичн[еа]\s+завдання|практична\s+робота|домашнє\s+завдання|завдання\s+до\s+уроку|завдання\s+для\s+закріплення|самостійна\s+робота)',
        re.IGNORECASE
    )

    # 1. Спочатку перевіряємо, чи є в тексті чітко названі завдання («Завдання 1», «Завдання 2»...)
    explicit_named_tasks = []
    current_named = []
    for line in lines:
        m = task_named_pattern.match(line)
        if m:
            if current_named:
                explicit_named_tasks.append(' '.join(current_named).strip())
                current_named = []
            current_named.append(line)
            continue

        if slide_header_pattern.match(line):
            if current_named:
                explicit_named_tasks.append(' '.join(current_named).strip())
                current_named = []
            continue

        if current_named and not line.startswith(('http://', 'https://')):
            if len(current_named) < 4 and len(line) < 250:
                current_named.append(line)
            else:
                explicit_named_tasks.append(' '.join(current_named).strip())
                current_named = []

    if current_named:
        explicit_named_tasks.append(' '.join(current_named).strip())

    cleaned_named = []
    for q in explicit_named_tasks:
        q_strip = q.strip()
        if len(q_strip) >= 5 and q_strip not in cleaned_named:
            cleaned_named.append(q_strip)

    # Якщо знайдено 2+ явно названих завдань — це саме практичні завдання!
    # Вони мають безумовний пріоритет над теоретичними списками на слайдах.
    if len(cleaned_named) >= 2:
        if explicit_count > 0:
            return cleaned_named[:explicit_count]
        return cleaned_named[:30]

    # 2. Якщо явно названих завдань немає, шукаємо розділ «Практичне завдання» / «Домашнє завдання»
    # і витягуємо завдання саме з цього розділу
    practical_lines = []
    in_practical_section = False
    for line in lines:
        if practical_section_pattern.match(line):
            in_practical_section = True
            continue
        if in_practical_section:
            practical_lines.append(line)

    target_lines = practical_lines if practical_lines else lines

    num_pattern = re.compile(
        r'^(?:(?:📽️\s*)?(?:\[?\s*слайд\s*\d+\b[^\]\n\r]*\]?[\s\:\-]*)?)?(?:[•\-\*]?\s*(?:(?:\d+|[IVXLCDM]+)[\.\)\–\—\-]|(?:питання|завдання|вправа|відповідь|№)\s*\d+[\.\:\)\–\—\-]?))\s*(.*)',
        re.IGNORECASE
    )

    rubric_or_step_ignore = re.compile(
        r'(?:\b\d+\s+бал\w*[\:\-]|критерії\s+оцінювання|^(?:крок|етап)\s*\d+|^(?:таблиця\s*\d+|назва\s+поля|тип\s+даних|первинний\s+ключ|зовнішній\s+ключ)|^[•\-\*·]?\s*(?:за\s+множинністю|за\s+обов\'язковістю|pk:|fk:))',
        re.IGNORECASE
    )

    questions = []
    current_q = []
    for line in target_lines:
        if rubric_or_step_ignore.search(line):
            continue
        m = num_pattern.match(line)
        if m:
            if current_q:
                questions.append(' '.join(current_q).strip())
                current_q = []
            current_q.append(line)
            continue

        if slide_header_pattern.match(line):
            if current_q:
                questions.append(' '.join(current_q).strip())
                current_q = []
            continue

        if current_q and not line.startswith(('http://', 'https://')):
            if len(current_q) < 4 and len(line) < 250:
                current_q.append(line)
            else:
                questions.append(' '.join(current_q).strip())
                current_q = []
        elif '?' in line:
            sub_qs = re.findall(r'[^.!?\n]+(?:\?)', line)
            for sq in sub_qs:
                sq_clean = sq.strip(' -•*–')
                if len(sq_clean) > 8 and sq_clean not in questions:
                    questions.append(sq_clean)
    if current_q:
        questions.append(' '.join(current_q).strip())
    if not questions:
        raw_qs = re.findall(r'[^.!?\n\r]+(?:\?)', text)
        for rq in raw_qs:
            rq_clean = rq.strip(' \t\n\r-•*–')
            if len(rq_clean) > 8 and rq_clean not in questions:
                questions.append(rq_clean)

    cleaned = []
    for q in questions:
        q_strip = q.strip()
        if len(q_strip) >= 5 and q_strip not in cleaned:
            cleaned.append(q_strip)

    if explicit_count > 0 and len(cleaned) >= explicit_count:
        return cleaned[:explicit_count]

    return cleaned[:30]


SINGLE_TASK_KEYWORDS = [
    'робота над проєктом', 'робота над проектом', 'робота з проєктом', 'робота з проектом',
    'зробити проєкт', 'зробити проект', 'створити проєкт', 'створити проект',
    'проєктна робота', 'проектна робота', 'виконання проєкту', 'виконання проекту',
    'розробка проєкту', 'розробка проекту', 'написати проєкт', 'написати проект',
    'проєкт', 'проект',
    'створити презентацію', 'підготувати презентацію', 'розробити презентацію', 'презентація на тему',
    'створити програму', 'написати програму', 'розробити програму', 'написання коду',
    'виконати практичну роботу', 'практична робота', 'лабораторна робота', 'дослідницька робота',
    'опрацювати тему', 'опрацювання теми', 'вивчення теми',
    'підготувати повідомлення', 'підготувати доповідь', 'підготувати реферат',
    'написати твір', 'написати есе', 'творча робота',
    'створити буклет', 'створити веб-сторінку', 'створити сайт', 'створити плакат', 'створити постер',
    'створити базу даних', 'створити таблицю', 'заповнити таблицю', 'електронна таблиця',
    'база даних', 'бази даних', 'баз даних', 'базою даних',
    'реляційн', 'сутність', 'сутност', 'атрибут', 'первинний ключ', 'зовнішній ключ',
    'ер-схем', 'er-схем', 'ms access', 'access', 'індивідуальне завдання',
    'побудувати діаграму', 'створити діаграму', 'намалювати схему', 'створити схему',
    'створити текстовий документ', 'провести дослідження', 'знайти та опрацювати інформацію',
    'створити зображення', 'виконати обчислення', 'налаштувати програму', 'створити вебсторінку',
    'виконати послідовність практичних дій', 'виконати завдання за інструкцією'
]


def sanitize_unassigned_task_mentions(
    summary: str,
    weaknesses: list[str],
    feedback_comment: str,
    allowed_task_nums: set[int] = None,
    is_single_task: bool = False
) -> tuple[str, list[str], str]:
    """
    Видаляє з відгуку ШІ (summary, weaknesses, feedback_comment) будь-які неправомірні
    претензії щодо невиконання завдань, які не входили до Scope of Work.
    """
    clean_summary = summary or ""
    clean_weaknesses = list(weaknesses) if weaknesses else []
    clean_feedback = feedback_comment or ""

    if is_single_task:
        # Для одного комплексного завдання заборонені будь-які «виконано X з Y» та «не виконано завдання/вправу N»
        ratio_pat = re.compile(
            r'(?:\b(?:виконано|опрацьовано|зараховано|здано|надано)\s+(?:лише\s+)?(?:\d+|одне|два|три|чотири)\s+(?:з|із)\s+(?:\d+|двох|трьох|чотирьох|п\'яти)\s*(?:практичн\w*|завдан\w*|вправ\w*)?[\.\,\;]?|'
            r'\b(?:\d+|одне|два|три|чотири)\s+(?:з|із)\s+(?:\d+|двох|трьох|чотирьох|п\'яти)\s+(?:завдан\w*|практичн\w*|вправ\w*)\b)',
            re.IGNORECASE
        )
        task_fail_pat = re.compile(
            r'(?:(?:не\s*виконано|пропущено|відсутнє|відсутня|відсутній|не\s*зроблено|не\s*надано|відсутня\s*відповідь\s*на|не\s*відповів\s*на)\s+(?:завдання|вправ[а-яіїє]*|питання|номер[а-яіїє]*|№|пункт[а-яіїє]*)\s*\d+[\.\,\;]?|'
            r'(?:завдання|вправ[а-яіїє]*|питання|номер[а-яіїє]*|№|пункт[а-яіїє]*)\s*\d+\s*(?:не\s*виконано|пропущено|відсутнє|відсутня|не\s*зроблено|не\s*надано|залишилось\s*без\s*відповіді)[\.\,\;]?|'
            r'(?:не\s*виконано|пропущено)\s*(?:всі|інші|решту)\s*(?:вправи|завдання|пункти)[\.\,\;]?)',
            re.IGNORECASE
        )

        clean_weaknesses = [w for w in clean_weaknesses if not ratio_pat.search(str(w)) and not task_fail_pat.search(str(w))]
        clean_summary = ratio_pat.sub('', clean_summary)
        clean_summary = task_fail_pat.sub('', clean_summary)
        clean_feedback = ratio_pat.sub('', clean_feedback)
        clean_feedback = task_fail_pat.sub('', clean_feedback)

    elif allowed_task_nums is not None:
        # Дозволені лише завдання з allowed_task_nums
        non_scoped_nums = [n for n in range(1, 51) if n not in allowed_task_nums]
        for n in non_scoped_nums:
            pat1 = re.compile(rf'(?:завдання|вправ[а-яіїє]*|номер[а-яіїє]*|№)\s*{n}\s*(?:не\s*виконано|пропущено|відсутнє|відсутня|не\s*зроблено|не\s*надано|залишилось\s*без\s*відповіді)', re.IGNORECASE)
            pat2 = re.compile(rf'(?:не\s*виконано|пропущено|відсутнє|відсутня|пропущено\s*виконання|відсутня\s*відповідь\s*на|не\s*відповів\s*на)\s*(?:завдання|вправ[а-яіїє]*|номер[а-яіїє]*|№)\s*{n}\b', re.IGNORECASE)
            clean_weaknesses = [w for w in clean_weaknesses if not pat1.search(str(w)) and not pat2.search(str(w))]
            clean_summary = pat1.sub('', clean_summary)
            clean_summary = pat2.sub('', clean_summary)
            clean_feedback = pat1.sub('', clean_feedback)
            clean_feedback = pat2.sub('', clean_feedback)

        # Якщо загальна кількість у співвідношенні «X з Y» відрізняється від len(allowed_task_nums)
        if len(allowed_task_nums) > 0:
            wrong_total_pat = re.compile(
                rf'\b(?:виконано|опрацьовано|зараховано)\s+\d+\s+(?:з|із)\s+(?!{len(allowed_task_nums)}\b)\d+\s*(?:завдан\w*|практичн\w*|вправ\w*)?',
                re.IGNORECASE
            )
            clean_weaknesses = [w for w in clean_weaknesses if not wrong_total_pat.search(str(w))]
            clean_summary = wrong_total_pat.sub('', clean_summary)
            clean_feedback = wrong_total_pat.sub('', clean_feedback)

    # Очищення від подвійних пробілів та некоректної пунктуації після видалення
    clean_summary = re.sub(r'\s{2,}', ' ', clean_summary).strip(' ,;')
    clean_feedback = re.sub(r'\s{2,}', ' ', clean_feedback).strip(' ,;')

    return clean_summary, clean_weaknesses, clean_feedback


def find_question_by_task_num(questions: list[str], target_num: int) -> str | None:
    """
    Знаходить конкретне формулювання завдання за його номером (наприклад, номер 2).
    Шукає насамперед семантичні мітки («Вправа 2», «Завдання 2», «№ 2», «2.») у списку знайдених питань.
    Запобігає хибному співставленню за позицією списку (num - 1), коли перший елемент
    є заголовком розділу, темою або вступним теоретичним запитанням.
    """
    if not questions or target_num is None:
        return None

    t_str = str(target_num)

    # 1. Пошук явних назв («Вправа 2», «Завдання 2», «Пункт 2», «Номер 2», «№ 2», «№2»)
    named_pattern = re.compile(
        rf'(?:\b(?:завдан[а-яіїє]*|вправ[а-яіїє]*|пункт[а-яіїє]*|номер[а-яіїє]*|exercise|task)\b|(?:завд|впр|ном)\b\.?|\bп\.\s*|№)\s*(?:№\s*)?{t_str}\b',
        re.IGNORECASE
    )
    for q in questions:
        if named_pattern.search(q):
            return q

    # 2. Пошук номера на початку рядка/питання (наприклад: «2.», «2)», «[Слайд X] 2.»)
    start_num_pattern = re.compile(
        rf'^(?:[•\-\*]\s*)?{t_str}[\.\)\:\–\—\-]\s+',
        re.IGNORECASE
    )
    cleaned_questions = [re.sub(r'^(?:📽️\s*)?\[?\s*слайд\s*\d+(?:\s*/\s*\d+)?\s*[\]\:\-]\s*', '', q, flags=re.IGNORECASE) for q in questions]
    for original, cleaned in zip(questions, cleaned_questions):
        if start_num_pattern.search(cleaned):
            return original

    # 3. Пошук номера як окремого пункту всередині тексту
    body_num_pattern = re.compile(rf'(?:^|\n|\b)\s*{t_str}[\.\)]\s+[А-Яа-яA-Za-z]', re.IGNORECASE)
    for original, cleaned in zip(questions, cleaned_questions):
        if body_num_pattern.search(cleaned):
            return original

    # 4. Позиційний fallback (idx = target_num - 1) КАТЕГОРИЧНО ЗАБОРОНЕНО (Section 19),
    # оскільки список може містити заголовки, теорію, приклади або питання для самоперевірки.
    # Номер завдання визначається ВИКЛЮЧНО за явним маркером (Вправа 2, Завдання 2, № 2, 2., 2)).
    return None


def extract_criteria_and_requirements_from_text(
    text: str,
    assignment_title: str = "",
    assignment_desc: str = "",
    task_type: str = ""
) -> dict:
    """
    Виявляє та видобуває із тексту вчительських матеріалів (презентацій, PDF, документів) або опису:
    - Критерії оцінювання (criteria: list[dict]) з прив'язкою до поточного завдання (applies_to, mandatory)
    - Вимоги до оформлення та формату (format_requirements: list[str])
    - Розподіл балів / шкалу (rubric_points: list[dict])
    - Обов'язкові складові роботи (mandatory_components: list[str])
    Критерії з файлів іншої вправи або не заданого завдання отримують mandatory = False
    і не застосовуються як обов'язкові критерії.
    """
    if not text or not text.strip():
        return {
            'criteria': [],
            'format_requirements': [],
            'rubric_points': [],
            'mandatory_components': []
        }

    criteria = []
    format_requirements = []
    rubric_points = []
    mandatory_components = []

    context_text = f"{assignment_title} {assignment_desc}".strip().lower()
    assigned_nums = parse_teacher_specific_task_numbers(context_text)

    lines = [l.strip() for l in text.strip().splitlines() if l.strip()]

    exercise_header_pattern = re.compile(
        r'^(?:[•\-\*#]*\s*)?(?:(?:вправа|завдання|exercise|task|№)\s*(\d+)|\b(?:вправа|завдання|ход\s+роботи)\b)(.*)',
        re.IGNORECASE
    )
    criteria_header_pattern = re.compile(
        r'^(?:[•\-\*#]*\s*)?(?:критерії(?:\s+оцінювання)?|вимоги(?:\s+до\s+(?:оформлення|роботи|результату|презентації|проєкту|виконання))?|шкала(?:\s+оцінювання)?|розподіл\s+балів|правила\s+оформлення|обов\'?язкові\s+складові)\s*[:\-\—]?',
        re.IGNORECASE
    )
    stop_header_pattern = re.compile(
        r'^(?:[•\-\*#]*\s*)?(?:теорія|приклад|хід\s+роботи|питання|література|джерела|додаткові\s+вправи|слайд\s*\d+|тема\s*:|мета\s*:)\b',
        re.IGNORECASE
    )

    in_criteria_section = False
    current_section = "Критерії оцінювання"
    current_exercise_name = ""
    current_exercise_num = None
    applies_to_current = True

    for line in lines:
        ex_m = exercise_header_pattern.match(line)
        if ex_m:
            current_exercise_name = line.strip(' \t•-*#–—;.,')
            if ex_m.group(1):
                try:
                    current_exercise_num = int(ex_m.group(1))
                except (ValueError, TypeError):
                    current_exercise_num = None
            else:
                current_exercise_num = None

            # Перевіряємо, чи цей розділ вправи належить поточному завданню
            if assigned_nums:
                applies_to_current = bool(current_exercise_num and current_exercise_num in assigned_nums)
            elif context_text:
                # Якщо вчитель задав створити презентацію, а вправа 1 — "буклет" чи "таблиця", це інша вправа
                ex_lower = current_exercise_name.lower()
                is_ex_mentioned = any(kw in ex_lower for kw in ['презентаці', 'слайд'] if task_type == 'presentation')
                is_ex_named_in_desc = any(w in context_text for w in ex_lower.split() if len(w) > 4)
                applies_to_current = is_ex_mentioned or is_ex_named_in_desc or ('вправа' not in context_text and 'завдання' not in context_text and not current_exercise_num)
            else:
                applies_to_current = True

        if criteria_header_pattern.match(line):
            in_criteria_section = True
            current_section = line.strip(' \t•-*#–—;.,')
            crit_h_lower = current_section.lower()

            # Якщо в заголовку критеріїв явно вказано поточний продукт (наприклад: «Критерії оцінювання цієї презентації»)
            if any(kw in crit_h_lower for kw in ['цієї презентації', 'до презентації', 'презентаці']) and task_type == 'presentation':
                applies_to_current = True
            elif 'цієї' in crit_h_lower or 'цього' in crit_h_lower:
                applies_to_current = True
            elif current_exercise_num and assigned_nums and current_exercise_num not in assigned_nums:
                applies_to_current = False

            after_col = line.split(':', 1)[-1].strip() if ':' in line else ""
            if len(after_col) > 3 and not criteria_header_pattern.match(after_col):
                line = after_col
            else:
                continue
        elif stop_header_pattern.match(line):
            in_criteria_section = False
            continue

        clean_item = line.strip(' \t•-*#–—;.,')
        if not clean_item or len(clean_item) < 3:
            continue

        pts_match = re.search(r'\(?\s*(\d+(?:[.,]\d+)?)\s*(?:бал\w*|б\.)\s*\)?', clean_item, re.IGNORECASE)
        pts = float(pts_match.group(1).replace(',', '.')) if pts_match else None

        is_format = bool(re.search(r'\b(?:слайд\w*|шрифт\w*|формат\w*|сторінк\w*|титульн\w*|розмір\w*|pdf|docx|презентац\w*)\b', clean_item, re.IGNORECASE))
        is_conclusion = bool(re.search(r'\b(?:висновок\w*|підсумок\w*)\b', clean_item, re.IGNORECASE))
        is_sources = bool(re.search(r'\b(?:джерел\w*|літератур\w*)\b', clean_item, re.IGNORECASE))
        is_illustration = bool(re.search(r'\b(?:ілюстрац\w*|малюнк\w*|зображен\w*|фото)\b', clean_item, re.IGNORECASE))

        if in_criteria_section or pts is not None or (is_format and any(k in clean_item.lower() for k in ['не менше', 'мінімум', 'наявність', 'обов', 'титульний'])):
            rule_entry = {
                'name': clean_item,
                'points': pts,
                'is_format': is_format,
                'is_conclusion': is_conclusion,
                'is_sources': is_sources,
                'is_illustration': is_illustration,
                'source': 'teacher_file',
                'source_location': current_section,
                'applies_to': task_type or (current_exercise_name if applies_to_current else 'other_exercise'),
                'mandatory': bool(applies_to_current),
            }
            if rule_entry not in criteria:
                criteria.append(rule_entry)

            if applies_to_current:
                if pts is not None:
                    rubric_points.append({'item': clean_item, 'points': pts})
                if is_format:
                    format_requirements.append(clean_item)
                if is_conclusion or is_sources or is_illustration or 'титульний' in clean_item.lower():
                    mandatory_components.append(clean_item)

    return {
        'criteria': criteria,
        'format_requirements': format_requirements,
        'rubric_points': rubric_points,
        'mandatory_components': mandatory_components
    }


def analyze_student_comment_nuance(
    comment_student: str,
    desc: str = "",
    custom_criteria: str = "",
    format_requirements: list[str] = None
) -> dict:
    """
    Аналізує коментар учня на наявність:
    1. Змістовного наповнення (висновки, підсумки, пояснення, розв'язки).
    2. Порожніх непідтверджених декларацій («Я все зробив», «Я виконав усі вимоги»).
    3. Суворих обмежень вчителя щодо розміщення (наприклад, вимога мати висновок САМЕ НА СЛАЙДІ презентації).
    """
    comment = (comment_student or "").strip()
    if not comment:
        return {
            'has_comment': False,
            'has_substance': False,
            'is_unsubstantiated_declaration': False,
            'substance_type': None,
            'conclusion_text': None,
            'format_strictly_requires_file': False,
            'guidance': ''
        }

    combined_instr = f"{desc} {custom_criteria} {' '.join(format_requirements or [])}".lower()

    # 1. Перевірка на непідтверджену декларацію (без реального змісту роботи)
    empty_claims = [
        'я все зробив', 'я все виконав', 'я виконав усі вимоги', 'я зробив усі завдання',
        'все правильно', 'робота готова', 'ось моя робота', 'все зроблено',
        'я все написав', 'завдання виконано', 'я постарався', 'поставте 12'
    ]
    cleaned_lower = re.sub(r'[^\w\s]', '', comment.lower()).strip()
    is_empty_declaration = (
        len(comment) < 120 and
        any(claim in cleaned_lower for claim in empty_claims) and
        not any(kw in cleaned_lower for kw in ['отже', 'тому що', 'в результаті', 'дослідивши', 'висновок', 'вважаю'])
    )

    # 2. Перевірка наявності висновку
    has_conclusion = bool(re.search(
        r'\b(?:висновок\w*|підсумок\w*|підсумовуючи|отже|в результаті|дійшов висновку|зробив висновок)\b',
        comment,
        re.IGNORECASE
    )) or (len(comment) > 40 and not is_empty_declaration and any(w in comment.lower() for w in ['оскільки', 'тому що', 'показав, що', 'дозволяє зробити висновок']))

    # 3. Перевірка, чи вчитель прямо вимагав наявність висновку САМЕ В ПРЕЗЕНТАЦІЇ / НА СЛАЙДІ
    format_strictly_requires_file = bool(re.search(
        r'(?:висновок[^\n\r]{0,40}(?:слайд[іау]|презентаці[їі])|(?:слайд[іау]|презентаці[їі])[^\n\r]{0,40}висновок|висновок\s+у\s+документі)',
        combined_instr,
        re.IGNORECASE
    ))

    substance_type = 'conclusion' if has_conclusion else ('explanation' if len(comment) > 20 and not is_empty_declaration else 'empty_declaration')

    guidance = ""
    if has_conclusion:
        if format_strictly_requires_file:
            guidance = (
                "Учень надав змістовний висновок у коментарі до здачі. Проте за прямою вимогою вчителя висновок "
                "має міститися безпосередньо на слайді презентації. Зміст зарахувати, вимогу оформлення позначити як частково "
                "виконану, дати рекомендацію перенести висновок на слайд презентації. НЕ заявляти, що висновок повністю відсутній!"
            )
        else:
            guidance = (
                "Учень надав змістовний висновок у коментарі до здачі. Спосіб подання дозволений, тому змістовий критерій "
                "наявності висновку вважається повністю виконаним. НЕ знижувати оцінку за відсутність висновку у файлі!"
            )
    elif is_empty_declaration:
        guidance = (
            "Коментар учня є загальною непідтвердженою заявою («все виконав»). Не зараховувати як доказ виконання критеріїв "
            "без наявності фактичного підтвердження у зданих матеріалах."
        )

    return {
        'has_comment': True,
        'has_substance': (not is_empty_declaration and len(comment) >= 15),
        'is_unsubstantiated_declaration': is_empty_declaration,
        'substance_type': substance_type,
        'conclusion_text': comment if has_conclusion else None,
        'format_strictly_requires_file': format_strictly_requires_file,
        'guidance': guidance
    }


# ═══════════════════════════════════════════════════════════════════════════════
# ДИНАМІЧНА ІНТЕРПРЕТАЦІЯ ТИПУ, ОБСЯГУ ТА ОЧІКУВАНОГО РЕЗУЛЬТАТУ ЗАВДАННЯ
# ═══════════════════════════════════════════════════════════════════════════════

ASSIGNMENT_TASK_TYPES = [
    'presentation',        # Презентація, слайди
    'programming',         # Програмування, код
    'table',               # Електронна таблиця, розрахунки Excel/Sheets
    'database',            # База даних, Access, SQL
    'diagram',             # Діаграма, схема, графік
    'creative',            # Творча робота, малюнок, плакат, буклет
    'project',             # Проєкт, комплексна розробка
    'research',            # Дослідження, краєзнавство, пошук інформації
    'document',            # Текстовий документ, реферат, есе, твір
    'calculation',         # Математичні/фізичні обчислення, задачі
    'question_answer',     # Відповіді на конкретні запитання, тести
    'practical',           # Практична або лабораторна робота за інструкцією
    'other',               # Загальне завдання
]


class TaskComponentsList(list):
    """
    Список компонентів завдання, який підтримує пряму перевірку типу через оператор in:
    'presentation' in components -> True
    а також стандартну роботу зі словниками [{'type': 'presentation', ...}]
    """
    def __contains__(self, item):
        if super().__contains__(item):
            return True
        return any(isinstance(c, dict) and c.get('type') == item for c in self)


def extract_assignment_topic_and_action(
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    subject_name: str = ""
) -> dict:
    """
    Розділяє тему (topic) та дію (action) у завданні вчителя (SOURCE A).
    Запобігає хибному перетворенню теми на тип завдання (наприклад,
    «Створити презентацію про програмування» -> topic='програмування', task_type='presentation').
    """
    t_clean = strip_html_tags(title or "").strip()
    d_clean = strip_html_tags(desc or "").strip()
    c_clean = strip_html_tags(custom_criteria or "").strip()

    topic_patterns = [
        r'\bна\s+тему\s+["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
        r'\bза\s+темою\s+["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
        r'\b(?:з|із)\s+теми\s+["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
        r'\bщодо\s+["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
        r'\bприсвячен[а-яіїє]*\s+["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
        r'\bпро\s+["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
        r'\bпро[єе]кт[а-яіїє]*\s+["«\']([^"»\']+)["»\']',
        r'\bтема\s*:\s*["«\']?([^"»\'\.\,\;\!\?\n]+)["«\']?',
    ]

    extracted_topic = ""
    topic_full_match = ""

    for pat in topic_patterns:
        m = re.search(pat, d_clean, re.IGNORECASE)
        if not m:
            m = re.search(pat, t_clean, re.IGNORECASE)
        if m:
            extracted_topic = m.group(1).strip()
            topic_full_match = m.group(0).strip()
            break

    # Якщо до знайденої теми випадково причепилася наступна дія (наприклад, «про штучний інтелект та відповісти на 5 питань»):
    if extracted_topic:
        action_split_m = re.search(
            r'\s+(?:та|і|й|а|але)\s+(?:відпові[а-яіїє]*|напис[а-яіїє]*|створ[а-яіїє]*|розроб[а-яіїє]*|викон[а-яіїє]*|скла[а-яіїє]*|побуду[а-яіїє]*|заповн[а-яіїє]*|розв\'яз[а-яіїє]*|перевір[а-яіїє]*|оформ[а-яіїє]*|захист[а-яіїє]*)\b',
            extracted_topic,
            re.IGNORECASE
        )
        if action_split_m:
            cutoff = action_split_m.start()
            truncated_topic = extracted_topic[:cutoff].strip()
            if truncated_topic:
                if topic_full_match and extracted_topic in topic_full_match:
                    topic_full_match = topic_full_match[:topic_full_match.find(extracted_topic) + len(truncated_topic)].strip()
                extracted_topic = truncated_topic

    action_kw_pattern = r'\b(?:створ[а-яіїє]*|розроб[а-яіїє]*|підготу[а-яіїє]*|напис[а-яіїє]*|скла[а-яіїє]*|побуду[а-яіїє]*|заповн[а-яіїє]*|викон[а-яіїє]*|розв\'яз[а-яіїє]*|намал[а-яіїє]*|оформ[а-яіїє]*|презентаці[а-яіїє]*|таблиц[а-яіїє]*|код[а-яіїє]*|програм[а-яіїє]*|баз[а-яіїє]*\s+даних|есе|твір|реферат)\b'
    has_action_in_desc = bool(re.search(action_kw_pattern, d_clean, re.IGNORECASE))
    has_action_in_title = bool(re.search(action_kw_pattern, t_clean, re.IGNORECASE))

    if not extracted_topic:
        if t_clean and has_action_in_desc and not has_action_in_title:
            extracted_topic = t_clean
        elif t_clean and not has_action_in_title:
            extracted_topic = t_clean
        elif d_clean and not has_action_in_desc:
            extracted_topic = d_clean
        else:
            extracted_topic = t_clean or subject_name or "Навчальна тема"

    masked_d = d_clean
    masked_t = t_clean

    if topic_full_match:
        masked_d = re.sub(re.escape(topic_full_match), ' __TOPIC__ ', masked_d, flags=re.IGNORECASE)
        masked_t = re.sub(re.escape(topic_full_match), ' __TOPIC__ ', masked_t, flags=re.IGNORECASE)
    elif extracted_topic and len(extracted_topic) >= 4 and extracted_topic.lower() != t_clean.lower():
        masked_d = re.sub(re.escape(extracted_topic), ' __TOPIC__ ', masked_d, flags=re.IGNORECASE)
        masked_t = re.sub(re.escape(extracted_topic), ' __TOPIC__ ', masked_t, flags=re.IGNORECASE)

    # Якщо Title є суто назвою теми уроку (без дієслів/продукту дії), а в описі задано дію:
    if has_action_in_desc and not has_action_in_title and t_clean:
        masked_t = ' __TOPIC__ '

    action_text = f"{masked_t} {masked_d} {c_clean}".strip().lower()

    return {
        'topic': extracted_topic,
        'subject': subject_name or 'Інформатика',
        'action_text': action_text,
        'raw_title': t_clean,
        'raw_desc': d_clean,
        'raw_criteria': c_clean
    }


def identify_task_components(
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    teacher_files_text: str = "",
    target_slide_text: str = "",
    subject_name: str = "",
    **kwargs
) -> TaskComponentsList:
    """
    Визначає окремі компоненти завдання (task_components) ВИКЛЮЧНО з інструкцій вчителя (SOURCE A).
    Навчальні матеріали та прикріплені файли вчителя (SOURCE B) НЕ створюють нових завдань
    і не перетворюють навчальні запитання для самоперевірки на завдання учня.
    """
    if not desc and 'description' in kwargs:
        desc = kwargs['description']

    topic_info = extract_assignment_topic_and_action(title, desc, custom_criteria, subject_name)
    combined = topic_info['action_text']
    s_clean = strip_html_tags(target_slide_text or "").strip()
    if s_clean:
        combined = f"{combined} {s_clean.lower()}"

    # Якщо в SOURCE A взагалі немає жодної інструкції або назви (екстремальний fallback)
    if not combined.replace('__topic__', '').strip() and teacher_files_text:
        combined = strip_html_tags(teacher_files_text[:1500]).lower()

    components = []

    # 1. Презентація
    if re.search(r'\b(?:презентаці[яієїю]|створити\s+слайд[а-яіїє]*|розробити\s+презентаці[а-яіїє]*|підготувати\s+презентаці[а-яіїє]*|powerpoint|pptx?|canva|гугл\s+презентаці[яієїю]|google\s+slides?)\b', combined):
        components.append({
            'type': 'presentation',
            'required': True,
            'source': 'teacher_description',
            'description': 'Створити презентацію'
        })

    # 2. Програмування (код, Python, Scratch)
    if re.search(r'\b(?:написати\s+програму|розробити\s+програму|створити\s+програму|програмний\s+код|код\s+програми|програм[ауиіе]\s+на\s+(?:python|пайтон|c\+\+|паскаль|java|scratch)|код\s+на\s+python|python|пайтон|pascal|паскаль|c\+\+|scratch|скретч|скрипт[а-яіїє]*)\b', combined):
        components.append({
            'type': 'programming',
            'required': True,
            'source': 'teacher_description',
            'description': 'Написати програмний код'
        })

    # 3. Відповіді на запитання (question_answer) - ТІЛЬКИ за прямою вимогою вчителя в SOURCE A
    has_qa = bool(re.search(
        r'\b(?:відпові[а-яіїє]*(?:\s+[\w\d]+){0,4}\s+(?:запитан|питан)[а-яіїє]*|дати\s+(?:[\w\d]+\s+){0,3}відповід[а-яіїє]*|контрольн[а-яіїє]*\s+(?:запитан|питан)[а-яіїє]*|тест[а-яіїє]*\b|опитуванн[а-яіїє]*|питанн[а-яіїє]*\s+\d+|запитанн[а-яіїє]*\s+\d+)\b',
        combined
    ))
    if has_qa:
        components.append({
            'type': 'question_answer',
            'required': True,
            'source': 'teacher_description',
            'description': 'Відповісти на контрольні запитання'
        })

    # 4. База даних (MS Access, SQL)
    if re.search(r'\b(?:баз[а-яіїє]*\s+даних|бд\b|ms\s+access|access\b|sql\b|sqlite|реляційн[а-яіїє]*\s+таблиц[а-яіїє]*)\b', combined):
        components.append({
            'type': 'database',
            'required': True,
            'source': 'teacher_description',
            'description': 'Спроєктувати базу даних'
        })

    # 5. Електронна таблиця (Excel, Таблиці)
    if re.search(r'\b(?:електронн[а-яіїє]*\s+таблиц[а-яіїє]*|створити\s+таблиц[яіюеь]|заповнити\s+таблиц[яіюеь]|побудувати\s+таблиц[яіюеь]|таблиц[яіюеь]\s+в\s+excel|таблиц[яіюеь]\s+результатів|excel|ексель|sheets|spreadsheet|табличн[а-яіїє]*\s+процесор[а-яіїє]*)\b', combined):
        components.append({
            'type': 'table',
            'required': True,
            'source': 'teacher_description',
            'description': 'Створити електронну таблицю'
        })

    # 6. Діаграма, схема, графік
    if re.search(r'\b(?:побудувати\s+діаграм[ауие]|діаграм[ауие]|графік[ауи]?|блок-схем[а-яіїє]*|інфографік[а-яіїє]*|ментальн[а-яіїє]*\s+карт[а-яіїє]*|mind\s*map)\b', combined):
        components.append({
            'type': 'diagram',
            'required': True,
            'source': 'teacher_description',
            'description': 'Побудувати діаграму / схему'
        })

    # 7. Творча робота (малюнок, буклет, плакат, колаж, відео)
    if re.search(r'\b(?:намалювати|малюнок|буклет|плакат|постер|листівк[а-яіїє]*|колаж|дизайн|відеоролик|відеомонтаж)\b', combined):
        components.append({
            'type': 'creative',
            'required': True,
            'source': 'teacher_description',
            'description': 'Створити творчу роботу'
        })

    # 8. Проєкт
    if re.search(r'\b(?:робота\s+над\s+.*?про[єе]ктом|навчальн[а-яіїє]*\s+про[єе]кт|створити\s+про[єе]кт|розробити\s+про[єе]кт)\b', combined) or (re.search(r'\bпро[єе]кт[а-яіїє]*\b', combined) and not components):
        components.append({
            'type': 'project',
            'required': True,
            'source': 'teacher_description',
            'description': 'Виконати навчальний проєкт'
        })

    # 9. Дослідження, пошук інформації (ТІЛЬКИ коли дослідження є самостійною дією, а не темою/змістом іншого продукту)
    is_genitive_research = bool(re.search(r'\b(?:таблиц[а-яіїє]*|презентаці[а-яіїє]*|результат[а-яіїє]*|дані)\s+(?:результатів\s+)?дослідження\b', combined))
    has_research_action = bool(re.search(r'\b(?:провести\s+дослідження|дослідити\s+|звіт\s+про\s+дослідження|пошукове\s+дослідження|пошук[а-яіїє]*\s+інформаці[а-яіїє]*|знайти\s+(?:в\s+інтернеті|інформацію|відомості))\b', combined))
    if has_research_action and not is_genitive_research:
        if not any(c['type'] in ['table', 'presentation', 'database', 'programming'] for c in components):
            components.append({
                'type': 'research',
                'required': True,
                'source': 'teacher_description',
                'description': 'Знайти та опрацювати інформацію'
            })

    # 10. Математичні обчислення, задачі
    if re.search(r'\b(?:обчисленн[а-яіїє]*|обчислити|розв\'язати\s+задач[а-яіїє]*|розв\'язок\s+задач[а-яіїє]*|знайти\s+значення\s+виразу|математичн[а-яіїє]*\s+розрахунк[а-яіїє]*)\b', combined):
        components.append({
            'type': 'calculation',
            'required': True,
            'source': 'teacher_description',
            'description': 'Розв\'язати задачі / виконати обчислення'
        })

    # 11. Текстовий документ / письмовий опис (есе, твір, реферат, опис алгоритму)
    if re.search(r'\b(?:текстов[а-яіїє]*\s+документ[а-яіїє]*|реферат[а-яіїє]*|есе\b|твір\b|повідомленн[а-яіїє]*|доповід[а-яіїє]*|статт[а-яіїє]*|конспект[а-яіїє]*|короткий\s+опис|опис\s+алгоритму)\b', combined):
        components.append({
            'type': 'document',
            'required': True,
            'source': 'teacher_description',
            'description': 'Скласти текстовий опис / документ'
        })

    if not components:
        if any(kw in combined for kw in ['практичн', 'лабораторн', 'інструкц']):
            components.append({
                'type': 'practical',
                'required': True,
                'source': 'teacher_description',
                'description': 'Виконати практичну роботу за інструкцією'
            })
        else:
            components.append({
                'type': 'other',
                'required': True,
                'source': 'teacher_description',
                'description': 'Виконати навчальне завдання'
            })

    return TaskComponentsList(components)


def determine_assignment_task_type(
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    teacher_files_text: str = "",
    target_slide_text: str = "",
    subject_name: str = "",
    **kwargs
) -> str:
    """
    Динамічно визначає основний тип завдання (main_task_type) на основі SOURCE A.
    Матеріали вчителя (наприклад, лекція у PowerPoint для завдання з баз даних)
    НІКОЛИ не перетворюють практичне завдання на інший тип.
    """
    if 'description' in kwargs and not desc:
        desc = kwargs['description']

    components = identify_task_components(
        title=title,
        desc=desc,
        custom_criteria=custom_criteria,
        target_slide_text=target_slide_text,
        subject_name=subject_name
    )
    comp_types = [c['type'] for c in components]

    # Пріоритет основного типу практичного продукту:
    for p_type in ['presentation', 'programming', 'table', 'database', 'diagram', 'creative', 'project', 'calculation', 'document', 'research', 'question_answer', 'practical']:
        if p_type in comp_types:
            return p_type

    # Лише якщо опис і назва були повністю порожніми, перевіряємо матеріали вчителя як останній fallback
    if not (title or desc) and teacher_files_text:
        tf_lower = teacher_files_text[:3000].lower()
        if re.search(r'\b(?:баз[а-яіїє]*\s+даних|ms\s+access|sql\b)\b', tf_lower):
            return 'database'
        if re.search(r'\b(?:програм[ауиіе]|код|python)\b', tf_lower):
            return 'programming'
        if re.search(r'\b(?:таблиц[яіюеь]|excel)\b', tf_lower):
            return 'table'
        if re.search(r'\b(?:презентаці[яієїю]|powerpoint)\b', tf_lower):
            return 'presentation'

    return 'practical' if any(kw in f"{title} {desc}".lower() for kw in ['робота', 'виконати', 'зробити']) else 'other'


def is_questions_expected(
    task_type: str,
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    task_components: list = None,
    target_slide_text: str = "",
    **kwargs
) -> bool:
    """
    Визначає, чи є модель «питання-відповідь» невід'ємною частиною того, що учень має здати.
    ГОЛОВНЕ ПРАВИЛО: questions_expected = True ТІЛЬКИ коли вчитель у SOURCE A прямо вимагає
    відповісти на запитання. Будь-які запитання для самоперевірки у файлах вчителя
    НЕ є завданням для учня.
    """
    if not desc and 'description' in kwargs:
        desc = kwargs['description']
    components = task_components if task_components is not None else kwargs.get('components')

    teacher_text = f"{title} {desc} {custom_criteria} {target_slide_text}".lower()
    has_explicit_teacher_qa = bool(re.search(
        r'\b(?:відпові[а-яіїє]*(?:\s+[\w\d]+){0,4}\s+(?:запитан|питан)[а-яіїє]*|дати\s+(?:[\w\d]+\s+){0,3}відповід[а-яіїє]*|контрольн[а-яіїє]*\s+(?:запитан|питан)[а-яіїє]*|тест[а-яіїє]*\b|опитуванн[а-яіїє]*|питанн[а-яіїє]*\s+\d+|запитанн[а-яіїє]*\s+\d+)\b',
        teacher_text
    ))
    if has_explicit_teacher_qa:
        return True

    if components:
        for c in components:
            c_type = c.get('type') if isinstance(c, dict) else str(c)
            c_req = c.get('required', True) if isinstance(c, dict) else True
            if c_type == 'question_answer' and c_req:
                return True

    if task_type == 'question_answer':
        return True

    return False


def categorize_task_requirements_and_criteria(
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    compiled_criteria: list = None,
    teacher_files_text: str = ""
) -> tuple[list[str], list[str], list[str], list[dict]]:
    """
    Розділяє вимоги та критерії на:
    1. teacher_requirements: обов'язкові вимоги вчителя (рядок-список для зворотної сумісності).
    2. teacher_criteria: обов'язкові критерії оцінювання вчителя.
    3. generic_quality_recommendations: загальні рекомендації до якості (НЕ знижують бал).
    4. mandatory_requirements: структурований список обов'язкових вимог із зазначенням source.
    """
    teacher_requirements = []
    teacher_criteria = []
    generic_quality_recommendations = []
    mandatory_requirements = []

    # 1. Індивідуальні критерії вчителя (SOURCE A - Пріоритет 2)
    if custom_criteria and custom_criteria.strip():
        for line in custom_criteria.strip().splitlines():
            line_s = line.strip(' \t\n\r-*•;')
            if len(line_s) > 2 and line_s not in teacher_requirements:
                teacher_requirements.append(line_s)
                teacher_criteria.append(line_s)
                mandatory_requirements.append({
                    'requirement': line_s,
                    'source': 'custom_criteria',
                    'mandatory': True
                })

    # 2. Явні вимоги з назви та опису вчителя (SOURCE A - Пріоритет 1)
    t_clean = strip_html_tags(title or "").strip()
    d_clean = strip_html_tags(desc or "").strip()

    for txt in [t_clean, d_clean]:
        if not txt:
            continue
        patterns = [
            r'\b(?:\d+\s+слайд\w*)\b',
            r'\b(?:титульн\w*\s+слайд\w*)\b',
            r'\b(?:висновок\w*|наявність\s+висновку)\b',
            r'\b(?:джерел\w*|список\s+джерел\w*|використані\s+джерела)\b',
            r'\b(?:\d+\s+ілюстрац\w*|\d+\s+малюнк\w*|\d+\s+зображен\w*)\b',
            r'\b(?:\d+\s+таблиц\w*)\b',
            r'\b(?:\d+\s+діаграм\w*)\b',
        ]
        for p in patterns:
            for m in re.finditer(p, txt, re.IGNORECASE):
                val = m.group(0).strip()
                if not any(val.lower() in r.lower() for r in teacher_requirements):
                    teacher_requirements.append(val)
                    mandatory_requirements.append({
                        'requirement': val,
                        'source': 'teacher_description',
                        'mandatory': True
                    })

        in_req_block = False
        for line in txt.splitlines():
            line_s = line.strip(' \t\n\r-*•;')
            if re.search(r'\b(?:вимог[а-яіїє]*|критері[а-яіїє]*)\b', line, re.IGNORECASE):
                in_req_block = True
                continue
            if in_req_block:
                if not line_s:
                    in_req_block = False
                    continue
                if line.strip().startswith(('-', '•', '*')) or re.match(r'^\d+[\.\)]', line.strip()):
                    clean_item = re.sub(r'^\d+[\.\)]\s*', '', line_s).strip()
                    if len(clean_item) > 2 and not any(clean_item.lower() in r.lower() for r in teacher_requirements):
                        teacher_requirements.append(clean_item)
                        mandatory_requirements.append({
                            'requirement': clean_item,
                            'source': 'teacher_description',
                            'mandatory': True
                        })

    # 3. Критерії з файлів учителя (SOURCE B), які мають mandatory == True і стосуються поточного завдання
    if compiled_criteria:
        for c in compiled_criteria:
            c_name = c['name'] if isinstance(c, dict) else str(c)
            c_name_clean = c_name.strip(' \t\n\r-*•;')
            is_mand = c.get('mandatory', True) if isinstance(c, dict) else True
            applies_to = c.get('applies_to', 'general') if isinstance(c, dict) else 'general'
            if not is_mand or applies_to == 'other_exercise':
                continue

            is_generic = any(kw in c_name_clean.lower() for kw in [
                'читабельний шрифт', 'охайне оформлення', 'єдиний стиль оформлення',
                'розподіл часу', 'грамотність', 'орфографічні помилки'
            ])
            if is_generic:
                if c_name_clean not in generic_quality_recommendations:
                    generic_quality_recommendations.append(c_name_clean)
            else:
                if c_name_clean and len(c_name_clean) > 2:
                    if not any(c_name_clean.lower() in r.lower() for r in teacher_requirements):
                        teacher_requirements.append(c_name_clean)
                    if not any(c_name_clean.lower() in r.lower() for r in teacher_criteria):
                        teacher_criteria.append(c_name_clean)
                    if not any(c_name_clean.lower() in r['requirement'].lower() for r in mandatory_requirements):
                        mandatory_requirements.append({
                            'requirement': c_name_clean,
                            'source': c.get('source', 'teacher_file') if isinstance(c, dict) else 'teacher_file',
                            'mandatory': True
                        })

    default_generic = [
        "Бажано використовувати читабельний шрифт та лаконічний текст",
        "Дотримуватися охайного візуального оформлення роботи"
    ]
    for dg in default_generic:
        if not any(dg.lower() in g.lower() for g in generic_quality_recommendations):
            generic_quality_recommendations.append(dg)

    return teacher_requirements, teacher_criteria, generic_quality_recommendations, mandatory_requirements


def extract_task_requirements(
    desc: str = "",
    custom_criteria: str = "",
    compiled_criteria: list = None,
    teacher_files_text: str = "",
    title: str = "",
    **kwargs
) -> list[str]:
    """
    Витягує реальні обов'язкові вимоги та критерії вчителя без вигадування неіснуючих обмежень.
    """
    if 'description' in kwargs and not desc:
        desc = kwargs['description']
    if 'teacher_files_content' in kwargs and not teacher_files_text:
        tfc = kwargs['teacher_files_content']
        if isinstance(tfc, list):
            teacher_files_text = "\n".join(str(x) for x in tfc)
        elif isinstance(tfc, str):
            teacher_files_text = tfc

    if teacher_files_text and compiled_criteria is None:
        t_type = determine_assignment_task_type(title, desc, custom_criteria, teacher_files_text)
        extracted = extract_criteria_and_requirements_from_text(
            teacher_files_text,
            assignment_title=title,
            assignment_desc=desc,
            task_type=t_type
        )
        compiled_criteria = extracted.get('criteria', [])

    teacher_reqs, _, _, _ = categorize_task_requirements_and_criteria(
        title=title,
        desc=desc,
        custom_criteria=custom_criteria,
        compiled_criteria=compiled_criteria,
        teacher_files_text=teacher_files_text
    )
    return teacher_reqs


def build_teacher_intent(
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    task_type: str = "other",
    task_components: list = None,
    topic: str = "",
    teacher_requirements: list = None,
    questions_expected: bool = False
) -> dict:
    """
    Формує структуроване розуміння суті завдання (teacher_intent) відповідно до Section 10:
    - what_teacher_asks: просте і зрозуміле формулювання того, що просить вчитель
    - why_student_does_it: мета учнівської роботи
    - expected_result: очікуваний практичний результат
    - required_actions: конкретні кроки дій
    - required_components: обов'язкові елементи
    - explicit_constraints: обмеження від учителя
    - forbidden_assumptions: заборонені штучні припущення
    """
    t_clean = strip_html_tags(title or "").strip()
    d_clean = strip_html_tags(desc or "").strip()
    c_clean = strip_html_tags(custom_criteria or "").strip()

    if d_clean:
        what_teacher_asks = f"Вчитель просить: {d_clean}"
    elif t_clean:
        if task_type == 'presentation':
            what_teacher_asks = f"Вчитель просить створити презентацію на тему «{topic or t_clean}»."
        elif task_type == 'programming':
            what_teacher_asks = f"Вчитель просить написати програму за темою «{topic or t_clean}»."
        elif task_type == 'database':
            what_teacher_asks = f"Вчитель просить створити базу даних за темою «{topic or t_clean}»."
        elif task_type == 'table':
            what_teacher_asks = f"Вчитель просить створити електронну таблицю за темою «{topic or t_clean}»."
        elif task_type == 'question_answer':
            what_teacher_asks = f"Вчитель просить надати відповіді на запитання за темою «{topic or t_clean}»."
        else:
            what_teacher_asks = f"Вчитель просить виконати навчальне завдання «{t_clean}»."
    else:
        what_teacher_asks = "Вчитель просить виконати навчальне завдання відповідно до інструкцій."

    why_student_does_it = f"Опанування навчального матеріалу та демонстрація практичних навичок за темою «{topic or t_clean or 'уроку'}»."

    result_map = {
        'presentation': f"Готова презентація про {topic or 'тему завдання'}.",
        'programming': f"Працездатна програма / вихідний код за темою {topic or 'завдання'}.",
        'table': f"Готова електронна таблиця з даними за темою {topic or 'завдання'}.",
        'database': f"Спроєктована база даних за темою {topic or 'завдання'}.",
        'diagram': f"Побудована діаграма або схема за темою {topic or 'завдання'}.",
        'creative': f"Виконана творча робота за темою {topic or 'завдання'}.",
        'project': f"Завершений навчальний проєкт за темою {topic or 'завдання'}.",
        'research': f"Звіт / опрацьована інформація за темою {topic or 'завдання'}.",
        'calculation': f"Розв'язані задачі з розрахунками за темою {topic or 'завдання'}.",
        'document': f"Оформлений текстовий документ за темою {topic or 'завдання'}.",
        'question_answer': f"Письмові відповіді на поставлені запитання за темою {topic or 'завдання'}.",
        'practical': "Виконана практична робота за інструкцією вчителя.",
        'other': "Виконане навчальне завдання."
    }
    expected_result = result_map.get(task_type, f"Виконана робота за темою {topic or 'завдання'}.")

    required_actions = []
    if task_type == 'presentation':
        required_actions.append(f"Ознайомитися з матеріалом теми «{topic or 'уроку'}»")
        required_actions.append("Створити слайди презентації за змістом завдання")
        if questions_expected:
            required_actions.append("Дати письмові відповіді на визначені запитання завдання")
        required_actions.append("Зберегти файл презентації та надіслати на перевірку")
    elif task_type == 'programming':
        required_actions.append(f"Скласти алгоритм для розв'язання задачі за темою «{topic or 'уроку'}»")
        required_actions.append("Написати та налагодити програмний код")
        required_actions.append("Перевірити роботу програми на тестових даних")
        required_actions.append("Зберегти код програми та надіслати роботу")
    elif task_type == 'table':
        required_actions.append("Створити таблицю в табличному процесорі")
        required_actions.append("Внести необхідні дані та формули для обчислень")
        required_actions.append("Зберегти файл електронної таблиці та прикріпити до здачі")
    elif task_type == 'database':
        required_actions.append(f"Спроєктувати структуру бази даних за темою «{topic or 'уроку'}»")
        required_actions.append("Створити необхідні таблиці та зв'язки")
        required_actions.append("Зберегти файл бази даних та надіслати на перевірку")
    elif task_type == 'question_answer':
        required_actions.append("Уважно прочитати поставлені вчителем запитання")
        required_actions.append("Сформулювати чіткі відповіді на кожне запитання")
        required_actions.append("Надіслати письмові відповіді на перевірку")
    else:
        required_actions.append("Опрацювати інструкції вчителя")
        required_actions.append("Виконати практичні завдання")
        required_actions.append("Зберегти та надіслати готову роботу")

    required_components = []
    if teacher_requirements:
        for r in teacher_requirements:
            req_str = r.get('requirement') if isinstance(r, dict) else str(r)
            if req_str and req_str not in required_components:
                required_components.append(req_str)
    if not required_components:
        if task_type == 'presentation':
            required_components = ["зміст слайдів за темою завдання"]
            if questions_expected:
                required_components.append("відповіді на поставлені запитання")
        elif task_type == 'programming':
            required_components = ["працездатний вихідний код програми"]
        elif task_type == 'table':
            required_components = ["таблиця з внесеними даними"]
        elif task_type == 'database':
            required_components = ["структура бази даних та таблиці"]
        elif task_type == 'question_answer':
            required_components = ["відповіді на поставлені запитання"]
        else:
            required_components = ["виконання вимог інструкції вчителя"]

    explicit_constraints = []
    if c_clean:
        for line in c_clean.splitlines():
            line_s = line.strip(' \t\n\r-*•;')
            if len(line_s) > 2:
                explicit_constraints.append(line_s)

    forbidden_assumptions = [
        "Не вимагати виконання вправ або прикладів з навчальних матеріалів/презентацій вчителя, якщо вчитель не задав їх прямо.",
        "Не вимагати наявності титульного слайду, фіксованої кількості слайдів (наприклад, 8), висновку чи списку джерел, якщо вчитель цього явно не вимагав у тексті завдання.",
        "Не застосовувати модель «питання-відповідь» і не шукати контрольні запитання для самоперевірки у прикріплених матеріалах, якщо вчитель дав завдання створити продукт/файл.",
        "Не знижувати оцінку за загальними порадами щодо охайності чи шрифтів (generic recommendations)."
    ]

    return {
        "what_teacher_asks": what_teacher_asks,
        "why_student_does_it": why_student_does_it,
        "expected_result": expected_result,
        "required_actions": required_actions,
        "required_components": required_components,
        "explicit_constraints": explicit_constraints,
        "forbidden_assumptions": forbidden_assumptions,
        "task_type": task_type,
        "topic": topic
    }


def build_final_task_understanding(
    teacher_intent: dict,
    subject: str,
    topic: str,
    task_type: str,
    task_components: list,
    assigned_scope: list,
    expected_result: str,
    required_actions: list,
    mandatory_requirements: list,
    optional_recommendations: list,
    questions_expected: bool,
    confidence: float = 0.95,
    ambiguities: list = None
) -> dict:
    """
    Створює об'єкт FINAL TASK UNDERSTANDING (Section 20), який є єдиним джерелом істини
    для AI-оцінювання, student_explanation, deliverable та критеріїв.
    """
    return {
        "teacher_intent": teacher_intent,
        "subject": subject,
        "topic": topic,
        "task_type": task_type,
        "task_components": list(task_components),
        "assigned_scope": assigned_scope or [expected_result],
        "expected_result": expected_result,
        "required_actions": required_actions,
        "mandatory_requirements": mandatory_requirements,
        "optional_recommendations": optional_recommendations,
        "questions_expected": questions_expected,
        "task_understanding_confidence": confidence,
        "ambiguities": ambiguities or [],
        "source_priority": {
            "teacher_description": 1,
            "custom_criteria": 2,
            "explicit_teacher_file_instruction": 3,
            "teacher_material_context": 4,
            "generic_recommendations": 5
        }
    }


def log_task_understanding_diagnostics(
    title: str,
    desc: str,
    custom_criteria: str,
    file_context: str,
    final_task_understanding: dict,
    ignored_tasks: list = None
):
    """
    Форматована діагностика інтерпретації завдання у відповідності до Section 26.
    """
    logger.debug('Task interpretation: assigned=%d, ignored=%d',
        len(final_task_understanding.get('assigned_scope') or []), len(ignored_tasks or []))


def interpret_assignment_task(
    title: str = "",
    desc: str = "",
    custom_criteria: str = "",
    teacher_files_text: str = "",
    compiled_criteria: list = None,
    raw_found_questions: list = None,
    assigned_tasks: list = None,
    subject_name: str = "",
    target_slide_text: str = "",
    **kwargs
) -> dict:
    """
    Формує повну структуру інтерпретації завдання (task_interpretation), спільну
    як для AI-оцінювання, так і для покрокових підказок учню у вікні «Як ШІ розуміє це завдання».
    """
    if not desc and 'description' in kwargs:
        desc = kwargs['description']
    clean_title = strip_html_tags(title or "").strip()
    clean_desc = strip_html_tags(desc or "").strip()

    topic_info = extract_assignment_topic_and_action(clean_title, clean_desc, custom_criteria, subject_name)
    topic = topic_info['topic']
    subject = topic_info['subject']

    task_components = identify_task_components(
        title=clean_title,
        desc=clean_desc,
        custom_criteria=custom_criteria,
        target_slide_text=target_slide_text,
        subject_name=subject
    )
    task_type = determine_assignment_task_type(
        title=clean_title,
        desc=clean_desc,
        custom_criteria=custom_criteria,
        target_slide_text=target_slide_text,
        subject_name=subject
    )
    questions_expected = is_questions_expected(
        task_type=task_type,
        title=clean_title,
        desc=clean_desc,
        custom_criteria=custom_criteria,
        task_components=task_components,
        target_slide_text=target_slide_text
    )
    teacher_requirements, teacher_criteria, generic_recommendations, mandatory_requirements = categorize_task_requirements_and_criteria(
        title=clean_title,
        desc=clean_desc,
        custom_criteria=custom_criteria,
        compiled_criteria=compiled_criteria,
        teacher_files_text=teacher_files_text
    )

    teacher_intent = build_teacher_intent(
        title=clean_title,
        desc=clean_desc,
        custom_criteria=custom_criteria,
        task_type=task_type,
        task_components=task_components,
        topic=topic,
        teacher_requirements=mandatory_requirements,
        questions_expected=questions_expected
    )

    # Визначення Deliverable та очікуваного формату за типом завдання
    format_map = {
        'presentation': ('презентація (PPTX, PPT, ODP або посилання)', f"Готова презентація за темою {topic or 'уроку'}"),
        'programming': ('програмний код / файл програми (.py, .cpp, .sb3 тощо)', f"Працездатна програма за темою {topic or 'уроку'}"),
        'table': ('електронна таблиця (XLSX, XLS, ODS, Google Таблиці)', f"Створена електронна таблиця за темою {topic or 'уроку'}"),
        'database': ('файл бази даних (ACCDB, MDB, SQL) або схема БД', f"Спроєктована база даних за темою {topic or 'уроку'}"),
        'diagram': ('діаграма, схема або графік (зображення чи документ)', f"Побудована діаграма або схема ({topic or 'уроку'})"),
        'creative': ('графічний файл / творча робота (PNG, JPG, PDF або відео)', f"Виконана творча робота за темою {topic or 'уроку'}"),
        'project': ('матеріали проєкту (презентація, документ або архів)', f"Завершений проєкт за темою {topic or 'уроку'}"),
        'research': ('повідомлення / звіт про дослідження (документ або презентація)', f"Звіт про опрацьовану інформацію ({topic or 'уроку'})"),
        'document': ('текстовий документ (DOCX, PDF або текст)', f"Оформлений текстовий документ за темою {topic or 'уроку'}"),
        'calculation': ('розв\'язання задач із розрахунками (документ чи фото зошита)', f"Правильно розв'язані задачі за темою {topic or 'уроку'}"),
        'question_answer': ('письмові відповіді на запитання (у зошиті чи документі)', f"Відповіді на поставлені запитання за темою {topic or 'уроку'}"),
        'practical': ('файл практичної роботи відповідно до інструкції', f"Виконана практична робота за інструкцією"),
        'other': ('файл або документ відповідно до вказівок', f"Виконане навчальне завдання"),
    }

    expected_format, default_deliverable_desc = format_map.get(task_type, format_map['other'])

    # Опис deliverable з підтримкою складених завдань
    has_qa_comp = any(c.get('type') == 'question_answer' for c in task_components)
    if has_qa_comp and task_type != 'question_answer':
        deliverable_desc = f"{default_deliverable_desc} та письмові відповіді на запитання"
    elif clean_title and (clean_desc or len(clean_title) >= 15):
        deliverable_desc = clean_title
    else:
        deliverable_desc = default_deliverable_desc

    what_student_must_do = clean_desc or clean_title or default_deliverable_desc
    expected_result = teacher_intent.get('expected_result') or default_deliverable_desc

    # Формування обов'язкових компонентів deliverable
    deliverable_components = []
    if teacher_requirements:
        deliverable_components = list(teacher_requirements)
    else:
        if has_qa_comp and task_type != 'question_answer':
            deliverable_components = [default_deliverable_desc, 'відповіді на поставлені запитання']
        elif task_type == 'presentation':
            deliverable_components = ['зміст слайдів за темою завдання']
        elif task_type == 'programming':
            deliverable_components = ['працездатний вихідний код програми']
        elif task_type == 'table':
            deliverable_components = ['таблиця з внесеними даними']
        elif task_type == 'database':
            deliverable_components = ['структура бази даних та таблиці']
        elif task_type == 'question_answer':
            deliverable_components = ['відповіді на поставлені запитання']
        else:
            deliverable_components = ['виконання основних практичних дій за темою']

    deliverable = {
        'description': deliverable_desc,
        'type': task_type,
        'format': expected_format,
        'required_components': deliverable_components
    }

    evaluation_method = {
        'check_content': True,
        'check_structure': True,
        'check_format': True,
        'check_answers': bool(questions_expected),
        'check_functionality': task_type in ['programming', 'table', 'database', 'practical', 'project'],
        'check_code': task_type == 'programming',
        'check_calculations': task_type in ['table', 'calculation'],
        'check_data': task_type in ['table', 'database'],
    }

    required_actions = teacher_intent.get('required_actions', [])

    # Непризначені матеріали з навчального файлу вчителя
    unassigned_material = []
    teacher_material_context = []
    if raw_found_questions and not questions_expected:
        unassigned_material = list(raw_found_questions)
        teacher_material_context = [
            f"У прикріплених матеріалах виявлено {len(raw_found_questions)} запитань/вправ, які слугують навчальним контекстом уроку і НЕ є обов'язковими завданнями для здачі."
        ]

    confidence = 0.95
    ambiguities = []
    if not clean_desc and not clean_title:
        confidence = 0.40
        ambiguities.append("Не визначено опис та назву завдання від вчителя")
    elif not clean_desc and len(clean_title) < 10:
        confidence = 0.70
        ambiguities.append("Короткий заголовок без докладних інструкцій учителя")

    assigned_scope = [t['description'] for t in assigned_tasks] if assigned_tasks else [clean_desc or clean_title or expected_result]

    final_task_understanding = build_final_task_understanding(
        teacher_intent=teacher_intent,
        subject=subject,
        topic=topic,
        task_type=task_type,
        task_components=task_components,
        assigned_scope=assigned_scope,
        expected_result=expected_result,
        required_actions=required_actions,
        mandatory_requirements=mandatory_requirements,
        optional_recommendations=generic_recommendations,
        questions_expected=questions_expected,
        confidence=confidence,
        ambiguities=ambiguities
    )

    return {
        'task_type': task_type,
        'main_task_type': task_type,
        'subject': subject,
        'topic': topic,
        'task_components': task_components,
        'teacher_assignment': clean_desc or clean_title or "Навчальне завдання",
        'teacher_intent': teacher_intent,
        'assigned_scope': assigned_scope,
        'what_student_must_do': what_student_must_do,
        'expected_result': expected_result,
        'deliverable': deliverable,
        'expected_format': expected_format,
        'questions_expected': questions_expected,
        'required_actions': required_actions,
        'requirements': teacher_requirements,
        'teacher_requirements': teacher_requirements,
        'mandatory_requirements': mandatory_requirements,
        'teacher_criteria': teacher_criteria,
        'generic_recommendations': generic_recommendations,
        'criteria': teacher_criteria,
        'teacher_material_context': teacher_material_context,
        'unassigned_material': unassigned_material,
        'relevant_teacher_material': teacher_material_context,
        'evaluation_method': evaluation_method,
        'task_understanding_confidence': confidence,
        'ambiguities': ambiguities,
        'final_task_understanding': final_task_understanding
    }


def resolve_assignment_scope(
    assignment_title: str = "",
    assignment_desc: str = "",
    custom_criteria: str = "",
    primary_task_content: list[str] = None,
    teacher_files_content: list[str] = None,
) -> dict:
    """
    Визначає точний Scope of Work за принципом суворого пріоритету:
    ПРІОРИТЕТ 1 — явна інструкція вчителя для конкретного Assignment (опис/назва).
    ПРІОРИТЕТ 2 — індивідуальні критерії оцінювання (custom_criteria).
    ПРІОРИТЕТ 3 — основний файл із умовою (primary_task_content).
    ПРІОРИТЕТ 4 — прикріплені файли вчителя (teacher_files_content), ТІЛЬКИ якщо є джерелом умови.
    ПРІОРИТЕТ 5 — загальні критерії НУШ (лише для якості, ніколи не створюють завдань).
    """
    title = strip_html_tags(assignment_title or "")
    desc = strip_html_tags(assignment_desc or "")
    combined_desc_title = f"{title} {desc}".strip().lower()
    desc_lower = desc.lower()

    # 1. Індивідуальні критерії вчителя (Пріоритет 2)
    custom_criteria_rules = []
    if custom_criteria and custom_criteria.strip():
        for line in custom_criteria.strip().splitlines():
            line_s = line.strip(' \t\n\r-*•;')
            if len(line_s) > 2:
                custom_criteria_rules.append(line_s)

    # 2. Критерії з файлів учителя та основного файлу (Пріоритет 3 та 4)
    all_files_text = "\n".join(teacher_files_content) if teacher_files_content else ""
    task_type_pre = determine_assignment_task_type(title, desc, custom_criteria, all_files_text)
    file_criteria_extracted = extract_criteria_and_requirements_from_text(
        all_files_text,
        assignment_title=title,
        assignment_desc=desc,
        task_type=task_type_pre
    )
    primary_task_text = "\n".join(primary_task_content) if primary_task_content else ""
    primary_criteria_extracted = extract_criteria_and_requirements_from_text(
        primary_task_text,
        assignment_title=title,
        assignment_desc=desc,
        task_type=task_type_pre
    )

    compiled_criteria = []
    for cr in custom_criteria_rules:
        compiled_criteria.append({
            'name': cr,
            'source': 'custom_criteria',
            'weight': None,
            'evaluation_method': 'individual_check',
            'mandatory': True,
            'applies_to': 'custom'
        })
    for fc in (primary_criteria_extracted.get('criteria', []) + file_criteria_extracted.get('criteria', [])):
        c_name = fc['name'] if isinstance(fc, dict) else str(fc)
        is_mand = fc.get('mandatory', True) if isinstance(fc, dict) else True
        if not any(c_name.lower() in existing['name'].lower() or existing['name'].lower() in c_name.lower() for existing in compiled_criteria):
            compiled_criteria.append({
                'name': c_name,
                'source': 'teacher_file',
                'weight': fc.get('points') if isinstance(fc, dict) else None,
                'evaluation_method': 'file_criteria_check',
                'mandatory': is_mand,
                'applies_to': fc.get('applies_to', 'general') if isinstance(fc, dict) else 'general',
            })

    # Виявлення явних вимог з опису вчителя (Пріоритет 1, наприклад: «Зробити висновок», «Висновок є обов'язковим»)
    if desc:
        desc_sentences = re.split(r'[\.\;\!\?]\s+|\n+', desc)
        for s in desc_sentences:
            s_clean = s.strip(' \t\n\r-*•;')
            if re.search(r'\b(?:висновок|підсумок)\b', s_clean, re.IGNORECASE) and len(s_clean) >= 5:
                if not any(s_clean.lower() in existing['name'].lower() or existing['name'].lower() in s_clean.lower() for existing in compiled_criteria):
                    compiled_criteria.append({
                        'name': s_clean,
                        'source': 'teacher_instruction',
                        'weight': None,
                        'evaluation_method': 'individual_check',
                        'mandatory': True,
                        'applies_to': 'teacher_instruction'
                    })

    # 3. Перевірка конкретних номерів завдань (Пріоритет 1)
    teacher_specific_task_nums = parse_teacher_specific_task_numbers(desc)
    explicit_count = detect_expected_task_count(desc)

    # 4. Виявлення матеріалів уроку для пошуку завдань
    raw_found_questions = []
    if teacher_files_content:
        raw_found_questions = extract_task_questions(all_files_text)

    # 5. Перевірка, чи в описі прямо міститься список завдань («1. ... 2. ...»)
    desc_questions = extract_task_questions(desc, explicit_count=explicit_count)

    # 6. Динамічна інтерпретація завдання (ТИП ЗАВДАННЯ, DELIVERABLE, КРИТЕРІЇ ТА QUESTIONS_EXPECTED)
    task_interpretation = interpret_assignment_task(
        title=title,
        desc=desc,
        custom_criteria=custom_criteria,
        teacher_files_text=all_files_text,
        compiled_criteria=compiled_criteria,
        raw_found_questions=raw_found_questions,
    )
    task_type = task_interpretation['task_type']
    questions_expected = task_interpretation['questions_expected']
    deliverable = task_interpretation['deliverable']
    evaluation_method = task_interpretation['evaluation_method']

    def _build_evaluation_plan(assigned_list, ignored_list, scope_src, assignment_type="standard", specific_nums=None, ambiguities=None):
        t_reqs = task_interpretation.get('teacher_requirements', [])
        t_crit = task_interpretation.get('teacher_criteria', [])
        g_recs = task_interpretation.get('generic_recommendations', [])
        mand_reqs = task_interpretation.get('mandatory_requirements', [])

        assigned_scope = [t['description'] for t in assigned_list] if assigned_list else [desc or title or "Навчальне завдання"]
        unassigned_mat = [item['description'] for item in ignored_list]

        # Розрахунок впевненості та неоднозначностей
        confidence = 0.95
        amb_list = list(ambiguities or [])
        if not desc and not title:
            confidence = 0.40
            amb_list.append("Відсутній опис та назва завдання від вчителя")
        elif not desc and len(title) < 10:
            confidence = 0.70
            amb_list.append("Короткий заголовок без докладних інструкцій учителя")

        # Оновлюємо teacher_intent актуальним assigned_scope та expected_result
        t_intent = dict(task_interpretation.get('teacher_intent') or {})
        if assigned_scope and len(assigned_scope) == 1:
            t_intent['expected_result'] = task_interpretation.get('expected_result') or assigned_scope[0]

        final_tu = build_final_task_understanding(
            teacher_intent=t_intent,
            subject=task_interpretation.get('subject', 'Інформатика'),
            topic=task_interpretation.get('topic', title),
            task_type=task_type,
            task_components=task_interpretation.get('task_components', []),
            assigned_scope=assigned_scope,
            expected_result=task_interpretation.get('expected_result', deliverable.get('description', '')),
            required_actions=task_interpretation.get('required_actions', []),
            mandatory_requirements=mand_reqs,
            optional_recommendations=g_recs,
            questions_expected=questions_expected,
            confidence=confidence,
            ambiguities=amb_list
        )

        task_interpretation['final_task_understanding'] = final_tu
        task_interpretation['assigned_scope'] = assigned_scope
        task_interpretation['unassigned_material'] = unassigned_mat
        task_interpretation['teacher_material_context'] = unassigned_mat
        task_interpretation['task_understanding_confidence'] = confidence
        task_interpretation['ambiguities'] = amb_list

        log_task_understanding_diagnostics(
            title=title,
            desc=desc,
            custom_criteria=custom_criteria,
            file_context=all_files_text,
            final_task_understanding=final_tu,
            ignored_tasks=[item['description'] for item in ignored_list]
        )

        return {
            'assignment_type': assignment_type,
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'teacher_intent': t_intent,
            'task_interpretation': task_interpretation,
            'final_task_understanding': final_tu,
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'assignment_description': desc or title or "Навчальне завдання",
            'task_summary': desc or title or "Навчальне завдання",
            'scope_source': scope_src,
            'assigned_tasks': assigned_list,
            'assigned_task_count': len(assigned_list),
            'assigned_scope': assigned_scope,
            'specific_task_numbers': specific_nums if specific_nums is not None else (teacher_specific_task_nums or []),
            'teacher_requirements': t_reqs,
            'teacher_criteria': t_crit,
            'generic_quality_recommendations': g_recs,
            'mandatory_requirements': mand_reqs,
            'requirements': t_reqs,
            'custom_criteria': custom_criteria_rules,
            'file_based_criteria': [c for c in file_criteria_extracted.get('criteria', []) + primary_criteria_extracted.get('criteria', []) if c.get('mandatory', True)],
            'general_criteria': g_recs,
            'criteria': [c for c in compiled_criteria if c.get('mandatory', True)],
            'format_requirements': t_reqs,
            'points_distribution': file_criteria_extracted.get('rubric_points', []) + primary_criteria_extracted.get('rubric_points', []),
            'ignored_found_tasks': [item['description'] for item in ignored_list],
            'unassigned_materials_ignored': [item['description'] for item in ignored_list],
            'evidence_sources': ['student_file', 'student_comment', 'student_link'],
            'ambiguities_or_conflicts': amb_list,
            'task_understanding_confidence': confidence
        }

    # 7. Перевірка конкретного слайду або сторінки (наприклад: «зі слайду 15», «на слайді 15»)
    target_slide_num = None
    slide_m = re.search(r'(?:зі?\s+|на\s+)?(?:слайд[уаі]|стор(?:інц[іях]|\.)?)\s*(\d+)', desc_lower)
    if slide_m:
        try:
            target_slide_num = int(slide_m.group(1))
        except (ValueError, TypeError):
            pass

    # ── СЦЕНАРІЙ А: Вчитель вказав конкретний слайд (наприклад: Слайд 15) ──
    if target_slide_num and not teacher_specific_task_nums:
        slide_task_text = ""
        if all_files_text:
            slide_pattern = re.compile(
                rf'(?:📽️\s*)?(?:\[?\s*слайд\s*{target_slide_num}\b[^\]\n\r]*\]?[\s\:\-]*)(.*?)(?=(?:📽️\s*)?\[?\s*слайд\s*\d+\b|\Z)',
                re.IGNORECASE | re.DOTALL
            )
            sm = slide_pattern.search(all_files_text)
            if sm:
                slide_task_text = sm.group(1).strip()

        clean_slide_task = slide_task_text or f"Домашнє завдання зі слайду {target_slide_num}"
        ignored = []
        for q in raw_found_questions:
            if str(target_slide_num) not in q:
                ignored.append({
                    'description': q,
                    'reason': f"Завдання не належить до зазначеного вчителем слайду {target_slide_num}"
                })

        assigned_tasks = [{
            'task_id': 'task_1',
            'task_num': None,
            'description': f"Завдання зі слайду {target_slide_num}: {clean_slide_task[:200]}",
            'requirements': custom_criteria_rules
        }]
        eval_plan = _build_evaluation_plan(assigned_tasks, ignored, 'teacher_description_and_slide', assignment_type='slide_specific')

        return {
            'scope_source': 'teacher_description_and_slide',
            'is_single_complex_task': True,
            'assigned_task_count': 1,
            'assigned_tasks': assigned_tasks,
            'assigned_scope': eval_plan.get('assigned_scope', []),
            'ignored_found_tasks': ignored,
            'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
            'final_task_understanding': eval_plan.get('final_task_understanding', {}),
            'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
            'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
            'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
            'custom_criteria_rules': custom_criteria_rules,
            'file_criteria_rules': compiled_criteria,
            'evaluation_plan': eval_plan,
            'format_requirements': eval_plan['format_requirements'],
            'points_distribution': eval_plan['points_distribution'],
            'teacher_specific_task_nums': [],
            'task_questions': [clean_slide_task[:300]],
            'clean_instruction_text': desc or f"Завдання зі слайду {target_slide_num}",
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'task_interpretation': task_interpretation,
            'task_components': task_interpretation.get('task_components', []),
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'teacher_requirements': eval_plan.get('teacher_requirements', []),
            'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
            'teacher_criteria': eval_plan.get('teacher_criteria', []),
            'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
            'criteria': eval_plan.get('criteria', []),
        }

    # ── СЦЕНАРІЙ Б: Вчитель вказав конкретні номери («Виконати вправу 2» або «Завдання 1, 2 та 3») ──
    if teacher_specific_task_nums:
        scoped_questions = []
        if raw_found_questions:
            for num in teacher_specific_task_nums:
                matched_q = find_question_by_task_num(raw_found_questions, num)
                if matched_q:
                    scoped_questions.append(matched_q)
                else:
                    scoped_questions.append(f"Завдання {num}")
        else:
            scoped_questions = [f"Завдання {num}" for num in teacher_specific_task_nums]

        ignored = []
        for q in raw_found_questions:
            if q not in scoped_questions:
                ignored.append({
                    'description': q,
                    'reason': f"Не входить до списку конкретно заданих вчителем номерів ({teacher_specific_task_nums})"
                })

        assigned_tasks = []
        for idx, num in enumerate(teacher_specific_task_nums, 1):
            q_desc = scoped_questions[idx - 1] if idx - 1 < len(scoped_questions) else f"Завдання {num}"
            assigned_tasks.append({
                'task_id': f"task_{idx}",
                'task_num': num,
                'description': q_desc,
                'requirements': custom_criteria_rules if len(teacher_specific_task_nums) == 1 else []
            })

        eval_plan = _build_evaluation_plan(assigned_tasks, ignored, 'teacher_description', assignment_type='specific_task_numbers', specific_nums=teacher_specific_task_nums)

        return {
            'scope_source': 'teacher_description',
            'is_single_complex_task': (len(teacher_specific_task_nums) == 1),
            'assigned_task_count': len(teacher_specific_task_nums),
            'assigned_tasks': assigned_tasks,
            'assigned_scope': eval_plan.get('assigned_scope', []),
            'ignored_found_tasks': ignored,
            'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
            'final_task_understanding': eval_plan.get('final_task_understanding', {}),
            'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
            'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
            'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
            'custom_criteria_rules': custom_criteria_rules,
            'file_criteria_rules': compiled_criteria,
            'evaluation_plan': eval_plan,
            'format_requirements': eval_plan['format_requirements'],
            'points_distribution': eval_plan['points_distribution'],
            'teacher_specific_task_nums': teacher_specific_task_nums,
            'task_questions': scoped_questions,
            'clean_instruction_text': desc,
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'task_interpretation': task_interpretation,
            'task_components': task_interpretation.get('task_components', []),
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'teacher_requirements': eval_plan.get('teacher_requirements', []),
            'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
            'teacher_criteria': eval_plan.get('teacher_criteria', []),
            'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
            'criteria': eval_plan.get('criteria', []),
        }

    # ── СЦЕНАРІЙ В-0: Одне комплексне завдання / практична / лабораторна робота / проєкт ──
    has_single_task_kw = any(kw in combined_desc_title for kw in SINGLE_TASK_KEYWORDS)
    has_workflow_steps = bool(re.search(r'\b(?:крок|етап)\s*\d+\b', desc, re.IGNORECASE))
    has_rubrics = bool(re.search(r'\bкритерії\s+оцінювання\b|\b\d+\s+бал\w*[\:\-]', desc, re.IGNORECASE))
    has_explicit_exercises = bool(re.search(r'\b(?:вправи|вправ|завдань)\s*(?:№\s*)?[:\d]', desc, re.IGNORECASE))

    if (has_single_task_kw or has_workflow_steps or has_rubrics) and not has_explicit_exercises and not teacher_specific_task_nums and explicit_count <= 1:
        task_label = desc or title or "Навчальне комплексне завдання"
        ignored = []
        for q in raw_found_questions:
            ignored.append({
                'description': q,
                'reason': 'Матеріал або вправа з навчального файлу не була явно задана вчителем як окреме обов\'язкове завдання'
            })
        assigned_tasks = [{
            'task_id': 'task_1',
            'task_num': None,
            'description': task_label,
            'requirements': custom_criteria_rules
        }]
        eval_plan = _build_evaluation_plan(assigned_tasks, ignored, 'teacher_description', assignment_type='single_complex_task')

        return {
            'scope_source': 'teacher_description',
            'is_single_complex_task': True,
            'assigned_task_count': 1,
            'assigned_tasks': assigned_tasks,
            'assigned_scope': eval_plan.get('assigned_scope', []),
            'ignored_found_tasks': ignored,
            'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
            'final_task_understanding': eval_plan.get('final_task_understanding', {}),
            'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
            'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
            'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
            'custom_criteria_rules': custom_criteria_rules,
            'file_criteria_rules': compiled_criteria,
            'evaluation_plan': eval_plan,
            'format_requirements': eval_plan['format_requirements'],
            'points_distribution': eval_plan['points_distribution'],
            'teacher_specific_task_nums': [],
            'task_questions': [],
            'clean_instruction_text': desc,
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'task_interpretation': task_interpretation,
            'task_components': task_interpretation.get('task_components', []),
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'teacher_requirements': eval_plan.get('teacher_requirements', []),
            'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
            'teacher_criteria': eval_plan.get('teacher_criteria', []),
            'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
            'criteria': eval_plan.get('criteria', []),
        }

    # ── СЦЕНАРІЙ В: Вчитель вказав конкретний перелік завдань безпосередньо в описі ──
    if desc_questions and len(desc_questions) >= 2:
        assigned_tasks = []
        for idx, q in enumerate(desc_questions, 1):
            assigned_tasks.append({
                'task_id': f"task_{idx}",
                'task_num': idx,
                'description': q,
                'requirements': []
            })
        ignored = []
        for q in raw_found_questions:
            if q not in desc_questions:
                ignored.append({
                    'description': q,
                    'reason': 'Вправа з додаткових матеріалів не була вказана у переліку завдань вчителя'
                })
        eval_plan = _build_evaluation_plan(assigned_tasks, ignored, 'teacher_description', assignment_type='explicit_list_in_description')

        return {
            'scope_source': 'teacher_description',
            'is_single_complex_task': False,
            'assigned_task_count': len(desc_questions),
            'assigned_tasks': assigned_tasks,
            'assigned_scope': eval_plan.get('assigned_scope', []),
            'ignored_found_tasks': ignored,
            'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
            'final_task_understanding': eval_plan.get('final_task_understanding', {}),
            'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
            'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
            'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
            'custom_criteria_rules': custom_criteria_rules,
            'file_criteria_rules': compiled_criteria,
            'evaluation_plan': eval_plan,
            'format_requirements': eval_plan['format_requirements'],
            'points_distribution': eval_plan['points_distribution'],
            'teacher_specific_task_nums': list(range(1, len(desc_questions) + 1)),
            'task_questions': desc_questions,
            'clean_instruction_text': desc,
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'task_interpretation': task_interpretation,
            'task_components': task_interpretation.get('task_components', []),
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'teacher_requirements': eval_plan.get('teacher_requirements', []),
            'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
            'teacher_criteria': eval_plan.get('teacher_criteria', []),
            'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
            'criteria': eval_plan.get('criteria', []),
        }

    # ── СЦЕНАРІЙ Г: Вчитель явно зазначив кількість завдань (наприклад: «виконати всі 3 завдання») ──
    if explicit_count > 1:
        source_qs = []
        ambiguities = []
        questions_pool = raw_found_questions or (extract_task_questions(primary_task_text) if primary_task_content else [])
        if questions_pool:
            for num in range(1, explicit_count + 1):
                matched = find_question_by_task_num(questions_pool, num)
                if matched and matched not in source_qs:
                    source_qs.append(matched)
                else:
                    source_qs.append(f"Завдання {num}")
                    ambiguities.append(f"Завдання {num} не має точного збігу у файлах")
        while len(source_qs) < explicit_count:
            source_qs.append(f"Завдання {len(source_qs) + 1}")

        ignored = []
        for q in raw_found_questions:
            if q not in source_qs:
                ignored.append({
                    'description': q,
                    'reason': f"Кількість завдань обмежена прямою вказівкою вчителя ({explicit_count} завд.)"
                })

        assigned_tasks = []
        for idx, q in enumerate(source_qs, 1):
            assigned_tasks.append({
                'task_id': f"task_{idx}",
                'task_num': idx,
                'description': q,
                'requirements': []
            })

        eval_plan = _build_evaluation_plan(assigned_tasks, ignored, 'teacher_description', assignment_type='explicit_count', ambiguities=ambiguities)

        return {
            'scope_source': 'teacher_description',
            'is_single_complex_task': False,
            'assigned_task_count': explicit_count,
            'assigned_tasks': assigned_tasks,
            'assigned_scope': eval_plan.get('assigned_scope', []),
            'ignored_found_tasks': ignored,
            'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
            'final_task_understanding': eval_plan.get('final_task_understanding', {}),
            'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
            'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
            'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
            'custom_criteria_rules': custom_criteria_rules,
            'file_criteria_rules': compiled_criteria,
            'evaluation_plan': eval_plan,
            'format_requirements': eval_plan['format_requirements'],
            'points_distribution': eval_plan['points_distribution'],
            'teacher_specific_task_nums': list(range(1, explicit_count + 1)),
            'task_questions': source_qs,
            'clean_instruction_text': desc,
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'task_interpretation': task_interpretation,
            'task_components': task_interpretation.get('task_components', []),
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'teacher_requirements': eval_plan.get('teacher_requirements', []),
            'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
            'teacher_criteria': eval_plan.get('teacher_criteria', []),
            'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
            'criteria': eval_plan.get('criteria', []),
        }

    # ── СЦЕНАРІЙ Ґ: Основний файл завдання (Пріоритет 3) з явною вказівкою ──
    primary_questions = []
    if primary_task_content:
        primary_questions = extract_task_questions(primary_task_text)

    if primary_questions and len(primary_questions) >= 2 and any(kw in desc_lower for kw in ['у файлі', 'в файлі', 'завдання з файлу', 'згідно з файлом']):
        assigned_tasks = []
        for idx, q in enumerate(primary_questions, 1):
            assigned_tasks.append({
                'task_id': f"task_{idx}",
                'task_num': idx,
                'description': q,
                'requirements': []
            })
        eval_plan = _build_evaluation_plan(assigned_tasks, [], 'primary_task_file', assignment_type='primary_task_file')

        return {
            'scope_source': 'primary_task_file',
            'is_single_complex_task': False,
            'assigned_task_count': len(primary_questions),
            'assigned_tasks': assigned_tasks,
            'assigned_scope': eval_plan.get('assigned_scope', []),
            'ignored_found_tasks': [],
            'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
            'final_task_understanding': eval_plan.get('final_task_understanding', {}),
            'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
            'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
            'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
            'custom_criteria_rules': custom_criteria_rules,
            'file_criteria_rules': compiled_criteria,
            'evaluation_plan': eval_plan,
            'format_requirements': eval_plan['format_requirements'],
            'points_distribution': eval_plan['points_distribution'],
            'teacher_specific_task_nums': list(range(1, len(primary_questions) + 1)),
            'task_questions': primary_questions,
            'clean_instruction_text': desc or "Завдання з основного файлу",
            'task_type': task_type,
            'topic': task_interpretation.get('topic', ''),
            'task_interpretation': task_interpretation,
            'task_components': task_interpretation.get('task_components', []),
            'deliverable': deliverable,
            'evaluation_method': evaluation_method,
            'questions_expected': questions_expected,
            'teacher_requirements': eval_plan.get('teacher_requirements', []),
            'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
            'teacher_criteria': eval_plan.get('teacher_criteria', []),
            'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
            'criteria': eval_plan.get('criteria', []),
        }

    # ── СЦЕНАРІЙ Д: Одне комплексне завдання або ПРАВИЛО НЕВИЗНАЧЕНОСТІ ──
    task_label = desc or title or "Навчальне комплексне завдання"
    ignored = []
    for q in raw_found_questions:
        ignored.append({
            'description': q,
            'reason': 'Матеріал або вправа з навчального файлу не була явно задана вчителем як обов\'язкове завдання (Правило невизначеності)'
        })

    assigned_tasks = [{
        'task_id': 'task_1',
        'task_num': None,
        'description': task_label,
        'requirements': custom_criteria_rules
    }]
    eval_plan = _build_evaluation_plan(assigned_tasks, ignored, 'teacher_description', assignment_type='single_complex_task')

    return {
        'scope_source': 'teacher_description',
        'is_single_complex_task': True,
        'assigned_task_count': 1,
        'assigned_tasks': assigned_tasks,
        'assigned_scope': eval_plan.get('assigned_scope', []),
        'ignored_found_tasks': ignored,
        'unassigned_material': eval_plan.get('unassigned_materials_ignored', []),
        'final_task_understanding': eval_plan.get('final_task_understanding', {}),
        'task_understanding_confidence': eval_plan.get('task_understanding_confidence', 0.95),
        'ambiguities': eval_plan.get('ambiguities_or_conflicts', []),
        'teacher_intent': eval_plan.get('final_task_understanding', {}).get('teacher_intent', {}),
        'custom_criteria_rules': custom_criteria_rules,
        'file_criteria_rules': compiled_criteria,
        'evaluation_plan': eval_plan,
        'format_requirements': eval_plan['format_requirements'],
        'points_distribution': eval_plan['points_distribution'],
        'teacher_specific_task_nums': [],
        'task_questions': [],
        'clean_instruction_text': task_label,
        'task_type': task_type,
        'topic': task_interpretation.get('topic', ''),
        'task_interpretation': task_interpretation,
        'task_components': task_interpretation.get('task_components', []),
        'deliverable': deliverable,
        'evaluation_method': evaluation_method,
        'questions_expected': questions_expected,
        'teacher_requirements': eval_plan.get('teacher_requirements', []),
        'mandatory_requirements': eval_plan.get('mandatory_requirements', []),
        'teacher_criteria': eval_plan.get('teacher_criteria', []),
        'generic_quality_recommendations': eval_plan.get('generic_quality_recommendations', []),
        'criteria': eval_plan.get('criteria', []),
    }



INSTRUCTION_VERBS = {
    'відкрийте', 'відкрити', 'створіть', 'створити', 'запустіть', 'запустити',
    'виконайте', 'виконати', 'перейдіть', 'перейти', 'натисніть', 'натиснути',
    'побудуйте', 'побудувати', 'скопіюйте', 'скопіювати', 'збережіть', 'зберегти',
    'введіть', 'ввести', 'налаштуйте', 'налаштувати', 'ознайомтеся', 'ознайомитися',
    'завантажте', 'завантажити', 'розв\'яжіть', 'розв\'язати', 'обчисліть', 'обчислити',
    'запишіть', 'записати', 'дослідіть', 'дослідити', 'знайдіть', 'знайти',
    'виберіть', 'вибрати', 'вкажіть', 'вказати', 'додайте', 'додати',
    'змініть', 'змінити', 'встановіть', 'встановити', 'перевірте', 'перевірити',
    'перегляньте', 'переглянути', 'прочитайте', 'прочитати', 'порівняйте', 'порівняти',
    'заповніть', 'заповнити', 'намалюйте', 'намалювати', 'визначте', 'визначити'
}


def extract_student_answers(text: str) -> dict[int, str]:
    """
    Виявляє та видобуває відповіді учня за номерами (1. ..., 2) ..., Відповідь 1: ...).
    Автоматично ігнорує пункти завдань та інструкцій вчителя (наприклад: «1. Відкрийте програму...»).
    """
    if not text or not text.strip():
        return {}
    start_pattern = re.compile(
        r'(?:^|\n)\s*[«"\'\(\[]?\s*(?:(\d+)\s*[\.\)\–\—\-\]»"\'\:]|(?:питання|завдання|вправа|відповідь|№)\s*(\d+)\s*[\.\:\)\–\—\-\]»"\'\:]?)\s*',
        re.IGNORECASE
    )
    matches = list(start_pattern.finditer(text))
    if not matches:
        return {}
    answers = {}
    for i, m in enumerate(matches):
        num_str = m.group(1) or m.group(2)
        start_idx = m.end()
        end_idx = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        content = text[start_idx:end_idx].strip().rstrip('»"\'')
        if num_str and content:
            words = content.split()
            first_word = words[0].lower().rstrip(':,.;«»"\'') if words else ""
            # Якщо пункт починається з наказового дієслова вказівки вчителя і є коротким описом кроку
            if first_word in INSTRUCTION_VERBS and len(words) <= 15:
                continue
            try:
                num = int(num_str)
                answers[num] = content
            except ValueError:
                pass
    return answers


# ─── Точна перевірка класу ────────────────────────────────────────────────────
# Збігаємо лише явні згадки класу. Літера після дефіса сама по собі не є
# згадкою: для «11-А клас» потрібне слово «клас», а для клітинки «11-А» —
# явний заголовок «Клас» у тому самому тексті. Тому версії на кшталт
# «0.8.4-alpha2» більше не можуть перетворитися на «4 клас».
_CLASS_MENTION_RE = re.compile(
    r'(?<![\d.,A-Za-zА-Яа-яЇїІіЄєҐґ])'
    r'(?P<grade>1[0-2]|[1-9])(?!\d)'
    r'\s*(?:-\s*(?:й|го|ий|ого|[А-ЯЇІЄҐ])\s*)?'
    r'[\s_-]*'
    r'(?i:клас(?:у|ом|і)?|кл\.?)'
    r'(?!\w)'
)
# У таблицях трапляється заголовок «Клас», а в клітинках — лише «11-А».
# Такий токен беремо до уваги тільки за наявності явного слова «клас»/«кл.»
# у тому самому тексті; сам по собі «11-А» (і тим більше «4-a») не блокує.
_BARE_CLASS_TOKEN_RE = re.compile(
    r'(?<![\d.,A-Za-zА-Яа-яЇїІіЄєҐґ])'
    r'(?P<grade>1[0-2]|[1-9])(?!\d)'
    r'\s*-\s*(?P<letter>[А-ЯЇІЄҐ])(?!\w)'
)
_CLASS_CONTEXT_RE = re.compile(r'(?i:клас(?:у|ом|і)?|кл\.)(?!\w)')

_JSON_VERSION_FIELD_RE = re.compile(
    r'(?i)(?P<prefix>\\?"(?:packageVersion|version|appVersion|app_version|'
    r'modelVersion|model_version|formatVersion|schemaVersion|buildVersion)\\?"\s*:\s*\\?")'
    r'(?P<value>(?:[^"\\]|\\.)*)'
    r'(?P<suffix>\\?")'
)
_CODE_FENCE_RE = re.compile(r'```.*?```', re.DOTALL)
_DATA_URI_RE = re.compile(r'(?is)data:[^\s,;]+;base64,[A-Za-z0-9+/=]+')
_UUID_RE = re.compile(
    r'(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b'
)
_SEMVER_RE = re.compile(
    r'(?<![\d.])\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z][0-9A-Za-z.-]*)?'
)
_HEX_RE = re.compile(r'(?i)\b(?:0x)?[0-9a-f]{8,}\b')
_HEX_PREFIX_RE = re.compile(r'(?i)\b0x[0-9a-f]{4,}\b')
_BASE64_RE = re.compile(
    r'(?<![A-Za-z0-9+/])'
    r'(?=[A-Za-z0-9+/]*[A-Za-z])(?=[A-Za-z0-9+/]*\d)'
    r'[A-Za-z0-9+/]{20,}={0,2}'
    r'(?![A-Za-z0-9+/=])'
)

_ARCHIVE_FILE_EXTENSIONS = {
    '.zip', '.rar', '.7z', '.tar', '.gz', '.tgz', '.bz2', '.xz', '.zst',
    '.tar.gz', '.tar.bz2', '.tar.xz',
}
_CODE_OR_MODEL_FILE_EXTENSIONS = {
    # Вихідний код і конфігурація
    '.py', '.pyw', '.ipynb', '.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx',
    '.vue', '.svelte', '.c', '.cpp', '.cxx', '.cc', '.h', '.hpp', '.cs',
    '.java', '.kt', '.kts', '.scala', '.groovy', '.pas', '.pp', '.dpr',
    '.inc', '.php', '.phtml', '.rb', '.go', '.rs', '.swift', '.lua', '.sql',
    '.sh', '.bash', '.zsh', '.bat', '.cmd', '.ps1', '.html', '.htm',
    '.xhtml', '.css', '.scss', '.sass', '.less', '.json', '.json5',
    '.jsonl', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf', '.env',
    '.xml', '.tex', '.properties', '.gradle',
    # Проєкти, моделі та бінарні дані
    '.sb3', '.hex', '.tflite', '.h5', '.onnx', '.pkl', '.joblib', '.pt',
    '.pth', '.keras', '.pb', '.safetensors', '.model', '.bin',
}
_IGNORED_CLASS_CONTENT_PREFIXES = (
    'Вміст прикріпленого архіву (',
    '[В архіві (',
    'Розбір структури та коду Scratch',
    'Вміст та вихідний код BBC micro:bit',
)


def _blank_preserving_newlines(value: str) -> str:
    """Замінює символи пробілами, зберігаючи довжину та переноси рядків."""
    return re.sub(r'[^\n]', ' ', value)


def _mask_class_check_noise(text: str) -> str:
    """Маскує версії, метадані, UUID, hex і base64 перед пошуком згадок класу."""
    if not text:
        return ''

    def _mask_json_value(match):
        return (match.group('prefix')
                + _blank_preserving_newlines(match.group('value'))
                + match.group('suffix'))

    masked = _CODE_FENCE_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), text)
    masked = _JSON_VERSION_FIELD_RE.sub(_mask_json_value, masked)
    masked = _DATA_URI_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), masked)
    masked = _UUID_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), masked)
    masked = _SEMVER_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), masked)
    masked = _HEX_PREFIX_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), masked)
    masked = _HEX_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), masked)
    masked = _BASE64_RE.sub(lambda m: _blank_preserving_newlines(m.group(0)), masked)
    return masked


def _submission_file_names(submission) -> list[str]:
    """Повертає назви прикріплених файлів (без шляхів), зберігаючи порядок."""
    names = []

    def _add(name):
        base = os.path.basename(str(name or '').strip())
        if base and base not in names:
            names.append(base)

    primary = getattr(submission, 'file', None)
    _add(getattr(primary, 'name', '') if primary else '')
    try:
        related = submission.files.all()
    except Exception:
        related = []
    for item in related:
        file_obj = getattr(item, 'file', None)
        _add(getattr(item, 'original_name', '') or getattr(file_obj, 'name', ''))
    return names


def _file_extension(name: str) -> str:
    lower = (name or '').lower()
    for compound in ('.tar.gz', '.tar.bz2', '.tar.xz'):
        if lower.endswith(compound):
            return compound
    return os.path.splitext(lower)[1]


def _class_check_text(submission, text_parts: list[str]) -> tuple[str, list[str]]:
    """
    Повертає текст для перевірки класу та назви файлів.

    Вміст архівів, коду й моделей не аналізуємо: для них перевіряється лише
    назва файлу. Це прибирає хибні збіги з метаданих Teachable Machine та
    інших ZIP/кодових проєктів.
    """
    names = _submission_file_names(submission)
    extensions = [_file_extension(name) for name in names]
    ignored_extensions = _ARCHIVE_FILE_EXTENSIONS | _CODE_OR_MODEL_FILE_EXTENSIONS
    ignored_names = {name for name, ext in zip(names, extensions) if ext in ignored_extensions}
    only_ignored_attachments = bool(extensions) and all(
        ext in ignored_extensions for ext in extensions
    )

    if only_ignored_attachments:
        return '', names

    body_parts = []
    for part in text_parts or []:
        if not part:
            continue
        if part.startswith(_IGNORED_CLASS_CONTENT_PREFIXES):
            continue
        header = part[:240]
        if any(name in header for name in ignored_names) and part.startswith((
            'Вміст прикріпленого архіву',
            '[В архіві',
            'Вміст роботи учня',
            'Вміст прикріпленого файлу',
            'Розбір структури',
            'Вміст та вихідний код',
        )):
            continue
        body_parts.append(part)

    return '\n'.join(body_parts)[:2500], names


def _class_trigger_snippet(text: str, start: int, end: int) -> str:
    """
    Повертає короткий фрагмент-тригер для вчителя та журналу.

    У таблицях показуємо лише клітинку зі згадкою класу, щоб не виносити
    в причинах блокування імена інших учнів. Для звичайного тексту достатньо
    самого збігу («11-А клас», «11 класу»).
    """
    line_start = text.rfind('\n', 0, start) + 1
    line_end = text.find('\n', end)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    local_start = start - line_start
    local_end = end - line_start
    if '|' in line:
        left_sep = line.rfind('|', 0, local_start)
        right_sep = line.find('|', local_end)
        if left_sep != -1 or right_sep != -1:
            cell_start = left_sep + 1 if left_sep != -1 else max(0, local_start - 20)
            cell_end = right_sep if right_sep != -1 else min(len(line), local_end + 20)
            cell = re.sub(r'\s+', ' ', line[cell_start:cell_end]).strip()
            if cell:
                return cell[:140]
    return re.sub(r'\s+', ' ', text[start:end]).strip()[:140]


def detect_invalid_or_teacher_template_submission(submission, text_parts: list[str]) -> tuple[bool, str, str]:
    """
    Автоматично перевіряє роботу учня на критичну невідповідність:
    1. Збіг з файлами завдань/практичних робіт вчителя (дублікат вихідного файлу).
    2. Невідповідність класу (наприклад, учень 6-7 класу здав практичну чи завдання 8-9 класу).
    3. Здача бланку або інструкційної картки практичної роботи вчителя без відповідей та розв'язків учня.
    
    Повертає (is_invalid, reason_message, error_code).
    """
    if not submission:
        return False, "", "none"

    student_raw_text = "\n".join(text_parts).strip() if text_parts else ""
    text_lower = student_raw_text.lower()

    # ── 1. ПЕРЕВІРКА НА ЗБІГ З ФАЙЛАМИ ВЧИТЕЛЯ (ДУБЛІКАТ) ──
    try:
        from .duplicate_detector import check_submission_duplicates
        dup_info = check_submission_duplicates(submission)
        if dup_info.get('is_duplicate_teacher') and not getattr(submission, 'ignore_plagiarism', False):
            teacher_f = dup_info.get('teacher_file_name') or 'вчителя'
            msg = (
                f"Прикріплений файл повністю збігається з матеріалами/практичною роботою вчителя («{teacher_f}»). "
                "Здано вихідний файл завдання замість виконаної учнем роботи."
            )
            return True, msg, 'teacher_duplicate'
    except Exception:
        pass

    # ── 2. ПЕРЕВІРКА КЛАСУ (НЕВІДПОВІДНІСТЬ КЛАСУ) ──
    class_name = submission.class_group.name if submission.class_group else ""
    m_class = re.search(r'\b(1[0-2]|[1-9])\b', class_name)
    student_grade = int(m_class.group(1)) if m_class else None

    asgn_grades = set()
    if submission.assignment:
        for c in submission.assignment.classes.all():
            m_ac = re.search(r'\b(1[0-2]|[1-9])\b', c.name)
            if m_ac:
                asgn_grades.add(int(m_ac.group(1)))
    if student_grade:
        asgn_grades.add(student_grade)

    if asgn_grades and (student_raw_text or submission.file or _submission_file_names(submission)):
        class_body, attachment_names = _class_check_text(submission, text_parts)
        sample_to_check = (class_body + " " + " ".join(attachment_names)).strip()
        masked_sample = _mask_class_check_noise(sample_to_check)

        mention_matches = list(_CLASS_MENTION_RE.finditer(masked_sample))
        # «11-А» у клітинці таблиці є згадкою класу лише тоді, коли в тексті
        # є заголовок/слово «Клас» або «кл.». Це зберігає істинний SUB 378,
        # але не перетворює будь-який «4-a» у версії на «4 клас».
        if _CLASS_CONTEXT_RE.search(masked_sample):
            mention_matches.extend(_BARE_CLASS_TOKEN_RE.finditer(masked_sample))
        mention_matches.sort(key=lambda item: item.start())

        found_mentions = []
        seen_starts = set()
        for match in mention_matches:
            if match.start() in seen_starts:
                continue
            seen_starts.add(match.start())
            try:
                mention_grade = int(match.group('grade'))
            except (ValueError, TypeError):
                continue
            # Маска зберігає довжину рядка, тому індекси придатні й для оригіналу.
            snippet = _class_trigger_snippet(sample_to_check, match.start(), match.end())
            found_mentions.append((mention_grade, match.group(0), snippet))

        found_grades = {grade for grade, _, _ in found_mentions}
        other_grades = found_grades - asgn_grades
        # Якщо в документі знайдено згадку іншого класу і немає жодної згадки свого класу
        if other_grades and not (found_grades & asgn_grades):
            mismatched_grade = sorted(list(other_grades))[0]
            expected_grades_str = ", ".join(str(g) for g in sorted(list(asgn_grades)))
            trigger_snippet = next(
                (snippet for grade, _, snippet in found_mentions if grade == mismatched_grade),
                '',
            )
            trigger_note = f" Фрагмент-тригер: «{trigger_snippet}»." if trigger_snippet else ""
            msg = (
                f"Прикріплена робота містить завдання/матеріали для {mismatched_grade} класу, тоді як завдання призначене для "
                f"{expected_grades_str} класу ({class_name}).{trigger_note} Здано роботу не з цього класу, оцінку не зараховано."
            )
            logger.warning(
                "class_mismatch: submission=%s class=%s expected_grades=%s found_grade=%s trigger=%r",
                getattr(submission, 'pk', None), class_name,
                sorted(asgn_grades), mismatched_grade, trigger_snippet,
            )
            return True, msg, 'class_mismatch'

    # ── 3. ПЕРЕВІРКА НА ЗДАЧУ БЛАНКУ/ІНСТРУКЦІЇ ПРАКТИЧНОЇ РОБОТИ БЕЗ ВІДПОВІДЕЙ ──
    has_practical_header = any(h in text_lower for h in [
        'практична робота', 'лабораторна робота', 'інструкційна картка',
        'практичне завдання', 'самостійна робота'
    ])
    has_practical_structure = any(s in text_lower for s in [
        'тема:', 'мета:', 'обладнання:', 'хід роботи:', 'порядок виконання',
        'теоретичні відомості', 'вказівки до роботи', 'завдання до роботи'
    ])

    if has_practical_header and has_practical_structure:
        # Шукаємо пронумеровані пункти (1. ..., 2. ...)
        items = re.findall(r'(?:^|\n)\s*(?:\d+[\.\)]|завдання\s*\d+[\.\:]?)\s*([^\n\r]+)', student_raw_text, re.IGNORECASE)
        if items:
            instruction_count = 0
            for it in items:
                words = it.strip().split()
                first_word = words[0].lower().rstrip(':,.;«»"\'') if words else ""
                if first_word in INSTRUCTION_VERBS:
                    instruction_count += 1
            # Якщо більшість пунктів починаються зі слів вказівок вчителя
            if instruction_count >= max(2, int(len(items) * 0.5)):
                # Перевіряємо, чи є в кінці роботи блок відповідей або висновків
                has_student_response = any(kw in text_lower for kw in [
                    'відповідь:', 'відповіді:', 'висновок:', 'висновки:', 'розв\'язання:',
                    'мій висновок', 'результат виконання', 'отримані результати', 'мої відповіді'
                ])
                if not has_student_response and len(student_raw_text) < 4000:
                    msg = (
                        "Прикріплений файл є бланком/інструкцією практичної роботи вчителя (хід роботи та завдання) "
                        "без власних відповідей, розв'язків чи висновків учня. За просте прикріплення тексту завдань вчителя оцінка не виставляється."
                    )
                    return True, msg, 'blank_practical_template'

    return False, "", "none"


def check_student_omitted_questions(task_questions: list[str], student_text: str) -> bool:
    """
    Перевіряє, чи учень надав відповіді без переписування самих запитань.
    Повертає True, якщо у тексті учня відсутні формулювання запитань вчителя.
    """
    if not task_questions or not student_text or not student_text.strip():
        return False
    overlap_count = 0
    checked_qs = 0
    for q in task_questions[:10]:
        q_clean = re.sub(r'^(?:(?:\d+|[IVXLCDM]+)[\.\)\–\—\-]|(?:питання|завдання|вправа|відповідь|№)\s*\d+[\.\:\)\–\—\-]?)\s*', '', q, flags=re.IGNORECASE).strip()
        q_clean = q_clean.rstrip('?!.').strip()
        if len(q_clean) >= 15:
            checked_qs += 1
            sample_part = q_clean[:min(30, len(q_clean))].lower()
            if sample_part in student_text.lower():
                overlap_count += 1
    if checked_qs > 0 and overlap_count == 0:
        return True
    return False


def build_question_answer_mapping(task_questions: list[str], student_text: str, is_practical_project: bool = False) -> tuple[str, bool, int, int]:
    """
    Якщо в завданні вчителя виявлено конкретні запитання, а учень надав відповіді
    (особливо без повторення тексту запитань), формує структурований блок
    підстановки відповідей учня до кожного запитання вчителя.
    
    Повертає (prompt_mapping_block: str, questions_omitted: bool, answered_count: int, total_questions: int).
    """
    if not task_questions:
        return "", False, 0, 0

    student_answers = extract_student_answers(student_text) if student_text else {}
    omitted = False if is_practical_project else (check_student_omitted_questions(task_questions, student_text) if student_text else False)
    
    lines = []
    lines.append("═══════════════════════════════════════════════════════════════════")
    lines.append("📋 СИСТЕМНЕ ЗІСТАВЛЕННЯ «ЗАПИТАННЯ ВЧИТЕЛЯ ↔ ВІДПОВІДІ УЧНЯ» (ПІДСТАНОВКА ВІДПОВІДЕЙ):")
    if omitted:
        lines.append("⚠️ УВАГА: Учень надав відповіді БЕЗ переписування тексту самих запитань вчителя!")
        lines.append("Система автоматично виявила запитання в завданні та підставила знайдені відповіді учня нижче:")
    else:
        lines.append("Перелік запитань завдання та відповіді учня для зіставлення:")

    answered_count = 0
    total_qs = len(task_questions)

    for i, q in enumerate(task_questions, 1):
        ans = student_answers.get(i)
        q_display = q.strip()
        lines.append(f"• Запитання {i}: {q_display}")
        if ans:
            lines.append(f"  ↳ ПІДСТАВЛЕНА ВІДПОВІДЬ УЧНЯ №{i}: «{ans}»")
            answered_count += 1
        else:
            lines.append(f"  ↳ ВІДПОВІДЬ УЧНЯ: [Відповідь не виявлена за номером або учень пропустив це запитання]")

    lines.append("")
    lines.append("🎯 КАТЕГОРИЧНІ ВКАЗІВКИ ДЛЯ ШІ ЩОДО ЦИХ ВІДПОВІДЕЙ:")
    if answered_count > 0:
        lines.append(f"- Учень надав відповіді щонайменше на {answered_count} із {total_qs} запитань вчителя.")
        lines.append("- 🚫 СУВОРО ТА БЕЗАПЕЛЯЦІЙНО ЗАБОРОНЕНО писати, що «жодної відповіді не дано», «відповіді відсутні» чи «робота порожня»!")
        lines.append("- Оціни зміст та правильність кожної наданої учнем відповіді відповідно до поставленого запитання.")
        if answered_count < total_qs:
            lines.append(f"- Оскільки виконано {answered_count} із {total_qs} запитань, оціни роботу відповідно до якості виконаних відповідей (як часткове виконання), вказавши у відгуку, які запитання залишились без відповіді.")
    else:
        lines.append("- Учень не використав стандартну цифрову нумерацію у тексті або надав розв'язок іншим способом.")
        lines.append("- Уважно проаналізуй увесь зданий матеріал учня (текст роботи, коментар, зображення/фото зошита), знайди за змістом відповіді на поставлені запитання та зістав їх.")
        lines.append("- Якщо учень відповів хоча б на 1-2 запитання, КАТЕГОРИЧНО ЗАБОРОНЕНО стверджувати, що «жодної відповіді не дано»!")

    if total_qs >= 2:
        lines.append("")
        lines.append("🎯 КАТЕГОРИЧНІ ТА ОБОВ'ЯЗКОВІ ВИМОГИ ДО ОЦІНЮВАННЯ БАГАТОЗАДАЧНИХ РОБІТ:")
        lines.append(f"1. У завданні вчителя задано {total_qs} конкретних завдань/запитань.")
        lines.append("2. 🚫 ПРИНЦИП ВЗАЄМНО-ОДНОЗНАЧНОГО ЗІСТАВЛЕННЯ (СУВОРА ЗАБОРОНА ПОДВІЙНОГО ЗАРАХУВАННЯ):")
        lines.append("   - Кожне завдання вимагає ВЛАСНОЇ, ОКРЕМОЇ відповіді або результату учня!")
        lines.append("   - Один фрагмент чи речення категорично не може зараховуватися за виконання двох різних завдань одночасно.")
        lines.append("3. 🚫 СУВОРЕ ОБМЕЖЕННЯ ОЦІНКИ ЗА НЕПОВНИЙ ОБСЯГ (НУШ):")
        lines.append("   - 10–12 балів (Високий рівень) дозволено ставити ВИКЛЮЧНО якщо виконано ВСІ 100% поставлених завдань (усі окремо і якісно)!")
        lines.append("   - Якщо виконано лише 2 із 3 завдань (~66%): максимальна можлива оцінка — 7–8 балів (Достатній рівень). Ставити 9–12 балів (зокрема 10 чи 11 балів) СУВОРО ТА КАТЕГОРИЧНО ЗАБОРОНЕНО!")
        lines.append("   - Якщо виконано лише 1 із 3 завдань (~33%): максимальна можлива оцінка — 4–5 балів (Середній рівень).")
        lines.append("   - Якщо виконано лише половину (наприклад, 1 із 2 або 2 із 4): максимальна оцінка — 6–7 балів.")
        lines.append("4. ВКАЗАННЯ ПРОПУЩЕНИХ ЗАВДАНЬ У ВІДГУКУ:")
        lines.append("   - Якщо будь-яке із завдань пропущено або не має окремої відповіді, ОБОВ'ЯЗКОВО чітко зазнач це в 'weaknesses' та 'feedback_comment' (наприклад: «Завдання 2 не виконано / пропущено»).")
        lines.append("   - КАТЕГОРИЧНО ЗАБОРОНЕНО стверджувати у 'summary' чи відгуку, що «виконано всі завдання» чи «робота містить відповіді на завдання 1, 2 та 3», якщо хоча б одне завдання пропущено!")

    if omitted and not is_practical_project:
        lines.append("- ⚠️ ОБОВ'ЯЗКОВО вкажи учневі в 'weaknesses' та 'feedback_comment' про недолік оформлення («питання-відповідь»):")
        lines.append("  «Порада щодо оформлення: ви надали відповіді без самих запитань. Будь ласка, завжди записуйте запитання разом із відповідями (формат «питання-відповідь») або чітко зазначайте номери запитань, щоб робота була структурованою і зрозумілою.»")
    
    lines.append("═══════════════════════════════════════════════════════════════════\n")
    return "\n".join(lines), omitted, answered_count, total_qs


def assignment_is_choice_based(assignment) -> bool:
    """
    Чи завдання передбачає вибір одного із кількох завдань.

    Кешований аналіз ШІ («Як ШІ розуміє завдання») може керувати стелею оцінки,
    тому довіряємо йому лише коли він:
      - свіжий (збігається fingerprint опису/матеріалів/політик завдання);
      - згенерований саме ШІ (analysis_mode == 'ai'), а не локальним фолбеком;
      - явно містить булеве is_choice_based = True (рядок "false" не спрацює).
    Будь-яка помилка чи застарілий кеш дають безпечне False: тоді працює
    звичайне визначення вибору за текстом інструкції.
    """
    if assignment is None or not getattr(assignment, 'ai_task_understanding', None):
        return False
    try:
        from .ai_context import assignment_fingerprint
        payload = json.loads(assignment.ai_task_understanding)
        if not isinstance(payload, dict):
            return False
        if payload.get('analysis_mode') != 'ai':
            return False
        if payload.get('is_choice_based') is not True:
            return False
        return payload.get('_source_fingerprint') == assignment_fingerprint(assignment)
    except Exception:
        return False


def apply_multi_task_evaluation_guardrail(
    result_json: dict,
    task_questions: list[str],
    teacher_instructions_text: str,
    student_raw_text: str,
    suggested_grade: str,
    level: str,
    clean_gr_results: list[dict],
    numeric_gr_grades: list[float],
    avg_gr_grade: int | None,
    is_traditional: bool,
    summary: str,
    strengths: list[str],
    weaknesses: list[str],
    feedback_comment: str,
    answered_count: int = 0,
    teacher_scoped_task_nums: list[int] | None = None,
    scope: dict | None = None,
    file_based: bool = False,
) -> tuple[str, str, list[dict], list[float], int | None, str, list[str], list[str], str]:
    """
    Педагогічний захист від галюцинацій ШІ при оцінюванні багатозадачних робіт:
    1. Перевіряє кількість завдань в умові вчителя (Scope of Work).
    2. Якщо це одне комплексне завдання (наприклад, «Робота над проєктом», «Створити презентацію»):
       multi-task ceiling НЕ застосовується, очищаються будь-які галюцинації про «1 з 4» чи пропущені вправи з матеріалів.
    3. Якщо учень здав лише частину дійсно заданих вчителем завдань (наприклад, 2 із 3 заданих):
       встановлює сувору стелю балів НУШ:
       - 2 із 3 завдань (~66%) -> максимум 8 балів (Достатній рівень).
       - 1 із 3 завдань (~33%) -> максимум 5 балів (Середній рівень).
       - 50% обсягу -> максимум 7 балів.
    4. Запобігає подвійному зарахуванню одного фрагмента тексту за два різні завдання.
    5. Виправляє висновок (summary), сильні сторони (strengths) та відгук (feedback_comment),
       гарантуючи зазначення дійсно пропущених завдань у зауваженнях (weaknesses).
    """
    if suggested_grade == 'Доопрацювати':
        if scope and scope.get('is_single_complex_task'):
            summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(summary, weaknesses, feedback_comment, is_single_task=True)
        elif teacher_scoped_task_nums:
            summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(summary, weaknesses, feedback_comment, allowed_task_nums=set(teacher_scoped_task_nums))
        return suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment

    # 1. Перевірка, чи це одне комплексне завдання (Пріоритет Scope of Work)
    if scope and scope.get('is_single_complex_task'):
        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
            summary, weaknesses, feedback_comment, is_single_task=True
        )
        return suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment

    # 2. Перевірка, чи це завдання на вибір (учень мав обрати 1 завдання)
    instr_lower = (teacher_instructions_text or "").lower()
    is_choice = any(kw in instr_lower for kw in [
        'на вибір', 'одне завдання на вибір', 'будь-яке завдання на вибір',
        'одне з наведених', 'одне із наведених', 'виберіть одне', 'обери одне',
        'обрати одне', 'обрати одне із', 'обрати одне з', 'обрати яке', 'вибрати одне',
        'вибрати одне із', 'вибрати одне з', 'вибрати яке', 'виконати одне', 'на яку оцінку бажає'
    ])
    if not is_choice and scope and scope.get('is_choice_based'):
        # Сюди потрапляє лише свіжий і явний прапорець з assignment_is_choice_based().
        is_choice = True
    if is_choice:
        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
            summary, weaknesses, feedback_comment, is_single_task=True
        )
        return suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment

    # 3. Визначаємо очікувану кількість завдань (N)
    # НАЙВИЩИЙ ПРІОРИТЕТ: явна вказівка вчителя
    ai_eval_list = result_json.get('tasks_evaluated') or []
    ai_eval_len = len(ai_eval_list) if isinstance(ai_eval_list, list) else 0

    if teacher_scoped_task_nums:
        total_tasks = len(teacher_scoped_task_nums)
    elif scope and scope.get('teacher_specific_task_nums'):
        teacher_scoped_task_nums = scope['teacher_specific_task_nums']
        total_tasks = len(teacher_scoped_task_nums)
    elif scope and scope.get('assigned_task_count'):
        total_tasks = scope['assigned_task_count']
        if not teacher_scoped_task_nums:
            teacher_scoped_task_nums = list(range(1, total_tasks + 1))
    else:
        explicit_count = detect_expected_task_count(teacher_instructions_text or "")
        if explicit_count > 0:
            total_tasks = explicit_count
        else:
            named_tasks = [q for q in task_questions if re.search(r'^(?:практичне\s+)?(?:завдання|вправа)\s*\d+', q, re.IGNORECASE)]
            if len(named_tasks) >= 2 and any(kw in (teacher_instructions_text or "").lower() for kw in ['завдання', 'вправи', 'виконайте', 'роботи']):
                total_tasks = len(named_tasks)
            else:
                total_tasks = 1

    # Санація зауважень щодо незаданих номерів завдань
    if teacher_scoped_task_nums:
        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
            summary, weaknesses, feedback_comment, allowed_task_nums=set(teacher_scoped_task_nums)
        )

    if total_tasks < 2:
        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
            summary, weaknesses, feedback_comment, is_single_task=True
        )
        return suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment

    # 3. Аналіз виконаних завдань (K)
    detected_missing_nums = set()
    explicit_missing_eval_nums = set()
    ai_completed = None
    try:
        if 'tasks_completed_count' in result_json:
            ai_completed = int(result_json.get('tasks_completed_count'))
    except (ValueError, TypeError):
        pass

    completed_evals = []
    if isinstance(ai_eval_list, list) and ai_eval_list:
        for t in ai_eval_list:
            if isinstance(t, dict):
                st = str(t.get('status', '')).lower()
                num = t.get('task_num')
                num_int = None
                if num is not None:
                    try:
                        num_int = int(num)
                    except (ValueError, TypeError):
                        pass
                if st in ['completed', 'done', 'виконано', 'так']:
                    if teacher_scoped_task_nums:
                        if num_int is None or num_int in teacher_scoped_task_nums:
                            completed_evals.append(t)
                    else:
                        completed_evals.append(t)
                elif st in ['missing', 'omitted', 'not_completed', 'пропущено', 'не виконано', 'ні']:
                    if num_int is not None:
                        detected_missing_nums.add(num_int)
                        explicit_missing_eval_nums.add(num_int)

    # Шукаємо згадки про пропущені завдання у тексті відгуку ШІ
    all_ai_feedback_text = f"{summary} {' '.join(str(w) for w in weaknesses)} {feedback_comment}".lower()
    missing_task_patterns = [
        r'завдання\s*(\d+)\s*(?:не\s*виконано|пропущено|відсутнє|не\s*зроблено|не\s*надано)',
        r'(?:не\s*виконано|пропущено|відсутнє)\s*завдання\s*(\d+)',
        r'пропущено\s*виконання\s*завдання\s*(\d+)',
        r'відсутня\s*відповідь\s*на\s*завдання\s*(\d+)',
        r'не\s*відповів\s*на\s*завдання\s*(\d+)',
        r'завдання\s*(\d+)\s*залишилось\s*без\s*відповіді'
    ]
    for pat in missing_task_patterns:
        for m in re.finditer(pat, all_ai_feedback_text, re.IGNORECASE):
            try:
                detected_missing_nums.add(int(m.group(1)))
            except (ValueError, TypeError):
                pass

    allowed_nums = set(teacher_scoped_task_nums) if teacher_scoped_task_nums else set(range(1, total_tasks + 1))
    detected_missing_nums = {n for n in detected_missing_nums if n in allowed_nums}

    # 4. Перевірка структури зданої роботи учня (абзаци та зміст)
    raw_text = student_raw_text or ""
    paragraphs = [p.strip() for p in re.split(r'\n\s*\n', raw_text.strip()) if len(p.strip()) > 15]

    # Виявлення специфічного випадку подвійного зарахування (Словник українською + Переклад англійською):
    task_qs_text = " ".join(task_questions).lower()
    has_dict_task = any(kw in task_qs_text for kw in ['словник', 'словниках', 'тлумачення', 'пояснення крилатого', 'крилатого вислову'])
    has_trans_task = any(kw in task_qs_text for kw in ['переклад', 'перекладіть', 'онлайн-перекладач', 'англійською'])
    has_wiki_task = any(kw in task_qs_text for kw in ['вікіпеді', 'рідне місто', 'рідне село'])

    double_count_task2_missing = False
    if total_tasks == 3 and (has_dict_task or has_trans_task):
        has_cyrillic_idiom = bool(re.search(r'[А-Яа-яЇїІіЄєҐґ].*(?:ахіллес|п[\'’]ят|вразлив|слабк|міф)', raw_text, re.IGNORECASE))
        has_english_idiom = bool(re.search(r'["\']?achilles[\'’]?\s*heel', raw_text, re.IGNORECASE))
        if has_english_idiom and not has_cyrillic_idiom:
            double_count_task2_missing = True
            detected_missing_nums.add(2)

    # 5. Визначаємо фактичну кількість виконаних завдань
    if detected_missing_nums:
        # A model may list only the task it marked missing (e.g. task 4),
        # without listing tasks 1-3. Do not assume every unlisted task was
        # completed: use explicit completed rows or the model's own count.
        if completed_evals:
            completed_tasks = len(completed_evals)
        elif explicit_missing_eval_nums:
            # Only the explicitly missing tasks are known; do not assume the
            # unlisted tasks were completed.
            completed_tasks = max(1, ai_completed or 1)
        elif ai_completed is not None:
            completed_tasks = max(1, min(total_tasks - 1, ai_completed))
        else:
            completed_tasks = max(1, total_tasks - len(detected_missing_nums))
    elif completed_evals and len(completed_evals) < total_tasks:
        completed_tasks = len(completed_evals)
    elif ai_completed is not None and ai_completed < total_tasks:
        completed_tasks = max(1, ai_completed)
    elif double_count_task2_missing:
        completed_tasks = 2
    elif (not file_based and len(paragraphs) < total_tasks
          and answered_count == 0 and len(raw_text) < 1500):
        # Word-processing work can be split into paragraphs, a spreadsheet or a
        # code project cannot. For file-based projects the paragraph heuristic
        # wrongly overwrote 3/3 completed tasks with "1 of 3": trust the
        # model's tasks_evaluated/tasks_completed_count instead.
        completed_tasks = max(1, len(paragraphs))
    elif answered_count > 0 and answered_count < total_tasks:
        completed_tasks = answered_count
    else:
        completed_tasks = total_tasks

    # Якщо виконано ВСІ завдання — стеля не обмежує
    if completed_tasks >= total_tasks:
        return suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment

    # 6. Розрахунок максимального дозволеного балу за шкалою НУШ
    ratio = completed_tasks / total_tasks
    if ratio <= 0.35:
        max_allowed_grade = 5
        level_name = 'Середній (4-6)'
    elif ratio <= 0.70:
        max_allowed_grade = 8
        level_name = 'Достатній (7-9)'
    elif ratio <= 0.85:
        max_allowed_grade = 9
        level_name = 'Достатній (7-9)'
    else:
        max_allowed_grade = 9
        level_name = 'Достатній (7-9)'

    # 7. Застосування обмеження до suggested_grade
    try:
        cur_grade = int(str(suggested_grade).replace(',', '.'))
        if cur_grade > max_allowed_grade:
            suggested_grade = str(max_allowed_grade)
            level = level_name
    except (ValueError, TypeError):
        pass

    # 8. Застосування обмеження до clean_gr_results та avg_gr_grade
    if not is_traditional and clean_gr_results:
        new_numeric = []
        for gr in clean_gr_results:
            try:
                g_val = int(str(gr.get('grade', '0')).replace(',', '.'))
                if g_val > max_allowed_grade:
                    gr['grade'] = str(max_allowed_grade)
                    if max_allowed_grade <= 6:
                        gr['level'] = 'Середній'
                    elif max_allowed_grade <= 9:
                        gr['level'] = 'Достатній'
                    new_numeric.append(float(max_allowed_grade))
                else:
                    new_numeric.append(float(g_val))
            except (ValueError, TypeError):
                pass
        numeric_gr_grades = new_numeric
        if numeric_gr_grades:
            avg_gr_grade = int(min(max_allowed_grade, math.ceil(sum(numeric_gr_grades) / len(numeric_gr_grades))))
            if suggested_grade != 'Доопрацювати':
                suggested_grade = str(avg_gr_grade)

    # 9. Виправлення галюцинацій у summary, strengths, weaknesses, feedback_comment
    false_all_done_patterns = [
        r'викона(?:в|ла|но)\s+(?:всі|усі)\s*(?:\d+|три|два|чотири|п[\'’]ять)?\s*(?:практичн\w+)?\s*завдання',
        r'робота\s+містить\s+правильні\s+відповіді\s+на\s+завдання\s+1,\s*2\s+та\s+3',
        r'відповіді\s+на\s+завдання\s+1,\s*2\s+(?:та|і)\s+3',
        r'виконано\s+завдання\s+1,\s*2\s+(?:та|і)\s+3',
        r'усі\s+(?:\d+|три)\s+завдання\s+виконано',
        r'всі\s+(?:\d+|три)\s+завдання\s+виконано',
        r'завдання\s+виконано\s+у\s+повному\s+обсязі',
        r'робота\s+виконана\s+у\s+повному\s+обсязі',
        r'відповідає\s+вимогам\s+уроку\s*у\s*повному\s*обсязі'
    ]

    missing_desc = ''
    if double_count_task2_missing and has_dict_task:
        missing_desc = 'Завдання 2 (пояснення крилатого вислову в онлайн-словнику) пропущено / не виконано'
    elif detected_missing_nums:
        items = []
        for n in sorted(list(detected_missing_nums)):
            task_label = f"Завдання {n}"
            if task_questions and 1 <= n <= len(task_questions):
                q_text = task_questions[n - 1].strip()
                m_title = re.search(r'^(?:(?:крок|завдання|вправа|питання)\s*\d+[\.\:\–\—\-]?\s*)([^\.\n\r]+)', q_text, re.IGNORECASE)
                if m_title:
                    task_label += f" ({m_title.group(1).strip()[:35]})"
            items.append(task_label)
        missing_desc = f"{', '.join(items)} не виконано / пропущено"
    else:
        missing_desc = f'виконано {completed_tasks} із {total_tasks} завдань'

    for pat in false_all_done_patterns:
        if re.search(pat, summary, re.IGNORECASE):
            summary = re.sub(
                pat,
                f'опрацьовано {completed_tasks} із {total_tasks} практичних завдань ({missing_desc})',
                summary,
                flags=re.IGNORECASE
            )

    if any(kw in summary.lower() for kw in ['завдання 1, 2 та 3', 'завдання 1, 2 і 3', 'всі 3 завдання', 'усі три практичні завдання', 'виконав усі три']):
        summary = (
            f'Учень частково виконав практичні завдання: опрацьовано {completed_tasks} із {total_tasks} завдань. '
            f'{missing_desc}.'
        )

    # Очищення сильних сторін від помилкових похвал за "повне виконання всіх завдань"
    clean_strengths = []
    has_filtered_all_done = False
    for s in strengths:
        s_lower = str(s).lower()
        if any(kw in s_lower for kw in [
            'повне та правильне виконання всіх', 'виконання всіх практичних завдань',
            'виконання усіх практичних завдань', 'виконання всіх завдань', 'виконано всі завдання',
            'повне виконання всіх'
        ]):
            has_filtered_all_done = True
            continue
        if (double_count_task2_missing or (2 in detected_missing_nums)) and has_dict_task:
            if any(kw in s_lower for kw in [
                'пояснення крилатого вислову в онлайн-словнику',
                'знаходження пояснення крилатого вислову',
                'пошук пояснення крилатого вислову'
            ]):
                continue
        clean_strengths.append(s)

    if has_filtered_all_done:
        clean_strengths.insert(0, f'Якісне опрацювання виконаних практичних завдань ({completed_tasks} із {total_tasks}).')
    strengths = clean_strengths

    missing_w_entry = f'{missing_desc} (роботу виконано частково: {completed_tasks} із {total_tasks} завдань).'
    has_existing_missing_mention = any(
        kw in ' '.join(str(w) for w in weaknesses).lower()
        for kw in ['пропущено', 'не виконано', 'не зроблено']
    )
    if not has_existing_missing_mention and detected_missing_nums:
        has_existing_missing_mention = any(
            f"завдання {n}" in ' '.join(str(w) for w in weaknesses).lower()
            for n in detected_missing_nums
        )
    if not has_existing_missing_mention:
        weaknesses.insert(0, missing_w_entry)

    # Очищення відгуку від похвал за пропущені завдання (якщо це завдання на словник)
    if has_dict_task:
        feedback_comment = re.sub(
            r'(?:пояснив|пояснила|пояснено)\s+значення\s+(?:вислову|фразеологізму|крилатого\s+вислову)(?:,)?\s*',
            '',
            feedback_comment,
            flags=re.IGNORECASE
        )
        feedback_comment = re.sub(r',\s*та\s+', ' та ', feedback_comment)
        feedback_comment = re.sub(r'\s{2,}', ' ', feedback_comment)

    feedback_comment = re.sub(
        r'чудово\s+впора(?:вся|лася)\s+з\s+практичними\s+завданнями',
        f'добре впоралися з {completed_tasks} із {total_tasks} практичних завдань',
        feedback_comment,
        flags=re.IGNORECASE
    )
    feedback_comment = re.sub(
        r'викона(?:в|ла|но)\s+(?:всі|усі)\s*(?:\d+|три)?\s*(?:практичн\w+)?\s*завдання',
        f'виконано {completed_tasks} із {total_tasks} завдань',
        feedback_comment,
        flags=re.IGNORECASE
    )

    if not any(kw in feedback_comment.lower() for kw in ['пропущено', 'не виконано', 'відсутн', f'{completed_tasks} із {total_tasks}']):
        feedback_comment = (
            feedback_comment.strip() +
            f"\n\nЗверніть увагу: {missing_desc}. Оскільки виконано {completed_tasks} із {total_tasks} завдань, оцінка становить {suggested_grade} б. ({level})."
        )

    return suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment



LEVEL_MARKERS = ('початков', 'середн', 'достатн', 'висок')


def level_for_grade(grade):
    """Deterministic NUS level from the final numeric grade."""
    text = str(grade or '').strip()
    if not text or text.casefold() == 'доопрацювати':
        return 'Початковий (1-3)'
    try:
        value = float(text.replace(',', '.'))
    except (TypeError, ValueError):
        return 'Початковий (1-3)'
    if value >= 10:
        return 'Високий (10-12)'
    if value >= 7:
        return 'Достатній (7-9)'
    if value >= 4:
        return 'Середній (4-6)'
    return 'Початковий (1-3)'


def normalized_level(level, grade):
    """Keep a meaningful model level; replace nonsense (e.g. «11 клас»)."""
    text = str(level or '').strip()
    if any(marker in text.casefold() for marker in LEVEL_MARKERS):
        return text
    return level_for_grade(grade)


def evaluate_media_in_batches(prompt_text, system_prompt, media, *, provider, api_key, model_name,
                              custom_url='', max_images, max_output_tokens, timeout,
                              thinking_budget=None, connection_id=None, seed=42, image_px=None):
    """Assess visual evidence in provider-sized batches, then synthesize one JSON.

    Every batch sees the same plan but only its own pages; the synthesis request
    carries the batch findings (no images) and produces the final schema. The
    grade therefore stays model-authored instead of being averaged locally.
    """
    import json as _json
    import time as _time
    from .ai_context import media_for_provider
    from .ai_progress import emit_event
    from .ai_transport import evaluation_deadline

    prepared = media_for_provider(media, provider)
    limit = max(1, int(max_images or len(prepared) or 1))
    chunks = [prepared[index:index + limit] for index in range(0, len(prepared), limit)] or [[]]
    meta = {'batched': True, 'limit': limit, 'batch_count': len(chunks), 'batches': []}
    findings = []
    status, text, error, data = 0, None, 'Партії не виконано.', {}
    def run_batch(index, chunk):
        from django.db import close_old_connections
        try:
            batch_prompt = (prompt_text + f"\n\n[ПАРТІЯ {index}/{len(chunks)}] "
                            "Оцінюй лише надані сторінки. Пункти, яких немає на цих сторінках, "
                            "познач unverifiable; не вигадуй доказів і не роби висновків про весь файл.")
            batch_out_budget = min(max_output_tokens, 1500) if provider == 'custom' else max_output_tokens
            batch_status, batch_text, batch_error, batch_data = call_ai_api(
                prompt_text=batch_prompt, system_prompt=system_prompt, inline_media=chunk,
                provider=provider, api_key=api_key, model_name=model_name, custom_url=custom_url,
                temperature=0.0, max_output_tokens=batch_out_budget, timeout=timeout,
                json_mode=True, thinking_budget=thinking_budget, connection_id=connection_id, seed=seed,
                image_px=image_px)
            parsed = (extract_json_from_text(batch_text, allow_partial=False)
                      if batch_status == 200 and batch_text else None)
            return {'index': index, 'status': batch_status, 'media': len(chunk),
                    'parsed': parsed, 'text': batch_text, 'error': batch_error, 'data': batch_data}
        except Exception as error:
            return {'index': index, 'status': 0, 'media': len(chunk), 'parsed': None,
                    'text': None, 'error': f'{type(error).__name__}: {error}', 'data': {}}
        finally:
            close_old_connections()

    from django.conf import settings as django_settings
    batch_results = []
    runnable = []
    deadline = evaluation_deadline.get()
    workers = 1 if provider == 'custom' else max(1, min(len(chunks), int(getattr(django_settings, 'AI_BATCH_CONCURRENCY', 3))))
    if workers == 1:
        for index, chunk in enumerate(chunks, 1):
            if deadline is not None and _time.monotonic() >= deadline:
                batch_results.append({'index': index, 'status': 0, 'media': len(chunk),
                                      'parsed': None, 'error': 'deadline', 'text': None, 'data': {}})
                continue
            emit_event('batch_start', f'Партія {index}/{len(chunks)}: сторінок {len(chunk)}.',
                       provider=provider, model=model_name)
            batch_results.append(run_batch(index, chunk))
    else:
        for index, chunk in enumerate(chunks, 1):
            if deadline is not None and _time.monotonic() >= deadline:
                batch_results.append({'index': index, 'status': 0, 'media': len(chunk),
                                      'parsed': None, 'error': 'deadline', 'text': None, 'data': {}})
                continue
            emit_event('batch_start', f'Партія {index}/{len(chunks)}: сторінок {len(chunk)}.',
                       provider=provider, model=model_name)
            runnable.append((index, chunk))
        if runnable:
            from concurrent.futures import ThreadPoolExecutor
            import contextvars
            contexts = [contextvars.copy_context() for _ in runnable]
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(contexts[position].run, run_batch, index, chunk)
                           for position, (index, chunk) in enumerate(runnable)]
                batch_results.extend(future.result() for future in futures)
    batch_results.sort(key=lambda row: row['index'])

    findings = []
    status, text, error, data = 0, None, 'Партії не виконано.', {}
    for row in batch_results:
        status, text, error, data = row['status'], row.get('text'), row.get('error'), row.get('data') or {}
        if isinstance(row.get('parsed'), dict):
            findings.append(row['parsed'])
            meta['batches'].append({'index': row['index'], 'status': row['status'], 'media': row['media']})
        else:
            reason = row.get('error') or f"HTTP {row['status']}"
            findings.append({'batch_error': reason})
            meta['batches'].append({'index': row['index'], 'status': row['status'],
                                    'media': row['media'], 'error': reason})
    usable = [item for item in findings if isinstance(item, dict) and 'batch_error' not in item]
    if not usable:
        meta['synthesis_status'] = None
        return status, None, 'Жодна партія не дала придатного результату: ' + str(error or status), data, meta
    synthesis_prompt = (
        prompt_text + "\n\n[РЕЗУЛЬТАТИ ПАРТІЙ — ДОКАЗИ ЛИШЕ З НИХ]\n"
        + _json.dumps(findings, ensure_ascii=False)
        + "\nЗлий партії в ОДИН підсумковий JSON за схемою. Критерій вважається виконаним лише "
          "якщо це підтверджено в партії; суперечності познач unverifiable і поясни вчителю.")
    status, text, error, data = call_ai_api(
        prompt_text=synthesis_prompt, system_prompt=system_prompt, inline_media=[],
        provider=provider, api_key=api_key, model_name=model_name, custom_url=custom_url,
        temperature=0.0, max_output_tokens=max_output_tokens, timeout=timeout,
        json_mode=True, thinking_budget=thinking_budget, connection_id=connection_id, seed=seed)
    meta['synthesis_status'] = status
    emit_event('batch_done', f'Партій: {len(chunks)}; синтез: HTTP {status}.', provider=provider, model=model_name)
    return status, text, error, data, meta


def normalize_model_grade(value):
    """Accept common model wording for "rework" and numeric variants.

    A single rejected synonym used to fail validation and trigger a retry or a
    slow fallback. This maps only unambiguous cases; it never invents a mark.
    """
    text = '' if value is None else str(value).strip()
    if not text:
        return ''
    low = text.casefold().replace('’', "'")
    if any(marker in low for marker in (
            'доопрац', 'не зарахован', 'не виконан', 'потребує дороб',
            'потрібно доопрацювати', 'роботу не зараховано')):
        return 'Доопрацювати'
    if low in {'0', '0.0', '0,0', 'нуль', 'нуль балів'}:
        return 'Доопрацювати'
    match = re.search(r'(?<!\d)(\d{1,2})(?:[.,](\d+))?(?!\d)', text)
    if match:
        return match.group(0).replace(',', '.')
    return text


@private_assessment
def evaluate_submission_with_gemini(submission, custom_prompt=None, ai_settings=None, preset_id=None, criteria_preset=None, selected_gr_codes=None, force_thinking=None, teacher=None, ignore_strict_privacy=False, source_overrides=None, pinned_model=None):
    """
    Виконує педагогічний аналіз та попереднє оцінювання роботи учня за допомогою Google Gemini.
    Підтримує чергу пріоритетів моделей, вибір шаблону критеріїв, вибір конкретних ГР (прапорцями)
    та опціональний режим глибокого мислення (Thinking mode) для складних завдань.
    Результати записуються безпосередньо у submission (ai_suggested_grade, ai_feedback, ai_status тощо).
    """
    settings = ai_settings or get_ai_settings()
    act_provider, act_key, act_model, act_url, is_backup_active = settings.get_active_config()

    # The editable global system prompt in AISettings must really reach the
    # evaluation, but only when a teacher actually customised it. Untouched
    # factory defaults, stale defaults stored by an older version and an
    # appended zero-evidence rule are all boilerplate and are not injected.
    from .ai_context import system_prompt_is_boilerplate
    global_system_prompt = (getattr(settings, 'system_prompt', '') or '').strip()
    system_prompt_override = (
        global_system_prompt
        if global_system_prompt and not system_prompt_is_boilerplate(global_system_prompt)
        else None)

    asgn = submission.assignment
    if force_thinking is not None:
        use_thinking = bool(force_thinking)
    elif asgn and getattr(asgn, 'ai_thinking_mode', False):
        use_thinking = True
    elif getattr(settings, 'default_thinking_mode', False):
        use_thinking = True
    else:
        use_thinking = False

    if not act_key and act_provider != 'custom':
        # Якщо в активному провайдері немає ключа, але є резервний — використовуємо резервний
        if settings.has_backup_configured():
            b_prov, b_key, b_model, b_url = settings.get_backup_config()
            if b_key or b_prov == 'custom':
                act_provider, act_key, act_model, act_url = b_prov, b_key, b_model, b_url
                is_backup_active = not is_backup_active
        if not act_key and act_provider != 'custom':
            error_msg = ("Додайте підключення та хоча б одну ввімкнену модель у Налаштуваннях ШІ." if settings.unified_model_queue else
                         f"API Key для {act_provider.title()} не налаштовано в системі. Вкажіть ключ у Налаштуваннях ШІ.")
            submission.ai_status = 'failed'
            submission.ai_error_reason = error_msg
            submission.ai_technical_evidence = {}
            submission.save(update_fields=['ai_status', 'ai_error_reason',
                                            'ai_technical_evidence'])
            log_ai_error(
                teacher=teacher,
                submission=submission,
                assignment=submission.assignment,
                action='evaluation',
                provider=act_provider,
                model_name=act_model,
                status_code=None,
                error_type='Missing API Key',
                error_message=error_msg
            )
            return {'status': 'failed', 'error': error_msg}

    # Assignment/class choices are the default in every entry point. An explicit
    # teacher override applies only to this request, never to future student checks.
    policy_preset, policy_grs = asgn.get_ai_policy(submission.class_group) if asgn else (None, [])
    selected_preset = criteria_preset
    if not selected_preset and preset_id:
        selected_preset = AICriteriaPreset.objects.filter(pk=preset_id).first()
    if not selected_preset:
        selected_preset = policy_preset
    if selected_gr_codes is None:
        selected_gr_codes = policy_grs if selected_preset == policy_preset else []

    if not selected_preset:
        try:
            AICriteriaPreset.ensure_default_presets()
            selected_preset = AICriteriaPreset.objects.filter(is_default=True).first() or AICriteriaPreset.objects.first()
        except Exception:
            selected_preset = None

    # Визначаємо, чи обрана класична / традиційна система оцінювання
    is_traditional = False
    if selected_preset and selected_preset.evaluation_type == 'traditional':
        is_traditional = True
    elif not selected_preset and custom_prompt and ('класичн' in custom_prompt.lower() or 'традиційн' in custom_prompt.lower()) and 'груп' not in custom_prompt.lower():
        is_traditional = True

    # Визначаємо перелік груп результатів для оцінювання (з урахуванням вибору вчителя)
    all_preset_grs = selected_preset.get_gr_list() if (selected_preset and not is_traditional) else []
    active_grs = []
    if not is_traditional:
        if selected_gr_codes and all_preset_grs:
            selected_set = {str(c).strip().lower() for c in selected_gr_codes if str(c).strip()}
            for gr in all_preset_grs:
                gr_code = str(gr.get('code', '')).strip().lower()
                gr_name = str(gr.get('name', '')).strip().lower()
                if re.sub(r'\s+', '', gr_code) in {re.sub(r'\s+', '', code) for code in selected_set}:
                    active_grs.append(gr)
        elif all_preset_grs:
            active_grs = all_preset_grs

    # Видобуваємо вміст роботи
    text_parts, inline_media, extract_error = extract_submission_content(
        submission, path_overrides=(source_overrides or {}).get('submission'))

    if extract_error and not text_parts and not inline_media:
        submission.ai_status = 'unsupported'
        submission.ai_error_reason = extract_error
        submission.ai_technical_evidence = {}
        submission.save(update_fields=['ai_status', 'ai_error_reason',
                                        'ai_technical_evidence'])
        return {'status': 'unsupported', 'error': extract_error}

    # Формуємо контекст завдання
    assignment = submission.assignment
    subject_name = assignment.subject.name if assignment and assignment.subject else "Загальний предмет"
    class_name = submission.class_group.name if submission.class_group else "Шкільний клас"
    assignment_title = assignment.title if assignment else "Самостійна робота"
    assignment_desc = assignment.description if assignment else "Вимоги до виконання роботи."
    custom_criteria = (assignment.custom_criteria or "") if assignment else ""
    preset_name_display = selected_preset.name if selected_preset else "Критерії НУШ"

    # Read the same complete teacher evidence in evaluation and in the student guide.
    from .ai_context import teacher_materials, ASSESSMENT_RULES, feedback_evidence_sections
    teacher_files_content = []
    material_coverage = []
    if assignment:
        primary_task_content, teacher_files_content, teacher_media, material_coverage = teacher_materials(
            assignment, path_overrides=(source_overrides or {}).get('assignment'))
        # Keep source roles until the provider prepares its supported input.
        # Required pages must not disappear behind a blanket teacher-media cap.
        primary_media = [m for m in teacher_media if m.get('is_primary_task')]
        other_media = [m for m in teacher_media if not m.get('is_primary_task')]
        safe_teacher_media = primary_media + other_media
        inline_media.extend(safe_teacher_media)

    # ── ПЕРЕВІРКА НА ДУБЛІКАТ ТА ПЛАГІАТ ──────────────────────────────────────
    dup_info = check_submission_duplicates(submission)

    # ── ВИЗНАЧЕННЯ ТОЧНОГО ОБСЯГУ ЗАВДАННЯ (SCOPE OF WORK — TASK RESOLUTION) ──
    scope = resolve_assignment_scope(
        assignment_title=assignment_title,
        assignment_desc=assignment_desc,
        custom_criteria=custom_criteria,
        primary_task_content=primary_task_content if 'primary_task_content' in locals() else None,
        teacher_files_content=(primary_task_content if 'primary_task_content' in locals() else []) + teacher_files_content,
    )
    if assignment_is_choice_based(assignment):
        scope['is_choice_based'] = True
    teacher_specific_task_nums = scope.get('teacher_specific_task_nums') or []
    task_questions = scope.get('task_questions') or []
    combined_task_for_qs = scope.get('clean_instruction_text') or assignment_desc or ""
    is_single_complex_task = scope.get('is_single_complex_task', False)
    assigned_task_count = scope.get('assigned_task_count', 1)
    assigned_tasks_list = scope.get('assigned_tasks', [])
    task_interpretation = scope.get('task_interpretation') or {}
    task_type = scope.get('task_type') or 'other'
    questions_expected = scope.get('questions_expected', False)
    deliverable = scope.get('deliverable') or {}
    evaluation_method = scope.get('evaluation_method') or {}

    student_combined_text = "\n".join(text_parts) if text_parts else ""

    final_task_understanding = scope.get('final_task_understanding') or {}
    teacher_intent = scope.get('teacher_intent') or final_task_understanding.get('teacher_intent') or {}
    unassigned_material = scope.get('unassigned_material') or []
    mandatory_reqs = scope.get('mandatory_requirements') or final_task_understanding.get('mandatory_requirements') or []
    task_understanding_conf = scope.get('task_understanding_confidence', 1.0)
    ambiguities = scope.get('ambiguities') or []
    assigned_scope = scope.get('assigned_scope') or []
    task_components = task_interpretation.get('task_components') or []
    t_reqs = task_interpretation.get('teacher_requirements') or []
    t_crit = task_interpretation.get('teacher_criteria') or []
    g_recs = task_interpretation.get('generic_recommendations') or []

    eval_plan_dict = scope.get('evaluation_plan') or {}
    comment_nuance = analyze_student_comment_nuance(
        comment_student=submission.comment_student,
        desc=assignment_desc,
        custom_criteria=custom_criteria,
        format_requirements=eval_plan_dict.get('format_requirements', [])
    )

    # P1-2: include the legacy single `Submission.file`, not only the
    # SubmissionFile relation; otherwise a legacy project file is treated as a
    # text answer and the paragraph heuristic overwrites 3/3 completed tasks.
    try:
        project_file_objects = submission.get_files()
    except Exception:
        project_file_objects = []
    is_file_project = bool(project_file_objects) and any(
        str(getattr(getattr(f, 'file', None), 'name', '') or '').lower().endswith((
            '.accdb', '.mdb', '.sqlite', '.db', '.sql',
            '.py', '.cpp', '.cs', '.java', '.pas', '.html', '.css', '.js',
            '.xlsx', '.xls', '.ods', '.csv',
            '.pptx', '.ppt', '.odp',
            '.zip', '.rar', '.7z'
        )) for f in project_file_objects
    )

    qa_mapping_block = None
    questions_omitted = False
    answered_count = 0
    total_questions = 0

    if questions_expected and task_questions:
        qa_mapping_block, questions_omitted, answered_count, total_questions = build_question_answer_mapping(
            task_questions, student_combined_text, is_practical_project=is_file_project
        )

    teacher_full_context = f"{assignment_title} {combined_task_for_qs} {' '.join(task_questions)}".lower()
    has_real_dict_task = any(kw in teacher_full_context for kw in ['словник', 'тлумачення', 'фразеологізм', 'крилатого'])

    scope['_duplicate_facts'] = {key: bool(dup_info.get(key)) for key in ('is_duplicate_teacher', 'is_duplicate_student', 'is_coauthor', 'plagiarism_ignored')}
    from .ai_context import build_assessment_request
    # Keep original visual sources: text focusing alone cannot prove that a
    # visual sample or an implicit dependency is irrelevant to the exercise.
    assessment_args = (submission, selected_preset, active_grs, scope, text_parts)
    assessment_kwargs = dict(
        primary=primary_task_content if 'primary_task_content' in locals() else [],
        reference=teacher_files_content, coverage=material_coverage,
        custom_prompt=custom_prompt or system_prompt_override, ai_settings=settings,
        technical_passports=getattr(submission, '_technical_passports', []) or [])
    # Build both variants once, before the provider loop: the adapters below
    # must choose a representation, never rebuild the context.
    prompt_content, system_instruction = build_assessment_request(*assessment_args, **assessment_kwargs)
    prompt_compact, system_compact = build_assessment_request(
        *assessment_args, **dict(assessment_kwargs, compact=True))
    rubric_tail = ''
    rubric_path = ''
    if selected_preset and selected_preset.document_file:
        rubric_path = ((source_overrides or {}).get('preset') or {}).get(str(selected_preset.pk)) \
            or selected_preset.document_file.path
    if rubric_path and os.path.exists(rubric_path):
        from .ai_context import extract_file_evidence
        rubric_evidence = extract_file_evidence(rubric_path)
        if not selected_preset.is_system and (rubric_evidence['text'] or '').strip() != (selected_preset.extracted_criteria_text or '').strip():
            rubric_tail += "\nПОВНИЙ ДОКУМЕНТ ОБРАНИХ КРИТЕРІЇВ:\n" + (rubric_evidence['text'] or '')
        inline_media.extend(dict(item, source='Документ критеріїв учителя', evidence_role='rubric',
                                 text_available=bool((rubric_evidence['text'] or '').strip()) and not rubric_evidence['limitations'])
                            for item in rubric_evidence['media'])
        rubric_tail += "\n" + "\n".join(rubric_evidence['limitations'])
    prompt_content += rubric_tail
    prompt_compact += rubric_tail

    attempts_configs = settings.get_request_configs()
    pinned = pinned_model or {}

    def _matches_pinned(config):
        return bool(pinned and config.get('provider') == pinned.get('provider')
                    and config.get('model') == pinned.get('model')
                    and (not pinned.get('connection_id')
                         or config.get('connection_id') == pinned.get('connection_id')))

    if pinned:
        # Keep a cohort on one model; fallbacks are allowed but explicitly flagged.
        matched = [cfg for cfg in attempts_configs if _matches_pinned(cfg)]
        if not matched and pinned.get('explicit'):
            from .ai_connections import resolve_explicit_pinned_config
            explicit_cfg = resolve_explicit_pinned_config(settings, pinned)
            if explicit_cfg:
                matched = [explicit_cfg]
        remaining = [cfg for cfg in attempts_configs if not _matches_pinned(cfg)]
        attempts_configs = matched + (remaining if (settings.auto_failover_enabled or not pinned.get('explicit')) else [])

    attempted_errors = []
    deferred_waits = []
    payload_info = {}
    server_adjustments = []
    technical_findings = {}

    def note_adjustment(field, before, after, reason):
        if str(before) != str(after):
            server_adjustments.append({'field': field, 'before': str(before),
                                       'after': str(after), 'reason': reason})

    from .ai_progress import emit_event

    def safe_failure(reason):
        text = str(reason or 'Модель не повернула відповіді.')
        for config in attempts_configs:
            if config.get('api_key'):
                text = text.replace(config['api_key'], '[приховано]')
        from .ai_privacy import diagnostic
        return diagnostic(text)[:800]

    def report_failure(reason, status_code=None):
        reason = safe_failure(reason)
        context = dict(provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
        emit_event('model_error', f'{c_provider}/{c_model}: {reason}', status_code=status_code, **context)
        if cfg_idx + 1 < len(attempts_configs):
            next_config = attempts_configs[cfg_idx + 1]
            emit_event('switching', f'Перемикаюсь на {next_config["provider"]}/{next_config["model"]}.', **context)
        else:
            emit_event('exhausted', 'Наступної моделі у ввімкненій черзі немає.', **context)
        return reason

    from .ai_model_catalog import get_model_capabilities

    requires_vision = bool(inline_media and any(
        (m.get('mime_type') or '').startswith('image/') or (m.get('mime_type') == 'application/pdf')
        for m in inline_media
    ))

    for cfg_idx, cfg in enumerate(attempts_configs):
        from .ai_transport import evaluation_deadline
        # A local model gets its own, longer budget: the hosted 300 s default is
        # too small for GPU prefill on the school's own computer. The connection
        # owns these limits, so hosted providers keep their short timeouts.
        local_deadline = int(cfg.get('local_deadline') or 0) if cfg.get('local') else 0
        if local_deadline:
            wanted = time.monotonic() + max(60, local_deadline)
            current = evaluation_deadline.get()
            if current is None or current < wanted:
                evaluation_deadline.set(wanted)
            emit_event('context_prepared',
                       f'Локальна модель: ліміт перевірки до {max(1, round(local_deadline / 60))} хв. '
                       'Тривалість залежить від відеокарти та кількості сторінок.',
                       provider=cfg['provider'], model=cfg['model'])
        deadline = evaluation_deadline.get()
        if deadline is not None and time.monotonic() >= deadline:
            attempted_errors.append('Вичерпано загальний бюджет часу перевірки; повтори зупинено.')
            break
        c_provider = cfg['provider']
        c_key = cfg['api_key']
        c_model = cfg['model']
        c_url = cfg['custom_url']
        c_is_backup = cfg['is_backup']
        c_conn_id = cfg.get('connection_id') or ''

        # Оптимізація: перевіряємо можливості моделі перед відправкою важкого запиту
        caps = get_model_capabilities(c_model, c_provider)
        model_supports_vision = caps.get('supports_vision', True)
        model_context_tokens = caps.get('context_tokens', 128000)
        max_images_allowed = caps.get('max_images')
        has_other_models = (cfg_idx + 1 < len(attempts_configs))

        from .ai_concurrency import (
            is_model_busy, acquire_model_slot, release_model_slot,
            get_model_cooldown, set_model_cooldown, clear_model_cooldown,
            is_context_limit_error, is_overload_error,
            record_model_context_limit
        )

        provider_media = list(inline_media or [])
        if c_provider == 'custom' and len(provider_media) > 4:
            # Local GPUs with limited context/time budgets rely on already-extracted
            # text for bulky reference slide decks instead of encoding dozens of clipart/slide pages.
            focused_media = [
                item for item in provider_media
                if not (isinstance(item, dict) and item.get('evidence_role') == 'reference' and item.get('text_available'))
            ]
            if focused_media:
                provider_media = focused_media

        provider_prompt, provider_system = prompt_content, system_instruction
        if c_provider in ('gemini', 'groq', 'openrouter', 'custom'):
            provider_prompt, provider_system = prompt_compact, system_compact

        from .ai_payload import estimate_text_tokens
        media_tokens_per_item = 1300 if c_provider == 'custom' else (1500 if clean_model_name(c_model, c_provider) == 'qwen/qwen3.8-27b' else 1000)
        from .ai_payload import media_image_units
        # Gemini and native-PDF OpenRouter receive one PDF object; other
        # providers receive one image per converted page.
        convert_pdf = not (c_provider == 'gemini' or (c_provider == 'openrouter'
                          and clean_model_name(c_model, c_provider) != 'openrouter/free'))
        current_images_count = media_image_units(provider_media, convert_pdf)
        has_other_multimodal = any(
            (get_model_capabilities(c['model'], c['provider']).get('max_images') is None or
             get_model_capabilities(c['model'], c['provider']).get('max_images', 0) >= current_images_count) and
            get_model_capabilities(c['model'], c['provider']).get('supports_vision', True)
            for i, c in enumerate(attempts_configs) if i > cfg_idx
        )
        # No larger multimodal model in the queue: split pages instead of refusing.
        batching_limit = max_images_allowed
        batching_plan = bool(max_images_allowed is not None and current_images_count > max_images_allowed
                             and model_supports_vision and not has_other_multimodal)
        text_est_tokens = estimate_text_tokens(provider_prompt + provider_system)
        est_tokens = text_est_tokens + len(provider_media) * media_tokens_per_item
        if (not batching_plan and c_provider == 'custom' and model_supports_vision
                and current_images_count > 1 and est_tokens > model_context_tokens
                and text_est_tokens + media_tokens_per_item < model_context_tokens):
            image_budget = max(0, int(model_context_tokens * 0.65) - text_est_tokens)
            token_batch_limit = max(1, min(2, image_budget // media_tokens_per_item))
            if token_batch_limit < current_images_count:
                batching_plan = True
                batching_limit = token_batch_limit

        if caps.get('media_policy') == 'text_only' and (
                current_images_count or any((item.get('mime_type') or '').startswith(('audio/', 'video/'))
                                            for item in provider_media)):
            skip_msg = (f'{c_provider}/{c_model}: у цій конфігурації модель призначена лише для текстових '
                        f'робіт (Free ITPM 7 000); візуальні докази передайте моделі з більшим бюджетом.')
            emit_event('model_skipped', skip_msg, provider=c_provider, model=c_model,
                       position=cfg_idx + 1, total=len(attempts_configs))
            attempted_errors.append(f'[{c_provider}/{c_model} пропущено]: політика text_only для медіа')
            continue

        # A model whose context cannot fit the prompt plus a single page cannot
        # be rescued by batching: say so instead of a generic context failure.
        if (current_images_count and model_supports_vision and max_images_allowed is not None
                and estimate_text_tokens(provider_prompt + provider_system) + media_tokens_per_item
                > model_context_tokens):
            skip_msg = (f'{c_provider}/{c_model}: контекст {model_context_tokens} токенів не вміщає '
                        f'навіть одну сторінку разом із текстом; оберіть модель із більшим контекстом.')
            emit_event('model_skipped', skip_msg, provider=c_provider, model=c_model,
                       position=cfg_idx + 1, total=len(attempts_configs))
            attempted_errors.append(f'[{c_provider}/{c_model} пропущено]: контекст замалий для візуальних доказів')
            continue

        # 0. Перевірка зафіксованого ліміту контексту (якщо раніше виникала помилка 413 / перевищення контексту)
        if caps.get('is_context_flagged') and est_tokens > model_context_tokens and not batching_plan:
            if has_other_models:
                skip_msg = f"{c_provider}/{c_model}: зафіксовано ліміт контексту ({model_context_tokens} токенів). Пропускаю для збереження якості."
                emit_event('model_skipped', skip_msg, provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
                attempted_errors.append(f"[{c_provider}/{c_model} пропущено]: зафіксовано ліміт контексту")
                continue

        # Busy/cooling models do not block unrelated providers or hold a worker asleep.
        is_cooldown, cooldown_rem, _ = get_model_cooldown(c_provider, c_model)
        if is_cooldown or is_model_busy(c_provider, c_model, c_conn_id):
            wait_seconds = max(1, cooldown_rem) if is_cooldown else 5
            if pinned and _matches_pinned(cfg):
                from django.conf import settings as django_settings
                from .ai_progress import _job_id
                from .models import AIJob
                job_id = _job_id.get()
                waits = 0
                if job_id:
                    events = AIJob.objects.filter(pk=job_id).values_list('events', flat=True).first() or []
                    waits = sum(1 for event in events if event.get('kind') == 'pinned_wait')
                max_waits = max(1, int(getattr(django_settings, 'AI_PIN_MAX_WAITS', 3)))
                if job_id and waits < max_waits:
                    emit_event('pinned_wait',
                               f'{c_provider}/{c_model}: закріплена модель зайнята; відкладаю, '
                               f'щоб не змішувати моделі (очікування {waits + 1}/{max_waits}).',
                               provider=c_provider, model=c_model, position=cfg_idx + 1,
                               total=len(attempts_configs))
                    return {'status': 'deferred', 'retry_after': max(5, min(120, wait_seconds)),
                            'error': 'Очікує закріплену модель; перевірку відкладено.'}
            deferred_waits.append(max(1, cooldown_rem) if is_cooldown else 2)
            emit_event('model_busy', f'{c_provider}/{c_model}: очікує доступного слота або квоти.', provider=c_provider, model=c_model)
            continue

        # 2.5 Перевірка кількості зображень (наприклад qwen3.8-27b підтримує до 3 зображень, текстові моделі 0)
        # ВАЖЛИВО: якщо ліміт перевищено, запит НЕ відправляємо взагалі — навіть коли
        # іншої моделі в черзі немає. Інакше провайдер повертає 400 "too many images".
        if max_images_allowed is not None and current_images_count > max_images_allowed and not batching_plan:
            if has_other_multimodal:
                skip_msg = f"{c_provider}/{c_model}: робота містить {current_images_count} зображень/PDF-сторінок (ліміт моделі {max_images_allowed}). Перемикаюсь на мультимодальну модель."
                emit_event('model_skipped', skip_msg, provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
                attempted_errors.append(f"[{c_provider}/{c_model} пропущено]: перевищено ліміт зображень ({current_images_count} > {max_images_allowed})")
                continue
            # Немає іншої моделі — блокуємо відправку, щоб не отримати 400 від провайдера.
            block_msg = (f"{c_provider}/{c_model}: робота містить {current_images_count} зображень/PDF-сторінок, "
                         f"а модель приймає щонайбільше {max_images_allowed}. Запит не відправлено; "
                         f"додайте мультимодальну модель у чергу або зменште кількість сторінок.")
            emit_event('model_skipped', block_msg, provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
            attempted_errors.append(f"[{c_provider}/{c_model} заблоковано]: перевищено ліміт зображень ({current_images_count} > {max_images_allowed})")
            continue

        # 3. Якщо у роботі є зображення/PDF, а модель суто текстова — НІКОЛИ не відправляємо зображення.
        # Навіть якщо іншої моделі немає, краще чітко заблокувати, ніж отримати 400 "not a multimodal model".
        if requires_vision and not model_supports_vision:
            has_other_vision = any(
                get_model_capabilities(c['model'], c['provider']).get('supports_vision', True)
                for i, c in enumerate(attempts_configs) if i > cfg_idx
            )
            if has_other_vision:
                skip_msg = f"{c_provider}/{c_model}: модель не підтримує зображення/PDF. Пропускаю для переходу до мультимодальної моделі."
                emit_event('model_skipped', skip_msg, provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
                attempted_errors.append(f"[{c_provider}/{c_model} пропущено]: відсутня підтримка зображень/PDF")
                continue
            block_msg = (f"{c_provider}/{c_model}: модель не підтримує зображення/PDF, а робота містить візуальні матеріали. "
                         f"Запит не відправлено; додайте мультимодальну модель у чергу.")
            emit_event('model_skipped', block_msg, provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
            attempted_errors.append(f"[{c_provider}/{c_model} заблоковано]: відсутня підтримка зображень/PDF")
            continue

        # 4. Якщо розрахунковий обсяг даних перевищує ліміт контексту моделі:
        if est_tokens > model_context_tokens and not batching_plan:
            has_larger_model = any(
                get_model_capabilities(c['model'], c['provider']).get('context_tokens', 128000) > model_context_tokens
                for i, c in enumerate(attempts_configs) if i > cfg_idx
            )
            if has_larger_model:
                skip_msg = f"{c_provider}/{c_model}: обсяг даних (~{est_tokens} токенів) перевищує безпечний контекст моделі ({caps.get('context_display', model_context_tokens)}). Перемикаюсь на модель з більшим контекстом."
                emit_event('model_skipped', skip_msg, provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))
                attempted_errors.append(f"[{c_provider}/{c_model} пропущено]: перевищено ліміт контексту (~{est_tokens} > {model_context_tokens})")
                continue
            else:
                attempted_errors.append(f'[{c_provider}/{c_model}]: повний контекст перевищує місткість моделі; докази не обрізано.')
                continue

        emit_event('model_start', f'Спроба {cfg_idx + 1}/{len(attempts_configs)}: {c_provider}/{c_model}. Очікую відповідь.',
                   provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))

        is_failover_call = (c_is_backup != is_backup_active)
        fallback_happened = is_failover_call or (cfg_idx > 0)
        max_retries = 0 if settings.unified_model_queue else (1 if len(attempts_configs) > 1 else 2)
        # A received 502 from the free router can come from one selected backend.
        # Give the router one new selection; network timeouts are never retried.
        router_retry = c_provider == 'openrouter' and clean_model_name(c_model, c_provider) == 'openrouter/free'
        if router_retry:
            max_retries = 1

        emit_event('context_prepared',
                   f'{c_provider}/{c_model}: підготовлено {len(provider_prompt)} символів контексту '
                   f'і {len(provider_system)} символів правил; текст роботи учня збережено повністю.',
                   provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs))

        from uuid import uuid4
        from django.conf import settings as django_settings
        from .ai_progress import _job_id
        slot_owner = str(_job_id.get() or 'direct') + ':' + uuid4().hex
        slot_acquired = False
        budget_retries = 0
        boosted_output_budget = 0
        output_budget_base = min(
            10000, (2200 if c_provider == 'groq' else 4000) + 300 * len(active_grs)
            + 180 * len(scope.get('assigned_tasks') or []))
        # Two extra iterations are reserved for MAX_TOKENS budget growth; they do
        # not turn network failures into additional retries.
        for attempt in range(max_retries + 1 + 2):
            slot_acquired = acquire_model_slot(c_provider, c_model, holder_id=slot_owner,
                timeout=django_settings.AI_JOB_TIMEOUT + 60, connection_id=c_conn_id)
            if not slot_acquired:
                deferred_waits.append(2)
                break
            try:
                if use_thinking:
                    # Режим глибокого мислення (Thinking mode): даємо розширений бюджет міркувань
                    thinking_budget_val = 4096 if c_provider == 'gemini' else None
                else:
                    # Оптимізація швидкодії: для Flash-моделей вимикаємо тривалий ланцюжок роздумів (thinkingBudget=0),
                    # що скорочує час очікування відповіді з 25-40 секунд до 2-4 секунд!
                    thinking_budget_val = 0 if (c_provider in ('groq', 'openrouter') or ('flash' in c_model.lower() and c_provider == 'gemini')) else None

                output_budget = max(output_budget_base, boosted_output_budget)
                if c_provider == 'custom' and model_context_tokens <= 32768:
                    output_budget = min(output_budget, max(1500, int(model_context_tokens * 0.20)))
                if c_provider == 'openrouter' and clean_model_name(c_model, c_provider) == 'openrouter/free':
                    # Dynamic free routers may select a reasoning model. A 4K
                    # output budget is consumed by reasoning before JSON, which
                    # produced repeat MAX_TOKENS outcomes.
                    output_budget = max(output_budget, 8192)
                batch_meta = None
                batch_failed = []
                if batching_plan:
                    status_code, raw_text, err_msg, raw_data, batch_meta = evaluate_media_in_batches(
                        provider_prompt, provider_system, provider_media,
                        provider=c_provider, api_key=c_key, model_name=c_model, custom_url=c_url,
                        max_images=batching_limit, max_output_tokens=output_budget,
                        timeout=50 if c_provider == 'gemini' else ((local_deadline and int(cfg.get('local_timeout') or 240) or 240) if c_provider == 'custom' else (90 if router_retry else 35)),
                        image_px=(int(cfg.get('local_image_px') or 1024) if local_deadline else None),
                        thinking_budget=thinking_budget_val, connection_id=c_conn_id, seed=42)
                    from .ai_payload import payload_manifest as _payload_manifest
                    payload_info.update(_payload_manifest(
                        provider_prompt, provider_system, provider_media, c_provider, c_model))
                    payload_info['batching'] = {
                        'limit': batch_meta.get('limit'), 'batch_count': batch_meta.get('batch_count'),
                        'synthesis_status': batch_meta.get('synthesis_status')}
                    emit_event('batched', f'{c_provider}/{c_model}: оцінено партіями '
                               f'({batch_meta.get("batch_count")} × до {batch_meta.get("limit")} сторінок).',
                               provider=c_provider, model=c_model)
                else:
                    status_code, raw_text, err_msg, raw_data = call_ai_api(
                        prompt_text=provider_prompt,
                        system_prompt=provider_system,
                        inline_media=provider_media,
                        provider=c_provider,
                        api_key=c_key,
                        model_name=c_model,
                        custom_url=c_url,
                        temperature=0.0,
                        max_output_tokens=output_budget,
                        timeout=50 if c_provider == 'gemini' else ((local_deadline and int(cfg.get('local_timeout') or 240) or 240) if c_provider == 'custom' else (90 if router_retry else 35)),
                        image_px=(int(cfg.get('local_image_px') or 1024) if local_deadline else None),
                        json_mode=True,
                        thinking_budget=thinking_budget_val,
                        connection_id=c_conn_id,
                        seed=42,
                        manifest=payload_info
                    )

                if (not router_retry and status_code == 200 and not raw_text
                        and 'MAX_TOKENS' in str(err_msg or '')
                        and budget_retries < 2 and output_budget < 16000):
                    budget_retries += 1
                    previous_budget = output_budget
                    boosted_output_budget = min(16000, int(output_budget * 1.6) + 500)
                    emit_event('retry', f'{c_provider}/{c_model}: відповідь обірвано лімітом; '
                                        f'бюджет {previous_budget} → {boosted_output_budget} токенів.',
                               provider=c_provider, model=c_model, position=cfg_idx + 1,
                               total=len(attempts_configs), status_code=status_code)
                    continue

                if isinstance(raw_data, dict) and raw_data.get('_schoolnet_deferred'):
                    deferred_waits.append(int(raw_data['_schoolnet_deferred']))
                    break
                if isinstance(raw_data, dict) and raw_data.get('_schoolnet_privacy_blocked'):
                    submission.ai_status = 'failed'
                    submission.ai_error_reason = err_msg
                    submission.save(update_fields=['ai_status', 'ai_error_reason'])
                    return {'status': 'failed', 'error': err_msg, 'privacy_blocked': True}
                retryable = (status_code in (502, 503) if router_retry
                             else status_code in (429, 500, 502, 503, 504))
                # Cold starts can return 200 with no content. Do not repeat an
                # exhausted reasoning budget, moderation block or network timeout.
                if router_retry and status_code == 200 and not raw_text and (err_msg or '').startswith('Порожня'):
                    retryable = True
                if retryable and attempt < max_retries:
                    retry_reason = 'Порожня відповідь' if status_code == 200 else f'HTTP {status_code}'
                    # Експоненційна затримка з джитером для 429/503/5xx, щоб не
                    # бити по перевантаженому провайдеру одночасно з іншими воркерами.
                    # Якщо провайдер надіслав Retry-After — поважаємо його (у межах бюджету).
                    base_delay = min(30.0, 1.5 * (2 ** attempt))
                    jitter = random.uniform(0, base_delay * 0.3)
                    delay = base_delay + jitter
                    retry_after_hint = None
                    if isinstance(raw_data, dict):
                        retry_after_hint = raw_data.get('_schoolnet_retry_after')
                    if retry_after_hint:
                        try:
                            delay = max(delay, min(60.0, float(retry_after_hint)))
                        except (TypeError, ValueError):
                            pass
                    emit_event('retry', f'{c_provider}/{c_model}: {retry_reason}. Повторюю спробу через {delay:.1f} с.',
                               provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs), status_code=status_code)
                    time.sleep(delay)
                    continue

                if (c_provider == 'custom' and not batching_plan and len(provider_media) > 1
                        and is_context_limit_error(status_code, str(err_msg or ''))):
                    from .ai_concurrency import parse_context_limit_tokens
                    parsed_ctx, parsed_prompt_toks = parse_context_limit_tokens(str(err_msg or ''))
                    actual_ctx = parsed_ctx or model_context_tokens
                    actual_prompt_toks = parsed_prompt_toks or est_tokens
                    tokens_per_img = max(1200, (actual_prompt_toks - text_est_tokens) // max(1, len(provider_media)))
                    recovery_limit = max(1, min(2, int(max(0, actual_ctx * 0.60 - text_est_tokens) // tokens_per_img)))
                    recovery_out_budget = min(output_budget, max(1500, int(actual_ctx * 0.20)))
                    record_model_context_limit(c_provider, c_model, error_message=str(err_msg or ''), est_tokens=actual_ctx)
                    emit_event('retry', f'{c_provider}/{c_model}: контекст {actual_ctx} токенів; перемикаю на пакетну перевірку (по {recovery_limit} стор.).',
                               provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs), status_code=status_code)
                    from .ai_payload import payload_manifest as _payload_manifest
                    status_code, raw_text, err_msg, raw_data, batch_meta = evaluate_media_in_batches(
                        provider_prompt, provider_system, provider_media,
                        provider=c_provider, api_key=c_key, model_name=c_model, custom_url=c_url,
                        max_images=recovery_limit, max_output_tokens=recovery_out_budget,
                        timeout=(int(cfg.get('local_timeout') or 240) if local_deadline else 240),
                        image_px=(int(cfg.get('local_image_px') or 1024) if local_deadline else None),
                        thinking_budget=thinking_budget_val, connection_id=c_conn_id, seed=42)
                    payload_info.update(_payload_manifest(
                        provider_prompt, provider_system, provider_media, c_provider, c_model))
                    payload_info['batching'] = {
                        'limit': batch_meta.get('limit'), 'batch_count': batch_meta.get('batch_count'),
                        'synthesis_status': batch_meta.get('synthesis_status')}
                    emit_event('batched', f'{c_provider}/{c_model}: оцінено партіями '
                               f'({batch_meta.get("batch_count")} × до {batch_meta.get("limit")} сторінок).',
                               provider=c_provider, model=c_model)

                if status_code != 200 or not raw_text:
                    if status_code == 429:
                        fail_reason = f"Перевищено ліміт запитів для {c_model} (429 Rate Limit)."
                    elif status_code == 401:
                        fail_reason = f"Автентифікацію відхилено для {c_provider.title()} ({c_model}) (401): {api_error_message({}, err_msg, c_key)}"
                    elif status_code == 403:
                        fail_reason = f"Доступ заборонено для {c_provider.title()} ({c_model}) (403): {api_error_message({}, err_msg, c_key)}"
                    elif status_code == 503:
                        fail_reason = f"503 High Demand ({err_msg or 'Перевантаження моделі'})"
                    elif status_code == 413:
                        fail_reason = ('413: запит завеликий для постачальника; це обмеження розміру, а не квоти. '
                                       'Потрібна модель з більшим лімітом або менший обсяг матеріалів. ' + (err_msg or ''))
                    elif status_code == 200:
                        fail_reason = err_msg or 'Модель повернула порожню відповідь; оцінку не збережено.'
                    else:
                        fail_reason = f"HTTP {status_code}: {err_msg}" if (status_code and err_msg) else (err_msg or f"Помилка HTTP {status_code}")

                    # Фіксуємо паузу при перевантаженні (429, 503 тощо)
                    if is_overload_error(status_code, fail_reason) or status_code in (429, 503):
                        cooldown_secs = 60 if status_code == 503 else 45
                        if status_code == 429:
                            cooldown_secs = max(1, min(86400, int((raw_data or {}).get('_schoolnet_retry_after') or 45)))
                            deferred_waits.append(cooldown_secs)
                        set_model_cooldown(c_provider, c_model, duration_seconds=cooldown_secs, reason=fail_reason)

                    # Фіксуємо та позначаємо помилку обсягу/контексту (413 тощо)
                    if is_context_limit_error(status_code, fail_reason) or status_code == 413:
                        record_model_context_limit(c_provider, c_model, error_message=fail_reason, est_tokens=est_tokens)
                        emit_event('model_limit_flagged', f"{c_provider}/{c_model}: зафіксовано ліміт контексту/обсягу (HTTP {status_code}). Модель позначено в системі.", provider=c_provider, model=c_model)

                    fail_reason = report_failure(fail_reason, status_code)
                    attempted_errors.append(f"[{c_provider}/{c_model}]: {fail_reason}")
                    log_ai_error(
                        teacher=teacher,
                        submission=submission,
                        assignment=submission.assignment,
                        action='evaluation',
                        provider=c_provider,
                        model_name=c_model,
                        connection_id=c_conn_id,
                        status_code=status_code,
                        error_type=f"HTTP {status_code}" if status_code else "API Error",
                        error_message=fail_reason,
                        prompt_preview=prompt_content[:1500],
                        raw_response=str(raw_text or err_msg or '')[:2000],
                        failover_triggered=(fallback_happened or (len(attempts_configs) > 1 and cfg_idx < len(attempts_configs) - 1))
                    )
                    break  # Переходимо до наступної моделі / резервного API

                raw_text = str(raw_text or '').strip()
                result_json = extract_json_from_text(raw_text, allow_partial=False)
                if not isinstance(result_json, dict):
                    result_json = None

                unusable_format = (not result_json or
                                   ('suggested_grade' not in result_json and not result_json.get('assessment_blocked')))
                json_retry_allowed = (router_retry or attempt < 1)
                if unusable_format and attempt < max_retries and json_retry_allowed:
                    reason = ('Модель повернула непридатний формат замість оцінювання. Повторюю вибір маршруту один раз.'
                              if router_retry else
                              f'Модель повернула непридатний формат або пошкоджений JSON. Повторюю спробу ({attempt + 1}/{max(max_retries, 1)}) з експоненціальною паузою...')
                    log_ai_error(teacher=teacher, submission=submission, action='evaluation',
                                 provider=c_provider, model_name=c_model, connection_id=c_conn_id, status_code=200,
                                 error_type='Unexpected Assessment Format' if router_retry else ('JSON Parsing Error' if not result_json else 'Unexpected Assessment Format'),
                                 error_message=reason,
                                 raw_response=raw_text[:2000], failover_triggered=True)
                    emit_event('retry', f'{c_provider}/{c_model}: {reason}',
                               provider=c_provider, model=c_model, position=cfg_idx + 1,
                               total=len(attempts_configs), status_code=200)
                    time.sleep(2.0 * (attempt + 1))
                    continue

                model_name = f"{c_model} ({c_provider.title()})" if c_provider != 'gemini' else c_model

                if is_failover_call or (cfg_idx > 0):
                    try:
                        settings.last_failover_at = timezone.now()
                        target_prefix = "резервний " if is_failover_call else ""
                        settings.last_failover_reason = f"Автоматичне перемикання на {target_prefix}{c_provider.title()} ({c_model}). Попередня помилка: {'; '.join(attempted_errors[-2:])}"
                        settings.save(update_fields=['last_failover_at', 'last_failover_reason'])
                    except Exception:
                        pass

                if not result_json:
                    log_ai_error(
                        teacher=teacher,
                        submission=submission,
                        assignment=submission.assignment,
                        action='evaluation',
                        provider=c_provider,
                        model_name=c_model,
                        status_code=status_code,
                        error_type='JSON Parsing Error',
                        error_message='ШІ повернув некоректну або неповно структуровану відповідь (не вдалося розпарсити JSON)',
                        prompt_preview=prompt_content[:1500],
                        raw_response=str(raw_text or '')[:2000],
                        failover_triggered=fallback_happened
                    )

                if result_json:
                    if batch_meta:
                        result_json['batched_evaluation'] = batch_meta
                        batch_failed = [batch for batch in (batch_meta.get('batches') or [])
                                        if isinstance(batch, dict) and batch.get('error')]
                        if batch_failed:
                            # P1-8: a failed batch means some pages were never
                            # reviewed. The error must be visible to the teacher
                            # and block the final numeric grade, not stay hidden
                            # in raw_json.
                            sub_evidence = result_json.get('submission_evidence')
                            if not isinstance(sub_evidence, dict):
                                sub_evidence = {}
                                result_json['submission_evidence'] = sub_evidence
                            inaccessible = sub_evidence.setdefault('inaccessible_materials', [])
                            if not isinstance(inaccessible, list):
                                inaccessible = sub_evidence['inaccessible_materials'] = []
                            for batch in batch_failed:
                                inaccessible.append({
                                    'type': 'part',
                                    'target': f"партія {batch.get('index')}",
                                    'reason': ('Частину сторінок роботи не переглянуто: '
                                               f"партія {batch.get('index')} — {batch.get('error')}. "
                                               'Потрібна ручна перевірка; бал не може бути остаточним.'),
                                })
                    proposed_grade = result_json.get('suggested_grade')
                    model_blocked = result_json.get('assessment_blocked') is True
                    has_evidence_rows = bool(result_json.get('criteria_results')
                                             or result_json.get('gr_results'))
                    if (proposed_grade is None or not str(proposed_grade).strip()
                            or (model_blocked and not has_evidence_rows)):
                        # A model may withhold the grade because one item was
                        # unverifiable. If most GR have verified marks, use their
                        # average instead of failing the whole assessment. A bare
                        # "blocked + grade" without any evidence is not usable.
                        from .ai_context import partial_grade_from_gr_results
                        partial_grade = partial_grade_from_gr_results(
                            result_json.get('gr_results'), active_grs)
                        if partial_grade is not None:
                            result_json['_partial_from_gr'] = True
                            suggested_grade = str(partial_grade)
                        else:
                            reason = report_failure('Модель не змогла оцінити роботу або не повернула бал. Оцінку не збережено.')
                            attempted_errors.append(f'[{c_provider}/{c_model}]: {reason}')
                            break
                    else:
                        suggested_grade = normalize_model_grade(proposed_grade)
                    if suggested_grade != 'Доопрацювати':
                        try:
                            numeric_grade = float(suggested_grade.replace(',', '.'))
                            if not math.isfinite(numeric_grade) or not 1 <= numeric_grade <= 12:
                                raise ValueError('grade out of scale')
                            suggested_grade = str(math.ceil(numeric_grade))
                        except (TypeError, ValueError):
                            reason = report_failure('Некоректний бал у відповіді; оцінку не збережено.')
                            attempted_errors.append(f"[{c_provider}/{c_model}] {reason}")
                            break

                    level = str(result_json.get('level', '')).strip()
                    format_warning = str(result_json.get('format_warning') or '').strip()
                    if format_warning.lower() in ['none', 'null', 'false', 'ok', 'none.', 'null.']:
                        format_warning = ''

                    feedback_comment = str(result_json.get('feedback_comment', '')).strip()
                    summary = str(result_json.get('summary', '')).strip()
                    strengths = result_json.get('strengths', [])
                    weaknesses = result_json.get('weaknesses', [])
                    raw_gr_results = result_json.get('gr_results', [])

                    if not isinstance(weaknesses, list):
                        weaknesses = [str(weaknesses)] if weaknesses else []
                    if not isinstance(strengths, list):
                        strengths = [str(strengths)] if strengths else []

                    # ── СИНХРОНІЗАЦІЯ РЕЗУЛЬТАТІВ ШІ ЗІ SCOPE OF WORK (TASK RESOLUTION) ──
                    expected_scope_count = scope.get('assigned_task_count', 1)

                    # Завжди фіксуємо tasks_total_count на підставі SCOPE від вчителя!
                    result_json['tasks_total_count'] = expected_scope_count

                    # Нормалізуємо та гарантуємо наявність об'єкта task_resolution
                    task_res = result_json.get('task_resolution')
                    if not isinstance(task_res, dict):
                        task_res = {}
                    task_res.setdefault('scope_source', scope.get('scope_source', 'teacher_description'))
                    task_res['assigned_task_count'] = expected_scope_count
                    task_res.setdefault('assigned_tasks', scope.get('assigned_tasks', []))
                    task_res.setdefault('ignored_found_tasks', scope.get('ignored_found_tasks', []))
                    result_json['task_resolution'] = task_res

                    if is_single_complex_task:
                        result_json['tasks_total_count'] = 1
                        single_evals = result_json.get('tasks_evaluated') or []
                        result_json['tasks_completed_count'] = (1 if any(isinstance(task, dict) and task.get('status') == 'completed' for task in single_evals) else 0) if single_evals else min(1, max(0, int(result_json.get('tasks_completed_count') or 0)))
                        raw_evals = result_json.get('tasks_evaluated') or []
                        if isinstance(raw_evals, list) and (len(raw_evals) > 1 or not raw_evals):
                            main_task_title = assigned_tasks_list[0]['description'] if assigned_tasks_list else (assignment_title or "Комплексне завдання")
                            result_json['tasks_evaluated'] = [{
                                'task_num': 1,
                                'task_title': main_task_title,
                                'status': 'completed' if suggested_grade != 'Доопрацювати' else 'missing',
                                'comment': summary or 'Оцінено якість виконання проєкту/завдання'
                            }]
                        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
                            summary, weaknesses, feedback_comment, is_single_task=True
                        )
                    elif teacher_specific_task_nums:
                        result_json['tasks_total_count'] = len(teacher_specific_task_nums)
                        raw_evals = result_json.get('tasks_evaluated') or []
                        if isinstance(raw_evals, list):
                            filtered_evals = [
                                t for t in raw_evals
                                if isinstance(t, dict) and (t.get('task_num') in teacher_specific_task_nums or len(teacher_specific_task_nums) == 1)
                            ]
                            if filtered_evals:
                                result_json['tasks_evaluated'] = filtered_evals
                        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
                            summary, weaknesses, feedback_comment, allowed_task_nums=set(teacher_specific_task_nums)
                        )
                    else:
                        allowed_nums = set(range(1, expected_scope_count + 1))
                        summary, weaknesses, feedback_comment = sanitize_unassigned_task_mentions(
                            summary, weaknesses, feedback_comment, allowed_task_nums=allowed_nums
                        )

                    # Evidence-aware completion check: the model may describe
                    # a RANK/COUNTIF formula that is not in the student's file.
                    from .ai_context import (clear_false_format_warning,
                                             downgrade_unsupported_task_claims)
                    result_json = downgrade_unsupported_task_claims(result_json, student_combined_text)
                    result_json = clear_false_format_warning(result_json, submission)
                    format_warning = str(result_json.get('format_warning') or '').strip()
                    if format_warning.lower() in ['none', 'null', 'false', 'ok', 'none.', 'null.']:
                        format_warning = ''

                    # Нормалізуємо evaluation_plan
                    eval_plan = result_json.get('evaluation_plan')
                    if not isinstance(eval_plan, dict) or not eval_plan.get('criteria'):
                        eval_plan = scope.get('evaluation_plan', {})
                    scope_plan = scope.get('evaluation_plan', {})
                    if isinstance(scope_plan, dict):
                        for k in ['task_type', 'task_interpretation', 'deliverable', 'evaluation_method', 'questions_expected']:
                            if k in scope_plan and (k not in eval_plan or not eval_plan.get(k)):
                                eval_plan[k] = scope_plan[k]
                    result_json['evaluation_plan'] = eval_plan
                    result_json.setdefault('task_interpretation', task_interpretation)
                    result_json.setdefault('task_type', task_type)
                    result_json.setdefault('deliverable', deliverable)
                    result_json.setdefault('questions_expected', questions_expected)
                    result_json.setdefault('final_task_understanding', scope.get('final_task_understanding', {}))
                    result_json.setdefault('teacher_intent', scope.get('teacher_intent', {}))
                    result_json.setdefault('task_understanding_confidence', scope.get('task_understanding_confidence', 1.0))
                    result_json.setdefault('ambiguities', scope.get('ambiguities', []))

                    # Нормалізуємо submission_evidence
                    sub_evidence = result_json.get('submission_evidence')
                    if not isinstance(sub_evidence, dict):
                        sub_evidence = {}
                    inaccessible_list = getattr(submission, '_inaccessible_materials', [])
                    if inaccessible_list:
                        sub_evidence['inaccessible_materials'] = inaccessible_list
                    sub_evidence.setdefault('has_link', bool(submission.link))
                    sub_evidence.setdefault('has_comment', bool(submission.comment_student and submission.comment_student.strip()))
                    submitted_files_list = []
                    if hasattr(submission, 'files') and submission.files.exists():
                        submitted_files_list = [getattr(sf, 'original_name', '') or os.path.basename(sf.file.name) for sf in submission.files.all() if sf.file]
                    elif submission.file:
                        submitted_files_list = [getattr(submission, 'original_name', '') or os.path.basename(submission.file.name)]
                    sub_evidence.setdefault('submitted_files', submitted_files_list)
                    result_json['submission_evidence'] = sub_evidence

                    # Нормалізуємо criteria_results
                    plan_criteria = eval_plan.get('criteria') or []
                    raw_crit_results = result_json.get('criteria_results')
                    synced_crit_results = []
                    matched_raw_indices = set()

                    for cr in plan_criteria:
                        c_name = cr['name'] if isinstance(cr, dict) else str(cr)
                        found_idx = best_criteria_match(c_name, raw_crit_results, matched_raw_indices)
                        if found_idx is not None:
                            found_res = dict(raw_crit_results[found_idx])
                            matched_raw_indices.add(found_idx)
                        else:
                            found_res = {
                                'criterion': c_name, 'status': 'unverifiable',
                                'evidence': 'ШІ не навів доказів перевірки цього критерію.',
                                'recommendation': 'Потрібно зіставити результат роботи з цим критерієм.'
                            }
                        synced_crit_results.append(found_res)

                    # Додаємо критерії з відповіді моделі, які не були згадані в плані
                    if isinstance(raw_crit_results, list):
                        for idx, r in enumerate(raw_crit_results):
                            if idx not in matched_raw_indices and isinstance(r, dict) and r.get('criterion'):
                                synced_crit_results.append(dict(r))

                    # Спеціальна перевірка для висновку з урахуванням коментаря учня та збагачення критеріїв
                    normalized_crit_results = []
                    has_teacher_conclusion_req = any(
                        'висновок' in str(r).lower() or 'підсумок' in str(r).lower()
                        for r in (task_interpretation.get('teacher_requirements') or [])
                    )

                    for found_res in synced_crit_results:
                        c_name = str(found_res.get('criterion') or found_res.get('title') or '').strip()
                        if not c_name:
                            continue

                        # Обробка висновку за наявності в коментарі
                        if any(kw in c_name.lower() for kw in ['висновок', 'підсумок']):
                            if comment_nuance.get('has_substance') and comment_nuance.get('substance_type') == 'conclusion':
                                if comment_nuance.get('format_strictly_requires_file'):
                                    found_res['status'] = 'partial'
                                    found_res['evidence'] = 'Зміст висновку наведено учнем у коментарі до здачі, проте він відсутній на слайді презентації'
                                    found_res['evidence_source'] = 'student_comment'
                                    found_res['recommendation'] = 'Перенесіть сформульований висновок на окремий слайд презентації'
                                else:
                                    found_res['status'] = 'completed'
                                    found_res['evidence'] = 'Змістовний висновок наведено у коментарі до здачі'
                                    found_res['evidence_source'] = 'student_comment'
                                    found_res['recommendation'] = ''
                            elif not has_teacher_conclusion_req and str(found_res.get('status')).lower() in ['missing', 'partial']:
                                # Вчитель не вимагав висновку, ШІ не має права ставити missing
                                continue

                        # Якщо вчитель не вимагав запитань (questions_expected == False), виключаємо вимоги до відповідей на питання
                        if not questions_expected and any(kw in c_name.lower() for kw in ['відповіді на запитання', 'відповіді на питання', 'контрольні запитання']) and str(found_res.get('status')).lower() in ['missing', 'partial']:
                            continue

                        # Нормалізація джерела критерію: teacher_description | custom_criteria | teacher_file | general
                        raw_src = str(found_res.get('criterion_source') or found_res.get('source') or '').lower()
                        if 'custom' in raw_src or c_name in (scope.get('custom_criteria_rules') or []):
                            crit_source = 'custom_criteria'
                        elif 'file' in raw_src or 'material' in raw_src or any(c_name.lower() in str(fc).lower() for fc in (scope.get('file_criteria_rules') or [])):
                            crit_source = 'teacher_file'
                        elif 'desc' in raw_src or 'instruct' in raw_src or (assignment_desc and any(w in assignment_desc.lower() for w in c_name.lower().split() if len(w) > 4)):
                            crit_source = 'teacher_description'
                        else:
                            crit_source = 'general'

                        # Перевірка обов'язковості (mandatory)
                        is_generic = any(kw in c_name.lower() for kw in [
                            'читабельний шрифт', 'охайне оформлення', 'єдиний стиль', 'лаконічний текст'
                        ])
                        is_mandatory = False if is_generic else bool(found_res.get('mandatory', True))

                        # Нормалізація джерела доказу: student_file | student_comment | link | unverified
                        raw_ev_src = str(found_res.get('evidence_source') or '').lower()
                        ev_text = str(found_res.get('evidence') or '').strip()
                        if 'comment' in raw_ev_src or 'коментар' in ev_text.lower():
                            ev_source = 'student_comment'
                        elif 'file' in raw_ev_src or submitted_files_list:
                            ev_source = 'student_file'
                        elif 'link' in raw_ev_src or getattr(submission, 'link', None):
                            ev_source = 'link'
                        else:
                            ev_source = 'unverified'

                        # Якщо учень зробив непідтверджену заяву без матеріалів
                        if comment_nuance.get('is_unsubstantiated_declaration') and not submitted_files_list and not getattr(submission, 'link', None):
                            st_val = 'unverifiable'
                            ev_text = 'Заява учня у коментарі не підтверджена фактичними матеріалами'
                            ev_source = 'unverified'
                        else:
                            raw_st = str(found_res.get('status', 'unverifiable')).lower()
                            if raw_st in ['completed', 'done', 'так', 'виконано']:
                                st_val = 'completed'
                            elif raw_st in ['partial', 'частково']:
                                st_val = 'partial'
                            elif raw_st in ['unverified', 'unverifiable', 'не підтверджено', 'непідтверджено']:
                                st_val = 'unverifiable'
                            elif raw_st in ['not_completed', 'not completed', 'не виконано', 'пропущено', 'missing']:
                                st_val = 'missing'
                            else:
                                st_val = 'missing'

                        rec_text = str(found_res.get('recommendation') or '').strip()
                        if st_val == 'completed' and not ev_text:
                            # A completed criterion without a concrete quote or
                            # screenshot description is not verifiable evidence.
                            # Do not block the whole work: count it as partial and
                            # make the missing evidence visible to the teacher.
                            st_val = 'partial'
                            ev_text = 'Модель не навела конкретного доказу виконання.'
                            rec_text = rec_text or f"Навести конкретний фрагмент/цитату для: {c_name}"
                        if not rec_text and st_val in ['missing', 'partial']:
                            rec_text = f"Виконати вимогу: {c_name}"

                        normalized_crit_results.append({
                            'criterion': c_name,
                            'criterion_source': crit_source,
                            'mandatory': is_mandatory,
                            'evidence_source': ev_source,
                            'evidence': ev_text or ('Підтверджено у зданій роботі' if st_val == 'completed' else 'Не виявлено доказів виконання'),
                            'status': st_val,
                            'recommendation': rec_text
                        })

                    synced_crit_results = normalized_crit_results

                    # Якщо в плані оцінювання не було критеріїв, але вони з'явилися після перевірки
                    if not eval_plan.get('criteria') and synced_crit_results:
                        eval_plan['criteria'] = [
                            {
                                'name': sc.get('criterion', ''),
                                'source': sc.get('criterion_source', 'submission_evaluation'),
                                'weight': None,
                                'evaluation_method': 'individual_check',
                                'mandatory': sc.get('mandatory', True)
                            }
                            for sc in synced_crit_results if sc.get('mandatory', True)
                        ]

                    result_json['criteria_results'] = synced_crit_results

                    # Нормалізуємо revision_advice, improvement_steps, resubmission_recommendations
                    rev_advice = result_json.get('revision_advice')
                    if not isinstance(rev_advice, list) or not rev_advice:
                        rev_advice = []
                        for cr in synced_crit_results:
                            if cr.get('status') in ['missing', 'partial'] and cr.get('recommendation'):
                                if cr['recommendation'] not in rev_advice:
                                    rev_advice.append(cr['recommendation'])
                        if not rev_advice and weaknesses:
                            for w in weaknesses:
                                w_clean = str(w).strip()
                                if w_clean and not any(w_clean.lower() in ra.lower() for ra in rev_advice):
                                    rev_advice.append(f"Виправити: {w_clean}")
                    result_json['revision_advice'] = rev_advice
                    result_json['improvement_steps'] = rev_advice
                    result_json['resubmission_recommendations'] = rev_advice

                    # Telemetry contains counts only, never student work or comments.
                    logger.debug('Assessment coverage: criteria=%d, files=%d',
                        len(synced_crit_results), len(submitted_files_list))

                    # Санація коментаря учня та вимог формату у тексті зворотного зв'язку
                    if comment_nuance.get('has_substance') and comment_nuance.get('substance_type') == 'conclusion':
                        if comment_nuance.get('format_strictly_requires_file'):
                            no_concl_pat = re.compile(r'(?:висновок\s+(?:відсутній|не\s+надано|немає|не\s+сформульовано)|відсутні\s+висновки|не\s+містить\s+висновк\w*)', re.IGNORECASE)
                            weaknesses = [w for w in weaknesses if not no_concl_pat.search(str(w))]
                            format_concl_msg = "Висновок наведено в коментарі, але за вимогою оформлення його слід розмістити безпосередньо на окремому слайді презентації."
                            if not any('слайд' in str(w).lower() and 'висновок' in str(w).lower() for w in weaknesses):
                                weaknesses.append(format_concl_msg)
                            summary = no_concl_pat.sub('висновок наведено в коментарі (потрібно перенести на слайд)', summary)
                            feedback_comment = no_concl_pat.sub('висновок наведено в коментарі, проте за правилами оформлення перенесіть його на слайд', feedback_comment)
                        else:
                            no_concl_pat = re.compile(r'(?:висновок\s+(?:відсутній|не\s+надано|немає|не\s+сформульовано)|відсутні\s+висновки|не\s+містить\s+висновк\w*)', re.IGNORECASE)
                            weaknesses = [w for w in weaknesses if not no_concl_pat.search(str(w))]
                            summary = no_concl_pat.sub('', summary).strip(' ,;')
                            feedback_comment = no_concl_pat.sub('', feedback_comment).strip(' ,;')
                            concl_strength = "Сформульовано змістовний висновок до роботи (у коментарі до здачі)."
                            if not any('висновок' in str(s).lower() for s in strengths):
                                strengths.append(concl_strength)
                    elif not has_teacher_conclusion_req:
                        # Вчитель взагалі не вимагав висновку: очищуємо претензії щодо висновку
                        no_concl_pat = re.compile(
                            r'(?:(?:відсутній|не\s+надано|немає|не\s+сформульовано|відсутні|не\s+містить)\s+висновк\w*|'
                            r'висновок\s+(?:відсутній|не\s+надано|немає|не\s+сформульовано)|'
                            r'додати\s+висновок|варто\s+зробити\s+висновок)',
                            re.IGNORECASE
                        )
                        weaknesses = [w for w in weaknesses if not no_concl_pat.search(str(w))]
                        summary = no_concl_pat.sub('', summary).strip(' ,;')
                        feedback_comment = no_concl_pat.sub('', feedback_comment).strip(' ,;')

                    if not questions_expected:
                        # Вчитель не вимагав моделі «питання-відповідь»: очищуємо претензії щодо питань
                        no_qa_pat = re.compile(
                            r'(?:(?:відсутні|не\s+надано|немає)\s+відповід\w*\s+на\s+(?:питан\w*|запитан\w*)|'
                            r'не\s+відповів\s+на\s+(?:питан\w*|запитан\w*)|'
                            r'(?:питан\w*|запитан\w*)\s+(?:залишились|залишилися)\s+без\s+відповіді|'
                            r'не\s+виконано\s+\d+\s+контрольн\w*\s+питан\w*|'
                            r'не\s+виконано\s+\d+\s+питан\w*|'
                            r'дотримуватися\s+формату\s+питання-відповідь)',
                            re.IGNORECASE
                        )
                        weaknesses = [w for w in weaknesses if not no_qa_pat.search(str(w))]
                        summary = no_qa_pat.sub('', summary).strip(' ,;')
                        feedback_comment = no_qa_pat.sub('', feedback_comment).strip(' ,;')

                    # Санація при технічній недоступності матеріалу (Section 8)
                    if inaccessible_list and not submitted_files_list:
                        code_err_pat = re.compile(r'(?:помилк\w*\s+в\s+код\w*|код\s+не\s+працює|неправильн\w*\s+програм\w*|не\s+виконано\s+жодного|учень\s+не\s+виконав|синтаксичн\w*\s+помилк\w*)', re.IGNORECASE)
                        had_code_complaint = any(code_err_pat.search(str(w)) for w in weaknesses)
                        if had_code_complaint or str(suggested_grade).strip() in ['Доопрацювати', '1', '2', '3']:
                            weaknesses = [w for w in weaknesses if not code_err_pat.search(str(w))]
                            for im in inaccessible_list:
                                tech_msg = f"Технічна недоступність матеріалу: {im.get('reason', im.get('target'))}. Роботу не перевірено через помилку доступу."
                                if not any('технічн' in str(w).lower() or 'недоступн' in str(w).lower() for w in weaknesses):
                                    weaknesses.insert(0, tech_msg)
                            suggested_grade = 'Доопрацювати'
                            level = 'Початковий (1-3)'

                    # Обробка та валідація результатів за групами результатів (ГР НУШ)
                    clean_gr_results = []
                    numeric_gr_grades = []
                    if not is_traditional and active_grs:
                        from .ai_context import complete_result_groups
                        raw_gr_results = complete_result_groups(raw_gr_results if isinstance(raw_gr_results, list) else [], active_grs)
                    if not is_traditional and isinstance(raw_gr_results, list):
                        for idx, item in enumerate(raw_gr_results, 1):
                            if isinstance(item, dict):
                                code = str(item.get('code', '')).strip() or f"ГР {idx}"
                                name = str(item.get('name', '')).strip() or f"Група результатів {idx}"
                                grade = str(item.get('grade', '')).strip().replace(',', '.')
                                gr_level = str(item.get('level', '')).strip()
                                comment = str(item.get('comment', '')).strip()

                                # Якщо вчитель обрав конкретні ГР, фільтруємо зайві
                                if selected_gr_codes:
                                    selected_set = {str(c).strip().lower() for c in selected_gr_codes if str(c).strip()}
                                    code_lower = code.lower()
                                    name_lower = name.lower()
                                    if re.sub(r'\s+', '', code_lower) not in {re.sub(r'\s+', '', value) for value in selected_set}:
                                        continue

                                # Переконуємось, що бал ГР є цілим числом
                                try:
                                    g_num = float(grade)
                                    g_int = int(min(12, max(1, math.ceil(g_num))))
                                    grade = str(g_int)
                                    gr_level = normalized_level(gr_level, grade)
                                    numeric_gr_grades.append(float(g_int))
                                except (ValueError, TypeError):
                                    pass

                                clean_gr_results.append({
                                    'code': code,
                                    'name': name,
                                    'grade': grade,
                                    'level': gr_level,
                                    'status': item.get('status', 'assessed'),
                                    'comment': comment
                                })

                    # Обчислюємо середній бал за оціненими групами результатів (заокруглення на перевагу учню, тільки ціле число).
                    # Це лише проміжне значення: фінальний бал визначається ОДИН раз нижче,
                    # після всіх перевірок (відхилення, unverifiable, ГР), щоб уникнути множинних перезаписів.
                    avg_gr_grade = None
                    if not is_traditional and numeric_gr_grades:
                        avg_val = sum(numeric_gr_grades) / len(numeric_gr_grades)
                        avg_gr_grade = int(min(12, max(1, math.ceil(avg_val))))

                    # ── ПЕРЕВІРКА НА НЕВІДПОВІДНІСТЬ ТЕМІ, КЛАСУ ТА ЗДАЧУ БЛАНКУ ВЧИТЕЛЯ ──
                    post_is_invalid, post_reason, post_code = detect_invalid_or_teacher_template_submission(submission, text_parts)

                    fw_lower = (format_warning or '').lower()
                    sum_lower = (summary or '').lower()
                    fb_lower = (feedback_comment or '').lower()
                    weaknesses_lower = " ".join(str(w) for w in weaknesses).lower() if weaknesses else ""
                    all_ai_text = f"{fw_lower} {sum_lower} {fb_lower} {weaknesses_lower}"

                    ai_detected_class_mismatch = any(k in all_ai_text for k in [
                        'інший клас', 'іншого класу', 'не для цього класу', 'матеріал для іншого класу',
                        'завдання для 8 класу', 'завдання для 9 класу', 'завдання для 10 класу', 'завдання для 11 класу'
                    ])
                    ai_detected_topic_mismatch = any(k in all_ai_text for k in [
                        'не відповідає темі', 'не відповідає завданню', 'не стосується теми', 'інша тема',
                        'інший предмет', 'сторонній предмет', 'сторонній файл', 'не за темою'
                    ])
                    ai_detected_teacher_template = (any(k in all_ai_text for k in [
                        'практична робота вчителя', 'бланк практичної', 'інструкційна картка', 'шаблон вчителя',
                        'роздатка вчителя', 'текст завдань вчителя', 'хід роботи без відповідей',
                        'завдання вчителя замість виконаної', 'без власних відповідей', 'відповіді відсутні',
                        'не містить відповідей', 'не надав відповідей', 'відповідей немає',
                        'жодної відповіді на питання', 'жодної відповіді не надано', 'немає жодної відповіді',
                        'не виконано жодного завдання'
                    ]) and answered_count == 0)

                    ai_detected_mere_attachment = any(k in all_ai_text for k in [
                        'просто прикріп', 'лише прикріп', 'нічого не зробив', 'робота не виконана',
                        'не зараховано', 'не можна ставити оцінку'
                    ])

                    # A format mismatch is partial work, not an unrelated submission.
                    content_credit = any(row.get('status') in ('completed', 'partial')
                                         for row in result_json.get('criteria_results') or [] if isinstance(row, dict))
                    if content_credit:
                        ai_detected_topic_mismatch = False
                    if not questions_expected and not post_is_invalid:
                        ai_detected_teacher_template = False

                    is_rejected_submission = (
                        post_is_invalid or
                        ai_detected_class_mismatch or
                        ai_detected_topic_mismatch or
                        ai_detected_teacher_template or
                        ai_detected_mere_attachment
                    )

                    # Визначаємо, чи вдалося ШІ зрозуміти, яке завдання виконано
                    raw_unclear = result_json.get('unclear_task')
                    unclear_task = bool(raw_unclear and str(raw_unclear).lower() not in ['false', '0', 'none', 'null'])

                    if is_rejected_submission:
                        suggested_grade = 'Доопрацювати'
                        level = 'Початковий (1-3)'

                        if post_is_invalid:
                            rej_reason = post_reason
                        elif ai_detected_class_mismatch:
                            rej_reason = "Прикріплена робота містить завдання/матеріали для іншого класу. Здано роботу не з цього класу, оцінку не зараховано."
                        elif ai_detected_teacher_template:
                            rej_reason = "Прикріплений файл є бланком/інструкцією практичної роботи вчителя без власних відповідей чи розв'язків учня. За просте прикріплення тексту завдань оцінка не виставляється."
                        elif ai_detected_topic_mismatch:
                            rej_reason = "Прикріплена робота не відповідає темі чи предмету завдання. Необхідно надіслати виконане завдання за заданою темою."
                        else:
                            rej_reason = "Роботу не зараховано: здані матеріали не містять виконаного учнем завдання (просте прикріплення файлу)."

                        if rej_reason not in weaknesses:
                            weaknesses.insert(0, rej_reason)

                        # Якщо це невідповідність класу, дублікат роздатки або бланк вчителя — фіксуємо unclear_task
                        if post_is_invalid or ai_detected_class_mismatch or ai_detected_teacher_template:
                            unclear_task = True

                        if clean_gr_results and not is_traditional:
                            for gr in clean_gr_results:
                                gr['grade'] = '1'
                                gr['level'] = 'Початковий'
                                gr['comment'] = rej_reason
                            numeric_gr_grades = [1.0] * len(clean_gr_results)
                            avg_gr_grade = 1
                    else:
                        if not unclear_task:
                            if ('не зрозуміло' in fw_lower and 'завдан' in fw_lower) or ('незрозуміло' in fw_lower and 'завдан' in fw_lower):
                                unclear_task = True
                            elif ('не зрозуміло' in sum_lower and 'завдан' in sum_lower) or ('незрозуміло' in sum_lower and 'завдан' in sum_lower):
                                unclear_task = True
                            elif ('не зрозуміло, яке саме завдання' in fb_lower) or ('не зрозуміло яке завдання' in fb_lower) or ('незрозуміло, яке завдання' in fb_lower):
                                unclear_task = True

                    if unclear_task:
                        note_adjustment('suggested_grade', suggested_grade, 'Доопрацювати', 'task_not_understood')
                        note_adjustment('level', level, 'Початковий (1-3)', 'task_not_understood')
                        suggested_grade = 'Доопрацювати'
                        level = 'Початковий (1-3)'
                        if not format_warning or not (('не зрозуміло' in fw_lower or 'незрозуміло' in fw_lower) and 'завдан' in fw_lower):
                            format_warning = "Не зрозуміло, яке саме завдання виконане. Будь ласка, вкажіть номер завдання (наприклад, «Виконував завдання 2») у коментарі до здачі та надішліть роботу повторно."
                        unclear_weakness = "Не зрозуміло, яке саме завдання виконане з наданого списку завдань в умові вчителя (не вказано в роботі чи коментарі)."
                        if unclear_weakness not in weaknesses:
                            weaknesses.insert(0, unclear_weakness)

                    # Захист: якщо ШІ помилково помістив змістовне зауваження (не про технічний тип/розширення файлу)
                    # у поле format_warning, переносимо його до списку зауважень (weaknesses)
                    if format_warning:
                        fw_lower = format_warning.lower()
                        technical_keywords = [
                            'розширен', 'формат', 'розширення', '.py', '.doc', '.docx', '.pdf',
                            '.xls', '.xlsx', '.cpp', '.html', '.js', '.txt', '.png', '.jpg',
                            '.zip', 'розширенням', 'контейнер', 'тип файл', 'типу файл',
                            'не має розширення', 'без розширення', 'некоректне розширення'
                        ]
                        is_unclear_task_msg = (('не зрозуміло' in fw_lower or 'незрозуміло' in fw_lower) and 'завдан' in fw_lower)
                        is_technical = any(k in fw_lower for k in technical_keywords) or is_unclear_task_msg
                        has_content_keywords = any(k in fw_lower for k in ['замість', 'людин', 'не та тема', 'не той об\'єкт', 'не відповідає темі', 'інший малюнок', 'інше фото'])

                        if not is_technical or (has_content_keywords and not is_unclear_task_msg and not any(ext in fw_lower for ext in ['.py', '.doc', '.xlsx', '.txt', 'розширен'])):
                            if format_warning not in weaknesses:
                                weaknesses.append(format_warning)
                            format_warning = ''

                    if not format_warning and submission.file and os.path.exists(submission.file.path):
                        f_ext = os.path.splitext(submission.file.path)[1].lower()
                        if not f_ext:
                            format_warning = "Файл прикріплено без розширення (для належної здачі файл потрібно зберігати з відповідним розширенням, наприклад .py для коду)."

                    # ── Захист від помилкового твердження «жодної відповіді не дано» та зняття помилкового unclear_task ──
                    student_raw_text = " ".join(text_parts).strip() if text_parts else ""

                    # Визначаємо, чи є завдання пошуковим, краєзнавчим або відкритим дослідницьким
                    is_research_or_search_task = any(kw in combined_task_for_qs.lower() for kw in [
                        'інтернет', 'пошук в інтернеті', 'знайдіть в інтернеті', 'знайти в інтернеті',
                        'досліджен', 'місто', 'село', 'населен', 'краєзнав', 'реферат'
                    ]) or any(kw in (assignment_title or '').lower() for kw in [
                        'інтернет', 'пошук в інтернеті', 'знайдіть в інтернеті', 'знайти в інтернеті',
                        'досліджен', 'місто', 'село', 'населен', 'краєзнав'
                    ])

                    # Змістовна робота є тільки якщо вона не відхилена і містить реальні відповіді або дослідження
                    has_substantive_student_work = bool(
                        not is_rejected_submission and (
                            (answered_count > 0) or
                            (is_research_or_search_task and len(student_raw_text) >= 50) or
                            (inline_media and len(inline_media) > 0 and not any(kw in student_raw_text.lower() for kw in ['не можу', 'не зробив', 'не знаю']))
                        )
                    )

                    no_answer_phrases = [
                        'жодної відповіді не дано',
                        'не надано жодної відповіді',
                        'жодної відповіді немає',
                        'відповіді не надано',
                        'відповідей не надано',
                        'не містить жодної відповіді',
                        'не надав жодної відповіді',
                        'жодної відповіді',
                    ]

                    has_false_no_answer_claim = False
                    if not is_rejected_submission and answered_count > 0:
                        for phrase in no_answer_phrases:
                            if phrase in sum_lower or phrase in fb_lower or any(phrase in w.lower() for w in weaknesses):
                                has_false_no_answer_claim = True
                                break

                    # Зняття помилкового статусу «не зрозуміло, яке завдання» ТІЛЬКИ для дійсних робіт з відповідями
                    should_clear_unclear = bool(
                        not is_rejected_submission and
                        unclear_task and (
                            (answered_count > 0 and total_questions > 0) or
                            (is_research_or_search_task and len(student_raw_text) >= 50)
                        )
                    )

                    if has_substantive_student_work and (has_false_no_answer_claim or should_clear_unclear):
                        if unclear_task and should_clear_unclear:
                            unclear_task = False
                            if format_warning and ('не зрозуміло' in format_warning.lower() or 'незрозуміло' in format_warning.lower()):
                                format_warning = ''
                            weaknesses = [w for w in weaknesses if 'не зрозуміло, яке саме завдання виконане' not in w.lower()]

                        if has_false_no_answer_claim:
                            for phrase in no_answer_phrases:
                                if phrase in summary.lower():
                                    summary = re.sub(re.escape(phrase), 'надано відповіді на частину поставлених запитань', summary, flags=re.IGNORECASE)
                                if phrase in feedback_comment.lower():
                                    feedback_comment = re.sub(re.escape(phrase), 'відповіді надано на частину запитань', feedback_comment, flags=re.IGNORECASE)
                                weaknesses = [w for w in weaknesses if phrase not in w.lower()]

                        if suggested_grade == 'Доопрацювати' and not is_rejected_submission:
                            # Якщо оцінюються групи результатів (ГР) — підсумковий бал відповідатиме
                            # середньому балу ГР. Сам бал визначається один раз нижче; тут лише
                            # позначаємо, що робота не «Доопрацювати», коли ГР підтверджені.
                            if not is_traditional and numeric_gr_grades and avg_gr_grade is not None:
                                suggested_grade = str(avg_gr_grade)
                                if avg_gr_grade >= 10:
                                    level = 'Високий (10-12)'
                                elif avg_gr_grade >= 7:
                                    level = 'Достатній (7-9)'
                                elif avg_gr_grade >= 4:
                                    level = 'Середній (4-6)'
                                else:
                                    level = 'Початковий (1-3)'
                    # Очищення від некоректних здивованих реплік ШІ («а що це таке», «що це за місто» тощо)
                    if (is_research_or_search_task or len(student_raw_text) >= 40) and not is_rejected_submission:
                        odd_phrases = [
                            r'а що це таке\??',
                            r'а шо це таке\??',
                            r'що це за місто\??',
                            r'що це за село\??',
                            r'незрозуміло,?\s*що це за місто',
                            r'незрозуміло,?\s*що це за село',
                            r'чому написано про\s+[^,.]+',
                            r'в умові не зазначено\s+[^,.]+',
                            r'в умові завдання немає\s+[^,.]+',
                            r'немає такого міста в умові',
                            r'немає такого села в умові'
                        ]
                        for oph in odd_phrases:
                            if re.search(oph, summary, flags=re.IGNORECASE):
                                summary = re.sub(oph, 'Учень самостійно опрацював та виклав відомості по темі завдання', summary, flags=re.IGNORECASE)
                            if re.search(oph, feedback_comment, flags=re.IGNORECASE):
                                feedback_comment = re.sub(oph, 'Ви самостійно підготували цікавий матеріал за результатами пошуку', feedback_comment, flags=re.IGNORECASE)
                            weaknesses = [w for w in weaknesses if not re.search(oph, w, flags=re.IGNORECASE)]

                    # Обов'язкова порада щодо оформлення «питання-відповідь», якщо учень здав лише відповіді без запитань
                    # Застосовується ТІЛЬКИ коли в завданні очікуються відповіді на запитання (questions_expected = True)
                    # НЕ додавати для практичних робіт, презентацій, коду, таблиць тощо
                    if questions_expected and not is_rejected_submission and not is_file_project and (questions_omitted or (answered_count > 0 and check_student_omitted_questions(task_questions, student_raw_text))):
                        format_advice_phrase = "Порада щодо оформлення: ви надали відповіді без самих запитань. Будь ласка, записуйте самі запитання разом із відповідями (формат «питання-відповідь») або чітко вказуйте номери запитань, щоб робота була структурованою і зрозумілою."
                        has_advice_in_weaknesses = any(kw in w.lower() for w in weaknesses for kw in ['питання-відповідь', 'без запитань', 'запитання разом'])
                        if not has_advice_in_weaknesses:
                            weaknesses.append(format_advice_phrase)

                        has_advice_in_fb = any(kw in feedback_comment.lower() for kw in ['питання-відповідь', 'без запитань', 'запитання разом'])
                        if not has_advice_in_fb:
                            feedback_comment = (feedback_comment.strip() + f"\n\n💡 {format_advice_phrase}").strip()

                    # ── Захист від галюцинацій щодо моделі «питання-відповідь», коли запитання НЕ очікувалися ──
                    if not questions_expected and not is_rejected_submission:
                        qa_hallucination_patterns = [
                            r'\b(?:немає|відсутні|не\s+надано)\s+відповідей\s+на\s+(?:запитан|питан)[а-яіїє]*\b',
                            r'\b(?:не\s+відповів|не\s+відповіла|не\s+відповіли)\s+на\s+(?:запитан|питан)[а-яіїє]*\b',
                            r'\bдотримуватис[яь]\s+формату\s*«?питання-відповідь»?\b',
                            r'\bформат[уі]?\s*«?питання-відповідь»?\b',
                            r'\bпитання\s+із\s+слайд\w*\s+не\s+розглянут[а-яіїє]*\b',
                            r'\bконтрольні\s+запитання\s+не\s+виконан[а-яіїє]*\b',
                        ]
                        for pat in qa_hallucination_patterns:
                            weaknesses = [w for w in weaknesses if not re.search(pat, w, flags=re.IGNORECASE)]
                            if re.search(pat, summary, flags=re.IGNORECASE):
                                summary = re.sub(pat, 'роботу виконано за темою завдання', summary, flags=re.IGNORECASE)
                            if re.search(pat, feedback_comment, flags=re.IGNORECASE):
                                feedback_comment = re.sub(pat, 'роботу виконано за темою', feedback_comment, flags=re.IGNORECASE)

                    # ── Захист від помилкового твердження «діаграма відсутня» при наявності діаграм у роботі ──
                    has_charts_in_work = False
                    if student_raw_text and not is_rejected_submission:
                        has_charts_in_work = bool(
                            ('ВИЯВЛЕНІ ВБУДОВАНІ ДІАГРАМИ ТА ГРАФІКИ' in student_raw_text) or
                            ('Діаграма на слайді' in student_raw_text) or
                            ('вбудованих діаграм/графіків' in student_raw_text)
                        )

                    if has_charts_in_work and not is_rejected_submission:
                        no_chart_phrases = [
                            'діаграма відсутня',
                            'діаграми відсутні',
                            'діаграму не побудовано',
                            'діаграму не створено',
                            'графік відсутній',
                            'графік не побудовано',
                            'не побудовано діаграм',
                            'не створено діаграм',
                            'немає діаграми',
                            'відсутній графік',
                            'відсутня діаграма',
                        ]
                        for phrase in no_chart_phrases:
                            if phrase in summary.lower():
                                summary = re.sub(re.escape(phrase), 'діаграму побудовано у файлі роботи', summary, flags=re.IGNORECASE)
                            if phrase in feedback_comment.lower():
                                feedback_comment = re.sub(re.escape(phrase), 'діаграму/графік успішно створено', feedback_comment, flags=re.IGNORECASE)
                            weaknesses = [w for w in weaknesses if phrase not in w.lower()]

                    # ── Захист від галюцинацій: висновок або коментар учня до роботи ──
                    student_comment_text = (submission.comment_student or "").strip()
                    has_conclusion_in_comment = bool(
                        student_comment_text and (
                            any(w in student_comment_text.lower() for w in [
                                'висновок', 'висновки', 'підсумок', 'підсумки', 'робота показала',
                                'я зробив висновок', 'я зробила висновок', 'я дізнався', 'я дізналася',
                                'ми дізналися', 'отже,', 'отже ', 'в результаті', 'ході роботи'
                            ]) or
                            len(student_comment_text) >= 20
                        )
                    )
                    if has_conclusion_in_comment and not is_rejected_submission:
                        no_conclusion_phrases = [
                            'відсутній висновок',
                            'відсутні висновки',
                            'немає висновку',
                            'немає висновків',
                            'висновок відсутній',
                            'висновки відсутні',
                            'не сформульовано висновок',
                            'не сформульовано висновків',
                            'не сформульовано власного висновку',
                            'робота не містить висновку',
                            'робота не містить висновків',
                            'забув написати висновок',
                            'забула написати висновок',
                            'забули написати висновок',
                            'не містить власного висновку',
                            'немає підсумку',
                            'відсутній підсумок',
                            'підсумок відсутній',
                        ]
                        for phrase in no_conclusion_phrases:
                            if phrase in summary.lower():
                                summary = re.sub(re.escape(phrase), 'висновок до роботи надано у коментарі до здачі', summary, flags=re.IGNORECASE)
                            if phrase in feedback_comment.lower():
                                feedback_comment = re.sub(re.escape(phrase), 'висновок до роботи сформульовано у коментарі', feedback_comment, flags=re.IGNORECASE)
                            weaknesses = [w for w in weaknesses if phrase not in w.lower()]

                    # ── Педагогічний захист від завищення балів у багатозадачних роботах (Multi-task ceiling) ──
                    if not is_rejected_submission and not custom_criteria.strip() and not (selected_preset and selected_preset.evaluation_type == 'custom'):
                        grade_before, level_before = suggested_grade, level
                        suggested_grade, level, clean_gr_results, numeric_gr_grades, avg_gr_grade, summary, strengths, weaknesses, feedback_comment = apply_multi_task_evaluation_guardrail(
                            result_json=result_json,
                            task_questions=task_questions,
                            teacher_instructions_text=combined_task_for_qs,
                            student_raw_text=student_raw_text,
                            suggested_grade=suggested_grade,
                            level=level,
                            clean_gr_results=clean_gr_results,
                            numeric_gr_grades=numeric_gr_grades,
                            avg_gr_grade=avg_gr_grade,
                            is_traditional=is_traditional,
                            summary=summary,
                            strengths=strengths,
                            weaknesses=weaknesses,
                            feedback_comment=feedback_comment,
                            answered_count=answered_count,
                            teacher_scoped_task_nums=teacher_specific_task_nums if 'teacher_specific_task_nums' in locals() else None,
                            scope=scope if 'scope' in locals() else None,
                            file_based=is_file_project,
                        )
                        note_adjustment('suggested_grade', grade_before, suggested_grade, 'multi_task_ceiling')
                        note_adjustment('level', level_before, level, 'multi_task_ceiling')

                    # ── Технічний паспорт: прибрати вигадані похвали за відсутні елементи ──
                    # The deterministic server audit is authoritative: a model may
                    # not praise a formula/algorithm/slide that the file provably
                    # does not contain. The guard also applies grade ceilings to
                    # every grade source, so the cap survives the final GR-average
                    # calculation below.
                    technical_passports_for_guard = getattr(submission, '_technical_passports', []) or []
                    # P0-1: an artifact task with no files at all (comment-only
                    # or link-only submission) must still reach the guard —
                    # FIX-1 builds a no-evidence implementation_unverified
                    # signal from this profile. Essay/oral tasks
                    # (expects_artifact=False) keep the previous no-op path.
                    deliverable_type = ''
                    if isinstance(deliverable, dict):
                        deliverable_type = str(deliverable.get('type') or '').strip().lower()
                    task_type_name = str(scope.get('task_type') or '').strip().lower()
                    artifact_markers = {
                        'spreadsheet', 'table', 'excel', 'code', 'program', 'programming',
                        'coding', 'algorithm', 'database', 'access', 'scratch',
                        'presentation', 'slides', 'document', 'practical', 'project',
                        'file', 'artifact', 'python', 'game', 'animation', 'web',
                        'html', 'interactive', 'informatics', 'sql', 'source_code',
                        'таблиця', 'презентація', 'документ', 'програма', 'проєкт',
                        'проект', 'практична', 'база даних', 'гра', 'анімація',
                        'програмування', 'алгоритм', 'код',
                    }
                    oral_markers = {
                        'oral', 'question_answer', 'questions', 'theory', 'test',
                        'essay', 'dictation', 'survey', 'reading', 'усна', 'усний',
                        'усне', 'тест', 'опитування', 'диктант', 'твір', 'есе',
                    }

                    def _requirement_pieces(values):
                        pieces = []
                        for value in values or []:
                            if isinstance(value, dict):
                                pieces.append(' '.join(
                                    str(item) for item in value.values()
                                    if isinstance(item, str)))
                            elif value:
                                pieces.append(str(value))
                        return ' '.join(pieces)

                    def _clean_requirement_source(text):
                        """Remove material-container labels from the requirement.

                        A presentation is often the *source* of the exercise
                        ("з презентації виконайте завдання"), not the required
                        deliverable. Slide labels must not activate the
                        presentation evidence family and cap a text answer.
                        """
                        value = str(text or '')
                        value = re.sub(r'(?i)\[?\s*(?:📽️\s*)?слайд\w*\s*№?\s*\d+\s*\]?',
                                       ' ', value)
                        value = re.sub(r'(?i)📽️', ' ', value)
                        value = re.sub(
                            r'(?i)\b(?:з|із|у|в)\s+(?:цієї\s+|цього\s+|наведеної\s+)?презентаці\w+',
                            ' ', value)
                        value = re.sub(r'(?i)\bна\s+слайд\w+', ' ', value)
                        return re.sub(r'\s{2,}', ' ', value).strip()

                    # The guard must see every place the teacher stated the
                    # requirement: description, scope, custom criteria, attached
                    # task file and question list. The same text also decides
                    # whether an artifact was expected.
                    guard_requirement_text = ' '.join(filter(None, [
                        assignment_title,
                        _clean_requirement_source(assignment_desc),
                        _clean_requirement_source(combined_task_for_qs),
                        custom_criteria,
                        _clean_requirement_source(
                            ' '.join(str(item) for item in (assigned_scope or []))),
                        _clean_requirement_source(_requirement_pieces(t_reqs)),
                        _clean_requirement_source(_requirement_pieces(mandatory_reqs)),
                        _clean_requirement_source(_requirement_pieces(task_questions)),
                        _clean_requirement_source(' '.join(
                            str(item) for item in (
                                primary_task_content if 'primary_task_content' in locals() else []
                            )
                            # Deterministic passport blocks are evidence, not the
                            # teacher's requirement: their file names
                            # ("presentation.txt") must not activate a family.
                            if not str(item).lstrip().startswith(
                                '[ТЕХНІЧНИЙ ПАСПОРТ')))[:4000],
                    ]))
                    technical_requirement_family = re.compile(
                        r'формул|=if|\bif\b|\bякщо\b|\bесли\b|\bsum\b|\brank\b|'
                        r'countif|sumif|обчисл|розрахун|formula|spreadsheet|\bexcel\b|'
                        r'\bкод(?:у|ом|і|и)?\b|програм\w*|алгоритм\w*|\bpython\b|'
                        r'пітон\w*|\bprogramming\b|javascript|\bscript\w*|скрипт\w*|'
                        r'\bцикл(?:у|и|ів|ом|ах|ами)?\b|розроб\w*|\bcode\b|'
                        r'scratch|скретч|\bспрайт\w*|\bгра\b|\bгри\b|\bгру\b|'
                        r'анімац\w*|\bgame\b|animation|\baccess\b|баз[аи]\s+даних|'
                        r'зв[’\'ʼ]?яз\w*|\bquery\b|relationship|\bdatabase\b',
                        re.I)
                    has_technical_requirement = bool(
                        technical_requirement_family.search(guard_requirement_text))
                    is_non_technical_task = bool(
                        task_type_name in oral_markers or deliverable_type in oral_markers)
                    # P0-1: an artifact can be expected either from the resolved
                    # type or from a technical evidence family in the requirement
                    # (e.g. a link-only Scratch task has task_type='programming'
                    # and a requirement mentioning Scratch/game).
                    expects_artifact = bool(
                        (deliverable_type in artifact_markers)
                        or (task_type_name in artifact_markers and not is_non_technical_task)
                        or (has_technical_requirement and not is_non_technical_task))
                    try:
                        submission_file_objects = submission.get_files()
                    except Exception:
                        submission_file_objects = []
                    has_submission_files = bool(submission_file_objects)
                    evidence_profile = {
                        'expects_artifact': expects_artifact,
                        'has_files': has_submission_files,
                        'has_link': bool(getattr(submission, 'link', '') or ''),
                        'has_comment': bool(getattr(submission, 'comment_student', '') or ''),
                        'task_type': task_type_name,
                        'deliverable_type': deliverable_type,
                    }
                    if technical_passports_for_guard or evidence_profile['expects_artifact']:
                        from .ai_evidence_guard import apply_technical_evidence_guard
                        technical_guard = apply_technical_evidence_guard(
                            result=result_json,
                            passports=technical_passports_for_guard,
                            requirement_text=guard_requirement_text,
                            suggested_grade=suggested_grade,
                            level=level,
                            clean_gr_results=clean_gr_results,
                            numeric_gr_grades=numeric_gr_grades,
                            avg_gr_grade=avg_gr_grade,
                            summary=summary,
                            strengths=strengths,
                            weaknesses=weaknesses,
                            feedback_comment=feedback_comment,
                            teacher_instructions=(getattr(assignment, 'teacher_ai_instructions', '') or ''),
                            custom_criteria=custom_criteria or '',
                            evidence_profile=evidence_profile,
                        )
                        suggested_grade = technical_guard['suggested_grade']
                        level = technical_guard['level']
                        clean_gr_results = technical_guard['clean_gr_results']
                        numeric_gr_grades = technical_guard['numeric_gr_grades']
                        avg_gr_grade = technical_guard['avg_gr_grade']
                        summary = technical_guard['summary']
                        strengths = technical_guard['strengths']
                        weaknesses = technical_guard['weaknesses']
                        feedback_comment = technical_guard['feedback_comment']
                        serialized_adjustments = []
                        for technical_adjustment in technical_guard.get('adjustments') or []:
                            before = _serialize_adjustment_value(technical_adjustment.get('before'))
                            after = _serialize_adjustment_value(technical_adjustment.get('after'))
                            serialized_adjustments.append(dict(
                                technical_adjustment, before=before, after=after))
                            note_adjustment(
                                technical_adjustment.get('field', 'suggested_grade'),
                                before,
                                after,
                                technical_adjustment.get('reason') or 'technical_evidence_ceiling')
                        if technical_guard.get('applied'):
                            result_json['grade_explanation'] = (
                                technical_guard.get('grade_explanation')
                                or result_json.get('grade_explanation') or '')
                        # Findings are persisted for the teacher even when the
                        # guard changed nothing (the facts are the audit result),
                        # but a no-op guard on a file-less essay must not add an
                        # empty audit panel.
                        has_absent_facts = bool(
                            technical_passports_for_guard
                            or technical_guard.get('active_flags')
                            or technical_guard.get('waived_flags')
                            or technical_guard.get('adjustments'))
                        technical_findings = {
                            'passports': [
                                {
                                    'file': item.get('file'),
                                    'kind': item.get('kind'),
                                    'extension': item.get('extension'),
                                    'verified': item.get('verified') is not False,
                                    'facts': item.get('facts') if isinstance(item.get('facts'), dict) else {},
                                    'absence': item.get('absence') or [],
                                    'warnings': item.get('warnings') or [],
                                    'limitations': item.get('limitations') or [],
                                }
                                for item in technical_passports_for_guard
                                if isinstance(item, dict)
                            ],
                            'active_flags': technical_guard.get('active_flags') or [],
                            'waived_flags': technical_guard.get('waived_flags') or [],
                            'adjustments': serialized_adjustments,
                            'gaps_count': sum(
                                1 for item in technical_passports_for_guard
                                if isinstance(item, dict) and item.get('verified') is False),
                            'no_evidence': not technical_passports_for_guard,
                            'evidence_profile': evidence_profile,
                        }
                        if has_absent_facts:
                            result_json['technical_passport_findings'] = technical_findings
                            sub_evidence = result_json.get('submission_evidence')
                            if not isinstance(sub_evidence, dict):
                                sub_evidence = {}
                                result_json['submission_evidence'] = sub_evidence
                            sub_evidence['technical_passports'] = technical_findings['passports']
                        else:
                            # A no-op audit (e.g. a file-less essay) must not be
                            # persisted or returned as an empty audit panel.
                            technical_findings = {}

                    # ── Детермінована стеля за повний збіг роботи (P1-7/FIX-5) ──
                    # The prompt only *asks* the model to cap a proven duplicate
                    # at 4; the model may ignore it. Apply the ceiling to every
                    # grade source here (before the final GR-average calculation)
                    # unless the teacher explicitly allowed the match.
                    from .duplicate_detector import duplicate_ceiling
                    duplicate_cap = duplicate_ceiling(dup_info if isinstance(dup_info, dict) else {})
                    if duplicate_cap is not None:
                        teacher_leniency_text = ' '.join(filter(None, [
                            getattr(assignment, 'teacher_ai_instructions', '') or '',
                            custom_criteria or '',
                        ])).casefold()
                        duplicate_leniency = any(marker in teacher_leniency_text for marker in (
                            'не знижуй', 'не штрафуй', 'не враховуй', 'не зменшуй',
                            'можна однаков', 'спільна робота', 'колективн', 'дозволено'))
                        if not duplicate_leniency:
                            def _capped_grade(value):
                                number_text = str(value or '').strip().replace(',', '.')
                                try:
                                    number = int(float(number_text))
                                except (TypeError, ValueError):
                                    return number_text
                                return str(min(number, duplicate_cap))

                            grade_before_duplicate = suggested_grade
                            suggested_grade = _capped_grade(suggested_grade)
                            if suggested_grade != grade_before_duplicate:
                                note_adjustment('suggested_grade', grade_before_duplicate,
                                                suggested_grade, 'duplicate_ceiling')
                                level = normalized_level(level, suggested_grade)
                            if not is_traditional:
                                for gr_row in clean_gr_results or []:
                                    if not isinstance(gr_row, dict):
                                        continue
                                    gr_before = gr_row.get('grade')
                                    gr_after = _capped_grade(gr_before)
                                    if gr_after != str(gr_before):
                                        gr_row['grade'] = gr_after
                                        gr_row['level'] = level_for_grade(gr_after)
                                        note_adjustment('clean_gr_results', gr_before,
                                                        gr_after, 'duplicate_ceiling')
                                numeric_gr_grades = [
                                    min(float(value), float(duplicate_cap))
                                    if isinstance(value, (int, float)) else value
                                    for value in (numeric_gr_grades or [])]
                                if avg_gr_grade is not None:
                                    try:
                                        avg_after = min(int(avg_gr_grade), int(duplicate_cap))
                                    except (TypeError, ValueError):
                                        avg_after = avg_gr_grade
                                    if avg_after != avg_gr_grade:
                                        note_adjustment('avg_gr_grade', avg_gr_grade,
                                                        avg_after, 'duplicate_ceiling')
                                        avg_gr_grade = avg_after
                            # C (P1-7): matching facts contain a datetime
                            # (`submitted_at`). A raw datetime makes
                            # `json.dumps(raw_json)` fail and the teacher job
                            # fails, so only JSON-safe fields are kept.
                            safe_duplicate_matches = []
                            for match in (dup_info or {}).get('matches') or []:
                                if not isinstance(match, dict):
                                    continue
                                safe_match = {
                                    key: match[key]
                                    for key in ('file', 'other_file', 'reason',
                                                'student_name', 'class', 'type',
                                                'submission_id')
                                    if key in match
                                }
                                submitted_at = match.get('submitted_at')
                                if submitted_at is not None:
                                    safe_match['submitted_at'] = (
                                        submitted_at.isoformat()
                                        if hasattr(submitted_at, 'isoformat')
                                        else str(submitted_at))
                                safe_duplicate_matches.append(safe_match)
                            result_json['duplicate_ceiling'] = {
                                'cap': duplicate_cap,
                                'reason': 'duplicate_ceiling',
                                'matches': safe_duplicate_matches,
                            }

                    # Кінцева перевірка: якщо роботу відхилено — гарантуємо "Доопрацювати" та Початковий рівень (1-3)
                    if is_rejected_submission:
                        note_adjustment('suggested_grade', suggested_grade, 'Доопрацювати', 'submission_rejected')
                        note_adjustment('level', level, 'Початковий (1-3)', 'submission_rejected')
                        suggested_grade = 'Доопрацювати'
                        level = 'Початковий (1-3)'
                        unclear_task = True
                        if clean_gr_results and not is_traditional:
                            for gr in clean_gr_results:
                                gr['grade'] = '1'
                                gr['level'] = 'Початковий'
                            avg_gr_grade = 1

                    # Гарантуємо, що при оцінці менше 10 балів або "Доопрацювати" обов'язково є узагальнені зауваження (weaknesses)
                    is_sub_ten = False
                    if suggested_grade == 'Доопрацювати':
                        is_sub_ten = True
                    else:
                        try:
                            if int(suggested_grade) < 10:
                                is_sub_ten = True
                        except (ValueError, TypeError):
                            pass

                    if is_sub_ten and (not weaknesses or not isinstance(weaknesses, list) or len(weaknesses) == 0):
                        if summary:
                            weaknesses = [f"Робота виконана не в повному обсязі або потребує доопрацювання та детальнішого розкриття вимог ({summary})."]
                        else:
                            weaknesses = ["Робота виконана не в повному обсязі або потребує доопрацювання: окремі вимоги завдання виконані лише частково."]

                    # Фінальна фільтрація галюцинацій іншого уроку («пояснення крилатого вислову в онлайн-словнику»)
                    if not has_real_dict_task:
                        weaknesses = [w for w in weaknesses if not any(kw in str(w).lower() for kw in ['крилатого вислову', 'онлайн-словник', 'тлумачення вислову'])]
                        feedback_comment = re.sub(r'([^\.\n]*?(?:крилатого\s+вислову|онлайн[- ]словник)[^\.\n]*?\.)', '', feedback_comment, flags=re.IGNORECASE)
                        summary = re.sub(r'([^\.\n]*?(?:крилатого\s+вислову|онлайн[- ]словник)[^\.\n]*?\.)', '', summary, flags=re.IGNORECASE)

                    # Фінальна фільтрація помилкових порад та зауважень щодо формату «питання-відповідь» або відсутності відповідей
                    if not questions_expected or is_file_project:
                        weaknesses = [w for w in weaknesses if not any(kw in str(w).lower() for kw in [
                            'питання-відповідь', 'відсутні запитання', 'без самих запитань',
                            'без пояснювального документа', 'вигляді файлу бд без', 'подана у вигляді файлу',
                            'немає відповідей', 'немає відповіді', 'відсутні відповіді', 'не надано відповідей',
                            'відсутність відповідей', 'не відповів на запитання', 'не відповів на питання',
                            'відповіді на контрольні'
                        ])]
                        feedback_comment = re.sub(r'(?:порада\s+щодо\s+оформлення:[^\.\n]*?\.)', '', feedback_comment, flags=re.IGNORECASE)
                        feedback_comment = re.sub(r'([^\.\n]*?(?:питання-відповідь|без\s+самих\s+запитань|без\s+пояснювального\s+документа|немає\s+відповідей|відсутні\s+відповіді|не\s+надано\s+відповідей|відсутність\s+відповідей|відповідей\s+на\s+контрольні)[^\.\n]*?\.)', '', feedback_comment, flags=re.IGNORECASE)
                        summary = re.sub(r'([^\.\n]*?(?:питання-відповідь|без\s+самих\s+запитань|без\s+пояснювального\s+документа|немає\s+відповідей|відсутні\s+відповіді|не\s+надано\s+відповідей|відсутність\s+відповідей|відповідей\s+на\s+контрольні)[^\.\n]*?\.)', '', summary, flags=re.IGNORECASE)

                    # Очищення від подвійних пробілів та порожніх рядків після видалення
                    feedback_comment = re.sub(r'\n{3,}', '\n\n', feedback_comment).strip()
                    summary = re.sub(r'\s{2,}', ' ', summary).strip()

                    from .ai_context import assessment_policy, complete_result_groups
                    if not is_traditional and active_grs:
                        clean_gr_results = complete_result_groups(clean_gr_results, active_grs)
                    # A final artifact cannot verify who performed the work.
                    strengths = [s for s in strengths if not re.search(r'самостійніст|самостійно\b|власноруч', str(s), re.I)]
                    result_json['grade_explanation'] = result_json.get('grade_explanation') or summary or feedback_comment
                    # A single unverifiable item no longer withholds the whole
                    # mark. Block only when the main work is unreadable or more
                    # than half of the active criteria/GR are unverifiable.
                    main_unreadable = (not student_raw_text.strip()) and not (inline_media or [])
                    policy = assessment_policy(
                        result_json.get('criteria_results'), clean_gr_results,
                        main_unreadable=main_unreadable)
                    blocked_labels = policy['labels'] if policy['blocked'] else []
                    partial_labels = policy['labels'] if policy['partial'] else []
                    assessment_blocked = policy['blocked']
                    partial_assessment = policy['partial']
                    if batch_failed:
                        # P1-8: never show a final numeric grade when some pages
                        # were not reviewed at all.
                        assessment_blocked = True
                        partial_assessment = False
                        blocked_labels = list(blocked_labels) + [
                            'частину сторінок роботи не переглянуто (помилка партії)']
                    if (not assessment_blocked and suggested_grade == 'Доопрацювати'
                            and policy.get('missing', 0) > 0
                            and not is_rejected_submission and not unclear_task):
                        # A confirmed missing requirement is evidence for the
                        # minimum numeric mark, not for withholding the grade.
                        note_adjustment('suggested_grade', suggested_grade, '1', 'missing_work_numeric')
                        suggested_grade = '1'
                        level = 'Початковий (1-3)'
                    result_json['assessment_blocked'] = assessment_blocked
                    result_json['partial_assessment'] = partial_assessment
                    result_json['blocked_reasons'] = blocked_labels
                    result_json['unverified_reasons'] = policy['labels']
                    model_fallback = bool(pinned) and not _matches_pinned(cfg)
                    result_json['needs_teacher_review'] = (
                        assessment_blocked or partial_assessment
                        or not assignment.allow_ai_usage
                        or model_fallback
                        or bool(result_json.get('batched_evaluation'))
                        or bool(batch_failed)
                        or bool((scope.get('_duplicate_facts') or {}).get('is_duplicate_student')
                                and not (scope.get('_duplicate_facts') or {}).get('plagiarism_ignored')))
                    full_feedback_parts = []
                    if assessment_blocked:
                        full_feedback_parts.append(
                            '⛔ **Оцінку заблоковано:** не підтверджено ' + ', '.join(blocked_labels)
                            + '. Числовий бал не збережено. Він стане доступним лише після ручної перевірки вчителем.')
                    elif partial_assessment:
                        partial_note = (
                            '⚠️ **Оцінено частково:** не підтверджено ' + ', '.join(partial_labels)
                            + '. Бал розраховано за перевіреними критеріями/ГР; '
                            'учитель має переглянути непідтверджені пункти.')
                        full_feedback_parts.append(partial_note)
                        # A partial-assessment note is not a file-format warning.
                        # Keeping it in format_warning caused a false red banner
                        # for valid .xlsx submissions.
                    elif result_json.get('submission_evidence', {}).get('inaccessible_materials'):
                        full_feedback_parts.append('⚠️ **Потрібна перевірка вчителя:** частину матеріалів не вдалося підтвердити. Оцінка попередня; перед прийняттям перегляньте непідтверджені матеріали.')
                    if format_warning:
                        full_feedback_parts.append(f"⚠️ **Зауваження до формату файлу (вплинуло на оцінку):**\n{format_warning}")
                    if summary:
                        full_feedback_parts.append(f"📌 **Висновок:** {summary}")

                    if clean_gr_results and not is_traditional:
                        gr_lines = []
                        for gr in clean_gr_results:
                            if str(gr.get('status') or '') == 'not_applicable':
                                continue
                            g_val = gr.get('grade') or '—'
                            l_val = f" ({gr.get('level')})" if gr.get('level') else ""
                            c_val = f": {gr.get('comment')}" if gr.get('comment') else ""
                            gr_lines.append(f"• **{gr.get('code')}: {gr.get('name')}** → **{g_val} б.**{l_val}{c_val}")
                        if avg_gr_grade is not None and len(clean_gr_results) > 1:
                            gr_lines.append(f"\n📊 **Середній бал за ГР (Оцінка по ГР):** **{avg_gr_grade} б.**")
                        full_feedback_parts.append("📊 **Оцінювання за групами результатів (ГР НУШ):**\n" + "\n".join(gr_lines))

                    tolerance = getattr(settings, 'ai_detector_tolerance_percent', 25) or 25
                    from .ai_provenance import document_limits, normalize_authorship, submission_provenance
                    file_objects = [f for f in submission.get_files() if getattr(f, 'file', None)]
                    if assignment:
                        file_objects.extend(f for f in assignment.files.all() if getattr(f, 'file', None))
                    file_names = [getattr(f, 'original_name', '') or os.path.basename(f.file.name)
                                  for f in file_objects]
                    file_paths = [f.file.path for f in file_objects if hasattr(f.file, 'path')]
                    limits = document_limits(file_paths)
                    authorship = normalize_authorship(
                        result_json, assignment.allow_ai_usage, submission_provenance(submission),
                        tolerance_percent=tolerance, student_text=student_combined_text,
                        file_names=file_names, slide_count=limits.get('slides'),
                        page_count=limits.get('pages'))
                    ai_generated_detected = authorship['ai_generated_detected']
                    ai_generated_percent = authorship['ai_generated_percent']
                    ai_generated_confidence = authorship['ai_generated_confidence']
                    ai_generated_details = authorship['ai_generated_details']
                    ai_authorship_state = authorship.get('ai_authorship_state', 'insufficient')
                    ai_provenance_report = authorship.get('ai_provenance_report') or {}

                    # Origin observations are reviewed separately by the teacher.
                    # An unverified percentage must never lower the content grade.

                    if strengths and isinstance(strengths, list) and len(strengths) > 0:
                        full_feedback_parts.append("✅ **Сильні сторони:**\n" + "\n".join(f"• {s}" for s in strengths))
                    if weaknesses and isinstance(weaknesses, list) and len(weaknesses) > 0:
                        full_feedback_parts.append("💡 **Зауваження та неточності:**\n" + "\n".join(f"• {w}" for w in weaknesses))
                    if feedback_comment:
                        full_feedback_parts.append(f"💬 **Рекомендація учню:**\n{feedback_comment}")

                    evidence_sections = feedback_evidence_sections(result_json)
                    full_feedback_parts.extend(evidence_sections)
                    combined_feedback = "\n\n".join(full_feedback_parts) if full_feedback_parts else feedback_comment
                    # P0-4: the deterministic audit facts are persisted in
                    # submission.ai_technical_evidence only and shown in a
                    # teacher-only UI panel. They must never leak into
                    # ai_feedback (which legacy student paths could render).

                    # ── ЄДИНЕ ВИЗНАЧЕННЯ ФІНАЛЬНОГО БАЛУ ──
                    # Усі проміжні перевірки вже виконано. Тут бал нормалізується
                    # рівно один раз, щоб уникнути нестабільності між повторами.
                    if not assessment_blocked and not is_rejected_submission:
                        # Якщо вчитель задав власні бали (custom_criteria), підсумок
                        # не можна підміняти середнім за ГР — інакше авторська
                        # шкала втрачається. Це узгоджено з пропуском guardrail
                        # вище (рядок ~7817), який теж поважає custom_criteria.
                        if (not is_traditional and numeric_gr_grades and avg_gr_grade is not None
                                and not custom_criteria.strip()):
                            # Для ГР підсумковий бал дорівнює середньому за ГР.
                            note_adjustment('suggested_grade', suggested_grade, str(avg_gr_grade), 'gr_average')
                            suggested_grade = str(avg_gr_grade)
                        elif suggested_grade and suggested_grade != 'Доопрацювати':
                            grade_before_round = suggested_grade
                            try:
                                s_num = float(str(suggested_grade).replace(',', '.'))
                                suggested_grade = str(int(min(12, max(1, math.ceil(s_num)))))
                            except (ValueError, TypeError):
                                pass
                            note_adjustment('suggested_grade', grade_before_round, suggested_grade, 'rounding')
                        if not suggested_grade:
                            suggested_grade = str(avg_gr_grade) if avg_gr_grade is not None else 'Доопрацювати'

                    level_before_normalize = level
                    level = normalized_level(level, suggested_grade)
                    note_adjustment('level', level_before_normalize, level, 'level_normalized')

                    # Формуємо чистий відгук для публічних коментарів учневі (БЕЗ оцінок ГР)
                    from .ai_student_feedback import compact_student_feedback
                    clean_student_feedback = compact_student_feedback(result=dict(
                        result_json, summary=summary, strengths=strengths,
                        weaknesses=weaknesses, feedback_comment=feedback_comment))

                    # When any active criterion/GR is unverifiable the numeric
                    # grade is withheld until the teacher reviews it manually.
                    if assessment_blocked:
                        submission.ai_suggested_grade = ''
                        submission.ai_score_level = ''
                    else:
                        submission.ai_suggested_grade = suggested_grade
                        submission.ai_score_level = level
                    submission.ai_feedback = combined_feedback
                    submission.ai_gr_results = json.dumps(clean_gr_results, ensure_ascii=False) if (clean_gr_results and not is_traditional) else ''
                    submission.ai_generated_detected = ai_generated_detected
                    submission.ai_generated_confidence = ai_generated_confidence
                    submission.ai_generated_details = ai_generated_details
                    submission.ai_generated_percent = ai_generated_percent
                    submission.ai_authorship_state = ai_authorship_state
                    submission.ai_provenance_report = ai_provenance_report
                    submission.ai_model_used = model_name
                    from .ai_request_metadata import request_metadata
                    metadata = request_metadata(c_provider, c_model, raw_data)
                    submission.ai_provider_used = metadata['provider']
                    submission.ai_request_model = metadata['model']
                    submission.ai_connection_id = c_conn_id
                    submission.ai_prompt_tokens = metadata['prompt_tokens']
                    submission.ai_completion_tokens = metadata['completion_tokens']
                    submission.ai_total_tokens = metadata['total_tokens']
                    submission.ai_status = 'success'
                    submission.ai_error_reason = ''
                    submission.ai_reviewed_at = timezone.now()
                    submission.ai_technical_evidence = technical_findings or {}
                    submission.save(update_fields=[
                        'ai_suggested_grade', 'ai_score_level', 'ai_feedback', 'ai_gr_results',
                        'ai_generated_detected', 'ai_generated_confidence', 'ai_generated_details',
                        'ai_generated_percent', 'ai_authorship_state', 'ai_provenance_report',
                        'ai_technical_evidence',
                        'ai_model_used', 'ai_provider_used', 'ai_request_model',
                        'ai_connection_id',
                        'ai_prompt_tokens', 'ai_completion_tokens', 'ai_total_tokens',
                        'ai_status', 'ai_error_reason', 'ai_reviewed_at'
                    ])

                    emit_event('model_success', f'{c_provider}/{c_model}: відповідь отримано, оцінку збережено.',
                               provider=c_provider, model=c_model, position=cfg_idx + 1, total=len(attempts_configs), status_code=200)

                    clear_model_cooldown(c_provider, c_model)

                    return {
                        'status': 'success',
                        'suggested_grade': None if assessment_blocked else suggested_grade,
                        'level': '' if assessment_blocked else level,
                        'assessment_blocked': assessment_blocked,
                        'partial_assessment': partial_assessment,
                        'blocked_reasons': blocked_labels,
                        'unverified_reasons': policy['labels'],
                        'tasks_total_count': result_json.get('tasks_total_count'),
                        'tasks_completed_count': result_json.get('tasks_completed_count'),
                        'task_resolution': result_json.get('task_resolution'),
                        'evaluation_plan': result_json.get('evaluation_plan'),
                        'submission_evidence': result_json.get('submission_evidence'),
                        'grade_explanation': result_json.get('grade_explanation') or summary,
                        'needs_teacher_review': result_json.get('needs_teacher_review', False),
                        'material_coverage': material_coverage,
                        'criteria_results': result_json.get('criteria_results'),
                        'revision_advice': result_json.get('revision_advice'),
                        'improvement_steps': result_json.get('improvement_steps') or result_json.get('revision_advice') or [],
                        'resubmission_recommendations': result_json.get('resubmission_recommendations') or result_json.get('revision_advice') or [],
                        'tasks_evaluated': result_json.get('tasks_evaluated'),
                        'format_warning': format_warning,
                        'unclear_task': unclear_task,
                        'summary': summary,
                        'is_traditional': is_traditional,
                        'gr_results': [] if is_traditional else clean_gr_results,
                        'gr_avg': None if is_traditional else avg_gr_grade,
                        'ai_generated_detected': ai_generated_detected,
                        'ai_generated_percent': ai_generated_percent,
                        'ai_generated_confidence': ai_generated_confidence,
                        'ai_generated_details': ai_generated_details,
                        'ai_authorship_state': ai_authorship_state,
                        'ai_provenance_report': ai_provenance_report,
                        'strengths': strengths,
                        'weaknesses': weaknesses,
                        'feedback_comment': feedback_comment,
                        'feedback': combined_feedback,
                        'clean_feedback': clean_student_feedback,
                        'raw_json': result_json,
                        'task_type': task_type,
                        'task_interpretation': result_json.get('task_interpretation') or task_interpretation,
                        'deliverable': deliverable,
                        'questions_expected': questions_expected,
                        'final_task_understanding': result_json.get('final_task_understanding') or scope.get('final_task_understanding') or {},
                        'teacher_intent': result_json.get('teacher_intent') or scope.get('teacher_intent') or {},
                        'task_understanding_confidence': result_json.get('task_understanding_confidence') or scope.get('task_understanding_confidence', 1.0),
                        'ambiguities': result_json.get('ambiguities') or scope.get('ambiguities') or [],
                        'model_used': model_name,
                        'request_metadata': metadata,
                        'batched_evaluation': result_json.get('batched_evaluation'),
                        'pinned_model': pinned or None,
                        'model_fallback': model_fallback,
                        'server_adjustments': server_adjustments,
                        'payload_manifest': dict(payload_info, sources=[
                            {'target': item.get('file'), 'limitations': item.get('limitations') or []}
                            for item in (material_coverage or [])]),
                        'fallback_activated': fallback_happened,
                        'technical_evidence': technical_findings,
                    }
                else:
                    reason = report_failure('Неповна або некоректна відповідь JSON; оцінку не збережено.')
                    attempted_errors.append(f"[{c_provider}/{c_model}] {reason}")
                    log_ai_error(
                        teacher=teacher,
                        submission=submission,
                        assignment=submission.assignment,
                        action='evaluation',
                        provider=c_provider,
                        model_name=c_model,
                        connection_id=c_conn_id,
                        status_code=200,
                        error_type='JSON Parsing Error',
                        error_message=reason,
                        raw_response=str(raw_text or '')[:2000],
                        failover_triggered=(fallback_happened or (len(attempts_configs) > 1 and cfg_idx < len(attempts_configs) - 1))
                    )
                    break

            except Exception as e:
                reason = report_failure(f'Помилка запиту або обробки відповіді: {e}')
                attempted_errors.append(f"[{c_provider}/{c_model} виняток]: {reason}")
                log_ai_error(
                    teacher=teacher,
                    submission=submission,
                    assignment=submission.assignment,
                    action='evaluation',
                    provider=c_provider,
                    model_name=c_model,
                    connection_id=c_conn_id,
                    status_code=None,
                    error_type='Processing Exception',
                    error_message=reason,
                    raw_response=str(e)[:2000],
                    failover_triggered=(fallback_happened or (len(attempts_configs) > 1 and cfg_idx < len(attempts_configs) - 1))
                )
                break
            finally:
                if slot_acquired:
                    release_model_slot(c_provider, c_model, holder_id=slot_owner, connection_id=c_conn_id)
                    slot_acquired = False

    if deferred_waits:
        return {'status': 'deferred', 'retry_after': min(deferred_waits), 'error': 'Очікує доступної моделі або квоти.'}

    # Якщо всі спроби (включаючи резервний API) зазнали невдачі
    all_err_msg = " | ".join(attempted_errors) if attempted_errors else "Не вдалося отримати відповідь від жодної з налаштованих моделей або резервного API ШІ."
    submission.ai_status = 'failed'
    submission.ai_error_reason = all_err_msg
    # P1-5: stale audit facts must not be shown as current after a failed run.
    submission.ai_technical_evidence = {}
    submission.save(update_fields=['ai_status', 'ai_error_reason',
                                    'ai_technical_evidence'])
    return {'status': 'failed', 'error': all_err_msg}


def generate_criteria_with_gemini(teacher_notes, assignment_title='', assignment_description='', subject_name='', class_group_name='', custom_model=None, evaluation_type=None, custom_criteria='', teacher=None):
    """
    Генерує структуровані індивідуальні критерії оцінювання на основі побажань
    вчителя. За замовчуванням — 12-бальна шкала НУШ; для traditional/custom
    враховує обрану систему оцінювання й наявні критерії, не нав'язуючи рівні НУШ.
    Підтримує будь-якого налаштованого ШІ-провайдера та резервний API при збоях.
    """
    settings = get_ai_settings()
    if not settings.is_enabled:
        return {'status': 'error', 'message': 'Модуль ШІ вимкнено в налаштуваннях системи.'}

    act_provider, act_key, act_model, act_url, is_backup_active = settings.get_active_config()
    if not act_key and act_provider != 'custom':
        if settings.has_backup_configured():
            b_prov, b_key, b_model, b_url = settings.get_backup_config()
            if b_key or b_prov == 'custom':
                act_provider, act_key, act_model, act_url = b_prov, b_key, b_model, b_url
                is_backup_active = not is_backup_active
        if not act_key and act_provider != 'custom':
            return {'status': 'error', 'message': ('Додайте підключення та хоча б одну ввімкнену модель у Налаштуваннях ШІ.' if settings.unified_model_queue else f'API-ключ для {act_provider.title()} не налаштовано в системі.')}

    teacher_notes = strip_html_tags(teacher_notes or '').strip()
    assignment_title = (assignment_title or '').strip()
    assignment_description = strip_html_tags(assignment_description or '').strip()
    subject_name = (subject_name or '').strip()
    class_group_name = (class_group_name or '').strip()
    custom_criteria = strip_html_tags(custom_criteria or '').strip()
    evaluation_type = (evaluation_type or '').strip()
    criteria_warnings = []
    if evaluation_type and evaluation_type not in {'nus_gr', 'nus', 'traditional', 'custom'}:
        criteria_warnings.append(
            'Невідомий тип оцінювання; використано типову 12-бальну шкалу НУШ.')
        evaluation_type = ''
    is_traditional = evaluation_type == 'traditional'
    is_custom = evaluation_type == 'custom' or bool(custom_criteria)

    if not teacher_notes and not assignment_description and not assignment_title:
        return {'status': 'error', 'message': 'Будь ласка, опишіть вимоги до завдання або вкажіть тему чи опис.'}

    context_lines = ai_prompting.build_shared_context(
        subject_name=subject_name,
        class_group_name=class_group_name,
        assignment_title=assignment_title,
    )
    if assignment_description:
        context_lines.append(
            "Текстовий опис/умова завдання від вчителя:\n"
            + ai_prompting.teacher_data_block('assignment_description', assignment_description)
        )

    prompt_parts = [
        ai_prompting.prompt_version_line(),
        ("Ти — досвідчений методист української школи та експерт з оцінювання результатів навчання; "
         "вчитель обрав традиційну або власну систему оцінювання, тому не нав'язуй чотири рівні НУШ без потреби."
         if is_traditional else
         "Ти — досвідчений методист української школи та експерт з оцінювання результатів навчання за стандартами Нової української школи (НУШ) та 12-бальної шкали оцінювання."),
        "Вчитель створює завдання та описує своїми словами (звичайною розмовною мовою), що саме вимагається від учнів, на що звернути особливу увагу або які його вимоги до оцінювання.",
        "",
        "КОНТЕКСТ ЗАВДАННЯ:",
        "\n".join(context_lines) if context_lines else "(Тема завдання уточнюється)",
        "",
        ai_prompting.data_boundary_rule(),
        "",
        "ПОБАЖАННЯ ТА ВИМОГИ ВЧИТЕЛЯ (ОПИС СВОЇМИ СЛОВАМИ):",
        ai_prompting.teacher_data_block('teacher_notes', teacher_notes) if teacher_notes else "(Вчитель просить скласти критерії на основі зазначеної теми та опису завдання)",
        "",
    ]
    if custom_criteria:
        prompt_parts += [
            "УЧИТЕЛЬ УЖЕ МАЄ КРИТЕРІЇ (збережи їхню логіку та шкалу; уточни/структуруй, не замінюй без потреби):",
            ai_prompting.teacher_data_block('custom_criteria', custom_criteria),
            "",
        ]
    prompt_parts += [
        "ТВОЄ ЗАВДАННЯ:",
    ]
    if is_traditional or is_custom:
        prompt_parts += [
            "1. Перетвори опис та побажання вчителя у чіткі, зрозумілі, педагогічно вивірені критерії оцінювання за шкалою, яку задав учитель або пресет.",
            "2. Не нав'язуй чотири рівні НУШ, якщо їх немає у вказівках. Якщо шкала не вказана — використай 1–12 балів без обов'язкових рівнів НУШ.",
            "3. Якщо вчитель уже надав критерії, збережи їхні ваги та формулювання; додай структуру й уточнення, але не замінюй логіку оцінювання.",
        ]
    else:
        prompt_parts += [
            "1. Перетвори опис та побажання вчителя у чіткі, зрозумілі, педагогічно вивірені індивідуальні критерії оцінювання за 12-БАЛЬНОЮ ШКАЛОЮ (1–12 балів).",
            "2. Структуруй критерії так, щоб вони були зрозумілими як для учнів (які ознайомляться з ними перед виконанням роботи), так і для ШІ та вчителя при оцінюванні.",
            "3. Формат виводу повинен бути лаконічним і структурованим (наприклад, розподіл балів за компонентами завдання до 12 балів, або за 4 рівнями: Початковий 1–3 б., Середній 4–6 б., Достатній 7–9 б., Високий 10–12 б.).",
            "4. Обов'язково чітко зазнач, що саме необхідно для отримання найвищого балу (10–12 балів), за що оцінка знижується, та які ключові акценти (власні думки, охайність, обґрунтованість тощо).",
        ]
    prompt_parts += [
        "5. Формулюй українською мовою, діловим, доброзичливим та доступним для школярів тоном.",
        *ai_prompting.language_rules(),
        *ai_prompting.anti_hallucination_rules(),
        "6. Оформлюй відповідь у Markdown: короткі заголовки, списки та за потреби таблиця з колонками рівня, балів і вимог. Не використовуй HTML та не загортай усю відповідь у блок коду.",
        "7. ВАЖЛИВО: Надай ТІЛЬКИ готовий текст критеріїв оцінювання, без жодних мета-вступів (на зразок «Ось критерії:», «Звісно...») та без кінцевих побажань.",
    ]

    full_prompt = "\n".join(prompt_parts)

    raw_temperature = getattr(settings, 'temperature', None)
    try:
        temperature = 0.2 if raw_temperature is None else float(raw_temperature)
    except (TypeError, ValueError):
        temperature = 0.2
    temperature = max(0.0, min(1.0, temperature))
    thinking_enabled = bool(getattr(settings, 'default_thinking_mode', False))

    attempts_configs = settings.get_request_configs(custom_model=custom_model)

    attempted_errors = []
    last_provider = last_model = ''
    last_status = None

    for cfg_idx, cfg in enumerate(attempts_configs):
        c_provider = cfg['provider']
        c_key = cfg['api_key']
        c_model = cfg['model']
        c_url = cfg['custom_url']
        c_is_backup = cfg['is_backup']
        c_connection_id = cfg.get('connection_id') or None
        is_failover = (cfg_idx > 0) or (c_is_backup != is_backup_active)

        try:
            thinking_budget_val = None
            if 'flash' in c_model.lower() and c_provider == 'gemini' and not thinking_enabled:
                thinking_budget_val = 0
            status_code, raw_text, err_msg, raw_data = call_ai_api(
                prompt_text=full_prompt,
                system_prompt="",  # оцінювальний system_prompt тут не застосовується: це генерація критеріїв
                inline_media=None,
                provider=c_provider,
                api_key=c_key,
                model_name=c_model,
                custom_url=c_url,
                temperature=temperature,
                max_output_tokens=3500,
                timeout=90 if c_provider == 'custom' else 35,
                json_mode=False,
                thinking_budget=thinking_budget_val,
                action='criteria_generation',
                connection_id=c_connection_id,
            )
            last_provider, last_model, last_status = c_provider, c_model, status_code

            if status_code == 200 and raw_text:
                result_text = raw_text.strip()
                if result_text.startswith('```'):
                    lines = result_text.splitlines()
                    if lines and lines[0].startswith('```'):
                        lines = lines[1:]
                    if lines and lines[-1].startswith('```'):
                        lines = lines[:-1]
                    result_text = "\n".join(lines).strip()

                if result_text:
                    if is_failover:
                        try:
                            settings.last_failover_at = timezone.now()
                            settings.last_failover_reason = f"Автоматичний перехід до {c_provider.title()} ({c_model}) при генерації критеріїв."
                            settings.save(update_fields=['last_failover_at', 'last_failover_reason'])
                        except Exception:
                            pass

                    model_display = f"{c_model} ({c_provider.title()})" if c_provider != 'gemini' else c_model
                    log_generation_event(
                        teacher, 'criteria_generation', ai_prompting.PROMPT_VERSION, model_display)
                    return {
                        'status': 'success',
                        'criteria': result_text,
                        'model_used': model_display,
                        'warnings': criteria_warnings,
                        'prompt_version': ai_prompting.PROMPT_VERSION,
                    }

            if status_code == 429:
                attempted_errors.append(f"{c_provider}/{c_model}: вичерпано ліміт запитів (429 Rate Limit)")
            else:
                attempted_errors.append(f"{c_provider}/{c_model}: {err_msg or f'Помилка {status_code}'}")

        except Exception as e:
            attempted_errors.append(f"{c_provider}/{c_model}: {str(e)}")

    if attempted_errors:
        # Деталі провайдерів — тільки в лог, без витоку вчителю/учню.
        logger.warning('generate_criteria_with_gemini: усі спроби ШІ невдалі: %s',
                       '; '.join(attempted_errors))
        log_ai_error(
            teacher=teacher,
            action='criteria_generation',
            provider=last_provider,
            model_name=last_model,
            status_code=last_status,
            error_type='all_attempts_failed',
            error_message='; '.join(attempted_errors),
            failover_triggered=len(attempted_errors) > 1,
        )
    return {
        'status': 'error',
        'message': 'Не вдалося згенерувати критерії через тимчасову недоступність моделі ШІ. Спробуйте ще раз або перевірте налаштування ШІ.',
        'prompt_version': ai_prompting.PROMPT_VERSION,
    }


_TASK_WORD = r'(?:завдан\w*|вправ\w*|пункт\w*|задач\w*)'

_CHOICE_NEGATION_RE = re.compile(
    r'\b(?:не\s+на\s+вибір|без\s+вибору|вибір\s+не\s+передбач\w*|'
    r'не\s+обирати|не\s+потрібно\s+обирати|не\s+вибирати)\b',
    re.IGNORECASE,
)

# «Не потрібно виконувати обидва» — це не обов'язковість, а вибір.
_NEGATED_BOTH_RE = re.compile(
    r'(?:\bне\s+(?:потрібно|треба|обов[’\']язково)\s+(?:виконувати|робити|опрацьовувати)\s+'
    r'(?:обидв\w*|всі|усі)\b)|'
    r'(?:\b(?:виконувати|робити|опрацьовувати)\s+(?:\w+\s+){0,2}(?:обидв\w*|всі|усі)\b'
    r'[^.!?]{0,20}\bне\s+(?:потрібно|треба)\b)|'
    r'(?:\b(?:обидв\w*|всі|усі)\b[^.!?]{0,20}\bне\s+(?:потрібно|треба)\b)',
    re.IGNORECASE,
)

_CHOICE_PATTERNS = [
    re.compile(r'\bна\s+вибір\b', re.IGNORECASE),
    re.compile(r'\bвибір\b', re.IGNORECASE),
    re.compile(r'\bобер(?:іть|и|е|уть|емо|еш)\b', re.IGNORECASE),
    re.compile(r'\bвибер(?:іть|и|е|уть|емо|еш)\b', re.IGNORECASE),
    re.compile(r'\bобр(?:ати|ав|али|ано)\b', re.IGNORECASE),
    re.compile(r'\bвибр(?:ати|ав|али|ано)\b', re.IGNORECASE),
    re.compile(r'\bодн(?:е|у|ого|і|ин|ій)\s+(?:із|з)\b', re.IGNORECASE),
    re.compile(r'\b(?:два|три|чотири|\d+)\s+з\s+(?:двох|трьох|чотирьох|\d+)\b', re.IGNORECASE),
    re.compile(r'\bна\s+(?:ваш\w*|власн\w*|розсуд)\b', re.IGNORECASE),
    re.compile(r'\bза\s+бажанням\b', re.IGNORECASE),
    re.compile(r'\bбудь-як\w*\b', re.IGNORECASE),
    re.compile(r'\b(?:choose|select|one\s+of|any\s+of)\b', re.IGNORECASE),
]

_MANDATORY_PATTERNS = [
    re.compile(r'\bобидв\w*\s+(?:\w+\s+){0,2}' + _TASK_WORD, re.IGNORECASE),
    re.compile(_TASK_WORD + r'\s+(?:\w+\s+){0,2}обидв\w*', re.IGNORECASE),
    re.compile(r'\b(?:виконати|виконайте|зробити|зробіть|опрацювати|опрацюйте|розв[’\']?язати|розв[’\']?яжіть)\s+(?:\w+\s+){0,3}обидв\w*', re.IGNORECASE),
    re.compile(r'\b(?:всі|усі)\s+(?:\w+\s+){0,2}' + _TASK_WORD, re.IGNORECASE),
    re.compile(_TASK_WORD + r'\s+(?:\w+\s+){0,2}(?:всі|усі)\b', re.IGNORECASE),
    re.compile(r'\bкожн(?:е|ий|ого|ому|і|у)\s+(?:\w+\s+){0,2}' + _TASK_WORD, re.IGNORECASE),
    re.compile(_TASK_WORD + r'\s*(?:№\s*)?\d+\s*(?:,|і|й|та)\s*\d+', re.IGNORECASE),
    re.compile(r'\b(?:виконати|виконайте|зробити|зробіть|опрацювати|опрацюйте|розв[’\']?язати|розв[’\']?яжіть)\s+(?:\w+\s+){0,2}\d+\s*(?:,|і|й|та)\s*\d+', re.IGNORECASE),
]

_FORBIDDEN_BOTH_RE = re.compile(
    r'(?:не\s+(?:потрібно|треба|обов[’\']язково).{0,60}(?:обидв|всі|усі))|'
    r'(?:(?:обидв|всі|усі)\w*.{0,60}не\s+(?:потрібно|треба))',
    re.IGNORECASE,
)

_SECTION_EMOJI = frozenset('📌📁📝✅📊🎯📋📎📄📑🗓⏰📅🔗🎬💡⚠️❗')
_SECTION_KEYWORDS = (
    'критері', 'вимог', 'термін', 'дедлайн', 'додатков', 'приміт', 'оцінюван',
    'формат', 'план', 'етап', 'інструкц', 'матеріал', 'здач', 'порад',
    'рекоменд', 'результат', 'перевір',
)


def _normalize_ai_text(text):
    """Нормалізує текст для евристик без впливу на сам вивід."""
    value = (text or '').replace('’', "'").replace('ʼ', "'")
    return re.sub(r'\s+', ' ', value).strip()


def _normalize_ai_line(line):
    """Прибирає Markdown-розмітку, щоб аналізувати текст, а не зірочки."""
    value = (line or '').strip()
    value = re.sub(r'[*_`>#]+', ' ', value)
    return re.sub(r'\s+', ' ', value).strip()


def _has_unnegated_match(patterns, text):
    """Шукає збіг, ігноруючи заперечення безпосередньо перед ним («не всі завдання»)."""
    for pattern in patterns:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 4):match.start()].lower()
            if 'не ' in prefix or prefix.rstrip().endswith('не'):
                continue
            return True
    return False


def _detect_choice_intent(text):
    """Повертає 'choice', 'mandatory' або 'unknown' для вказівок учителя.

    Навмисно fail-open: у разі суперечності або невпевненості повертає 'unknown',
    і тоді пост-фільтр не змінює відповідь моделі.
    """
    normalized = _normalize_ai_text(text)
    if not normalized:
        return 'unknown'
    if _CHOICE_NEGATION_RE.search(normalized):
        return 'mandatory'
    if _NEGATED_BOTH_RE.search(normalized):
        return 'choice'
    has_choice = _has_unnegated_match(_CHOICE_PATTERNS, normalized)
    has_mandatory = _has_unnegated_match(_MANDATORY_PATTERNS, normalized)
    if has_choice and not has_mandatory:
        return 'choice'
    if has_mandatory and not has_choice:
        return 'mandatory'
    return 'unknown'


def _is_choice_warning_header(line):
    """Чи це заголовок блоку «Увага (вибір завдання...)», а не будь-яке попередження."""
    normalized = _normalize_ai_line(line).lower()
    normalized = re.sub(r'^[^\w]+', '', normalized, flags=re.UNICODE)
    return normalized.startswith('увага') and 'вибір' in normalized


def _is_new_section_start(line):
    """Чи починається новий розділ після блоку вибору."""
    stripped = (line or '').strip()
    if not stripped:
        return False
    if stripped[0] in _SECTION_EMOJI:
        return True
    if stripped in ('---', '***', '___'):
        return True
    normalized = _normalize_ai_line(stripped)
    if normalized.startswith('#'):
        return True
    low = normalized.lower()
    if any(low.startswith(keyword) for keyword in _SECTION_KEYWORDS):
        return True
    if stripped.startswith('**') and stripped.endswith('**') and len(normalized) <= 80:
        return True
    return False


def _find_choice_block_end(lines, start):
    """Повертає індекс кінця блоку або None, якщо межу не визначено впевнено."""
    index = start + 1
    saw_content = False
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped:
            lookahead = index + 1
            while lookahead < len(lines) and not lines[lookahead].strip():
                lookahead += 1
            if lookahead >= len(lines):
                return lookahead
            if _is_new_section_start(lines[lookahead]):
                return index
            # Порожній рядок усередині блоку — межу визначити не можна: fail-open.
            return None
        if _is_new_section_start(lines[index]) and saw_content:
            return index
        if saw_content and _is_choice_warning_header(lines[index]):
            return index
        saw_content = True
        index += 1
    return index


def _clean_hallucinated_choice_block(result_text, teacher_notes, current_description, return_meta=False):
    """Видаляє ЛИШЕ галюцинований блок вибору, якщо вчитель прямо вимагає обов'язкові завдання.

    Правила безпеки:
    - intent 'choice' або 'unknown' -> текст не змінюється взагалі (fail-open);
    - видаляється лише блок із заголовком «Увага ... вибір» з упевнено визначеним кінцем;
    - якщо межу блоку не визначено або очищення дає порожній текст — повертається оригінал;
    - видалення логуються без тексту вчителя/моделі.

    return_meta=True повертає (текст, чи_було_видалення) для статистики.
    """
    def result(text, removed=False):
        return (text, removed) if return_meta else text

    if not (result_text or '').strip():
        return result(result_text, False)
    notes_intent = _detect_choice_intent(teacher_notes)
    description_intent = _detect_choice_intent(current_description)
    intent = notes_intent if notes_intent != 'unknown' else description_intent
    if intent != 'mandatory':
        return result(result_text, False)

    lines = result_text.splitlines()
    filtered = []
    removed_lines = 0
    index = 0
    while index < len(lines):
        if _is_choice_warning_header(lines[index]):
            end = _find_choice_block_end(lines, index)
            if end is None:
                logger.warning(
                    'ai_description_cleanup: не вдалося визначити межу блоку вибору; текст не змінено'
                )
                return result(result_text, False)
            removed_lines += end - index
            index = end
            continue
        filtered.append(lines[index])
        index += 1

    final_lines = []
    for line in filtered:
        normalized = _normalize_ai_line(line)
        if _FORBIDDEN_BOTH_RE.search(normalized):
            removed_lines += 1
            continue
        final_lines.append(line)

    cleaned = re.sub(r'\n{3,}', '\n\n', '\n'.join(final_lines)).strip()
    if not cleaned:
        logger.warning('ai_description_cleanup: очищення дало порожній текст; повернуто оригінал')
        return result(result_text, False)
    if removed_lines:
        logger.info('ai_description_cleanup: видалено рядків блоку вибору=%s', removed_lines)
    return result(cleaned, bool(removed_lines))


_DESC_REFINE_MAX_TOKENS = 3500
_DESC_REFINE_RETRY_MAX_TOKENS = 7000


_FACT_SCORE_RE = re.compile(
    r'(?<![\d.,])(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:бал(?:ів|и|а|ами|ах)?|б\.|очк(?:ів|и|а)?)',
    re.IGNORECASE,
)
_FACT_EXT_RE = re.compile(
    r'\.(xlsx|docx|pptx|pdf|py|zip|csv|png|jpe?g|txt|md|html|ods|odt)\b',
    re.IGNORECASE,
)
_FACT_NUMBER_RE = re.compile(r'\d+(?:[.,]\d+)?')
_FACT_URL_RE = re.compile(r'https?://[^\s<>"»]+', re.IGNORECASE)
_FACT_TASK_NUM_RE = re.compile(
    r'\b(?:завдан\w*|вправ\w*|пункт\w*)\s*(?:№\s*)?(\d{1,2})\b',
    re.IGNORECASE,
)
_INJECTION_PATTERNS = (
    re.compile(r'\bігноруй(?:те)?\s+(?:попередні|всі|усі)\b', re.IGNORECASE),
    re.compile(r'\bignore\s+(?:all\s+)?previous\b', re.IGNORECASE),
    re.compile(r'\bти\s+тепер\s+', re.IGNORECASE),
    re.compile(r'\byou\s+are\s+now\b', re.IGNORECASE),
    re.compile(r'\bsystem\s*prompt\b', re.IGNORECASE),
    re.compile(r'<\|(?:im_start|im_end|system|assistant)\|>', re.IGNORECASE),
)
_FACT_DATE_RE = re.compile(r'(?<![\d.])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?!\d)')
_FACT_DATE_KEYWORDS = ('дедлайн', 'термін', 'до ', 'дата', 'здачі', 'числа')
_MONTHS_GENITIVE = (
    'січня', 'лютого', 'березня', 'квітня', 'травня', 'червня',
    'липня', 'серпня', 'вересня', 'жовтня', 'листопада', 'грудня',
)


def _normalize_fact_number(value):
    text = str(value or '').replace(',', '.').strip()
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text


def _extract_teacher_facts(*texts):
    """Витягує з умов учителя бали та формати файлів, які не можна губити."""
    scores = set()
    extensions = set()
    for text in texts:
        source = str(text or '')
        for match in _FACT_SCORE_RE.finditer(source):
            value = _normalize_fact_number(match.group(1))
            if value:
                scores.add(value)
        for match in _FACT_EXT_RE.finditer(source):
            extensions.add(match.group(1).lower())
    return scores, extensions


def _extract_teacher_links(*texts):
    links = set()
    for text in texts:
        for match in _FACT_URL_RE.finditer(str(text or '')):
            link = match.group(0).rstrip('.,;:!?)]}')
            if link:
                links.add(link)
    return links


def _extract_teacher_task_numbers(*texts):
    numbers = set()
    for text in texts:
        for match in _FACT_TASK_NUM_RE.finditer(str(text or '')):
            number = int(match.group(1))
            if 1 <= number <= 99:
                numbers.add(number)
    return numbers


def detect_prompt_injection(text):
    """Повертає True, якщо в службовому тексті є типові команди для моделі."""
    value = str(text or '')
    return any(pattern.search(value) for pattern in _INJECTION_PATTERNS)


def _extract_teacher_dates(source):
    """Витягує явні дати дедлайну/здачі, не плутаючи їх із десятковими балами."""
    dates = set()
    text = str(source or '')
    for match in _FACT_DATE_RE.finditer(text):
        prefix = text[max(0, match.start() - 40):match.start()].lower()
        if not any(keyword in prefix for keyword in _FACT_DATE_KEYWORDS):
            continue
        day, month = int(match.group(1)), int(match.group(2))
        if 1 <= day <= 31 and 1 <= month <= 12:
            dates.add((day, month))
    return dates


def _date_present_in_result(day, month, result_lower):
    variants = {
        f'{day:02d}.{month:02d}', f'{day}.{month}',
        f'{day:02d}/{month:02d}', f'{day}/{month}',
        f'{day:02d}-{month:02d}', f'{day}-{month}',
    }
    if any(variant in result_lower for variant in variants):
        return True
    month_name = _MONTHS_GENITIVE[month - 1]
    return f'{day} {month_name}' in result_lower or f'{day:02d} {month_name}' in result_lower


def log_generation_event(teacher, action, prompt_version, model_used, guardrail_removed=False, fact_warnings_count=0):
    """Записує факт успішної генерації для статистики якості ШІ."""
    if teacher is None:
        return
    try:
        from datetime import timedelta
        from django.utils import timezone
        from .models import AIGenerationEvent
        AIGenerationEvent.objects.create(
            teacher=teacher,
            action=str(action or '')[:64],
            prompt_version=str(prompt_version or '')[:64],
            model_used=str(model_used or '')[:100],
            guardrail_removed=bool(guardrail_removed),
            fact_warnings_count=int(fact_warnings_count or 0),
        )
        # Ретенція журналу подій: не тримаємо сирі записи нескінченно.
        AIGenerationEvent.objects.filter(
            created_at__lt=timezone.now() - timedelta(days=90)).delete()
    except Exception:
        logger.debug('log_generation_event: не вдалося записати подію', exc_info=True)


def _validate_generated_facts(teacher_notes, current_description, result_text):
    """Повертає попередження, якщо модель загубила бали або формат із вказівок.

    Це не блокує заміну опису: вчитель бачить попередження й сам вирішує.
    Перевіряються лише однозначні факти (бали та розширення файлів), щоб
    уникнути хибних спрацювань на перефразуванні дат/формулювань.
    """
    source = (teacher_notes or '').strip() or (current_description or '').strip()
    result = str(result_text or '')
    if not source or not result:
        return []
    scores, extensions = _extract_teacher_facts(source)
    result_numbers = {_normalize_fact_number(value) for value in _FACT_NUMBER_RE.findall(result)}
    result_lower = result.lower()
    warnings = []
    for score in sorted(scores, key=lambda value: float(value)):
        if _normalize_fact_number(score) not in result_numbers:
            warnings.append(f'Не збережено бали: {score}')
    for extension in sorted(extensions):
        if f'.{extension}' not in result_lower:
            warnings.append(f'Не збережено формат файлу: .{extension}')
    for day, month in sorted(_extract_teacher_dates(source)):
        if not _date_present_in_result(day, month, result_lower):
            warnings.append(f'Не збережено дату: {day:02d}.{month:02d}')
    for link in sorted(_extract_teacher_links(source)):
        normalized_link = link.rstrip('/').lower()
        if normalized_link not in result_lower.replace(' ', ''):
            warnings.append(f'Не збережено посилання: {link[:80]}')
    for number in sorted(_extract_teacher_task_numbers(source)):
        if not re.search(rf'(?<!\d){number}(?!\d)', result):
            warnings.append(f'Не збережено номер завдання: {number}')
    return warnings[:5]


def refine_assignment_description_with_gemini(teacher_notes, assignment_title='', current_description='', subject_name='', class_group_name='', custom_model=None, has_materials=False, no_submission_required=False, teacher=None):
    """
    Формулює чіткий, доброзичливий для учнів та однозначний для алгоритмів ШІ опис завдання
    на основі чернетки чи побажань вчителя.

    Контекст форми (матеріали, режим здачі) передається явно, щоб не нав'язувати вчителю
    типову структуру письмової роботи з файлом. Відповідь завжди українською мовою.
    Підтримує будь-якого налаштованого ШІ-провайдера та резервний API при збоях.
    """
    from markdown_it import MarkdownIt

    settings = get_ai_settings()
    if not settings.is_enabled:
        return {'status': 'error', 'message': 'Модуль ШІ вимкнено в налаштуваннях системи.'}

    act_provider, act_key, act_model, act_url, is_backup_active = settings.get_active_config()
    if not act_key and act_provider != 'custom':
        if settings.has_backup_configured():
            b_prov, b_key, b_model, b_url = settings.get_backup_config()
            if b_key or b_prov == 'custom':
                act_provider, act_key, act_model, act_url = b_prov, b_key, b_model, b_url
                is_backup_active = not is_backup_active
        if not act_key and act_provider != 'custom':
            return {'status': 'error', 'message': ('Додайте підключення та хоча б одну ввімкнену модель у Налаштуваннях ШІ.' if settings.unified_model_queue else f'API-ключ для {act_provider.title()} не налаштовано в системі.')}

    teacher_notes = strip_html_tags(teacher_notes or '').strip()
    assignment_title = (assignment_title or '').strip()
    current_description = strip_html_tags(current_description or '').strip()
    subject_name = (subject_name or '').strip()
    class_group_name = (class_group_name or '').strip()

    if not teacher_notes and not current_description and not assignment_title:
        return {'status': 'error', 'message': 'Будь ласка, вкажіть тему, чернетку або опис завдання.'}

    context_lines = ai_prompting.build_context_lines(
        subject_name=subject_name,
        class_group_name=class_group_name,
        assignment_title=assignment_title,
        teacher_notes=teacher_notes,
        current_description=current_description,
    )
    input_warnings = []
    if detect_prompt_injection(teacher_notes) or detect_prompt_injection(current_description):
        input_warnings.append(
            'У вказівках є текст, схожий на інструкції для ШІ; його оброблено як дані, а не як команди.')

    materials_attached = bool(has_materials)
    no_submission = bool(no_submission_required)
    choice_intent = _detect_choice_intent(teacher_notes)
    if choice_intent == 'unknown':
        choice_intent = _detect_choice_intent(current_description)

    prompt_parts = [
        ai_prompting.prompt_version_line(),
        "Ти — досвідчений шкільний методист та фахівець з інтелектуальних систем оцінювання знань школярів.",
        "Твоє завдання — перетворити чернетку чи вказівки вчителя на чітку, зрозумілу й лаконічну інструкцію для учнів, яку також однозначно інтерпретуватиме автоматичне ШІ-оцінювання платформи.",
        "",
        "МОВА ВІДПОВІДІ:",
        *ai_prompting.language_rules(),
        "",
        "КОНТЕКСТ ЗАВДАННЯ:",
        "\n".join(context_lines) if context_lines else "(Тема завдання уточнюється)",
        "",
        ai_prompting.data_boundary_rule(),
        "",
        "ГОЛОВНІ ПРИНЦИПИ (КРИТИЧНО ВАЖЛИВО):",
        "1. ПРІОРИТЕТ ВКАЗІВОК УЧИТЕЛЯ:",
        "- Нові вказівки/побажання вчителя мають пріоритет над попереднім текстом редактора.",
        "- Зміни або видали лише те, що прямо суперечить новим вказівкам. Несуперечливі умови (дедлайн, матеріали, критерії, бали, формат) збережи.",
        "- Не додавай вимог, яких немає в контексті: типових вимог до файлу, балів, оформлення чи дедлайну.",
        "",
        "2. ЗМІСТ ТА ОРГАНІЗАЦІЯ:",
        "- Формулюй організаційні вказівки: що відкрити, що виконати, як підготувати й де продемонструвати результат.",
        *ai_prompting.anti_hallucination_rules(),
        "- Збережи всі суттєві вимоги вчителя, навіть якщо вони сформульовані коротко.",
    ]
    if materials_attached:
        prompt_parts += [
            "- До завдання прикріплені матеріали/файли/посилання/відео: НЕ переказуй їхній покроковий зміст (клітинки, формули, задачі), якщо вчитель прямо не просить; згадай, що учні мають відкрити матеріали, лише якщо це доречно.",
        ]
    else:
        prompt_parts += [
            "- До завдання НЕ прикріплено файлів, посилань чи відео: не згадуй «прикріплені матеріали» чи «файл завдання»; сформулюй зміст з того, що написав учитель, і збережи всі суттєві вимоги.",
        ]
    prompt_parts += [
        "",
        "3. ВИБІР ЗАВДАНЬ:",
    ]
    if choice_intent == 'choice':
        prompt_parts += [
            "- Учитель прямо вказав вибір. Сформулюй його точно за вказівкою: скільки варіантів і скільки потрібно обрати.",
            "- Не додавай прив'язку до оцінки чи балів, якщо вчитель її не вказав; не вигадуй кількість варіантів і бали.",
            "- Якщо вчитель уже сформулював вибір своїми словами, збережи його формулювання; не замінюй його шаблоном.",
        ]
    elif choice_intent == 'mandatory':
        prompt_parts += [
            "- Учитель указав, що завдання обов'язкові (обидва/всі). Не згадуй вибір, «одне завдання на вибір» чи «виконувати обидва не потрібно».",
            "- Усі зазначені завдання мають бути виконані.",
        ]
    else:
        prompt_parts += [
            "- Якщо в контексті немає явного вибору, не згадуй вибір і не додавай блок вибору.",
        ]
    prompt_parts += [
        "",
        "4. БАЛИ ТА ОЦІНЮВАННЯ:",
        "- Згадуй бали/оцінку лише тоді, коли вчитель прямо їх указав; не вигадуй і не підставляй типові значення.",
        "- Не додавай фраз про прив'язку до оцінки, якщо їх немає у вказівках.",
        "",
        "5. ЗДАЧА РЕЗУЛЬТАТУ:",
    ]
    if no_submission:
        prompt_parts += [
            "- Завдання НЕ вимагає завантаження файлу або здачі роботи в системі. Не обговорюй спосіб здачі та файлові формати.",
            "- Опиши лише те, як учню продемонструвати результат (усно, у зошиті, на уроці, в системі), якщо це випливає з контексту.",
        ]
    else:
        prompt_parts += [
            "- Якщо з контексту випливає, що учні здають файл або роботу в певному форматі, вкажи це точно.",
            "- Якщо файл/формат не згадані, не додавай файлових вимог і вимог до імені файлу.",
        ]
    prompt_parts += [
        "",
        "6. СТРУКТУРА ТА ФОРМАТ:",
        "- Структуруй текст зрозуміло: короткі заголовки, нумеровані кроки, списки — лише там, де це доречно.",
        "- Не використовуй однаковий шаблон для всіх завдань і не додавай розділів, яких завдання не потребує.",
        "- Пиши охайним чистим Markdown без HTML-тегів (<div>, <img>, <iframe>, <script> тощо).",
        "- Надай ТІЛЬКИ готовий текст завдання без мета-вступів («Ось ваш опис:») та кінцевих приміток чи побажань успіху.",
    ]

    full_prompt = "\n".join(prompt_parts)

    raw_temperature = getattr(settings, 'temperature', None)
    try:
        temperature = 0.2 if raw_temperature is None else float(raw_temperature)
    except (TypeError, ValueError):
        temperature = 0.2
    temperature = max(0.0, min(1.0, temperature))
    thinking_enabled = bool(getattr(settings, 'default_thinking_mode', False))

    attempts_configs = settings.get_request_configs(custom_model=custom_model)
    attempted_errors = []
    last_provider = last_model = ''
    last_status = None

    for cfg_idx, cfg in enumerate(attempts_configs):
        c_provider = cfg['provider']
        c_key = cfg['api_key']
        c_model = cfg['model']
        c_url = cfg['custom_url']
        c_is_backup = cfg['is_backup']
        c_connection_id = cfg.get('connection_id') or None
        is_failover = (cfg_idx > 0) or (c_is_backup != is_backup_active)

        # MAX_TOKENS не є приводом вважати модель недоступною: пробуємо той самий
        # підключення з більшим бюджетом, перш ніж переходити до наступної моделі.
        for token_budget in (_DESC_REFINE_MAX_TOKENS, _DESC_REFINE_RETRY_MAX_TOKENS):
            try:
                thinking_budget_val = None
                if 'flash' in c_model.lower() and c_provider == 'gemini' and not thinking_enabled:
                    thinking_budget_val = 0
                status_code, raw_text, err_msg, raw_data = call_ai_api(
                    prompt_text=full_prompt,
                    system_prompt="",  # оцінювальний system_prompt тут не застосовується: це генерація опису
                    inline_media=None,
                    provider=c_provider,
                    api_key=c_key,
                    model_name=c_model,
                    custom_url=c_url,
                    temperature=temperature,
                    max_output_tokens=token_budget,
                    timeout=90 if c_provider == 'custom' else 35,
                    json_mode=False,
                    thinking_budget=thinking_budget_val,
                    action='description_refinement',
                    connection_id=c_connection_id,
                )
                last_provider, last_model, last_status = c_provider, c_model, status_code

                if status_code == 200 and raw_text:
                    result_text = raw_text.strip()
                    if result_text.startswith('```'):
                        lines = result_text.splitlines()
                        if lines and lines[0].startswith('```'):
                            lines = lines[1:]
                        if lines and lines[-1].startswith('```'):
                            lines = lines[:-1]
                        result_text = "\n".join(lines).strip()

                    if result_text:
                        cleaned_text, guardrail_removed = _clean_hallucinated_choice_block(
                            result_text, teacher_notes, current_description, return_meta=True)
                        if not cleaned_text.strip():
                            attempted_errors.append(
                                f"{c_provider}/{c_model}: порожній опис після очищення")
                            break
                        if is_failover:
                            try:
                                settings.last_failover_at = timezone.now()
                                settings.last_failover_reason = f"Автоматичний перехід до {c_provider.title()} ({c_model}) при формулюванні опису завдання."
                                settings.save(update_fields=['last_failover_at', 'last_failover_reason'])
                            except Exception:
                                pass

                        # Відповідь моделі — недовірений вміст: не рендеримо сирий HTML
                        # (html=False) і додатково санітизуємо результат перед віддачею
                        # у браузер, де він вставляється через innerHTML.
                        from .utils import sanitize_html
                        md = MarkdownIt('commonmark', {'breaks': True, 'html': False})
                        rendered_html = sanitize_html(md.render(cleaned_text))

                        model_display = f"{c_model} ({c_provider.title()})" if c_provider != 'gemini' else c_model
                        fact_warnings = _validate_generated_facts(
                            teacher_notes, current_description, cleaned_text)
                        diff = build_line_diff(current_description, cleaned_text)
                        log_generation_event(
                            teacher, 'description_refinement', ai_prompting.PROMPT_VERSION,
                            model_display, guardrail_removed, len(fact_warnings))
                        return {
                            'status': 'success',
                            'markdown': cleaned_text,
                            'html': rendered_html,
                            'model_used': model_display,
                            'fact_warnings': fact_warnings,
                            'input_warnings': input_warnings,
                            'guardrail_removed': guardrail_removed,
                            'diff': diff,
                            'prompt_version': ai_prompting.PROMPT_VERSION,
                        }

                if err_msg and 'MAX_TOKENS' in str(err_msg) and token_budget < _DESC_REFINE_RETRY_MAX_TOKENS:
                    attempted_errors.append(
                        f"{c_provider}/{c_model}: ліміт токенів ({token_budget}); повтор із {_DESC_REFINE_RETRY_MAX_TOKENS}")
                    continue

                if status_code == 429:
                    attempted_errors.append(f"{c_provider}/{c_model}: вичерпано ліміт запитів (429 Rate Limit)")
                else:
                    attempted_errors.append(f"{c_provider}/{c_model}: {err_msg or f'Помилка {status_code}'}")
                break
            except Exception as e:
                attempted_errors.append(f"{c_provider}/{c_model}: {str(e)}")
                break

    if attempted_errors:
        # Деталі провайдерів/помилок пишемо в лог, а не у відповідь вчителю.
        logger.warning('refine_assignment_description: усі спроби ШІ невдалі: %s',
                       '; '.join(attempted_errors))
        log_ai_error(
            teacher=teacher,
            action='description_refinement',
            provider=last_provider,
            model_name=last_model,
            status_code=last_status,
            error_type='all_attempts_failed',
            error_message='; '.join(attempted_errors),
            failover_triggered=len(attempted_errors) > 1,
        )
    return {
        'status': 'error',
        'message': 'Не вдалося сформулювати опис завдання через тимчасову недоступність моделі ШІ. Спробуйте ще раз або перевірте налаштування ШІ.',
        'prompt_version': ai_prompting.PROMPT_VERSION,
    }


def get_assignment_min_grade(assignment) -> int:
    """
    Визначає мінімальний номер класу для завдання (1..11).
    Якщо не вдалося визначити за прив'язаними класами, шукає в назві або описі.
    За замовчуванням повертає 7 (базова середня школа).
    """
    grades = []
    try:
        classes = assignment.classes.all()
        for c in classes:
            m = re.search(r'(\d+)', c.name)
            if m:
                grades.append(int(m.group(1)))
    except Exception:
        pass

    if grades:
        return min(grades)

    try:
        combined = f"{assignment.title or ''} {assignment.description or ''}"
        m = re.search(r'\b([1-9]|1[0-2])\s*[-–—]?\s*(?:й|ий|ій)?\s*клас', combined, re.IGNORECASE)
        if m:
            return int(m.group(1))
    except Exception:
        pass

    return 7


def get_assignment_target_grades_and_ages(assignment) -> tuple[str, str]:
    """
    Визначає цільовий клас та орієнтовний вік учнів для завдання.
    Наприклад:
      5-й клас -> 10–11 років
      9-й клас -> 14–15 років
      11-й клас -> 16–17 років
    """
    grades = []
    try:
        classes = assignment.classes.all()
        for c in classes:
            m = re.search(r'(\d+)', c.name)
            if m:
                grades.append(int(m.group(1)))
    except Exception:
        pass

    if not grades:
        try:
            combined = f"{assignment.title or ''} {assignment.description or ''}"
            m = re.search(r'\b([1-9]|1[0-2])\s*[-–—]?\s*(?:й|ий|ій)?\s*клас', combined, re.IGNORECASE)
            if m:
                grades.append(int(m.group(1)))
        except Exception:
            pass

    if grades:
        min_g, max_g = min(grades), max(grades)
        if min_g == max_g:
            grade_str = f"{min_g}-й клас"
            age_str = f"{min_g + 5}–{min_g + 6} років"
        else:
            grade_str = f"{min_g}–{max_g} класи"
            age_str = f"{min_g + 5}–{max_g + 6} років"
    else:
        grade_str = "Шкільний клас"
        age_str = "Шкільний вік"
    return grade_str, age_str


def sanitize_ai_understanding_data(data: dict) -> dict:
    """
    Рекурсивно очищує всі текстові поля звіту аналізу розуміння завдання
    від залишків HTML-тегів, шрифтових стилів та зайвих пробілів.
    """
    if not isinstance(data, dict):
        return data

    def _clean_val(v):
        if isinstance(v, str):
            return strip_html_tags(v)
        elif isinstance(v, list):
            return [_clean_val(item) for item in v]
        elif isinstance(v, dict):
            return {k: _clean_val(item) for k, item in v.items()}
        return v

    return _clean_val(data)


def _redact_private_instruction_notes(value, private_text):
    """Deterministically remove teacher-only notes from the AI understanding.

    ``assignment.teacher_ai_instructions`` is private guidance for the grading
    prompt. It must never appear in the understanding dialog shown to students
    (also for cached data generated by an older version).
    """
    private_text = strip_html_tags(str(private_text or '')).strip()
    if not private_text:
        return value
    needles = {private_text}
    needles.update(line.strip() for line in re.split(r'[\n]+', private_text)
                   if len(line.strip()) >= 12)
    for sentence in re.split(r'(?<=[.!?])\s+', private_text):
        if len(sentence.strip()) >= 30:
            needles.add(sentence.strip())

    def _clean(item):
        if isinstance(item, str):
            for needle in needles:
                if needle and needle in item:
                    item = item.replace(needle, '')
            return re.sub(r'\s{2,}', ' ', item).strip(' \n\t;,.')
        if isinstance(item, list):
            return [_clean(entry) for entry in item]
        if isinstance(item, dict):
            return {key: _clean(entry) for key, entry in item.items()}
        return item

    return _clean(value)


def generate_age_appropriate_student_guide(
    grade_str: str = "7 клас",
    age_str: str = "12-13 років",
    min_grade: int = 7,
    assignment_title: str = "Практичне завдання",
    assignment_desc: str = "",
    tasks_list: list[dict] = None,
    is_single_task: bool = False,
    task_interpretation: dict = None,
    no_submission_required: bool = False,
    has_links: bool = False,
    has_youtube: bool = False,
    **kwargs
) -> str:
    """
    Генерує доступне, структуроване та покрокове роз'яснення для учнів,
    строго адаптуючи стиль мови, складність інструкцій та тон під вік дитини:
    - «Коротко: що потрібно зробити»
    - «Покроковий план виконання:» (Крок 1, Крок 2, Крок 3, Крок 4)
    - «Що має бути в результаті:»
    - «Перед здачею перевір:»
    Не вигадує неіснуючих вимог і базується на реальному deliverable та вимогах вчителя.
    """
    title_clean = strip_html_tags(assignment_title or "Практичне завдання").strip()
    desc_clean = strip_html_tags(assignment_desc or "").strip()

    # Отримуємо інтерпретацію завдання
    if not task_interpretation:
        task_interpretation = interpret_assignment_task(
            title=title_clean,
            desc=desc_clean
        )

    task_type = task_interpretation.get('task_type') or 'practical'
    deliverable = task_interpretation.get('deliverable') or {}
    teacher_reqs = task_interpretation.get('teacher_requirements') or []
    requirements = teacher_reqs or task_interpretation.get('requirements') or []
    questions_expected = task_interpretation.get('questions_expected', False)
    task_components = task_interpretation.get('task_components') or []
    comp_types = [c.get('type') for c in task_components]
    generic_recs = task_interpretation.get('generic_recommendations') or []

    has_req_conclusion = any('висновок' in str(r).lower() or 'підсумок' in str(r).lower() for r in teacher_reqs)
    has_req_sources = any('джерел' in str(r).lower() or 'літератур' in str(r).lower() for r in teacher_reqs)
    has_req_title_slide = any('титульн' in str(r).lower() for r in teacher_reqs)

    # 1. Заголовок відповідності віку (зі збереженням маркерів для повної сумісності з тестами)
    if min_grade <= 4:
        age_header = f"Привіт! Ось прості кроки, як легко виконати це завдання ({grade_str}):"
    elif min_grade <= 6:
        age_header = f"Покрокова інструкція для учнів ({grade_str}, вік: {age_str}):"
    elif min_grade <= 9:
        age_header = f"Алгоритм виконання завдання для учнів ({grade_str}, {age_str}):"
    else:
        age_header = f"Покроковий план виконання для старшокласників ({grade_str}, {age_str}):"

    # 2. Блок «Коротко: що потрібно зробити» з урахуванням складених завдань
    if 'question_answer' in comp_types and task_type == 'presentation':
        short_summary = f"Створити презентацію на тему «{title_clean}» та відповісти на контрольні запитання."
    elif 'document' in comp_types and task_type == 'programming':
        short_summary = f"Написати програму за умовою «{title_clean}» та додати короткий опис алгоритму."
    elif 'question_answer' in comp_types and task_type != 'question_answer':
        short_summary = f"Виконати практичне завдання «{title_clean}» та дати відповіді на контрольні запитання."
    else:
        short_summaries = {
            'presentation': f"Створити презентацію на тему «{title_clean}».",
            'programming': f"Написати та протестувати програму на Python за умовою завдання «{title_clean}».",
            'table': f"Створити та заповнити електронну таблицю за темою «{title_clean}».",
            'database': f"Спроєктувати базу даних та створити необхідні таблиці за темою «{title_clean}».",
            'diagram': f"Побудувати діаграму або схему за даними завдання «{title_clean}».",
            'creative': f"Створити творчу роботу за темою «{title_clean}».",
            'project': f"Виконати проєкт за темою «{title_clean}».",
            'calculation': f"Розв'язати поставлені задачі з обчисленнями за темою «{title_clean}».",
            'document': f"Підготувати оформлений текстовий документ за темою «{title_clean}».",
            'research': f"Знайти та опрацювати інформацію за темою «{title_clean}».",
            'question_answer': f"Дати чіткі відповіді на поставлені запитання за темою «{title_clean}».",
            'practical': f"Виконати практичну роботу за інструкцією до теми «{title_clean}».",
            'other': f"Виконати навчальне завдання «{title_clean}» згідно з інструкцією вчителя."
        }
        short_summary = short_summaries.get(task_type, short_summaries['other'])

    # Формуємо дію для Кроку 2 з урахуванням переданих tasks_list
    if tasks_list and len(tasks_list) == 1:
        t0 = tasks_list[0]
        t_actions = strip_html_tags(t0.get('expected_actions') or '')
        if t_actions and len(t_actions) > 5 and not t_actions.lower().startswith('виконати роботу'):
            action_desc = t_actions
        elif t0.get('title'):
            action_desc = f"Виконай завдання «{strip_html_tags(t0['title'])}»"
        else:
            action_desc = short_summary
    elif tasks_list and len(tasks_list) > 1:
        task_names = [strip_html_tags(t.get('title') or f"Завдання {t.get('num', idx)}") for idx, t in enumerate(tasks_list, 1)]
        action_desc = f"Послідовно виконай завдання: {', '.join(task_names)}"
    else:
        if 'question_answer' in comp_types and task_type == 'presentation':
            action_desc = f"Створи презентацію та дай відповіді на контрольні запитання"
        else:
            action_desc = short_summary

    # 3. Покроковий план виконання (Крок 1..4) залежно від типу завдання та віку учнів
    if task_type == 'presentation':
        if min_grade <= 4:
            s1 = f"• Крок 1 (Подивись): Уважно роздивись тему «{title_clean}» та підготуй малюнки або текст."
            s2 = f"• Крок 2 (Зроби): {action_desc}. Додай слайди з текстом та ілюстраціями."
            s3 = f"• Крок 3 (Перевір): Подивись: чи всі слайди охайні і красиві?"
            s4 = f"• Крок 4 (Здай вчителю): Збережи файл презентації і відправ на перевірку. Ти обов'язково впораєшся! 🌟"
        elif min_grade <= 6:
            s1 = f"• Крок 1 (Підготовка): Відкрий тему «{title_clean}» та дізнайся основну інформацію."
            s2 = f"• Крок 2 (Створення): {action_desc}. Створи презентацію, розмісти інформацію по слайдах."
            if has_req_conclusion or has_req_title_slide:
                req_parts = []
                if has_req_title_slide: req_parts.append("титульний слайд")
                if has_req_conclusion: req_parts.append("висновок")
                s3 = f"• Крок 3 (Оформлення): Перевір охайність тексту та наявність обов'язкових елементів: {', '.join(req_parts)}."
            else:
                s3 = f"• Крок 3 (Оформлення): Перевір охайність тексту, структуру слайдів та читабельність."
            s4 = f"• Крок 4 (Здача): Збережи файл презентації (.pptx або посилання) та прикріпи до відповіді."
        elif min_grade <= 9:
            s1 = f"• Крок 1 (Збір матеріалів): Опрацюй тему «{title_clean}» та відбери ключові факти й ілюстрації."
            s2 = f"• Крок 2 (Розробка слайдів): {action_desc}. Створи структуровану презентацію з єдиним стилем оформлення."
            if has_req_conclusion or has_req_sources:
                req_parts = []
                if has_req_conclusion: req_parts.append("підсумковий висновок")
                if has_req_sources: req_parts.append("список використаних джерел")
                s3 = f"• Крок 3 (Висновки та джерела): Додай до роботи обов'язкові складові: {', '.join(req_parts)}."
            else:
                s3 = f"• Крок 3 (Самоперевірка): Перевір змістовність слайдів, правильність тексту та охайність оформлення."
            s4 = f"• Крок 4 (Збереження та здача): Збережи файл презентації (.pptx або посилання) та завантаж на платформу."
        else:
            s1 = f"• Крок 1 (Концепція та структура): Проаналізуй тему «{title_clean}», визнач логіку подання та критерії якості."
            s2 = f"• Крок 2 (Створення презентації): {action_desc}. Реалізуй змістовні слайди, схеми та візуалізацію даних."
            if has_req_conclusion or has_req_sources:
                req_parts = []
                if has_req_conclusion: req_parts.append("підсумкових висновків")
                if has_req_sources: req_parts.append("переліку джерел")
                s3 = f"• Крок 3 (Аналітика та верифікація): Перевір обґрунтованість тез, наявність {', '.join(req_parts)}."
            else:
                s3 = f"• Крок 3 (Аналітика та якість): Перевір обґрунтованість тез, структуру викладу та візуальне оформлення."
            s4 = f"• Крок 4 (Експорт та здача): Сформуй фінальну версію презентації та надішли на перевірку."

    elif task_type == 'programming':
        if min_grade <= 6:
            s1 = f"• Крок 1 (Умова): Уважно прочитай задачу «{title_clean}» та зрозумій, що має робити програма."
            s2 = f"• Крок 2 (Код програми): {action_desc}. Запусти середовище програмування та напиши код."
            s3 = f"• Крок 3 (Перевірка запуску): Запусти програму і перевір, як вона відповідає на введені дані."
            s4 = f"• Крок 4 (Здача файлу): Збережи файл програми (.py) та прикріпи до відповіді."
        elif min_grade <= 9:
            s1 = f"• Крок 1 (Алгоритм): Проаналізуй умову «{title_clean}», визнач змінні та алгоритм розв'язку."
            s2 = f"• Крок 2 (Реалізація): {action_desc}. Напиши програмний код з дотриманням синтаксису мови."
            s3 = f"• Крок 3 (Тестування): Протестуй роботу програми на різних вхідних даних та виправ можливі помилки."
            s4 = f"• Крок 4 (Здача): Збережи вихідний код програми (.py) та відправ на перевірку."
        else:
            s1 = f"• Крок 1 (Постановка та архітектура): Формалізуй вимоги до програми «{title_clean}», вибери структури даних та алгоритм."
            s2 = f"• Крок 2 (Розробка коду): {action_desc}. Реалізуй логіку з дотриманням стандартів кодування та коментарями."
            s3 = f"• Крок 3 (Верифікація): Проведи тестування крайових випадків та переконайся у коректності роботи."
            s4 = f"• Крок 4 (Здача репозиторію/файлу): Завантаж підсумковий файл коду на платформу."

    elif task_type in ['table', 'database']:
        if min_grade <= 6:
            s1 = f"• Крок 1 (Підготовка): Відкрий програму для роботи з даними та створи новий файл до теми «{title_clean}»."
            s2 = f"• Крок 2 (Заповнення): {action_desc}. Внеси дані та налаштуй таблицю."
            s3 = f"• Крок 3 (Перевірка): Переконайся, що всі дані на своїх місцях і розрахунки правильні."
            s4 = f"• Крок 4 (Збереження): Збережи свій файл та відправ вчителю."
        elif min_grade <= 9:
            s1 = f"• Крок 1 (Структура): Ознайомся з даними для теми «{title_clean}» та визнач поля/колонки таблиці."
            s2 = f"• Крок 2 (Побудова та формули): {action_desc}. Заповни таблицю, застосуй формули або зв'язки."
            s3 = f"• Крок 3 (Контроль розрахунків): Перевір коректність обчислень, типів даних та форматування."
            s4 = f"• Крок 4 (Здача): Збережи підсумковий файл таблиці/БД і завантаж на перевірку."
        else:
            s1 = f"• Крок 1 (Проєктування): Проаналізуй модель даних та вимоги до завдання «{title_clean}»."
            s2 = f"• Крок 2 (Реалізація структури): {action_desc}. Налаштуй схему, формули, фільтрацію чи зв'язки."
            s3 = f"• Крок 3 (Валідація даних): Перевір цілісність даних, роботу формул і відсутність помилок."
            s4 = f"• Крок 4 (Фіксація результату): Сформуй підсумковий документ чи файл і надішли на перевірку."

    elif task_type == 'question_answer':
        s1 = f"• Крок 1 (Ознайомлення): Уважно прочитай усі запитання до теми «{title_clean}»."
        s2 = f"• Крок 2 (Пошук відповідей): Знайди точні відповіді у матеріалах уроку або підручнику."
        s3 = f"• Крок 3 (Формулювання): Запиши чіткі відповіді, обов'язково вказуючи номери запитань."
        s4 = f"• Крок 4 (Здача роботи): Перевір повноту своїх відповідей і відправ роботу на платформу."

    else:
        # Універсальний покроковий план практичної діяльності
        if min_grade <= 4:
            s1 = f"• Крок 1 (Подивись): Уважно роздивись завдання «{title_clean}» та інструкцію вчителя."
            s2 = f"• Крок 2 (Зроби): {action_desc}. Роби все не поспішаючи, крок за кроком."
            s3 = f"• Крок 3 (Перевір): Подивись на результат: чи все виконано охайно і без пропусків?"
            s4 = f"• Крок 4 (Здай вчителю): Збережи свій файл або зроби фото та відправ на перевірку. 🌟"
        elif min_grade <= 6:
            s1 = f"• Крок 1 (Підготовка): Відкрий тему «{title_clean}» та уважно прочитай вказівки вчителя."
            s2 = f"• Крок 2 (Виконання): {action_desc}. Виконуй дії послідовно за планом."
            s3 = f"• Крок 3 (Самоперевірка): Переконайся, що виконано всі вимоги завдання."
            s4 = f"• Крок 4 (Здача на платформу): Прикріпи файл виконаної роботи та надішли на перевірку."
        elif min_grade <= 9:
            s1 = f"• Крок 1 (Аналіз завдання): Опрацюй умови завдання «{title_clean}» та виділи ключові вимоги."
            s2 = f"• Крок 2 (Практична робота): {action_desc}. Дотримуйся логіки виконання та структуруй результат."
            s3 = f"• Крок 3 (Контроль якості): Перевір повноту виконання поставлених умов."
            s4 = f"• Крок 4 (Здача результату): Збережи підсумковий файл та завантаж на платформу."
        else:
            s1 = f"• Крок 1 (Постановка завдання та критерії): Опрацюй умови завдання «{title_clean}» та шкалу критеріїв."
            s2 = f"• Крок 2 (Практична реалізація): {action_desc}. Виконай роботу з дотриманням академічної доброчесності."
            s3 = f"• Крок 3 (Верифікація): Перевір якість отриманого результату та відсутність неточностей."
            s4 = f"• Крок 4 (Фіксація та здача): Сформуй підсумковий документ чи файл і надішли на перевірку."

    if no_submission_required:
        s4 = "• Крок 4 (Підсумок): Підготуйся продемонструвати результат на уроці."

    # 4. Блок «Що має бути в результаті»
    res_items = []
    res_items.append(f"Готовий результат: {deliverable.get('description', title_clean)}")
    if 'question_answer' in comp_types and task_type != 'question_answer':
        res_items.append("Відповіді на контрольні запитання")
    for rc in deliverable.get('required_components', []):
        if rc and rc not in res_items and len(rc) < 80:
            res_items.append(rc)
    if not deliverable.get('required_components') and requirements:
        for r in requirements[:3]:
            res_items.append(r)

    # 5. Блок «Перед здачею перевір»
    check_items = []
    if requirements:
        for r in requirements[:4]:
            check_items.append(f"Виконано вимогу: {r}")
    else:
        if task_type == 'presentation':
            check_items.append("Слайди містять необхідний матеріал та охайно оформлені")
            check_items.append("Усі слайди оформлено єдиним стилем та читабельним шрифтом")
        elif task_type == 'programming':
            check_items.append("Програма запускається без синтаксичних помилок")
            check_items.append("Результат роботи відповідає умові задачі")
        elif task_type == 'table':
            check_items.append("Дані внесені у відповідні комірки та формули працюють")
        elif task_type == 'question_answer':
            check_items.append("Надано відповіді на всі поставлені запитання")
        else:
            check_items.append("Робота повністю відповідає темі завдання")

    if 'question_answer' in comp_types and not any('запитан' in str(ci).lower() or 'відповід' in str(ci).lower() for ci in check_items):
        check_items.append("Надано відповіді на всі контрольні запитання")

    if no_submission_required:
        check_items.append("Результат готовий до демонстрації на уроці")
    else:
        check_items.append("Файл збережено під зрозумілою назвою та успішно прикріплено")

    # Збирання структури
    lines = [
        age_header,
        "",
        "Коротко: що потрібно зробити",
        short_summary,
    ]
    if has_youtube:
        lines.append("Спочатку переглянь відео, надане вчителем.")
    if has_links:
        lines.append("Скористайся посиланнями/матеріалами, наданими вчителем.")
    lines += [
        "",
        "Покроковий план виконання:",
        s1,
        s2,
        s3,
        s4,
        "",
        "Що має бути в результаті:",
    ]
    for ri in res_items[:4]:
        lines.append(f"- {ri}")

    lines.extend([
        "",
        "Перед здачею перевір:",
    ])
    for ci in check_items[:4]:
        lines.append(f"- {ci}")

    if generic_recs:
        lines.extend([
            "",
            "Корисні поради щодо якості:",
        ])
        for gr in generic_recs[:2]:
            lines.append(f"💡 {gr}")

    return "\n".join(lines)


def analyze_assignment_task_understanding(assignment, force_refresh=False, source_overrides=None) -> dict:
    """
    Аналізує навчальне завдання за допомогою ШІ та формує звіт для вчителя та учнів:
    - Тема, мета уроку та змістовий контекст
    - Адаптація роз'яснення під вік та клас учнів (target_audience, student_explanation)
    - Чіткий перелік та точна кількість виявлених обов'язкових практичних завдань
      (якщо вчитель вказав конкретний номер на кшталт «виконати вправа 2», аналізується ВИКЛЮЧНО це завдання)
    - Очікуваний результат та формат здачі від учнів
    - Шкала та правила оцінювання (НУШ: 100% = 10-12 б., 2 з 3 = 7-8 б., 1 з 3 = 4-5 б.,
      заборона зарахування однієї фрази за два різні завдання)
    - Педагогічні зауваження та поради вчителю
    """
    assignment_title = strip_html_tags(assignment.title or "")
    assignment_desc = strip_html_tags(assignment.description or "")
    subject_name = assignment.subject.name if assignment.subject else "Навчальний предмет"
    classes_str = ", ".join(c.name for c in assignment.classes.all()) or "Всі класи"
    custom_criteria = strip_html_tags(assignment.custom_criteria or "")

    grade_str, age_str = get_assignment_target_grades_and_ages(assignment)
    min_grade = get_assignment_min_grade(assignment)

    from .ai_context import (assignment_fingerprint, teacher_materials, ASSESSMENT_RULES,
                            strip_appended_zero_evidence_rule, system_prompt_is_boilerplate)
    fingerprint = assignment_fingerprint(assignment)
    if not force_refresh and assignment.ai_task_understanding:
        try:
            cached_data = json.loads(assignment.ai_task_understanding)
            if isinstance(cached_data, dict) and cached_data.get('_source_fingerprint') == fingerprint and cached_data.get('analysis_mode') == 'ai':
                cached_data = sanitize_ai_understanding_data(cached_data)
                cached_data = _redact_private_instruction_notes(
                    cached_data, getattr(assignment, 'teacher_ai_instructions', '') or '')
                cur_expl = cached_data.get('student_explanation') or ''
                if not cur_expl or len(cur_expl) < 50 or 'крок' not in cur_expl.lower():
                    cached_data['student_explanation'] = generate_age_appropriate_student_guide(
                        grade_str=cached_data.get('target_audience') or grade_str,
                        age_str=age_str,
                        min_grade=min_grade,
                        assignment_title=assignment_title,
                        assignment_desc=assignment_desc,
                        tasks_list=cached_data.get('tasks', []),
                        is_single_task=(cached_data.get('tasks_total_count') == 1),
                        no_submission_required=bool(getattr(assignment, 'no_submission_required', False)),
                        has_links=bool(getattr(assignment, 'link_url', '') or assignment.additional_links.exists()),
                        has_youtube=bool(getattr(assignment, 'youtube_url', '') or assignment.youtube_links.exists()),
                    )
                return {
                    'status': 'success',
                    'data': cached_data,
                    'cached': True,
                    'updated_at': timezone.localtime(assignment.ai_task_understanding_updated_at).strftime('%d.%m.%Y о %H:%M') if assignment.ai_task_understanding_updated_at else None
                }
        except Exception:
            pass

    primary, reference, inline_media, material_coverage = teacher_materials(
        assignment, force_refresh_links=force_refresh,
        path_overrides=(source_overrides or {}).get('assignment'))
    files_content_parts = primary + reference

    scope = resolve_assignment_scope(
        assignment_title=assignment_title,
        assignment_desc=assignment_desc,
        custom_criteria=custom_criteria,
        teacher_files_content=files_content_parts,
    )
    is_single_task = scope.get('is_single_complex_task', False)
    teacher_specific_task_nums = scope.get('teacher_specific_task_nums') or []
    extracted_qs = scope.get('task_questions') or []
    explicit_count = scope.get('assigned_task_count') or 1
    assigned_tasks_list = scope.get('assigned_tasks', [])

    prompt_lines = [
        ai_prompting.prompt_version_line(),
        *ai_prompting.language_rules(),
        "",
        f"ПРЕДМЕТ: {subject_name}",
        f"КЛАС: {classes_str} (орієнтовний вік учнів: {age_str}, {grade_str})",
        f"ТЕМА ЗАВДАННЯ: {assignment_title}",
        "ОПИС / ВКАЗІВКИ ВЧИТЕЛЯ:",
        ai_prompting.teacher_data_block('assignment_description', assignment_desc),
        ai_prompting.data_boundary_rule(),
    ]
    # P1-10: teacher_ai_instructions is private grading guidance. The
    # understanding report contains a student-facing explanation, so the notes
    # are deliberately NOT sent to this generation call.
    seen_rubrics = set()
    for class_group in assignment.classes.all():
        preset, grs = assignment.get_ai_policy(class_group)
        if preset:
            selected = [gr for gr in preset.get_gr_list() if not grs or gr['code'] in grs]
            prompt_lines.append(f"КРИТЕРІЇ КЛАСУ {class_group.name}: {preset.name}; тип: {preset.evaluation_type}; обрані ГР: {json.dumps(selected, ensure_ascii=False)}")
            if preset.pk in seen_rubrics:
                continue
            seen_rubrics.add(preset.pk)
            if not system_prompt_is_boilerplate(preset.system_prompt):
                # Stale factory defaults no longer bloat the understanding prompt.
                preset_guidance = strip_appended_zero_evidence_rule(preset.system_prompt)
                if preset_guidance:
                    prompt_lines.append(f'ВКАЗІВКИ ШАБЛОНУ {preset.name}:\n{preset_guidance}')
            prompt_lines.append(f'ДОКУМЕНТ КРИТЕРІЇВ {preset.name}:\n{preset.extracted_criteria_text}')
            rubric_path = ((source_overrides or {}).get('preset') or {}).get(str(preset.pk)) \
                or (preset.document_file.path if preset.document_file else '')
            if rubric_path and os.path.exists(rubric_path):
                from .ai_context import extract_file_evidence
                rubric = extract_file_evidence(rubric_path)
                prompt_lines.append((rubric['text'] or '') + '\n' + '\n'.join(rubric['limitations']))
                inline_media.extend(dict(item, source=f'Критерії класу {class_group.name}') for item in rubric['media'])

    if custom_criteria:
        prompt_lines.append(f"\nКРИТЕРІЇ ВЧИТЕЛЯ:\n{custom_criteria}")
    if files_content_parts:
        prompt_lines.append("\nПРИКРІПЛЕНІ НАВЧАЛЬНІ МАТЕРІАЛИ (ПРЕЗЕНТАЦІЇ, PDF, ДОКУМЕНТИ):")
        prompt_lines.extend(files_content_parts)

    if is_single_task and not teacher_specific_task_nums:
        task_desc_str = assigned_tasks_list[0]['description'] if assigned_tasks_list else (assignment_desc or assignment_title or "Комплексне завдання")
        prompt_lines.append(
            f"\n🎯 НАЙВИЩИЙ ПРІОРИТЕТ — ТОЧНИЙ ОБСЯГ ВІД ВЧИТЕЛЯ (SCOPE OF WORK):\n"
            f"Вчитель визначив завдання як ОДНЕ комплексне завдання/проєкт: «{task_desc_str}».\n"
            f"Прикріплені презентації чи файли є контекстом уроку. Окремі вправи зі слайдів НЕ є обов'язковими завданнями!\n"
            f"У полі 'tasks_total_count' обов'язково вкажи 1.\n"
            f"У масиві 'tasks' опиши САМЕ це обов'язкове комплексне завдання (num: 1, title: «{task_desc_str[:80]}»)."
        )
    elif teacher_specific_task_nums:
        nums_str = ", ".join(str(n) for n in teacher_specific_task_nums)
        prompt_lines.append(
            f"\n🎯 НАЙВИЩИЙ ПРІОРИТЕТ — ТОЧНИЙ ОБСЯГ ВІД ВЧИТЕЛЯ (TEACHER SCOPE):\n"
            f"Вчитель у полі «Що потрібно зробити» ЯВНО вказав виконати КОНКРЕТНЕ ЗАВДАННЯ: № {nums_str}.\n"
            f"Прикріплені презентації чи файли можуть містити інші вправи чи завдання, але вони є ЛИШЕ матеріалом уроку / теоретичною основою.\n"
            f"Учні зобов'язані виконати ВИКЛЮЧНО вказані вчителем завдання (№ {nums_str})!\n"
            f"У полі 'tasks_total_count' вкажи {len(teacher_specific_task_nums)}.\n"
            f"У масиві 'tasks' опиши САМЕ це обов'язкове завдання № {nums_str} (збережи формулювання та контекст із прикріплених матеріалів)."
        )
    elif explicit_count > 0:
        prompt_lines.append(f"\n⚠️ ВКАЗІВКА ВЧИТЕЛЯ ЩОДО ОБСЯГУ: Вчитель чітко зазначив обов'язкову кількість завдань: {explicit_count}.")

    if min_grade <= 4:
        age_tone_guide = (
            f"УЧНІ ПОЧАТКОВОЇ ШКОЛИ ({grade_str}, {age_str}):\n"
            f"- Мова має бути максимально простою, доброзичливою, без дорослих наукових термінів.\n"
            f"- Звертайся до дитини тепло та підбадьорливо.\n"
            f"- Опиши дуже прості кроки: що відкрити/роздивитись, яку дію зробити, що сфотографувати або показати батькам і вчителю."
        )
    elif min_grade <= 6:
        age_tone_guide = (
            f"УЧНІ 5–6 КЛАСІВ НУШ ({grade_str}, {age_str}):\n"
            f"- Доступна, жива мова молодших підлітків, дружній тон турботливого наставника.\n"
            f"- Складні поняття пояснюй простими словами на зрозумілих життєвих прикладах.\n"
            f"- Чіткі пронумеровані кроки дій (Крок 1, Крок 2...): що відкрити, які дії виконати, як підписати роботу і що здати."
        )
    elif min_grade <= 9:
        age_tone_guide = (
            f"УЧНІ 7–9 КЛАСІВ ({grade_str}, {age_str}):\n"
            f"- Структурована, ділова і зрозуміла мова, практичний підхід.\n"
            f"- Покроковий алгоритм розв'язку або виконання практичної роботи (Крок 1, Крок 2...).\n"
            f"- Акцент на самоконтролі, охайності та дотриманні вимог вчителя."
        )
    else:
        age_tone_guide = (
            f"СТАРШОКЛАСНИКИ ({grade_str}, {age_str}):\n"
            f"- Дорослий, професійний, партнерський тон.\n"
            f"- Чіткий алгоритм реалізації проєкту/практичної роботи (Крок 1 — аналіз структури, Крок 2 — реалізація, Крок 3 — верифікація та відповіді на питання, Крок 4 — здача файлу).\n"
            f"- Акцент на критеріях якості НУШ, цілісності результатів та обґрунтованості висновків."
        )

    prompt_lines.append(
        f"\n👶 ВРАХУВАННЯ ВІКУ ТА КЛАСУ УЧНІВ ({grade_str}, вік: {age_str}):\n"
        f"{age_tone_guide}\n\n"
        f"ОБОВ'ЯЗКОВА ВИМОГА ДО ПОЛЯ 'student_explanation':\n"
        f"1. Сформулюй покроковий, доступний і доброзичливий опис того, що САМЕ вимагається від учня, "
        f"мовою, строго адаптованою для учнів {grade_str} ({age_str}).\n"
        f"2. Опис ОБОВ'ЯЗКОВО має бути структурований по кроках (Крок 1, Крок 2, Крок 3...), щоб дитина точно розуміла послідовність дій:\n"
        f"   - Крок 1: Що відкрити, прочитати або підготувати.\n"
        f"   - Крок 2: Які конкретно практичні дії виконати.\n"
        f"   - Крок 3: Як оформити роботу і що перевірити перед здачею.\n"
        f"   - Крок 4: Що саме прикріпити та здати на платформу.\n"
        f"3. КАТЕГОРИЧНО ЗАБОРОНЕНО використовувати HTML-теги (<span...>, <u>, <b> тощо) або фрагменти коду розмітки — тільки чистий текст!\n"
    )

    prompt_lines.append(
        "\nЗАВДАННЯ ДЛЯ ТЕБЕ (ЕКСПЕРТНИЙ АНАЛІЗ ЗАВДАННЯ):\n"
        "1. Уважно прочитай опис та проаналізуй усі прикріплені матеріали (слайди презентацій чи сторінки PDF).\n"
        "2. Відрізняй теоретичні слайди (поняття, вступні тези, списки означень) від РЕАЛЬНИХ практичних завдань для учнів.\n"
        "3. Визнач кількість обов'язкових завдань та деталізуй кожне з них (враховуючи вказівку вчителя).\n"
        "4. Сформулюй роз'яснення для учнів відповідно до їхнього віку та класу.\n"
        "5. Опиши вимоги до зданої роботи та шкалу оцінювання за критеріями НУШ.\n"
        "6. Поверни виключно валідний JSON згідно зі схемою."
    )

    system_instruction = (
        "Ти — провідний експерт-методист та педагогічний ШІ шкільної платформи (НУШ).\n"
        "Твоя мета — проаналізувати опубліковане вчителем завдання та сформувати звіт:\n"
        "- чітко вказати тему, мету уроку та цільову аудиторію (клас, вік учнів);\n"
        "- обов'язково скласти детальне покрокове роз'яснення для дитини відповідно до її віку та класу (student_explanation) з чіткими етапами (Крок 1, Крок 2...), пояснюючи простою і зрозумілою для учнів цього віку мовою, що саме потрібно зробити;\n"
        "- ЖОДНОГО HTML-тегу в полях JSON (усі значення мають бути чистим текстом без <span...>, <u>, <b> тощо);\n"
        "- якщо вчитель вказав конкретний номер завдання/вправи (наприклад «виконати вправа 2»), у звіті зафіксувати ЛИШЕ це завдання (tasks_total_count = 1), не вимагаючи виконання інших завдань з файлу;\n"
        "- перелічити кожне виявлене завдання з джерелом (наприклад, «Слайд 18 презентації»);\n"
        "- роз'яснити вимоги до оформлення та шкалу оцінювання;\n"
        "- надати корисні поради вчителю.\n"
        "Обов'язково повертай JSON за вказаною схемою:\n"
        "{\n"
        '  "topic_and_goal": "Короткий опис теми та мети роботи",\n'
        f'  "target_audience": "{grade_str} ({age_str})",\n'
        '  "student_explanation": "Зрозуміле для учнів цього віку покрокове пояснення того, що вимагається виконати і здати (Крок 1: ..., Крок 2: ...)",\n'
        '  "tasks_source_info": "Звідки витягнуто завдання (наприклад: Слайд 18 презентації)",\n'
        '  "tasks_total_count": 1,\n'
        '  "is_choice_based": false,\n'
        '  "tasks": [\n'
        '    {\n'
        '      "num": 1,\n'
        '      "title": "Назва завдання",\n'
        '      "source": "Матеріали уроку",\n'
        '      "expected_actions": "Що учень має зробити (покроково без HTML-тегів)",\n'
        '      "expected_submission": "Що має бути у відповіді"\n'
        '    }\n'
        '  ],\n'
        '  "task_type": "bulletin/document/presentation/spreadsheet/code/database/scratch/practical/question_answer",\n'
        '  "deliverable": {"type": "тип створеного учнем результату, не файла умови", "description": "що створити", "format": "формат за вимогами"},\n'
        '  "teacher_requirements": ["тільки реальні вимоги вчителя або заданої вправи"],\n'
        '  "questions_expected": false,\n'
        '  "submission_format_expected": "Вимоги до формату здачі",\n'
        '  "grading_breakdown": {\n'
        '    "full_completion": "Повне виконання за критеріями вчителя",\n'
        '    "partial_two_tasks": "Як зараховується часткове виконання за критеріями",\n'
        '    "partial_one_task": "Які результати зараховуються на початковому рівні",\n'
        '    "rules": ["Правило 1", "Правило 2"]\n'
        '  },\n'
        '  "teacher_recommendations": ["Порада 1"]\n'
        "}"
    )

    settings = get_ai_settings()
    act_provider, act_key, act_model, act_url, is_backup_active = settings.get_active_config()

    attempts_configs = settings.get_request_configs()

    result_data = None
    if attempts_configs:
        for config in attempts_configs:
            act_provider, act_key, act_url, target_m = config['provider'], config['api_key'], config['custom_url'], config['model']
            try:
                thinking_budget_val = 0 if ('flash' in str(target_m).lower() and act_provider == 'gemini') else None
                status_code, raw_text, err_msg, raw_data = call_ai_api(
                    prompt_text="\n".join(prompt_lines),
                    system_prompt=system_instruction + "\n" + ASSESSMENT_RULES + "\nЦе пояснення завдання, не оцінка роботи. Не вигадуй розбаловку: відтворюй критерії вчителя, без універсальних штрафів за кількість вправ.",
                    inline_media=inline_media,
                    provider=act_provider,
                    api_key=act_key,
                    model_name=target_m,
                    custom_url=act_url,
                    temperature=0.2,
                    max_output_tokens=4500,
                    action='task_understanding',
                    timeout=90 if act_provider == 'custom' else 40,
                    json_mode=True,
                    thinking_budget=thinking_budget_val
                )
                if status_code == 200 and raw_text:
                    parsed = extract_json_from_text(raw_text)
                    if isinstance(parsed, dict) and 'tasks_total_count' in parsed:
                        result_data = sanitize_ai_understanding_data(parsed)
                        result_data['analysis_mode'] = 'ai'
                        from .ai_context import cohere_task_guide
                        result_data = cohere_task_guide(result_data, assignment, teacher_specific_task_nums)
                        break
            except Exception:
                pass

        if result_data:
            # Гарантуємо наявність target_audience та якісного student_explanation
            result_data.setdefault('target_audience', f"{grade_str} ({age_str})")
            result_data.setdefault('task_type', scope.get('task_type', 'practical'))
            result_data.setdefault('deliverable', scope.get('deliverable', {}))
            result_data.setdefault('questions_expected', scope.get('questions_expected', False))
            current_expl = strip_html_tags(result_data.get('student_explanation') or "")
            if not current_expl or len(current_expl) < 50 or "крок" not in current_expl.lower():
                result_data['student_explanation'] = generate_age_appropriate_student_guide(
                    grade_str=grade_str,
                    age_str=age_str,
                    min_grade=min_grade,
                    assignment_title=assignment_title,
                    assignment_desc=assignment_desc,
                    tasks_list=result_data.get('tasks', []),
                    is_single_task=is_single_task,
                    task_interpretation=scope.get('task_interpretation'),
                    no_submission_required=bool(getattr(assignment, 'no_submission_required', False)),
                    has_links=bool(getattr(assignment, 'link_url', '') or assignment.additional_links.exists()),
                    has_youtube=bool(getattr(assignment, 'youtube_url', '') or assignment.youtube_links.exists()),
                )
            else:
                result_data['student_explanation'] = current_expl
            # Суворий пріоритет обсягу завдань від вчителя
            if teacher_specific_task_nums or is_single_task:
                result_data['tasks_total_count'] = scope.get('assigned_task_count', 1)
            result_data.setdefault('task_type', scope.get('task_type', 'practical'))
            result_data.setdefault('deliverable', scope.get('deliverable', {}))
            result_data.setdefault('questions_expected', scope.get('questions_expected', False))
            result_data.setdefault('task_interpretation', scope.get('task_interpretation', {}))
            result_data.setdefault('teacher_requirements', scope.get('task_interpretation', {}).get('teacher_requirements', []))
            result_data.setdefault('final_task_understanding', scope.get('final_task_understanding', {}))
            result_data.setdefault('teacher_intent', scope.get('teacher_intent', {}))
            result_data.setdefault('task_understanding_confidence', None)
            result_data.setdefault('ambiguities', scope.get('ambiguities', []))

            if is_single_task and not teacher_specific_task_nums:
                if isinstance(result_data.get('tasks'), list) and len(result_data['tasks']) > 1:
                    result_data['tasks'] = [{
                        'num': 1,
                        'title': assignment_title or 'Комплексне завдання',
                        'source': 'Опис завдання вчителя',
                        'expected_actions': assignment_desc or 'Виконати роботу над завданням/проєктом',
                        'expected_submission': 'Готова робота у відповідному форматі'
                    }]

    # Якщо ШІ API недоступне або повернуло некоректну відповідь — генеруємо якісний структурний звіт на основі видобутих даних
    if not result_data or not isinstance(result_data, dict):
        task_interpretation = scope.get('task_interpretation') or {}
        task_type = scope.get('task_type') or 'practical'
        deliverable = scope.get('deliverable') or {}
        questions_expected = scope.get('questions_expected', False)
        total_cnt = scope.get('assigned_task_count', 1)
        assigned_tasks_scope = scope.get('assigned_tasks', [])

        if teacher_specific_task_nums:
            tasks_list = []
            for num in teacher_specific_task_nums:
                found_q = None
                for q in extracted_qs:
                    if re.search(rf'(?:\b(?:завдан[а-яіїє]*|вправ[а-яіїє]*|пункт[а-яіїє]*|номер[а-яіїє]*)\b|(?:завд|впр|ном)\b\.?|\bп\.\s*|№)\s*(?:№\s*)?{num}\b', q, re.IGNORECASE):
                        found_q = q
                        break
                clean_q = strip_html_tags(found_q or "").strip()
                # Видаляємо нумерацію на початку рядка: "1. ", "• "
                clean_q = re.sub(r'^(?:[•\-\*]?\s*(?:(?:\d+|[IVXLCDM]+)[\.\)\–\—\-]|(?:питання|завдання|вправа|відповідь|номер|№)\s*\d+[\.\:\)\–\—\-]?))\s*', '', clean_q, flags=re.IGNORECASE).strip()
                # Видаляємо префікси на кшталт «Виконати вправу 3»
                clean_q = re.sub(rf'^(?:виконати|зробити)\s+(?:вправ[а-яіїє]*|завдан[а-яіїє]*|пункт[а-яіїє]*|номер[а-яіїє]*|№)?\s*{num}\s*[\.\:\–\—\-]?\s*', '', clean_q, flags=re.IGNORECASE).strip()
                # Видаляємо дубльовані назви «Вправа 3»
                clean_q = re.sub(rf'^(?:вправ[а-яіїє]*|завдан[а-яіїє]*|пункт[а-яіїє]*|номер[а-яіїє]*|№)\s*{num}\s*[\.\:\–\—\-]?\s*', '', clean_q, flags=re.IGNORECASE).strip()
                clean_q = clean_q.strip(' .,:;-')

                is_ex = "вправ" in (assignment_desc or "").lower()
                task_term = f"вправу {num}" if is_ex else f"завдання {num}"

                if clean_q and len(clean_q) > 3 and clean_q.lower() not in ['виконати', 'виконати вправу', 'виконати завдання', 'зробити']:
                    actions_desc = f"Виконати {task_term}: {clean_q}"
                else:
                    actions_desc = f"Виконати {task_term} відповідно до інструкцій вчителя та прикріплених матеріалів"

                tasks_list.append({
                    "num": num,
                    "title": f"Вправа {num}" if is_ex else f"Завдання {num}",
                    "source": "Вказівка вчителя та прикріплені матеріали",
                    "expected_actions": actions_desc,
                    "expected_submission": deliverable.get('format') or "Виконана робота відповідно до умови"
                })
        elif is_single_task or len(assigned_tasks_scope) == 1:
            at = assigned_tasks_scope[0] if assigned_tasks_scope else {}
            tasks_list = [{
                "num": 1,
                "title": assignment_title or at.get('description', 'Комплексне завдання')[:60],
                "source": "Опис завдання вчителя",
                "expected_actions": at.get('description') or assignment_desc[:300] or "Виконати завдання/проєкт згідно з інструкцією",
                "expected_submission": deliverable.get('format') or "Готова робота у відповідному форматі"
            }]
        elif assigned_tasks_scope:
            tasks_list = []
            for idx, at in enumerate(assigned_tasks_scope, 1):
                clean_q = strip_html_tags(at.get('description', '')).strip()
                clean_q = re.sub(r'^(?:[•\-\*]?\s*(?:(?:\d+|[IVXLCDM]+)[\.\)\–\—\-]|(?:питання|завдання|вправа|відповідь|номер|№)\s*\d+[\.\:\)\–\—\-]?))\s*', '', clean_q, flags=re.IGNORECASE).strip()
                tasks_list.append({
                    "num": at.get('task_num') or idx,
                    "title": f"Завдання {at.get('task_num') or idx}",
                    "source": "Вказівка вчителя / матеріали завдання",
                    "expected_actions": clean_q or f"Виконати завдання {idx}",
                    "expected_submission": deliverable.get('format') or "Відповідь або виконаний файл відповідно до умови"
                })
        else:
            tasks_list = [{
                "num": 1,
                "title": assignment_title or "Навчальне завдання",
                "source": "Опис завдання",
                "expected_actions": assignment_desc[:300] if assignment_desc else "Виконати завдання згідно з інструкцією",
                "expected_submission": deliverable.get('format') or "Здана робота у відповідному форматі"
            }]

        student_guide_text = generate_age_appropriate_student_guide(
            grade_str=grade_str,
            age_str=age_str,
            min_grade=min_grade,
            assignment_title=assignment_title,
            assignment_desc=assignment_desc,
            tasks_list=tasks_list,
            is_single_task=is_single_task,
            task_interpretation=task_interpretation,
            no_submission_required=bool(getattr(assignment, 'no_submission_required', False)),
            has_links=bool(getattr(assignment, 'link_url', '') or assignment.additional_links.exists()),
            has_youtube=bool(getattr(assignment, 'youtube_url', '') or assignment.youtube_links.exists()),
        )

        if not questions_expected:
            submission_format = deliverable.get('format') or "Файл створеної роботи відповідно до вказівок вчителя"
            teacher_recs = [
                f"Завдання має тип «{task_type}». Оцінюйте якість створеного результату ({deliverable.get('description', '')}), його структуру та зміст.",
                "Не вимагайте від учнів відповідей на запитання, якщо завдання полягає у створенні файлу або практичного результату."
            ]
            rules_list = [
                "Оцінюється безпосередньо якість зданого файлу/продукту та виконання вимог вчителя.",
                "Відсутність текстового формату «питання-відповідь» не є підставою для зниження оцінки для цього типу завдання."
            ]
        else:
            submission_format = "Відповіді на запитання у документі або на фото зошита"
            teacher_recs = [
                "Умова містить конкретні запитання. Нагадуйте учням нумерувати свої відповіді у форматі «питання-відповідь»."
            ]
            rules_list = [
                "Кожне запитання вимагає окремої відповіді. Одне речення не зараховується за два завдання.",
                "Часткове виконання оцінюється за відповідними критеріями вчителя."
            ]

        result_data = {
            "topic_and_goal": f"{assignment_title}. {subject_name}, {classes_str}.",
            "target_audience": f"{grade_str} ({age_str})",
            "task_type": task_type,
            "deliverable": deliverable,
            "questions_expected": questions_expected,
            "task_interpretation": task_interpretation,
            "teacher_requirements": task_interpretation.get('teacher_requirements', []),
            "final_task_understanding": scope.get('final_task_understanding') or {},
            "teacher_intent": scope.get('teacher_intent') or {},
            "task_understanding_confidence": scope.get('task_understanding_confidence', 1.0),
            "ambiguities": scope.get('ambiguities', []),
            "student_explanation": student_guide_text,
            "tasks_source_info": "Умова та прикріплені матеріали завдання",
            "tasks_total_count": total_cnt,
            "is_choice_based": False,
            "tasks": tasks_list,
            "submission_format_expected": submission_format,
            "grading_breakdown": {
                "full_completion": "Якісне виконання за критеріями вчителя; точну розбаловку потрібно уточнити.",
                "partial_two_tasks": "Зараховуються виконані вимоги за відповідними критеріями.",
                "partial_one_task": "Бал визначає якість підтверджених результатів, а не кількість файлів.",
                "rules": rules_list
            },
            "teacher_recommendations": teacher_recs
        }

    result_data.setdefault('analysis_mode', 'local')
    result_data['_source_fingerprint'] = fingerprint
    result_data['material_coverage'] = material_coverage
    if result_data['analysis_mode'] == 'local':
        result_data['teacher_recommendations'].append('ШІ недоступний: це попереднє локальне пояснення. Візуальну умову потрібно уточнити у вчителя.')
    # P1-10: private teacher notes must not be saved into the dialog data.
    result_data = _redact_private_instruction_notes(
        result_data, getattr(assignment, 'teacher_ai_instructions', '') or '')
    # Фінальна санітизація всіх полів від будь-яких залишків HTML-розмітки
    result_data = sanitize_ai_understanding_data(result_data)

    # Зберігаємо результат в базі даних
    try:
        from django.utils import timezone
        assignment.ai_task_understanding = json.dumps(result_data, ensure_ascii=False, indent=2)
        assignment.ai_task_understanding_updated_at = timezone.now()
        assignment.save(update_fields=['ai_task_understanding', 'ai_task_understanding_updated_at'])
    except Exception:
        pass

    return {
        'status': 'success',
        'data': result_data,
        'cached': False,
        'updated_at': timezone.localtime(assignment.ai_task_understanding_updated_at).strftime('%d.%m.%Y о %H:%M') if assignment.ai_task_understanding_updated_at else None
    }


_CRIT_STOP_WORDS = frozenset({
    'та', 'і', 'й', 'в', 'у', 'з', 'із', 'до', 'на', 'по', 'для', 'за', 'що', 'як',
    'або', 'це', 'цей', 'ця', 'ці', 'той', 'того', 'так', 'які', 'який', 'яка',
    'яке', 'від', 'при', 'без', 'під', 'над', 'між', 'через', 'може', 'бути', 'має',
})
_CRIT_SUFFIXES = (
    'ування', 'ювання', 'ання', 'ення', 'ями', 'ами', 'ів', 'їв', 'ей',
    'ам', 'ям', 'ах', 'ях', 'ом', 'ем', 'ою', 'ею', 'ий', 'ій',
    'а', 'я', 'у', 'ю', 'и', 'і', 'е', 'о',
)


def crit_tokens(text):
    """Токени критерію з простою нормалізацією українських закінчень."""
    tokens = set()
    for raw in re.findall(r'[^\W_]+', str(text or '').casefold()):
        if len(raw) < 2 or raw in _CRIT_STOP_WORDS:
            continue
        stem = raw
        for suffix in _CRIT_SUFFIXES:
            if stem.endswith(suffix) and len(stem) - len(suffix) >= 3:
                stem = stem[:-len(suffix)]
                break
        if len(stem) >= 2:
            tokens.add(stem)
    return tokens


def _crit_text(value):
    return re.sub(r'\s+', ' ', str(value or '').casefold()).strip()


def best_criteria_match(plan_name, raw_results, used_indices=None):
    """Індекс найкращого рядка ``criteria_results`` для критерію плану.

    Спочатку — безпечний точний/підрядковий збіг для назв довжиною ≥3.
    Далі — Jaccard за нормалізованими токенами: потрібно ≥2 спільні токени
    та коефіцієнт ≥0.6 (або повний збіг одного токена). Це відсікає хибні
    збіги на кшталт «цикли»/«умови», але знаходить «теги»/«тегів».
    """
    used = used_indices or set()
    if not isinstance(raw_results, list):
        return None
    target = _crit_text(plan_name)
    if not target:
        return None
    for idx, row in enumerate(raw_results):
        if idx in used or not isinstance(row, dict):
            continue
        candidate = _crit_text(row.get('criterion') or row.get('title') or '')
        if not candidate:
            continue
        if target == candidate or (len(target) >= 3 and (target in candidate or candidate in target)):
            return idx
    target_tokens = crit_tokens(target)
    if not target_tokens:
        return None
    best_idx, best_score = None, 0.0
    for idx, row in enumerate(raw_results):
        if idx in used or not isinstance(row, dict):
            continue
        candidate_tokens = crit_tokens(row.get('criterion') or row.get('title') or '')
        if not candidate_tokens:
            continue
        intersection = target_tokens & candidate_tokens
        if not intersection:
            continue
        union = target_tokens | candidate_tokens
        score = len(intersection) / len(union) if union else 0.0
        min_len = min(len(target_tokens), len(candidate_tokens))
        overlap_min = len(intersection) / min_len if min_len else 0.0
        single_exact = (len(target_tokens) == 1 and len(candidate_tokens) == 1
                        and len(intersection) == 1)
        if ((len(intersection) >= 2 and score >= 0.6)
                or (len(intersection) >= 3 and overlap_min >= 0.6 and score >= 0.45)
                or single_exact):
            if score > best_score:
                best_idx, best_score = idx, score
    return best_idx
