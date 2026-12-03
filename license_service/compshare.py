"""MiniMax H3 metadata API. Result media URLs are never fetched here."""
import os
from urllib.parse import quote, urlsplit

import httpx


HOST = "https://cp.compshare.cn"
CREATE = "/minimax/v2/video_generation"
QUERY = "/minimax/v2/query/video_generation/"
FAILED = {"failed", "blocked", "cancelled"}
PENDING = {"scheduled", "moderating", "queued", "running"}


class ResultUnknown(RuntimeError):
    pass


class CreateRejected(RuntimeError):
    pass


def https_asset(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username and not parsed.password
    except (TypeError, ValueError):
        return False


class CompShare:
    @property
    def enabled(self):
        return bool(os.environ.get("COMPSHARE_VIDEO_API_KEY", "").strip())

    def _request(self, method, path, *, payload=None, key=None):
        token = os.environ.get("COMPSHARE_VIDEO_API_KEY", "").strip()
        if not token:
            raise ResultUnknown()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        try:
            response = httpx.request(method, HOST + path, json=payload, headers=headers, timeout=15,
                                     follow_redirects=False)
            if method == "POST" and response.status_code in (400, 401, 402, 403, 422):
                raise CreateRejected()
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ResultUnknown() from exc
        if not isinstance(data, dict):
            raise ResultUnknown()
        return data

    def create(self, key, spec, prompt, reference):
        content = [{"type": "text", "text": prompt}]
        if reference:
            content.append({"type": "image_url", "role": "first_frame",
                            "image_url": {"url": f"data:image/jpeg;base64,{reference}"}})
        data = self._request("POST", CREATE, key=key, payload={
            "model": "MiniMax-H3", "content": content, **spec,
            "aigc_watermark": False, "use_context_ir": False,
        })
        task_id = data.get("task_id")
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            raise ResultUnknown()
        return task_id

    def query(self, task_id):
        task = self._request("GET", QUERY + quote(task_id, safe="")).get("task")
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise ResultUnknown()
        return task
