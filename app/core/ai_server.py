"""
Client of any AI server that speaks the OpenAI protocol (`/chat/completions`, `/models`): LM Studio and Ollama on this
computer, or a paid service. It exposes only what the translation engine uses of the Groq client, with the same names.
"""
import ipaddress
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

PRESETS = (
    ("LM Studio", "http://localhost:1234/v1"),
    ("Ollama", "http://localhost:11434/v1"),
    ("OpenAI", "https://api.openai.com/v1"),
    ("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("OpenRouter", "https://openrouter.ai/api/v1"),
)

_THINKING = re.compile(r"<think>.*?(?:</think>|\Z)", re.DOTALL | re.IGNORECASE)


def _is_local(host):
    if "." not in host.strip("[]") and ":" not in host or host.endswith((".localhost", ".local")):
        return True  # localhost, or the name of a computer of the network
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def clean_url(url):
    """
    The address without a trailing slash or endpoint, or None if it cannot be used. Plain http is only accepted for this
    computer and the local network: over the internet, the key and the text would travel unprotected.
    """
    url = (url or "").strip().rstrip("/")
    url = re.sub(r"/(?:chat/completions|models)$", "", url)
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # raises ValueError when it is not a number
    except ValueError:
        return None
    if not host or parts.scheme not in ("http", "https") or parts.username or parts.query or parts.fragment:
        return None
    if parts.scheme == "http" and not _is_local(host):
        return None
    return url


def origin(url):
    """'https://host:port' of an address: what a saved key belongs to."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


class AIServerError(Exception):
    """An answer that is not a success; `status_code` and `response` as in the errors of the Groq client."""
    def __init__(self, response):
        super().__init__(f"HTTP {response.status_code}: {response.text[:200]}")
        self.status_code = response.status_code
        self.response = response


class AIServerClient:
    MIN_TOKENS = 1024  # models that think before answering spend part of the limit on it

    def __init__(self, url, api_key="", timeout=30.0):
        import requests  # here, not at the top: the settings import this module when the program opens
        self.url = url
        self.timeout = (4.0, timeout)  # (connect, read): a server that is not running fails quickly
        self._session = requests.Session()
        self._session.trust_env = not _is_local(urlsplit(url).hostname or "")  # no proxy for a local server
        if api_key:
            self._session.headers["Authorization"] = f"Bearer {api_key}"
        self._new_parameters = False  # the server only accepts the newer names (OpenAI's reasoning models)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.models = SimpleNamespace(list=self.list_models)

    def _send(self, method, path, **kwargs):
        response = self._session.request(method, self.url + path, timeout=self.timeout, allow_redirects=False, **kwargs)
        if response.status_code != 200:
            raise AIServerError(response)
        return response.json()

    def list_models(self):
        """Names of the models the server offers."""
        data = self._send("GET", "/models")
        return [m["id"] for m in data.get("data") or [] if isinstance(m, dict) and m.get("id")]

    def _create(self, messages, model, max_tokens=None, temperature=None, **_):  # keeps its own time limit
        def body():
            payload = {"messages": messages, "model": model}
            if max_tokens:
                payload["max_completion_tokens" if self._new_parameters else "max_tokens"] = max(max_tokens, self.MIN_TOKENS)
            if temperature is not None and not self._new_parameters:
                payload["temperature"] = temperature
            return payload
        try:
            data = self._send("POST", "/chat/completions", json=body())
        except AIServerError as e:
            if e.status_code != 400 or self._new_parameters or not re.search("max_tokens|temperature", str(e)):
                raise
            self._new_parameters = True
            data = self._send("POST", "/chat/completions", json=body())
        content = data["choices"][0]["message"].get("content") or ""
        message = SimpleNamespace(content=_THINKING.sub("", content).strip())
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])
