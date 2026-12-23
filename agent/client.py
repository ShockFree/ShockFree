"""OpenAI-compatible /chat/completions client (stdlib urllib) with error classification."""
import json
import time
import urllib.error
import urllib.request

from agent import envfile

BACKOFF = (2.0, 5.0)   # seconds before retry 1 and retry 2 (3 attempts in total)
MAX_RETRY_AFTER = 10.0


class ApiError(Exception):
    def __init__(self, kind, detail, status=None, retry_after=None):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail, self.status, self.retry_after = kind, detail, status, retry_after


def classify_status(status):
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if 500 <= status <= 599:
        return "api_5xx"
    return "bad_request"   # other 4xx: a bug in our request, not an infra fault


def retryable(kind):
    return kind in ("rate_limit", "api_5xx", "network")


def _post(url, key, body, timeout):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Authorization": f"Bearer {key}", "User-Agent": "aftershock-agent/1",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        ra = None
        try:
            ra = float(e.headers.get("Retry-After")) if e.headers.get("Retry-After") else None
        except ValueError:
            pass
        snippet = ""
        try:
            snippet = e.read(300 + len(key)).decode("utf-8", "replace").replace(key, "***")[:300]
        except Exception:
            pass
        e.close()
        raise ApiError(classify_status(e.code), f"HTTP {e.code} {snippet}".strip(), e.code, ra) from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        reason = str(getattr(e, "reason", e)).replace(key, "***")[:200]
        raise ApiError("network", f"{e.__class__.__name__}: {reason}") from None
    try:
        parsed = json.loads(raw.decode("utf-8"))
        assert isinstance(parsed["choices"][0]["message"], dict)
    except Exception:
        raise ApiError("network", "response is not a valid chat completion")
    return parsed


def chat(base_url, key, body, timeout, sleep=time.sleep, on_retry=None):
    """POST with the documented backoff. Returns (response_dict, retries_used). Raises ApiError."""
    try:
        key = envfile.clean_key(key)
    except envfile.KeyRejected as e:
        raise ApiError("auth", str(e)) from None
    url = base_url.rstrip("/") + "/chat/completions"
    retries = 0
    while True:
        try:
            return _post(url, key, body, timeout), retries
        except ApiError as e:
            if not retryable(e.kind) or retries >= len(BACKOFF):
                raise
            wait = BACKOFF[retries]
            if e.kind == "rate_limit" and e.retry_after:
                wait = min(e.retry_after, MAX_RETRY_AFTER)
            retries += 1
            if on_retry:
                on_retry(retries, e)
            sleep(wait)
