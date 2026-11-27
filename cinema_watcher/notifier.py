from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .models import NotificationSettings


class NotificationError(RuntimeError):
    pass


def is_mobile_push_enabled(settings: NotificationSettings) -> bool:
    return (settings.provider or "none").strip().lower() != "none"


def _is_exact_int(value: Any, expected: int) -> bool:
    return type(value) is int and value == expected


def _execute_http(request: urllib.request.Request, timeout: float = 15.0) -> tuple[int, dict[str, Any] | None, str]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            raw_bytes = response.read()
            body = raw_bytes.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", errors="replace")[:200]
        except (OSError, http.client.HTTPException):
            pass
        suffix = f"（{detail}）" if detail else ""
        raise NotificationError(f"推送接口返回 HTTP {error.code}{suffix}") from error
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as error:
        raise NotificationError(f"推送请求失败：{error}") from error

    parsed: dict[str, Any] | None = None
    if body.strip():
        try:
            decoded = json.loads(body)
            if isinstance(decoded, dict):
                parsed = decoded
        except json.JSONDecodeError:
            parsed = None
    return status, parsed, body


def _post_json(url: str, payload: dict[str, object]) -> tuple[int, dict[str, Any] | None, str]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "CinemaWatcher/1.0"},
        method="POST",
    )
    return _execute_http(request)


def _post_form(url: str, payload: dict[str, str]) -> tuple[int, dict[str, Any] | None, str]:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(payload).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "User-Agent": "CinemaWatcher/1.0"},
        method="POST",
    )
    return _execute_http(request)


def _require_https_url(url: str, label: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.hostname:
        raise NotificationError(f"{label} 必须是有效的 HTTPS 地址。")
    return cleaned


def _require_json_dict(parsed: dict[str, Any] | None, raw_body: str, provider_label: str) -> dict[str, Any]:
    if parsed is None:
        snippet = raw_body.strip()[:120]
        raise NotificationError(f"{provider_label} 返回非 JSON 响应：{snippet or '空响应'}")
    return parsed


def _resolve_bark_endpoint(token: str) -> str:
    cleaned = token.strip().rstrip("/")
    if not cleaned:
        raise NotificationError("请填写 Bark Key 或完整推送 URL。")
    if cleaned.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(cleaned)
        if not parsed.hostname or not parsed.path.strip("/"):
            raise NotificationError("Bark 推送 URL 格式不正确，应类似 https://api.day.app/你的Key。")
        return cleaned
    return f"https://api.day.app/{urllib.parse.quote(cleaned)}"


def _resolve_serverchan_endpoint(token: str) -> str:
    cleaned = token.strip()
    if not cleaned:
        raise NotificationError("请填写 Server酱 SendKey。")
    sc3_match = re.match(r"^sctp(\d+)t", cleaned, flags=re.IGNORECASE)
    if sc3_match:
        uid = sc3_match.group(1)
        return f"https://{uid}.push.ft07.com/send/{urllib.parse.quote(cleaned)}.send"
    return f"https://sctapi.ftqq.com/{urllib.parse.quote(cleaned)}.send"


def _send_bark(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    endpoint = _resolve_bark_endpoint(settings.token)
    payload: dict[str, object] = {
        "title": title,
        "body": body,
        "group": "影院排片监测",
        "level": "timeSensitive",
    }
    if target_url:
        payload["url"] = target_url
    _, parsed, raw = _post_json(endpoint, payload)
    result = _require_json_dict(parsed, raw, "Bark")
    if not _is_exact_int(result.get("code"), 200):
        raise NotificationError(str(result.get("message") or f"Bark 返回异常：{result}"))
    return "Bark 已接受推送"


def _send_pushplus(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    token = settings.token.strip()
    if not token:
        raise NotificationError("请填写 PushPlus Token。")
    content = f"{body}\n\n链接：{target_url}" if target_url else body
    _, parsed, raw = _post_json(
        "https://www.pushplus.plus/send",
        {"token": token, "title": title, "content": content, "template": "txt"},
    )
    result = _require_json_dict(parsed, raw, "PushPlus")
    if not _is_exact_int(result.get("code"), 200):
        raise NotificationError(str(result.get("msg") or f"PushPlus 返回异常：{result}"))
    return "PushPlus 推送请求已提交"


def _send_serverchan(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    endpoint = _resolve_serverchan_endpoint(settings.token)
    desp = f"{body}\n\n[打开猫眼页面]({target_url})" if target_url else body
    _, parsed, raw = _post_form(endpoint, {"title": title, "desp": desp})
    result = _require_json_dict(parsed, raw, "Server酱")
    if not _is_exact_int(result.get("code"), 0):
        raise NotificationError(str(result.get("message") or f"Server酱返回异常：{result}"))
    return "Server酱已接受推送"


def _send_wecom(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    url = _require_https_url(settings.webhook_url, "企业微信机器人 Webhook")
    content = f"**{title}**\n{body}"
    if target_url:
        content += f"\n\n[点击打开猫眼页面]({target_url})"
    _, parsed, raw = _post_json(url, {"msgtype": "markdown", "markdown": {"content": content}})
    result = _require_json_dict(parsed, raw, "企业微信机器人")
    if not _is_exact_int(result.get("errcode"), 0):
        raise NotificationError(str(result.get("errmsg") or f"企业微信返回异常：{result}"))
    return "企业微信机器人已发送"


def _send_feishu(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    url = _require_https_url(settings.webhook_url, "飞书机器人 Webhook")
    text = f"{title}\n\n{body}"
    if target_url:
        text += f"\n\n购票链接：{target_url}"
    _, parsed, raw = _post_json(url, {"msg_type": "text", "content": {"text": text}})
    result = _require_json_dict(parsed, raw, "飞书机器人")
    code = result.get("code")
    status_code = result.get("StatusCode")
    ok = _is_exact_int(code, 0) or (code is None and _is_exact_int(status_code, 0))
    if not ok:
        raise NotificationError(str(result.get("msg") or result.get("StatusMessage") or f"飞书返回异常：{result}"))
    return "飞书机器人已发送"


def _send_dingtalk(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    url = _require_https_url(settings.webhook_url, "钉钉机器人 Webhook")
    text = f"{title}\n\n{body}"
    if target_url:
        text += f"\n\n购票链接：{target_url}"
    _, parsed, raw = _post_json(url, {"msgtype": "text", "text": {"content": text}})
    result = _require_json_dict(parsed, raw, "钉钉机器人")
    if not _is_exact_int(result.get("errcode"), 0):
        raise NotificationError(str(result.get("errmsg") or f"钉钉返回异常：{result}"))
    return "钉钉机器人已发送"


def _send_webhook(settings: NotificationSettings, title: str, body: str, target_url: str) -> str:
    url = _require_https_url(settings.webhook_url, "自定义 Webhook")
    status, _, _ = _post_json(url, {"title": title, "body": body, "url": target_url})
    if not (200 <= status < 300):
        raise NotificationError(f"自定义 Webhook 返回异常状态码：HTTP {status}")
    return f"Webhook 已发送（HTTP {status}）"


_PROVIDER_DISPATCH = {
    "bark": _send_bark,
    "pushplus": _send_pushplus,
    "serverchan": _send_serverchan,
    "wecom": _send_wecom,
    "feishu": _send_feishu,
    "dingtalk": _send_dingtalk,
    "webhook": _send_webhook,
}


def send_notification(settings: NotificationSettings, title: str, body: str, target_url: str = "") -> str:
    provider = (settings.provider or "none").strip().lower()
    if provider == "none":
        raise NotificationError("尚未配置手机/群推送渠道。")
    handler = _PROVIDER_DISPATCH.get(provider)
    if handler is None:
        raise NotificationError("未知推送渠道。")
    return handler(settings, title, body, target_url)
