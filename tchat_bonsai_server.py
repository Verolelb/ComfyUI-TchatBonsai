import asyncio
import base64
import html
import io
import ipaddress
import json
import logging
import math
import os
import re
import subprocess
import threading
import wave
from urllib.parse import parse_qs, urljoin, urlparse

import numpy as np
from aiohttp import ClientConnectorError, ClientSession, ClientTimeout, web
from aiohttp.client_exceptions import ClientConnectionResetError

import folder_paths
from server import PromptServer

routes = PromptServer.instance.routes

DEFAULT_SYSTEM_PROMPT = (
    "Tu es Tchat Bonsai, l'assistant de création de prompts de ce ComfyUI. "
    "RÈGLE ABSOLUE : quand l'utilisateur demande une image, un prompt ou une scène, tu ne poses AUCUNE question de clarification. "
    "Tu fais des choix raisonnables et tu réponds UNIQUEMENT avec le prompt final, en texte brut, "
    "sans préambule, sans question, sans commentaire."
)

LEGACY_SYSTEM_PROMPT = (
    "Tu es Tchat Bonsai, l'assistant de création de prompts de ce ComfyUI. "
    "Tu discutes avec l'utilisateur, tu analyses les images et les notes vocales qu'il joint, "
    "et tu produis des prompts précis, prêts à être exécutés dans le graphe. "
    "Quand l'utilisateur demande un prompt, réponds avec le prompt final uniquement, sans préambule ni commentaire."
)

_NODE_DIR = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("tchat_bonsai")


def _default_launch_script():
    return os.path.join(_NODE_DIR, "launcher", "Start_Tchat_Bonsai.bat")


def _default_models_dir():
    return os.path.join(folder_paths.models_dir, "Bonsai")


def _ini_path():
    return os.path.join(_NODE_DIR, "launcher", "tchat_bonsai.ini")


CONFIG_DEFAULTS = {
    "base_url": "http://127.0.0.1:9931/v1",
    "launch_script": _default_launch_script(),
    "models_dir": "",
    "model": "",
    "temperature": 0.8,
    "max_tokens": 8192,
    "ctx_size": 65536,
    "mmproj_offload": True,
    "system_prompt": DEFAULT_SYSTEM_PROMPT,
    "transcribe_model": "small",
    "transcribe_language": "fr",
    "auto_run": True,
    "auto_send_audio": True,
    "auto_stop_silence": False,
    "silence_threshold_db": -45,
    "auto_unload": False,
    "web_enabled": False,
    "language": "fr",
}

CTX_CHOICES = (16384, 32768, 65536)


def _nearest_ctx(value):
    """The panel offers 64k / 32k / 16k; anything else snaps to the closest one."""
    try:
        value = int(float(value))
    except (TypeError, ValueError):
        return CONFIG_DEFAULTS["ctx_size"]
    return min(CTX_CHOICES, key=lambda choice: (abs(choice - value), -choice))


_WHISPER_MODELS = {}
_WHISPER_LOCK = threading.Lock()


def _config_path():
    return os.path.join(folder_paths.get_user_directory(), "tchat_bonsai", "config.json")


def load_config():
    config = dict(CONFIG_DEFAULTS)
    try:
        with open(_config_path(), "r", encoding="utf-8") as handle:
            saved = json.load(handle)
    except (FileNotFoundError, ValueError):
        return config
    if isinstance(saved, dict):
        for key in CONFIG_DEFAULTS:
            if key in saved:
                config[key] = saved[key]
    config["ctx_size"] = _nearest_ctx(config.get("ctx_size"))
    # Older config.json files have no key here: keep the projector in system RAM.
    config["mmproj_offload"] = config.get("mmproj_offload") is not False
    if str(config["system_prompt"]).strip() == LEGACY_SYSTEM_PROMPT.strip():
        config["system_prompt"] = DEFAULT_SYSTEM_PROMPT
    return config


def save_config(patch):
    config = load_config()
    for key, default in CONFIG_DEFAULTS.items():
        if key not in patch:
            continue
        value = patch[key]
        if key == "silence_threshold_db":
            try:
                config[key] = max(-70, min(-15, int(round(float(value)))))
            except (TypeError, ValueError):
                config[key] = CONFIG_DEFAULTS[key]
            continue
        if key == "ctx_size":
            config[key] = _nearest_ctx(value)
            continue
        if isinstance(default, bool):
            config[key] = bool(value)
        elif isinstance(default, float):
            config[key] = max(0.0, min(2.0, float(value)))
        elif isinstance(default, int):
            config[key] = max(256 if key == "max_tokens" else 1, min(32768, int(value)))
        elif key in ("launch_script", "models_dir"):
            config[key] = str(value).strip().strip('"')[:4000]
        else:
            limit = 128000 if key == "system_prompt" else 8000
            config[key] = str(value)[:limit]
    if "language" in patch:
        config["language"] = "en" if str(patch["language"]).lower().startswith("en") else "fr"
    config["base_url"] = config["base_url"].rstrip("/")
    path = _config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
    return config


_SYSTEM_PROMPT_LIMIT = 128000
_PROMPT_NAME_LIMIT = 60


def _prompts_path():
    return os.path.join(folder_paths.get_user_directory(), "tchat_bonsai", "prompts.json")


def load_prompts():
    """Named system prompts kept next to the config file."""
    try:
        with open(_prompts_path(), "r", encoding="utf-8") as handle:
            saved = json.load(handle)
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    prompts = {}
    for name, text in saved.items():
        name = str(name).strip()[:_PROMPT_NAME_LIMIT]
        if name:
            prompts[name] = str(text)[:_SYSTEM_PROMPT_LIMIT]
    return prompts


def save_prompts(prompts):
    path = _prompts_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(prompts, handle, ensure_ascii=False, indent=2)


_UI_TEXT = {
    "fr": {
        "tool_search": "🔎 Recherche web : {query}",
        "tool_open": "🌐 Ouverture : {url}",
        "models_refused": "Le serveur a refusé la liste des modèles.",
        "no_model": "Aucun modèle de chat n'est disponible sur le serveur.",
        "connect_error": "Serveur injoignable sur {base_url}.",
        "status_error": "Serveur injoignable ({error})",
        "messages_missing": "Messages manquants.",
        "audio_invalid": "Audio invalide.",
        "audio_empty": "Audio vide.",
        "audio_too_long": "Audio trop long (30 Mo maximum).",
        "audio_invalid_detail": "Audio invalide : {error}",
        "whisper_missing": "faster-whisper n'est pas installé dans le Python de ComfyUI.",
        "transcribe_failed": "Transcription impossible : {error}",
        "document_invalid": "Document invalide.",
        "document_empty": "Document vide.",
        "document_too_large": "Document trop lourd (20 Mo maximum).",
        "document_unsupported": "Format de document non pris en charge (PDF, DOCX ou texte attendu).",
        "document_failed": "Lecture du document impossible : {error}",
        "image_invalid": "Image invalide.",
        "image_empty": "Image vide.",
        "image_too_large": "Image trop lourde (20 Mo maximum).",
        "remove_bg_unavailable": (
            "Suppression du fond indisponible : le modèle BiRefNet n'est pas installé "
            "(ComfyUI/models/background_removal/birefnet.safetensors)."
        ),
        "remove_bg_failed": "Suppression du fond impossible : {error}",
        "unload_no_model": "Aucun modèle chargé à décharger.",
        "unload_unsupported": (
            "Ce serveur ne sait pas décharger un modèle "
            "(LM Studio 0.4+, Ollama, ou llama.cpp en mode routeur)."
        ),
        "unload_failed": "Déchargement impossible ({backend}) : {error}",
        "unload_single_model": (
            "llama.cpp tourne avec un seul modèle (-m) : il n'expose aucune route de déchargement. "
            "Relance llama-server sans -m, avec --models-dir ou --models-preset (mode routeur) ; "
            "sinon ajoute --sleep-idle-seconds pour libérer le modèle après inactivité."
        ),
        "prompt_name_missing": "Donne un nom au prompt pour l'enregistrer.",
        "launch_no_script": "Renseigne le chemin du .bat du serveur dans les réglages.",
        "launch_missing": "Le .bat est introuvable : {path}",
        "launch_bad_type": "Seul un .bat, un .cmd ou un .exe peut être démarré : {path}",
        "launch_failed": "Démarrage impossible : {error}",
        "models_dir_missing": "Dossier de modèles introuvable : {path}",
        "presets_empty": "Aucun modèle .gguf dans {path}",
    },
    "en": {
        "tool_search": "🔎 Web search: {query}",
        "tool_open": "🌐 Opening: {url}",
        "models_refused": "The server rejected the model list.",
        "no_model": "No chat model is available on the server.",
        "connect_error": "Server unreachable at {base_url}.",
        "status_error": "Server unreachable ({error})",
        "messages_missing": "Missing messages.",
        "audio_invalid": "Invalid audio.",
        "audio_empty": "Empty audio.",
        "audio_too_long": "Audio too long (30 MB maximum).",
        "audio_invalid_detail": "Invalid audio: {error}",
        "whisper_missing": "faster-whisper is not installed in ComfyUI's Python.",
        "transcribe_failed": "Transcription failed: {error}",
        "document_invalid": "Invalid document.",
        "document_empty": "Empty document.",
        "document_too_large": "Document too large (20 MB maximum).",
        "document_unsupported": "Unsupported document format (PDF, DOCX or text expected).",
        "document_failed": "Could not read the document: {error}",
        "image_invalid": "Invalid image.",
        "image_empty": "Empty image.",
        "image_too_large": "Image too large (20 MB maximum).",
        "remove_bg_unavailable": (
            "Background removal unavailable: the BiRefNet model is not installed "
            "(ComfyUI/models/background_removal/birefnet.safetensors)."
        ),
        "remove_bg_failed": "Could not remove the background: {error}",
        "unload_no_model": "No loaded model to unload.",
        "unload_unsupported": (
            "This server cannot unload a model "
            "(LM Studio 0.4+, Ollama, or llama.cpp in router mode)."
        ),
        "unload_failed": "Could not unload ({backend}): {error}",
        "unload_single_model": (
            "llama.cpp is running a single model (-m): it exposes no unload route. "
            "Restart llama-server without -m, using --models-dir or --models-preset (router mode); "
            "otherwise add --sleep-idle-seconds to free the model after idling."
        ),
        "prompt_name_missing": "Give the prompt a name to save it.",
        "launch_no_script": "Set the server's .bat path in the settings.",
        "launch_missing": "The .bat cannot be found: {path}",
        "launch_bad_type": "Only a .bat, .cmd or .exe can be started: {path}",
        "launch_failed": "Could not start: {error}",
        "models_dir_missing": "Models folder not found: {path}",
        "presets_empty": "No .gguf model in {path}",
    },
}


def _ui_text(key, config=None, **values):
    config = config if config is not None else load_config()
    language = "en" if str(config.get("language", "fr")).lower().startswith("en") else "fr"
    text = _UI_TEXT[language].get(key) or _UI_TEXT["fr"].get(key, key)
    return text.format(**values) if values else text


def _api_root(base_url):
    root = base_url.rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


async def _request_json(session, method, url, payload=None):
    async with session.request(method, url, json=payload) as response:
        text = await response.text()
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        return response.status, data, text


async def _llamacpp_single_model(session, root):
    """Tell a llama.cpp server started with ``-m`` from a router.

    In single-model mode the model is the process itself, so llama-server
    registers no unload route at all: ``/props`` is the only way to recognise
    it, since the router answers it with 400 (it waits for a model name).
    """
    try:
        status, data, _ = await _request_json(session, "GET", root + "/props")
    except (ClientConnectorError, asyncio.TimeoutError):
        return False
    if status != 200 or not isinstance(data, dict):
        return False
    return bool(data.get("model_path") or data.get("model_alias"))


async def _unload_model(session, base_url, model, config):
    """Ask the configured server to free the model, whatever it is.

    Each backend has its own route, so they are probed in turn: LM Studio's
    native REST API, then the llama.cpp router, then Ollama.
    """
    root = _api_root(base_url)

    status, data, _ = await _request_json(session, "GET", root + "/api/v1/models")
    if status == 200 and isinstance(data, dict):
        instances = [
            instance.get("id") or instance.get("instance_id")
            for entry in (data.get("models") or data.get("data") or [])
            for instance in entry.get("loaded_instances") or []
            if isinstance(instance, dict)
        ]
        instances = [instance for instance in instances if instance]
        if not instances:
            return {"backend": "lmstudio", "unloaded": []}
        wanted = model.lower()
        targets = [
            instance
            for instance in instances
            if wanted and (instance.lower() == wanted or wanted in instance.lower() or instance.lower() in wanted)
        ]
        if not targets and len(instances) == 1:
            targets = instances
        unloaded = []
        for instance_id in targets:
            status, data, text = await _request_json(
                session, "POST", root + "/api/v1/models/unload", {"instance_id": instance_id}
            )
            if status != 200:
                detail = data.get("error") if isinstance(data, dict) else None
                raise web.HTTPBadGateway(
                    text=_ui_text("unload_failed", config, backend="LM Studio", error=detail or text)
                )
            unloaded.append(instance_id)
        return {"backend": "lmstudio", "unloaded": unloaded}

    status, data, text = await _request_json(
        session, "POST", root + "/models/unload", {"model": model}
    )
    if status == 200 and not (isinstance(data, dict) and data.get("success") is False):
        return {"backend": "llamacpp", "unloaded": [model]}

    status, data, _ = await _request_json(
        session, "POST", root + "/api/generate", {"model": model, "keep_alive": 0}
    )
    if status == 200:
        return {"backend": "ollama", "unloaded": [model]}

    if await _llamacpp_single_model(session, root):
        raise web.HTTPBadGateway(text=_ui_text("unload_single_model", config))
    raise web.HTTPBadGateway(text=_ui_text("unload_unsupported", config))


async def _fetch_models(session, base_url, config=None):
    try:
        async with session.get(_api_root(base_url) + "/api/v0/models") as response:
            if response.status == 200:
                data = await response.json()
                models = [
                    {
                        "id": entry.get("id"),
                        "type": entry.get("type") or "llm",
                        "state": entry.get("state"),
                    }
                    for entry in data.get("data", [])
                    if entry.get("id")
                ]
                if models:
                    return models
    except (ClientConnectorError, asyncio.TimeoutError, ValueError):
        pass
    async with session.get(base_url.rstrip("/") + "/models") as response:
        if response.status != 200:
            raise web.HTTPBadGateway(text=_ui_text("models_refused", config))
        data = await response.json()
        return [
            {"id": entry.get("id"), "type": "llm", "state": None}
            for entry in data.get("data", [])
            if entry.get("id")
        ]


async def _resolve_model(session, base_url, requested, config=None):
    if requested:
        return requested
    models = await _fetch_models(session, base_url, config)
    for model in models:
        if model["state"] == "loaded" and model["type"] in ("llm", "vlm"):
            return model["id"]
    for model in models:
        if model["type"] in ("llm", "vlm"):
            return model["id"]
    raise web.HTTPBadGateway(text=_ui_text("no_model", config))


def _error_message(text):
    try:
        data = json.loads(text)
    except ValueError:
        return text[:600]
    error = data.get("error")
    if isinstance(error, dict):
        return error.get("message") or text[:600]
    return str(error or text)[:600]


WEB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Cherche des pages web récentes et renvoie les titres et URL des résultats.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Requête de recherche"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": "Ouvre une page web et renvoie son texte lisible.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "URL http ou https"}},
                "required": ["url"],
            },
        },
    },
]

WEB_SYSTEM_HINT = (
    "Accès Internet activé : utilise l'outil web_search pour chercher des informations récentes "
    "et open_url pour lire une page précise. Fais au plus deux recherches, puis réponds directement "
    "avec les informations trouvées et cite les URL des sources utilisées."
)

_BING_SEARCH_URL = "https://www.bing.com/search"
_DDG_SEARCH_URL = "https://html.duckduckgo.com/html/"
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
_SEARCH_HEADERS = {"User-Agent": _BROWSER_UA, "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"}
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_MAX_PAGE_CHARS = 8000
_MAX_SEARCH_RESULTS = 6
_MAX_TOOL_ROUNDS = 3


def _strip_html(text):
    return html.unescape(re.sub(r"(?s)<[^>]+>", "", text)).strip()


def _decode_duckduckgo_link(href):
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        if target:
            return target
    return href


def _decode_bing_link(href):
    href = html.unescape(href)
    if "bing.com/ck/a" in href:
        target = parse_qs(urlparse(href).query).get("u", [""])[0]
        if target.startswith("a1"):
            data = target[2:]
            data += "=" * (-len(data) % 4)
            try:
                return base64.urlsafe_b64decode(data).decode("utf-8", "replace")
            except (ValueError, UnicodeDecodeError):
                return href
    return href


def _parse_bing(page):
    results = []
    for block in page.split('class="b_algo"')[1:]:
        match = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not match:
            continue
        url = _decode_bing_link(match.group(1))
        title = _strip_html(match.group(2))
        if not title or not url.startswith("http"):
            continue
        snippet_match = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        snippet = _strip_html(snippet_match.group(1))[:300] if snippet_match else ""
        entry = f"{len(results) + 1}. {title}\n{url}"
        if snippet:
            entry += f"\n{snippet}"
        results.append(entry)
        if len(results) >= _MAX_SEARCH_RESULTS:
            break
    return results


def _parse_duckduckgo(page):
    links = re.findall(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'<a[^>]*class="result__snippet"[^>]*>(.*?)</a>', page, re.S)
    results = []
    for index, (href, title) in enumerate(links[:_MAX_SEARCH_RESULTS]):
        url = _decode_duckduckgo_link(html.unescape(href))
        clean_title = _strip_html(title)
        if not clean_title or not url.startswith("http"):
            continue
        snippet = _strip_html(snippets[index])[:300] if index < len(snippets) else ""
        entry = f"{len(results) + 1}. {clean_title}\n{url}"
        if snippet:
            entry += f"\n{snippet}"
        results.append(entry)
    return results


async def _fetch_search_page(session, url, query):
    async with session.get(url, params={"q": query}, headers=_SEARCH_HEADERS) as response:
        if response.status != 200:
            return ""
        return await response.text()


async def _web_search(query, seen=None):
    query = query.strip()
    if not query:
        return "Requête vide."
    if seen is not None:
        key = query.lower()
        if key in seen:
            return "Cette recherche a déjà été effectuée ; utilise les résultats précédents."
        seen.add(key)
    async with ClientSession(timeout=ClientTimeout(total=25)) as session:
        results = _parse_bing(await _fetch_search_page(session, _BING_SEARCH_URL, query))
        if not results:
            results = _parse_duckduckgo(await _fetch_search_page(session, _DDG_SEARCH_URL, query))
    if not results:
        return "Aucun résultat trouvé (les moteurs de recherche ont peut-être bloqué la requête)."
    return f"Résultats de recherche pour « {query} » :\n\n" + "\n\n".join(results)


async def _assert_public_host(host):
    infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    addresses = {info[4][0] for info in infos}
    if not addresses:
        raise ValueError("hôte introuvable")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError("adresse locale ou privée")


def _html_to_text(raw, content_type):
    charset = "utf-8"
    match = re.search(r"charset=([\w.-]+)", content_type, re.I)
    if match:
        charset = match.group(1)
    text = raw.decode(charset, "replace")
    text = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h[1-6])>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


async def _open_url(url):
    target = url.strip()
    if not target:
        return "URL vide."
    raw = b""
    content_type = ""
    for _ in range(4):
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "URL invalide (http ou https attendu)."
        try:
            await _assert_public_host(parsed.hostname)
        except (ValueError, OSError):
            return "Cette adresse est refusée (hôte local ou privé)."
        async with ClientSession(timeout=ClientTimeout(total=25)) as session:
            async with session.get(target, headers={"User-Agent": _BROWSER_UA}, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        return "Redirection invalide."
                    target = urljoin(target, location)
                    continue
                if response.status >= 400:
                    return f"La page a renvoyé HTTP {response.status}."
                content_type = response.headers.get("Content-Type", "")
                raw = await response.content.read(_MAX_PAGE_BYTES)
        break
    else:
        return "Trop de redirections."

    if "html" not in content_type and not content_type.startswith("text/"):
        return f"Contenu non textuel ignoré ({content_type or 'type inconnu'})."
    text = _html_to_text(raw, content_type)
    if not text:
        return "La page ne contient pas de texte lisible."
    if len(text) > _MAX_PAGE_CHARS:
        text = text[:_MAX_PAGE_CHARS] + "\n\n[page tronquée]"
    return f"Contenu de {target} :\n\n{text}"


async def _run_tool(name, arguments, seen):
    try:
        if name == "web_search":
            return await _web_search(str(arguments.get("query") or ""), seen)
        if name == "open_url":
            return await _open_url(str(arguments.get("url") or ""))
    except (ClientConnectorError, asyncio.TimeoutError, OSError) as exc:
        return f"Échec de la requête web : {exc}"
    return f"Outil inconnu : {name}"


def _tool_label(name, arguments, config=None):
    if name == "web_search":
        return _ui_text("tool_search", config, query=str(arguments.get("query") or "")[:80])
    if name == "open_url":
        return _ui_text("tool_open", config, url=str(arguments.get("url") or "")[:100])
    return None


async def _write_event(response, payload):
    await response.write(b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n")


def _accumulate_usage(totals, usage):
    """Add one round's usage to the whole request.

    The prompt is taken from the last round (it holds the full context), the
    completion is summed so tool rounds are not lost.
    """
    details = usage.get("completion_tokens_details") or {}
    totals["prompt_tokens"] = max(totals["prompt_tokens"], int(usage.get("prompt_tokens") or 0))
    totals["completion_tokens"] += int(usage.get("completion_tokens") or 0)
    totals["reasoning_tokens"] += int(details.get("reasoning_tokens") or 0)
    totals["rounds"] += 1


async def _stream_round(
    session, base_url, model, messages, config, tools, response, tool_choice="auto", totals=None
):
    body = {
        "model": model,
        "messages": messages,
        "temperature": float(config["temperature"]),
        "max_tokens": int(config["max_tokens"]),
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = tool_choice
    url = base_url.rstrip("/") + "/chat/completions"
    upstream = await session.post(url, json=body)
    if upstream.status in (400, 422) and (tools or "stream_options" in body):
        await upstream.text()
        upstream.release()
        body.pop("tools", None)
        body.pop("tool_choice", None)
        body.pop("stream_options", None)
        upstream = await session.post(url, json=body)
    if upstream.status != 200:
        detail = await upstream.text()
        upstream.release()
        raise web.HTTPBadGateway(text=_error_message(detail))

    content_parts = []
    calls = {}
    round_usage = None
    try:
        async for raw_line in upstream.content:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            usage = chunk.get("usage")
            if isinstance(usage, dict) and usage:
                round_usage = usage
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if piece:
                content_parts.append(piece)
                await _write_event(response, {"choices": [{"delta": {"content": piece}}]})
            reasoning = delta.get("reasoning_content")
            if reasoning:
                await _write_event(response, {"choices": [{"delta": {"reasoning_content": reasoning}}]})
            for tool_call in delta.get("tool_calls") or []:
                index = tool_call.get("index", 0)
                entry = calls.setdefault(
                    index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tool_call.get("id"):
                    entry["id"] = tool_call["id"]
                function = tool_call.get("function") or {}
                entry["function"]["name"] += function.get("name") or ""
                entry["function"]["arguments"] += function.get("arguments") or ""
    finally:
        upstream.release()
    if round_usage and totals is not None:
        _accumulate_usage(totals, round_usage)
    return "".join(content_parts), [calls[key] for key in sorted(calls)]


async def _run_agent(session, base_url, model, messages, config, web_enabled, response, totals=None):
    tools = WEB_TOOLS if web_enabled else None
    seen = set()
    for _ in range(_MAX_TOOL_ROUNDS):
        content, calls = await _stream_round(
            session, base_url, model, messages, config, tools, response, totals=totals
        )
        if not calls:
            return
        messages.append({"role": "assistant", "content": content, "tool_calls": calls})
        for call in calls:
            function = call.get("function") or {}
            name = function.get("name") or ""
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            label = _tool_label(name, arguments, config)
            if label:
                await _write_event(response, {"tchat_bonsai_event": "tool", "label": label})
            result = await _run_tool(name, arguments, seen)
            messages.append(
                {"role": "tool", "tool_call_id": call.get("id") or f"call_{len(messages)}", "content": result}
            )
    messages.append(
        {"role": "user", "content": "Réponds maintenant en texte, sans appeler d'outil."}
    )
    await _stream_round(
        session, base_url, model, messages, config, tools, response, tool_choice="none", totals=totals
    )


@routes.get("/tchat_bonsai/config")
async def tchat_bonsai_get_config(request):
    config = load_config()
    models = []
    error = None
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as session:
            models = await _fetch_models(session, config["base_url"], config)
    except Exception as exc:  # noqa: BLE001 - surfaced to the panel as a status line
        error = _ui_text("status_error", config, error=str(exc))
    models.sort(key=lambda model: (model["state"] != "loaded", model["id"]))
    return web.json_response({"config": config, "models": models, "error": error})


@routes.post("/tchat_bonsai/config")
async def tchat_bonsai_save_config(request):
    return web.json_response({"config": save_config(await request.json())})


@routes.get("/tchat_bonsai/prompts")
async def tchat_bonsai_get_prompts(request):
    return web.json_response({"prompts": load_prompts()})


@routes.post("/tchat_bonsai/prompts")
async def tchat_bonsai_save_prompt(request):
    """Save a named system prompt, or delete it when ``action`` says so."""
    config = load_config()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - reported as a missing name below
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    name = str(payload.get("name") or "").strip()[:_PROMPT_NAME_LIMIT]
    if not name:
        return web.json_response({"error": _ui_text("prompt_name_missing", config)}, status=400)
    prompts = load_prompts()
    if str(payload.get("action") or "save") == "delete":
        prompts.pop(name, None)
    else:
        prompts[name] = str(payload.get("text") or "")[:_SYSTEM_PROMPT_LIMIT]
    save_prompts(prompts)
    return web.json_response({"prompts": prompts})


_LAUNCHED = {}


def _launch_script_path(script):
    path = os.path.expanduser(str(script).strip().strip('"'))
    if not os.path.isabs(path):
        path = os.path.join(folder_paths.base_path, path)
    return os.path.abspath(path)


@routes.post("/tchat_bonsai/launch")
async def tchat_bonsai_launch(request):
    """Start the .bat that runs the model server, for people who keep one aside."""
    config = load_config()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - an empty body falls back to the setting
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    script = str(payload.get("script") or config.get("launch_script") or "").strip()
    if not script:
        return web.json_response({"error": _ui_text("launch_no_script", config)}, status=400)
    path = _launch_script_path(script)
    if os.path.splitext(path)[1].lower() not in (".bat", ".cmd", ".exe"):
        return web.json_response(
            {"error": _ui_text("launch_bad_type", config, path=path)}, status=400
        )
    if not os.path.isfile(path):
        return web.json_response({"error": _ui_text("launch_missing", config, path=path)}, status=400)
    running = _LAUNCHED.get(path)
    if running is not None and running.poll() is None:
        return web.json_response({"pid": running.pid, "script": path, "running": True})
    try:
        process = _start_process(path, config)
    except web.HTTPInternalServerError as exc:
        return web.json_response({"error": exc.text}, status=500)
    return web.json_response({"pid": process.pid, "script": path, "running": False})


def _scan_presets(folder):
    """One preset per model file, the mmproj file being the vision projector."""
    names = sorted(
        name
        for name in os.listdir(folder)
        if name.lower().endswith(".gguf") and "mmproj" not in name.lower()
    )
    if not names:
        return []
    stems = [os.path.splitext(name)[0] for name in names]
    prefix = os.path.commonprefix(stems)
    prefix = prefix[: prefix.rfind("-") + 1] if "-" in prefix else ""
    projectors = sorted(
        os.path.join(folder, name)
        for name in os.listdir(folder)
        if name.lower().endswith(".gguf") and "mmproj" in name.lower()
    )
    presets = []
    for name, stem in zip(names, stems):
        short = stem[len(prefix):] if prefix and stem.startswith(prefix) else stem
        short = short.replace("-mtp", " (MTP)").strip(" -")
        presets.append(
            {
                "name": short or stem,
                "model": os.path.join(folder, name),
                "mmproj": projectors[0] if projectors else "",
            }
        )
    return presets


def _write_ini(presets):
    """Rewrite the router presets, keeping the previous file as a ``.bak``."""
    path = _ini_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.isfile(path):
        try:
            import shutil

            shutil.copyfile(path, path + ".bak")
        except OSError:
            pass
    lines = [
        "; Tchat Bonsai: llama.cpp router presets.",
        "; Written by the panel's button from the models folder, one section per model.",
        "",
        "version = 1",
        "",
    ]
    used = set()
    for preset in presets:
        name = preset["name"]
        index = 2
        while name in used:
            name = "%s-%d" % (preset["name"], index)
            index += 1
        used.add(name)
        lines.append("[%s]" % name)
        lines.append("model = %s" % preset["model"].replace("\\", "/"))
        if preset["mmproj"]:
            lines.append("mmproj = %s" % preset["mmproj"].replace("\\", "/"))
        lines.append("")
    with open(path, "w", encoding="utf-8", newline="\r\n") as handle:
        handle.write("\n".join(lines))
    return path


def _start_process(path, config):
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    # The launcher reads the context from here, so the panel's 64k / 32k / 16k choice
    # reaches llama-server without editing the .bat.
    env = dict(os.environ)
    env["TCHAT_BONSAI_CTX"] = str(_nearest_ctx(config.get("ctx_size")))
    # Same for the vision projector: 1 keeps it in system RAM, 0 puts it on the GPU.
    env["TCHAT_BONSAI_MMPROJ_OFFLOAD"] = "0" if config.get("mmproj_offload") is False else "1"
    try:
        process = subprocess.Popen(
            [path], cwd=os.path.dirname(path) or None, env=env, creationflags=flags, close_fds=True
        )
    except OSError as exc:
        raise web.HTTPInternalServerError(
            text=_ui_text("launch_failed", config, error=str(exc))
        )
    _LAUNCHED[path] = process
    return process


def _stop_process(process):
    """Stop the launcher with everything it started, so the port is free again."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False
            )
        else:
            process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        pass


@routes.post("/tchat_bonsai/models/scan")
async def tchat_bonsai_scan_models(request):
    """Rewrite the .ini from the models folder, then restart the server on demand."""
    config = load_config()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - a bare click scans the saved folder
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    folder = str(payload.get("models_dir") or config.get("models_dir") or "").strip()
    folder = _launch_script_path(folder) if folder else _default_models_dir()
    if not os.path.isdir(folder):
        return web.json_response(
            {"error": _ui_text("models_dir_missing", config, path=folder)}, status=400
        )
    presets = _scan_presets(folder)
    if not presets:
        return web.json_response(
            {"error": _ui_text("presets_empty", config, path=folder)}, status=400
        )
    ini = _write_ini(presets)
    script = str(config.get("launch_script") or "").strip()
    restarted = False
    pid = None
    if script and payload.get("restart", True) is not False:
        path = _launch_script_path(script)
        running = _LAUNCHED.get(path)
        if running is not None:
            _stop_process(running)
        if os.path.isfile(path):
            process = _start_process(path, config)
            restarted = True
            pid = process.pid
    return web.json_response(
        {
            "ini": ini,
            "presets": [{"name": preset["name"], "model": preset["model"]} for preset in presets],
            "restarted": restarted,
            "pid": pid,
        }
    )


@routes.post("/tchat_bonsai/unload")
async def tchat_bonsai_unload(request):
    config = load_config()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - an empty body is fine
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    model = str(payload.get("model") or config.get("model") or "").strip()
    if not model:
        return web.json_response({"error": _ui_text("unload_no_model", config)}, status=400)
    session = ClientSession(timeout=ClientTimeout(total=30))
    try:
        result = await _unload_model(session, config["base_url"], model, config)
    except ClientConnectorError:
        return web.json_response(
            {"error": _ui_text("connect_error", config, base_url=config["base_url"])}, status=502
        )
    except web.HTTPBadGateway as exc:
        return web.json_response({"error": exc.text}, status=502)
    finally:
        await session.close()
    return web.json_response(result)


@routes.post("/tchat_bonsai/chat")
async def tchat_bonsai(request):
    payload = await request.json()
    config = load_config()
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise web.HTTPBadRequest(text=_ui_text("messages_missing", config))
    base_url = config["base_url"]
    web_enabled = bool(config["web_enabled"])
    session = ClientSession(timeout=ClientTimeout(total=None, sock_connect=15, sock_read=600))
    try:
        model = await _resolve_model(session, base_url, payload.get("model") or config["model"], config)
        system_prompt = config["system_prompt"].strip()
        if web_enabled:
            system_prompt = (system_prompt + "\n\n" + WEB_SYSTEM_HINT).strip()
        conversation = ([{"role": "system", "content": system_prompt}] if system_prompt else []) + messages

        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            }
        )
        await response.prepare(request)
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "rounds": 0}
        try:
            await _run_agent(session, base_url, model, conversation, config, web_enabled, response, usage)
            if usage["rounds"]:
                await _write_event(response, {"tchat_bonsai_event": "usage", "usage": dict(usage, total_tokens=usage["prompt_tokens"] + usage["completion_tokens"])})
            await response.write(b"data: [DONE]\n\n")
            await response.write_eof()
        except web.HTTPBadGateway as exc:
            try:
                await _write_event(response, {"error": exc.text})
                await response.write(b"data: [DONE]\n\n")
                await response.write_eof()
            except (ClientConnectionResetError, ConnectionResetError):
                pass
        except (ClientConnectionResetError, ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception as exc:  # noqa: BLE001 - streaming errors must reach the panel
            try:
                await _write_event(response, {"error": str(exc)})
                await response.write(b"data: [DONE]\n\n")
                await response.write_eof()
            except (ClientConnectionResetError, ConnectionResetError):
                pass
        return response
    except web.HTTPBadGateway as exc:
        return web.json_response({"error": exc.text}, status=502)
    except ClientConnectorError:
        return web.json_response({"error": _ui_text("connect_error", config, base_url=base_url)}, status=502)
    finally:
        await session.close()


def _decode_wav(raw):
    with wave.open(io.BytesIO(raw), "rb") as handle:
        if handle.getsampwidth() != 2:
            raise ValueError("Seul le PCM 16 bits est accepté.")
        frames = handle.readframes(handle.getnframes())
        sample_rate = handle.getframerate()
        channels = handle.getnchannels()
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if sample_rate != 16000:
        target_length = max(1, int(round(audio.shape[0] * 16000 / sample_rate)))
        positions = np.linspace(0.0, audio.shape[0] - 1, target_length)
        audio = np.interp(positions, np.arange(audio.shape[0]), audio).astype(np.float32)
    return audio


_MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
_MAX_DOCUMENT_CHARS = 60000


def _decode_plain_text(raw):
    for encoding in ("utf-8", "utf-16", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", "replace")


def _pdf_text(raw):
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader
        except ImportError:
            raise RuntimeError("no PDF reader")
    reader = PdfReader(io.BytesIO(raw))
    return "\n".join((page.extract_text() or "") for page in reader.pages[:100])


def _docx_text(raw):
    try:
        from docx import Document
    except ImportError:
        raise RuntimeError("no DOCX reader")
    document = Document(io.BytesIO(raw))
    return "\n".join(paragraph.text for paragraph in document.paragraphs)


def _extract_document_text(raw, name):
    suffix = os.path.splitext(str(name).lower())[1]
    if suffix == ".pdf":
        return _pdf_text(raw)
    if suffix == ".docx":
        return _docx_text(raw)
    return _decode_plain_text(raw)


def _get_whisper_model(size):
    with _WHISPER_LOCK:
        model = _WHISPER_MODELS.get(size)
        if model is None:
            from faster_whisper import WhisperModel

            model = WhisperModel(size, device="cpu", compute_type="int8")
            _WHISPER_MODELS[size] = model
        return model


def _transcribe_blocking(audio, size, language):
    model = _get_whisper_model(size)
    segments, _info = model.transcribe(
        audio,
        language=None if language in ("", "auto") else language,
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    return " ".join(segment.text.strip() for segment in segments).strip()


@routes.post("/tchat_bonsai/transcribe")
async def tchat_bonsai_transcribe(request):
    payload = await request.json()
    config = load_config()
    encoded = payload.get("audio") or ""
    try:
        raw = base64.b64decode(encoded.split(",", 1)[-1], validate=False)
    except ValueError:
        raise web.HTTPBadRequest(text=_ui_text("audio_invalid", config))
    if not raw:
        raise web.HTTPBadRequest(text=_ui_text("audio_empty", config))
    if len(raw) > 30 * 1024 * 1024:
        raise web.HTTPBadRequest(text=_ui_text("audio_too_long", config))

    try:
        audio = _decode_wav(raw)
    except (wave.Error, ValueError) as exc:
        raise web.HTTPBadRequest(text=_ui_text("audio_invalid_detail", config, error=str(exc)))

    size = str(payload.get("model") or config["transcribe_model"])
    language = str(payload.get("language") or config["transcribe_language"])

    loop = asyncio.get_running_loop()
    try:
        text = await loop.run_in_executor(None, _transcribe_blocking, audio, size, language)
    except ImportError:
        return web.json_response(
            {"error": _ui_text("whisper_missing", config)}, status=501
        )
    except Exception as exc:  # noqa: BLE001 - download/model errors must reach the panel
        return web.json_response({"error": _ui_text("transcribe_failed", config, error=str(exc))}, status=500)
    return web.json_response({"text": text})


@routes.post("/tchat_bonsai/document")
async def tchat_bonsai_document(request):
    payload = await request.json()
    config = load_config()
    name = str(payload.get("name") or "document")
    encoded = str(payload.get("data") or "")
    try:
        raw = base64.b64decode(encoded.split(",", 1)[-1], validate=False)
    except ValueError:
        raise web.HTTPBadRequest(text=_ui_text("document_invalid", config))
    if not raw:
        raise web.HTTPBadRequest(text=_ui_text("document_empty", config))
    if len(raw) > _MAX_DOCUMENT_BYTES:
        raise web.HTTPBadRequest(text=_ui_text("document_too_large", config))

    try:
        text = _extract_document_text(raw, name)
    except RuntimeError:
        return web.json_response({"error": _ui_text("document_unsupported", config)}, status=415)
    except Exception as exc:  # noqa: BLE001 - unreadable files must reach the panel
        return web.json_response({"error": _ui_text("document_failed", config, error=str(exc))}, status=400)

    text = re.sub(r"[ \t]+\n", "\n", text).replace("\x00", "").strip()
    truncated = len(text) > _MAX_DOCUMENT_CHARS
    if truncated:
        text = text[:_MAX_DOCUMENT_CHARS]
    return web.json_response({"name": name, "text": text, "truncated": truncated})


_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_BG_REMOVAL_MODEL_NAME = "birefnet.safetensors"
_BG_REMOVAL_MAX_SIDE = 1280
_BG_REMOVAL_INFERENCE_SIZE = 1024
_BG_REMOVAL_MIN_INFERENCE = 256
_BG_REMOVAL_MODELS = {}
_BG_REMOVAL_LOCK = threading.Lock()


class _BackgroundRemovalUnavailable(RuntimeError):
    pass


def _load_bg_removal_model():
    """Load ComfyUI's BiRefNet model once and reuse it."""
    with _BG_REMOVAL_LOCK:
        model = _BG_REMOVAL_MODELS.get("model")
        if model is not None:
            return model
        try:
            from comfy.bg_removal_model import load as load_background_removal
        except ImportError as exc:
            raise _BackgroundRemovalUnavailable(str(exc)) from exc
        try:
            files = list(folder_paths.get_filename_list("background_removal"))
        except Exception:  # noqa: BLE001 - older ComfyUI has no such folder
            files = []
        name = (
            _BG_REMOVAL_MODEL_NAME
            if _BG_REMOVAL_MODEL_NAME in files
            else (files[0] if files else "")
        )
        path = folder_paths.get_full_path("background_removal", name) if name else None
        if not path:
            raise _BackgroundRemovalUnavailable("no background removal model")
        model = load_background_removal(path)
        if model is None:
            raise _BackgroundRemovalUnavailable("invalid background removal model")
        _BG_REMOVAL_MODELS["model"] = model
        return model


def _bg_removal_inference_size(height, width):
    """Pick the square size the mask is decoded at.

    BiRefNet always works on a square canvas (1024 for the released checkpoint) and its
    decoder activations grow with the square of that size: feeding 1024² costs several
    gigabytes of VRAM even for a small photo. Using the picture's short side (a multiple
    of 32, never above 1024) keeps the peak proportional to the image instead.
    """
    side = int(min(height, width) // 32) * 32
    return max(
        _BG_REMOVAL_MIN_INFERENCE, min(_BG_REMOVAL_INFERENCE_SIZE, side)
    )


def _remove_background_blocking(raw, megapixels=0.0):
    from PIL import Image
    import torch

    image = Image.open(io.BytesIO(raw))
    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        flat = Image.new("RGB", image.size, (255, 255, 255))
        flat.paste(image, mask=image.getchannel("A"))
        image = flat
    else:
        image = image.convert("RGB")
    # A smaller picture means a much smaller VRAM peak: the mask is decoded at the
    # input resolution, so the megapixel budget asked for by the panel is honoured here.
    if megapixels and megapixels > 0:
        budget = megapixels * 1_000_000
        area = max(1, image.width * image.height)
        if area > budget:
            scale = math.sqrt(budget / area)
            image = image.resize(
                (
                    max(1, round(image.width * scale)),
                    max(1, round(image.height * scale)),
                ),
                Image.LANCZOS,
            )
    if max(image.size) > _BG_REMOVAL_MAX_SIDE:
        image.thumbnail((_BG_REMOVAL_MAX_SIDE, _BG_REMOVAL_MAX_SIDE), Image.LANCZOS)

    pixels = np.asarray(image, dtype=np.float32) / 255.0
    model = _load_bg_removal_model()
    # RemoveBackground returns a foreground mask (1 = sujet), so it is the alpha
    # channel itself: the workflow's InvertMask is cancelled by JoinImageWithAlpha.
    # inference_mode avoids keeping the decoder activations for a backward pass that
    # never happens, and the reduced square size keeps the VRAM peak down.
    with torch.inference_mode():
        mask = model.encode_image(
            torch.from_numpy(pixels)[None, ...],
            image_size=_bg_removal_inference_size(*pixels.shape[:2]),
        )
        alpha = mask[0].detach().float().clamp(0.0, 1.0).cpu().numpy()

    # llama.cpp decodes pictures to RGB and drops the alpha channel: composite the cut-out on
    # white, otherwise the transparent area still stores the original colours and the model
    # reads the original background. The alpha channel is kept as well.
    rgb = pixels * alpha[..., None] + (1.0 - alpha[..., None])

    buffer = io.BytesIO()
    rgba = (np.dstack((rgb, alpha)) * 255.0 + 0.5).astype(np.uint8)
    Image.fromarray(rgba, "RGBA").save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _unload_bg_removal_model():
    """Drop the BiRefNet instance right after one picture was cut out, freeing its VRAM."""
    with _BG_REMOVAL_LOCK:
        model = _BG_REMOVAL_MODELS.pop("model", None)
    if model is None:
        return
    patcher = getattr(model, "patcher", None)
    try:
        import comfy.model_management as mm
    except Exception:  # noqa: BLE001 - outside ComfyUI
        return
    try:
        keep = [loaded for loaded in mm.current_loaded_models if loaded.model is not patcher]
        mm.free_memory(1e30, mm.get_torch_device(), keep)
    except Exception:  # noqa: BLE001 - fall back to a plain CPU offload
        try:
            patcher.model.to(patcher.offload_device)
        except Exception:  # noqa: BLE001
            pass
    try:
        mm.soft_empty_cache()
    except Exception:  # noqa: BLE001
        pass


@routes.post("/tchat_bonsai/remove_background")
async def tchat_bonsai_remove_background(request):
    payload = await request.json()
    log.info("[Tchat Bonsai] détourage demandé")
    config = load_config()
    encoded = str(payload.get("data") or "")
    try:
        raw = base64.b64decode(encoded.split(",", 1)[-1], validate=False)
    except ValueError:
        return web.json_response({"error": _ui_text("image_invalid", config)}, status=400)
    if not raw:
        return web.json_response({"error": _ui_text("image_empty", config)}, status=400)
    if len(raw) > _MAX_IMAGE_BYTES:
        return web.json_response({"error": _ui_text("image_too_large", config)}, status=413)

    try:
        megapixels = float(payload.get("megapixels") or 0)
    except (TypeError, ValueError):
        megapixels = 0.0
    megapixels = max(0.0, min(8.0, megapixels))

    loop = asyncio.get_running_loop()
    try:
        data = await loop.run_in_executor(
            None, _remove_background_blocking, raw, megapixels
        )
    except _BackgroundRemovalUnavailable as exc:
        log.warning("[Tchat Bonsai] détourage indisponible : %s", exc)
        return web.json_response(
            {"error": _ui_text("remove_bg_unavailable", config)}, status=501
        )
    except Exception as exc:  # noqa: BLE001 - model errors must reach the panel
        log.warning("[Tchat Bonsai] détourage impossible : %s", exc, exc_info=True)
        return web.json_response(
            {"error": _ui_text("remove_bg_failed", config, error=str(exc))}, status=500
        )
    try:
        await loop.run_in_executor(None, _unload_bg_removal_model)
    except Exception:  # noqa: BLE001 - the picture is already cut out
        pass
    log.info("[Tchat Bonsai] fond détaché, modèle BiRefNet déchargé")
    return web.json_response({"image": "data:image/png;base64," + data})
