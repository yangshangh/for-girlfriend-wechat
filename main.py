"""微信每日提醒。兼容旧 config.txt；--dry-run 完全离线，不发送消息。"""

import argparse
import ast
import json
import logging
import os
from pathlib import Path
import random
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests
from zhdate import ZhDate

import cityinfo


ROOT = Path(__file__).resolve().parent
BEIJING = timezone(timedelta(hours=8))
TIMEOUT = (5, 15)
LOG = logging.getLogger("weixin")
FALLBACK_WEATHER = ("天气暂时无法获取", "--", "--")
FALLBACK_NOTE = ("愿你今天也有好心情。", "Wishing you a lovely day.")
SECRET_VALUES = set()


class ServiceError(RuntimeError):
    pass


class ConfigError(RuntimeError):
    pass


class WeChatError(ServiceError):
    def __init__(self, code, message):
        self.code = code
        hints = {
            40001: "微信凭证无效，请检查 AppSecret 或其他程序是否刷新了凭证",
            40013: "AppID 无效",
            40125: "AppSecret 无效",
            40164: "运行机器的出口 IP 不在微信白名单中，请检查公众号后台设置",
            40003: "接收人的 OpenID 无效，请确认属于当前公众号",
            40036: "模板 ID 格式或长度不正确",
            40037: "模板 ID 无效，请确认属于当前公众号",
            43004: "接收人尚未关注公众号",
            45009: "微信接口调用次数已达上限",
            48001: "当前账号没有此接口权限",
            40014: "access_token 无效",
            42001: "access_token 已过期",
        }
        super().__init__(f"微信错误 {code}: {message}；{hints.get(code, '请根据微信错误码排查')}")


def redact(message):
    text = str(message)
    for value in sorted(SECRET_VALUES, key=len, reverse=True):
        if value:
            text = text.replace(value, "[已隐藏]")
    text = re.sub(r"(?i)(access_token|secret|appid)=([^\s&]+)", r"\1=[已隐藏]", text)
    return text.replace("\r", " ").replace("\n", " ")


class SafeFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


def setup_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter("%(levelname)s: %(message)s"))
    LOG.handlers = [handler]
    LOG.setLevel(logging.INFO)
    LOG.propagate = False


def parse_config(text):
    try:
        result = json.loads(text)
    except ValueError:
        try:
            result = ast.literal_eval(text)
        except (ValueError, SyntaxError, TypeError):
            raise ConfigError("配置格式不正确：请使用 JSON 或原来的字典格式") from None
    if not isinstance(result, dict):
        raise ConfigError("配置必须是一个字典对象")
    return result


def birthday_parts(value):
    if not isinstance(value, str):
        raise ValueError("生日须为字符串")
    parts = value.split("-")
    if len(parts) != 3:
        raise ValueError("生日格式不正确")
    lunar = parts[0].startswith("r")
    month, day = int(parts[1]), int(parts[2])
    if lunar:
        if not (1 <= month <= 12 and 1 <= day <= 30):
            raise ValueError("农历生日月日不正确")
    else:
        date(2000, month, day)  # 允许 2 月 29 日。
    return lunar, month, day


def load_config(path=None):
    text = os.environ.get("WECHAT_CONFIG", "").strip()
    if not text:
        try:
            text = Path(path or ROOT / "config.txt").read_text(encoding="utf-8-sig")
        except OSError:
            raise ConfigError("无法读取 config.txt，请放在程序旁，或设置 WECHAT_CONFIG") from None
    cfg = parse_config(text)
    for key in ("app_id", "app_secret", "template_id", "province", "city", "love_date"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise ConfigError(f"配置字段 {key} 必须是非空字符串")
    users = cfg.get("user")
    if not isinstance(users, list) or not users or any(
        not isinstance(user, str) or not user.strip() for user in users
    ):
        raise ConfigError("user 必须是至少包含一个 OpenID 的字符串列表")
    cfg["user"] = list(dict.fromkeys(users))
    try:
        date.fromisoformat(cfg["love_date"])
    except ValueError:
        raise ConfigError("love_date 必须是有效日期，格式为 YYYY-MM-DD") from None
    for key, value in cfg.items():
        if key.startswith("birth"):
            if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not value["name"]:
                raise ConfigError(f"{key} 须包含 name 和 birthday")
            try:
                birthday_parts(value.get("birthday"))
            except (ValueError, TypeError):
                raise ConfigError(f"{key} 的生日不正确，公历用 YYYY-MM-DD，农历用 rYYYY-MM-DD") from None
    SECRET_VALUES.update([cfg["app_id"], cfg["app_secret"], cfg["template_id"], *cfg["user"]])
    return cfg


def get_response(session, url, label, **kwargs):
    """只重试只读 GET；日志不包含带凭证的请求 URL。"""
    for attempt in range(3):
        try:
            response = session.get(url, timeout=TIMEOUT, **kwargs)
        except requests.RequestException:
            if attempt == 2:
                raise ServiceError(f"{label}连接失败或超时（已尝试 3 次）") from None
        else:
            if response.status_code < 400:
                return response
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise ServiceError(f"{label}返回 HTTP {response.status_code}")
        time.sleep(0.5 * (2 ** attempt))
    raise ServiceError(f"{label}请求失败")


def response_json(response, label):
    try:
        obj = response.json()
    except ValueError:
        raise ServiceError(f"{label}返回的内容不是有效 JSON") from None
    if not isinstance(obj, dict):
        raise ServiceError(f"{label}返回的数据结构不正确")
    return obj


def get_access_token(session, cfg):
    response = get_response(
        session, "https://api.weixin.qq.com/cgi-bin/token", "微信凭证接口",
        params={"grant_type": "client_credential", "appid": cfg["app_id"], "secret": cfg["app_secret"]},
    )
    data = response_json(response, "微信凭证接口")
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise WeChatError(data.get("errcode", "未知"), data.get("errmsg", "响应中缺少 access_token"))
    SECRET_VALUES.add(token)
    return token


def parse_weather(text):
    # 兼容 JSON 与 var cityDZ = {...};，不执行服务端返回的 JavaScript。
    candidates = [text.lstrip("\ufeff \r\n")]
    candidates.extend(text[match.end():] for match in re.finditer(
        r"(?:^|;)\s*(?:var\s+)?[A-Za-z_$][\w$]*\s*=\s*", text
    ))
    for candidate in candidates:
        try:
            obj, _ = json.JSONDecoder().raw_decode(candidate.lstrip())
            info = obj["weatherinfo"]
            result = tuple(info[key] for key in ("weather", "temp", "tempn"))
            if all(isinstance(value, (str, int, float)) and str(value).strip() for value in result):
                return tuple(str(value) for value in result)
        except (ValueError, KeyError, TypeError):
            continue
    raise ServiceError("天气接口数据格式已变更或缺少天气字段")


def get_weather(session, province, city):
    try:
        area = cityinfo.cityInfo[province][city]["AREAID"]
    except KeyError:
        raise ServiceError("未找到配置的省份/城市，请沿用 cityinfo.py 中的名称") from None
    response = get_response(
        session, f"https://d1.weather.com.cn/dingzhi/{area}.html", "天气接口",
        params={"_": int(time.time() * 1000)},
        headers={"Referer": f"https://www.weather.com.cn/weather1d/{area}.shtml"},
    )
    response.encoding = "utf-8"
    return parse_weather(response.text)


def get_ciba(session):
    data = response_json(get_response(session, "https://open.iciba.com/dsapi/", "每日一句接口"), "每日一句接口")
    if any(not isinstance(data.get(key), str) or not data[key].strip() for key in ("note", "content")):
        raise ServiceError("每日一句接口缺少中英文句子")
    return data["note"], data["content"]


def get_birthday(birthday, year, today):
    """返回到下一次生日的整数天数；农历以 today 所在农历年为起点。"""
    lunar, month, day = birthday_parts(birthday)
    if lunar:
        first_year = ZhDate.from_datetime(datetime.combine(today, datetime.min.time())).lunar_year
        for candidate_year in range(first_year, min(first_year + 9, 2101)):
            try:
                candidate = ZhDate(candidate_year, month, day).to_datetime().date()
            except (TypeError, ValueError):  # 某年的该农历月没有三十日。
                continue
            if candidate >= today:
                return (candidate - today).days
    else:
        for candidate_year in range(today.year, today.year + 9):
            try:
                candidate = date(candidate_year, month, day)
            except ValueError:  # 2 月 29 日等待下一个闰年。
                continue
            if candidate >= today:
                return (candidate - today).days
    raise ValueError("无法在历法支持范围内找到下一次生日")


def build_message(cfg, user, weather, note, today=None):
    today = today or datetime.now(BEIJING).date()
    week = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")[today.weekday()]
    values = {
        "date": f"{today} {week}", "city": cfg["city"], "weather": weather[0],
        "max_temperature": weather[1], "min_temperature": weather[2],
        "love_day": (today - date.fromisoformat(cfg["love_date"])).days,
        "note_ch": note[0], "note_en": note[1],
    }
    for key, value in cfg.items():
        if key.startswith("birth"):
            try:
                days = get_birthday(value["birthday"], today.year, today)
                name = value["name"]
                values[key] = f"今天{name}生日哦，祝{name}生日快乐！" if days == 0 else f"距离{name}的生日还有{days}天"
            except (ValueError, TypeError):
                LOG.warning("%s 的生日换算失败，其他提醒继续发送", key)
                values[key] = "生日日期暂时无法换算"
    return {
        "touser": user, "template_id": cfg["template_id"],
        "url": "https://weixin.qq.com/download", "topcolor": "#FF0000",
        "data": {key: {"value": str(value), "color": f"#{random.randint(0, 0xFFFFFF):06x}"} for key, value in values.items()},
    }


def send_message(session, token, payload):
    # POST 超时可能代表微信已收到，禁止盲目重试以免重复推送。
    try:
        response = session.post(
            "https://api.weixin.qq.com/cgi-bin/message/template/send",
            params={"access_token": token}, json=payload, timeout=TIMEOUT,
        )
    except requests.RequestException:
        raise ServiceError("微信发送连接失败或超时，发送状态未知；请先检查微信消息再决定是否重跑") from None
    if response.status_code >= 400:
        raise ServiceError(f"微信发送返回 HTTP {response.status_code}；请确认是否收到消息再重跑")
    data = response_json(response, "微信发送接口")
    if "errcode" not in data:
        raise ServiceError("微信发送接口缺少 errcode，发送状态未知")
    if data["errcode"] != 0:
        raise WeChatError(data["errcode"], data.get("errmsg", "未提供错误说明"))


def run(cfg, session):
    token = get_access_token(session, cfg)
    try:
        weather = get_weather(session, cfg["province"], cfg["city"])
    except ServiceError as error:
        LOG.warning("%s；使用备用天气文案", error)
        weather = FALLBACK_WEATHER
    try:
        note = get_ciba(session)
    except ServiceError as error:
        LOG.warning("%s；使用备用每日一句", error)
        note = FALLBACK_NOTE
    failed = 0
    today = datetime.now(BEIJING).date()
    for index, user in enumerate(cfg["user"], 1):
        payload = build_message(cfg, user, weather, note, today)
        try:
            try:
                send_message(session, token, payload)
            except WeChatError as error:
                if error.code not in (40001, 40014, 42001):
                    raise
                LOG.warning("微信凭证失效，重新获取后尝试本条消息一次")
                token = get_access_token(session, cfg)
                send_message(session, token, payload)
        except ServiceError as error:
            failed += 1
            LOG.error("第 %s 位接收人推送失败：%s", index, error)
        else:
            LOG.info("第 %s 位接收人推送成功（微信接口已受理）", index)
    LOG.info("本次完成：成功 %s，失败 %s", len(cfg["user"]) - failed, failed)
    return 1 if failed else 0


def main(argv=None):
    setup_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="配置文件路径；WECHAT_CONFIG 环境变量优先")
    parser.add_argument("--dry-run", action="store_true", help="离线预览模板内容，不请求任何接口、不发送微信")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.dry_run:
            payload = build_message(cfg, "[接收人已隐藏]", FALLBACK_WEATHER, FALLBACK_NOTE)
            payload["template_id"] = "[模板 ID 已隐藏]"
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            LOG.info("离线预览完成，天气和每日一句为备用内容，没有发送微信")
            return 0
        with requests.Session() as session:
            session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; WechatDailyReminder/2.0)"})
            return run(cfg, session)
    except (ConfigError, ServiceError) as error:
        LOG.error("%s", error)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
