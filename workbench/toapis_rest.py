"""Official ToAPIs asynchronous image REST adapter; never retries a submission."""

import http.client
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

from workbench.toapis import ToAPIsError


REST_ENDPOINTS = {"com": "https://toapis.com", "cn": "https://toapis.cn"}
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}\Z")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ToAPIsRESTClient:
    def __init__(self, region, api_key, timeout=45):
        if region not in REST_ENDPOINTS:
            raise ValueError("ToAPIs 站点无效")
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("请先在服务设置中配置 ToAPIs API Key")
        self.endpoint = REST_ENDPOINTS[region]
        self.api_key = api_key.strip()
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirectHandler)

    def _redact(self, value):
        return str(value).replace(self.api_key, "[已隐藏]")[:500]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def _request(self, path, payload=None):
        submitting = payload is not None
        request = urllib.request.Request(
            self.endpoint + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8") if submitting else None,
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Locale": "zh",
                "User-Agent": "rednote-workbench/0.1.0 REST-client",
            },
            method="POST" if submitting else "GET",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                error = json.loads(exc.read(4096).decode("utf-8", "replace"))
                nested = error.get("error") if isinstance(error, dict) else None
                if isinstance(nested, dict):
                    detail = nested.get("message") or nested.get("code") or ""
                elif isinstance(nested, str):
                    detail = nested
                if not detail and isinstance(error, dict):
                    detail = error.get("detail") or error.get("message") or ""
            except (ValueError, OSError, http.client.HTTPException):
                pass
            raise ToAPIsError(
                "ToAPIs REST 返回 HTTP {}{}".format(
                    exc.code, "：" + self._redact(detail) if detail else "",
                ),
                uncertain=submitting and exc.code >= 500,
            ) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise ToAPIsError(
                "ToAPIs REST {}失败：{}".format("提交" if submitting else "查询", self._redact(exc)),
                uncertain=submitting,
            ) from None
        if len(body) > MAX_RESPONSE_BYTES:
            raise ToAPIsError("ToAPIs REST 响应超过 8 MB", uncertain=submitting)
        try:
            value = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ToAPIsError("ToAPIs REST 返回了无法识别的 JSON", uncertain=submitting) from None
        if not isinstance(value, dict):
            raise ToAPIsError("ToAPIs REST 返回了无法识别的任务", uncertain=submitting)
        return self._normalize(value, submitting)

    def _normalize(self, value, submitting):
        status = str(value.get("status") or value.get("state") or "").lower()
        states = {"queued": "running", "in_progress": "running", "running": "running",
                  "completed": "completed", "failed": "failed"}
        error = value.get("error")
        if isinstance(error, dict):
            error = error.get("message") or error.get("code") or "生成失败"
        if error and not status:
            raise ToAPIsError("ToAPIs REST 返回错误：" + self._redact(error), uncertain=False)
        task_id = str(value.get("id") or value.get("task_id") or "")
        if status not in states or (status != "failed" and not _TASK_ID.fullmatch(task_id)):
            raise ToAPIsError("ToAPIs REST 返回的任务状态或编号无法识别", uncertain=submitting)
        result = dict(value)
        result.update({"state": states[status], "task_id": task_id, "poll_after_seconds": 5})
        if error:
            result["error"] = self._redact(error)
        return result

    def generate_image(self, model, params):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("请填写 ToAPIs 图片模型名称")
        if not isinstance(params, dict) or not params:
            raise ValueError("模型参数必须是非空 JSON 对象")
        forbidden = {"model", "client_request_id", "stream"}.intersection(params)
        if forbidden:
            raise ValueError("图片参数不能包含：{}".format("、".join(sorted(forbidden))))
        # REST does not document MCP client_request_id or an idempotency header.
        # Submit once and retain uncertainty rather than automatically replaying.
        return self._request("/v1/images/generations", {"model": model.strip(), **params})

    def get_generation(self, task_id):
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise ValueError("ToAPIs 任务编号无效")
        return self._request("/v1/images/generations/" + urllib.parse.quote(task_id, safe=""))
