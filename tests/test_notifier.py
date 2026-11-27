from __future__ import annotations

import http.client
import json
import unittest
from unittest.mock import patch

from cinema_watcher.models import NotificationSettings
from cinema_watcher.notifier import NotificationError, is_mobile_push_enabled, send_notification


class _FakeResponse:
    def __init__(self, body: str, status: int = 200):
        self._body = body.encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class NotifierContractTests(unittest.TestCase):
    def _run_with_fake_http(
        self, settings: NotificationSettings, response_body: str, status: int = 200
    ) -> tuple[str, object]:
        captured = []

        def fake_urlopen(request, timeout=15):
            captured.append(request)
            return _FakeResponse(response_body, status=status)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = send_notification(settings, "发现新排片", "正文内容", "https://www.maoyan.com/cinema/12345")
        return result, captured[0]

    def test_feishu_uses_official_msg_type_field(self) -> None:
        result, req = self._run_with_fake_http(
            NotificationSettings("feishu", "", "https://open.feishu.cn/open-apis/bot/v2/hook/demo"),
            json.dumps({"code": 0, "msg": "success"}),
        )
        self.assertIn("飞书", result)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["msg_type"], "text")
        self.assertNotIn("msgtype", body)
        self.assertIn("发现新排片", body["content"]["text"])

    def test_wecom_and_dingtalk_payload_contracts(self) -> None:
        res1, req1 = self._run_with_fake_http(
            NotificationSettings("wecom", "", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"),
            json.dumps({"errcode": 0, "errmsg": "ok"}),
        )
        self.assertIn("企业微信", res1)
        body1 = json.loads(req1.data.decode("utf-8"))
        self.assertEqual(body1["msgtype"], "markdown")

        res2, req2 = self._run_with_fake_http(
            NotificationSettings("dingtalk", "", "https://oapi.dingtalk.com/robot/send?access_token=xyz"),
            json.dumps({"errcode": 0, "errmsg": "ok"}),
        )
        self.assertIn("钉钉", res2)
        body2 = json.loads(req2.data.decode("utf-8"))
        self.assertEqual(body2["msgtype"], "text")

    def test_bark_key_and_custom_server(self) -> None:
        res1, req1 = self._run_with_fake_http(
            NotificationSettings("bark", "demoKey", ""),
            json.dumps({"code": 200, "message": "success"}),
        )
        self.assertIn("Bark", res1)
        self.assertEqual(req1.full_url, "https://api.day.app/demoKey")

        _, req2 = self._run_with_fake_http(
            NotificationSettings("bark", "https://bark.myhost.com/customKey/", ""),
            json.dumps({"code": 200}),
        )
        self.assertEqual(req2.full_url, "https://bark.myhost.com/customKey")

    def test_pushplus_and_serverchan_turbo_sc3(self) -> None:
        res_pp, req_pp = self._run_with_fake_http(
            NotificationSettings("pushplus", "pp-tok", ""),
            json.dumps({"code": 200, "msg": "请求成功"}),
        )
        self.assertIn("PushPlus", res_pp)
        self.assertEqual(json.loads(req_pp.data.decode("utf-8"))["token"], "pp-tok")

        _, req_turbo = self._run_with_fake_http(
            NotificationSettings("serverchan", "SCT12345ABC", ""),
            json.dumps({"code": 0}),
        )
        self.assertEqual(req_turbo.full_url, "https://sctapi.ftqq.com/SCT12345ABC.send")

        _, req_sc3 = self._run_with_fake_http(
            NotificationSettings("serverchan", "sctp9876tXYZ", ""),
            json.dumps({"code": 0}),
        )
        self.assertEqual(req_sc3.full_url, "https://9876.push.ft07.com/send/sctp9876tXYZ.send")

    def test_html_maintenance_or_missing_code_or_bad_type_rejected_on_dedicated_providers(self) -> None:
        providers = [
            NotificationSettings("bark", "k", ""),
            NotificationSettings("pushplus", "k", ""),
            NotificationSettings("serverchan", "SCT1", ""),
            NotificationSettings("wecom", "", "https://qyapi.weixin.qq.com/hook"),
            NotificationSettings("feishu", "", "https://open.feishu.cn/hook"),
            NotificationSettings("dingtalk", "", "https://oapi.dingtalk.com/hook"),
        ]
        bad_bodies = ["<html>502 Maintenance</html>", "", "{}", json.dumps({"code": [], "errcode": []})]
        for cfg in providers:
            for body in bad_bodies:
                with self.subTest(provider=cfg.provider, body=body):
                    with self.assertRaises(NotificationError):
                        self._run_with_fake_http(cfg, body, status=200)

        # Custom webhook still accepts HTTP 200 regardless of body format
        res, _ = self._run_with_fake_http(
            NotificationSettings("webhook", "", "https://example.com/hook"),
            "OK",
            status=200,
        )
        self.assertIn("HTTP 200", res)

    def test_incomplete_read_wrapped_as_notification_error(self) -> None:
        class BrokenReadResponse(_FakeResponse):
            def read(self) -> bytes:
                raise http.client.IncompleteRead(b"partial")

        with patch("urllib.request.urlopen", return_value=BrokenReadResponse("")):
            with self.assertRaises(NotificationError):
                send_notification(NotificationSettings("bark", "k", ""), "标题", "正文")

    def test_missing_provider(self) -> None:
        self.assertFalse(is_mobile_push_enabled(NotificationSettings()))
        with self.assertRaises(NotificationError):
            send_notification(NotificationSettings(), "标题", "内容")


if __name__ == "__main__":
    unittest.main()
