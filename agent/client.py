import http.client
import json
import time
import urllib.error
import urllib.request

from agent import envfile

BACKOFF = (2.0, 5.0)
MAX_RETRY_AFTER = 10.0
MAX_ERROR_BODY = 65536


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
    return "bad_request"


def retryable(kind):
    return kind in ("rate_limit", "api_5xx", "network")


def _redact(text, key):
    text = text.replace(key, "***")
    for size in range(len(key) - 1, 0, -1):
        if text.endswith(key[:size]):
            return text[:-size] + "***"
    return text


def _http_error(e, key):
    ra = None
    try:
        ra = float(e.headers.get("Retry-After")) if e.headers.get("Retry-After") else None
    except ValueError:
        pass
    snippet = ""
    try:
        snippet = _redact(e.read(MAX_ERROR_BODY).decode("utf-8", "replace"), key)[:300]
    except Exception:
        pass
    e.close()
    return ApiError(classify_status(e.code), f"HTTP {e.code} {snippet}".strip(), e.code, ra)


def _transport_error(kind, e, key):
    reason = _redact(str(getattr(e, "reason", e)), key)[:200]
    return ApiError(kind, f"{e.__class__.__name__}: {reason}")


def _post(url, key, body, timeout):
    data = json.dumps(body).encode("utf-8")
    failure = None
    try:
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "Authorization": f"Bearer {key}", "User-Agent": "aftershock-agent/1",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        failure = _http_error(e, key)
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        failure = _transport_error("network", e, key)
    except (ValueError, http.client.InvalidURL) as e:
        failure = _transport_error("bad_request", e, key)
    except http.client.HTTPException as e:
        failure = _transport_error("network", e, key)
    if failure is None:
        try:
            parsed = json.loads(raw.decode("utf-8"))
            assert isinstance(parsed["choices"][0]["message"], dict)
            return parsed
        except Exception:
            failure = ApiError("network", "response is not a valid chat completion")
    raise failure


def chat(base_url, key, body, timeout, sleep=time.sleep, on_retry=None):
    rejected = None
    try:
        key = envfile.clean_key(key)
    except envfile.KeyRejected as e:
        rejected = ApiError("auth", str(e))
    if rejected:
        raise rejected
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
