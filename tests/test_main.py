"""全部使用模拟响应，不调用微信，不依赖真实配置。"""
import contextlib
from datetime import date, datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as app
import requests


def config():
    return {
        "app_id": "test-app", "app_secret": "test-secret", "template_id": "test-template",
        "user": ["openid-one", "openid-two"], "province": "山东", "city": "济南",
        "love_date": "2020-01-01", "birthday1": {"name": "小明", "birthday": "2000-06-15"},
        "birthday2": {"name": "小红", "birthday": "r2000-12-30"},
    }


def response(data=None, status=200, text=""):
    result = Mock(status_code=status, text=text)
    result.json.return_value = data
    return result


class ConfigTests(unittest.TestCase):
    def test_legacy_config_and_json(self):
        self.assertEqual(app.parse_config(repr(config())), config())
        self.assertEqual(app.parse_config(json.dumps(config())), config())

    def test_executable_config_rejected(self):
        with self.assertRaises(app.ConfigError):
            app.parse_config("__import__('os').system('echo should-not-run')")

    def test_environment_without_config_file(self):
        cfg = config()
        cfg["user"].append("openid-one")
        with patch.dict(os.environ, {"WECHAT_CONFIG": repr(cfg)}):
            self.assertEqual(app.load_config(Path("missing-config.txt"))["user"], ["openid-one", "openid-two"])

    def test_missing_fields_fail_before_network(self):
        cfg = config()
        del cfg["app_secret"]
        with patch.dict(os.environ, {"WECHAT_CONFIG": repr(cfg)}):
            with self.assertRaisesRegex(app.ConfigError, "app_secret"):
                app.load_config()

    def test_invalid_date_and_user_and_birthday(self):
        for key, value in (("love_date", "2024-02-30"), ("user", "openid"),
                           ("birthday1", {"name": "a", "birthday": "2000-13-01"})):
            cfg = config()
            cfg[key] = value
            with self.subTest(key=key), patch.dict(os.environ, {"WECHAT_CONFIG": repr(cfg)}):
                with self.assertRaises(app.ConfigError):
                    app.load_config()

    def test_dry_run_never_opens_network(self):
        with patch.dict(os.environ, {"WECHAT_CONFIG": repr(config())}), \
                patch.object(app.requests, "Session") as session, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(app.main(["--dry-run"]), 0)
        session.assert_not_called()
        payload = json.loads(output.getvalue())
        self.assertNotIn("test-secret", output.getvalue())
        self.assertEqual(payload["touser"], "[接收人已隐藏]")

    def test_file_path_does_not_depend_on_cwd(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.txt"
            path.write_text(repr(config()), encoding="utf-8-sig")
            with patch.dict(os.environ, {"WECHAT_CONFIG": ""}):
                self.assertEqual(app.load_config(path)["city"], "济南")


class PublicServiceTests(unittest.TestCase):
    def test_weather_javascript_multiple_assignments(self):
        text = 'var unrelated={"a":null};var cityDZ={"weatherinfo":{"weather":"晴;多云","temp":"28℃","tempn":"18℃"}};var more={};'
        self.assertEqual(app.parse_weather(text), ("晴;多云", "28℃", "18℃"))

    def test_weather_plain_json(self):
        self.assertEqual(app.parse_weather('{"weatherinfo":{"weather":"晴","temp":28,"tempn":18}}'), ("晴", "28", "18"))

    def test_weather_bad_responses(self):
        for text in ("<html>Forbidden</html>", "var cityDZ={};", "__import__('os').system('echo unsafe')"):
            with self.subTest(text=text), self.assertRaises(app.ServiceError):
                app.parse_weather(text)

    def test_weather_get_uses_https_and_timeout(self):
        session = Mock()
        session.get.return_value = response(text='var cityDZ={"weatherinfo":{"weather":"晴","temp":"28","tempn":"18"}};')
        app.get_weather(session, "山东", "济南")
        self.assertTrue(session.get.call_args.args[0].startswith("https://"))
        self.assertEqual(session.get.call_args.kwargs["timeout"], app.TIMEOUT)

    def test_get_timeout_retries_are_bounded(self):
        session = Mock()
        session.get.side_effect = requests.Timeout("secret-url")
        with patch.object(app.time, "sleep"), self.assertRaises(app.ServiceError) as caught:
            app.get_response(session, "https://example.com", "测试接口")
        self.assertEqual(session.get.call_count, 3)
        self.assertNotIn("secret-url", str(caught.exception))

    def test_get_transient_status_retried(self):
        session = Mock()
        good = response({})
        session.get.side_effect = [response(status=503), good]
        with patch.object(app.time, "sleep"):
            self.assertIs(app.get_response(session, "https://example.com", "测试接口"), good)
        self.assertEqual(session.get.call_count, 2)

    def test_get_403_not_retried(self):
        session = Mock()
        session.get.return_value = response(status=403)
        with self.assertRaisesRegex(app.ServiceError, "403"):
            app.get_response(session, "https://example.com", "测试接口")
        self.assertEqual(session.get.call_count, 1)

    def test_ciba_https_success_and_invalid_json(self):
        session = Mock()
        session.get.return_value = response({"note": "早安", "content": "Good morning"})
        self.assertEqual(app.get_ciba(session), ("早安", "Good morning"))
        self.assertEqual(session.get.call_args.args[0], "https://open.iciba.com/dsapi/")
        session.get.return_value.json.side_effect = ValueError("bad json")
        with self.assertRaises(app.ServiceError):
            app.get_ciba(session)


class CalendarTests(unittest.TestCase):
    def test_birthday_today_integer_zero(self):
        self.assertEqual(app.get_birthday("2000-06-15", 2026, date(2026, 6, 15)), 0)

    def test_solar_passed_birthday(self):
        self.assertEqual(app.get_birthday("2000-01-01", 2026, date(2026, 12, 31)), 1)

    def test_leap_day_waits_until_next_leap_year(self):
        self.assertEqual(app.get_birthday("2000-02-29", 2025, date(2025, 3, 1)), (date(2028, 2, 29) - date(2025, 3, 1)).days)

    def test_lunar_december_before_chinese_new_year(self):
        self.assertEqual(app.get_birthday("r2000-12-30", 2024, date(2024, 1, 1)), 39)

    def test_lunar_birthday_today(self):
        self.assertEqual(app.get_birthday("r2000-12-30", 2024, date(2024, 2, 9)), 0)

    def test_missing_lunar_day_skips_invalid_year(self):
        days = app.get_birthday("r2000-12-30", 2025, date(2025, 2, 1))
        self.assertGreater(days, 0)

    def test_beijing_date_and_template_fields_preserved(self):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
                return instant.astimezone(tz)
        cfg = config()
        with patch.object(app, "datetime", FrozenDateTime):
            payload = app.build_message(cfg, "user", app.FALLBACK_WEATHER, app.FALLBACK_NOTE)
        self.assertEqual(payload["data"]["date"]["value"], "2026-12-03 星期四")
        self.assertEqual(set(payload["data"]), {"date", "city", "weather", "max_temperature", "min_temperature", "love_day", "note_ch", "note_en", "birthday1", "birthday2"})


class WeChatTests(unittest.TestCase):
    def test_token_error_retains_actual_code(self):
        session = Mock()
        session.get.return_value = response({"errcode": 40164, "errmsg": "invalid ip"})
        with self.assertRaises(app.WeChatError) as caught:
            app.get_access_token(session, config())
        self.assertEqual(caught.exception.code, 40164)
        self.assertIn("白名单", str(caught.exception))

    def test_post_timeout_not_retried(self):
        session = Mock()
        session.post.side_effect = requests.Timeout("url?access_token=PRIVATE")
        with self.assertRaisesRegex(app.ServiceError, "状态未知") as caught:
            app.send_message(session, "PRIVATE", {})
        self.assertEqual(session.post.call_count, 1)
        self.assertNotIn("PRIVATE", str(caught.exception))

    def test_post_http_error_and_missing_code_and_success(self):
        session = Mock()
        for result in (response({}, status=500), response({}), response({"errcode": 40037, "errmsg": "invalid template"})):
            session.post.return_value = result
            with self.assertRaises(app.ServiceError):
                app.send_message(session, "token", {})
        session.post.return_value = response({"errcode": 0, "errmsg": "ok"})
        app.send_message(session, "token", {})

    def test_external_service_failure_still_sends(self):
        with patch.object(app, "get_access_token", return_value="token"), \
                patch.object(app, "get_weather", side_effect=app.ServiceError("weather failed")), \
                patch.object(app, "get_ciba", side_effect=app.ServiceError("ciba failed")), \
                patch.object(app, "send_message") as send:
            self.assertEqual(app.run(config(), Mock()), 0)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args[2]["data"]["weather"]["value"], app.FALLBACK_WEATHER[0])

    def test_partial_failure_continues_and_returns_nonzero(self):
        with patch.object(app, "get_access_token", return_value="token"), \
                patch.object(app, "get_weather", return_value=app.FALLBACK_WEATHER), \
                patch.object(app, "get_ciba", return_value=app.FALLBACK_NOTE), \
                patch.object(app, "send_message", side_effect=[app.WeChatError(40003, "bad openid"), None]) as send:
            self.assertEqual(app.run(config(), Mock()), 1)
        self.assertEqual(send.call_count, 2)

    def test_expired_token_refreshes_once(self):
        with patch.object(app, "get_access_token", side_effect=["old", "new"]) as token, \
                patch.object(app, "get_weather", return_value=app.FALLBACK_WEATHER), \
                patch.object(app, "get_ciba", return_value=app.FALLBACK_NOTE), \
                patch.object(app, "send_message", side_effect=[app.WeChatError(42001, "expired"), None, None]) as send:
            self.assertEqual(app.run(config(), Mock()), 0)
        self.assertEqual(token.call_count, 2)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(send.call_args_list[1].args[1], "new")

    def test_log_hides_credentials_and_newlines(self):
        app.SECRET_VALUES.add("super-secret")
        text = app.redact("super-secret\naccess_token=foo&secret=bar")
        self.assertNotIn("super-secret", text)
        self.assertNotIn("foo", text)
        self.assertNotIn("bar", text)
        self.assertNotIn("\n", text)


if __name__ == "__main__":
    unittest.main()
