#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qywx-push-gateway（Webhook 版）
==============================

在原 `kukudemajia/qywx_api` 的基础上做的兼容增强版：

* 保留原版 `/wechat`（GET/POST）、同一套环境变量、同一批消息类型；
* 新增 `POST /webhook`，可直接作为任意「JSON Webhook」推送目标的接收端
  （例如 Agent2API 的「设置 - 通知 - Webhook (JSON)」）；
* Webhook URL 上的 query 参数就是「预制参数」：num / touser / msgtype /
  title / picurl / redirect_url ... 每个请求都能临时覆盖；
* 推来的 JSON 会被自动渲染成人能看懂的中文文本（无需为每种事件写模板）；
* `?dry=1` 只回显将要发送的内容而不真正调用企业微信，方便联调。

消息类型（msgtype）：
    1 = text      纯文本
    2 = textcard  文本卡片（title / description / url / btntxt）
    3 = news      图文卡片（title / description / picurl / url）
    4 = mpnews    图文消息（title / content / media_id / url）
    5 = markdown  微信插件与企业微信客户端支持

典型 URL：
    http://<host>:5105/webhook?key=<安全码>&num=1&touser=@all&title=Agent2API
    http://<host>:5105/webhook?key=<安全码>&num=1&touser=zhangsan|wangwu&msgtype=1
    http://<host>:5105/webhook?key=<安全码>&dry=1        # 只看渲染结果

作者备注：源码基于 Docker Hub 镜像行为与 README 复刻，未参考原作者未公开的实现。
"""

from __future__ import annotations

import hmac
import html as _html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import deque
from typing import Any
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, request

VERSION = os.environ.get("QYWX_VERSION", "").strip() or "qywx-push-gateway/1.0.0"
# 构建时间由镜像注入（Dockerfile 的 QYWX_BUILDTIME，CI 传 UTC ISO 8601）；
# 源码直跑 / 本地构建未传时为 dev，不再把某个固定日期焊进代码。
BUILDTIME = os.environ.get("QYWX_BUILDTIME", "").strip() or "dev"

# --------------------------------------------------------------------------- #
# 配置（全部来自环境变量，与镜像原有约定保持一致）
# --------------------------------------------------------------------------- #


def _env(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _split(value: str) -> list[str]:
    return [p.strip() for p in value.split(",") if p.strip()]


SECRET_KEY = _env("QYWX_SECRET_KEY")          # 自定义安全码（webhook key）
CORP_ID = _env("QYWX_CORPID")                 # 企业 ID
AGENT_IDS = _split(_env("QYWX_AGENTID"))      # 应用 AgentId，逗号分隔
SECRETS = _split(_env("QYWX_SECRET"))         # 应用 Secret，顺序与 AgentId 对应

API_BASE = _env("QYWX_API_BASE", "https://qyapi.weixin.qq.com").rstrip("/")
BIND = _env("QYWX_BIND", "0.0.0.0")
PORT = _env_int("QYWX_PORT", 5105)

DEFAULT_NUM = _env_int("QYWX_DEFAULT_NUM", 1)
DEFAULT_TOUSER = _env("QYWX_DEFAULT_TOUSER", "@all")
DEFAULT_MSGTYPE = _env("QYWX_DEFAULT_MSGTYPE", "1")

ALLOW_NO_AUTH = _env("QYWX_ALLOW_NO_AUTH", "0").lower() in ("1", "true", "yes", "on")
TOKEN_SAFETY = _env_int("QYWX_TOKEN_SAFETY", 300)   # token 提前多少秒过期
MAX_LINES = _env_int("QYWX_MAX_LINES", 30)          # 渲染时最多输出多少行
MAX_VALUE = _env_int("QYWX_MAX_VALUE", 200)         # 单个字段最多保留多少字符
RATE_LIMIT = _env_int("QYWX_RATE_LIMIT", 0)         # 每分钟最多几次，0=不限
TRUST_PROXY = _env("QYWX_TRUST_PROXY", "0").lower() in ("1", "true", "yes", "on")
HTTP_TIMEOUT = float(_env("QYWX_HTTP_TIMEOUT", "10"))
TZ_NAME = _env("QYWX_TZ", "Asia/Shanghai")

_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$")


def _resolve_tz(name: str):
    """把 QYWX_TZ 解析成 tzinfo：先试 IANA 名，再试 UTC±N，最后兜底 +8。"""
    name = (name or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
        m = _OFFSET_RE.match(name.upper())
        if m:
            sign = -1 if m.group(1) == "-" else 1
            return timezone(sign * timedelta(hours=int(m.group(2)),
                                             minutes=int(m.group(3) or 0)))
    return timezone(timedelta(hours=8))


TZ = _resolve_tz(TZ_NAME)

# 企业微信官方限制（字节）：text 2048；textcard 描述 512；news 描述 512；
# mpnews 内容 512 用作摘要；markdown 2048
CONTENT_LIMIT = {1: 2048, 2: 512, 3: 512, 4: 512, 5: 2048}
TITLE_LIMIT = 128
MSGTYPE_NAMES = {1: "text", 2: "textcard", 3: "news", 4: "mpnews", 5: "markdown"}
DEFAULT_BTNTXT = "详情"

log = logging.getLogger("qywx")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False


class BadRequest(Exception):
    """请求参数错误 → 400。"""


class ConfigError(Exception):
    """服务端配置缺失 → 503。"""


class UpstreamError(Exception):
    """企业微信返回错误 → 502。"""


class RateLimited(Exception):
    """超过限流阈值 → 429。"""


# --------------------------------------------------------------------------- #
# 文本渲染：把任意 JSON 变成企业微信里读起来舒服的中文消息
# --------------------------------------------------------------------------- #

# 常见字段的中文标签（Agent2API 等系统通知里高频出现）
LABELS = {
    "level": "级别", "severity": "级别", "priority": "级别",
    "event": "事件", "event_type": "事件", "type": "类型", "action": "动作",
    "status": "状态", "state": "状态", "result": "结果",
    "account": "账号", "account_name": "账号", "account_id": "账号",
    "user": "用户", "username": "用户", "user_id": "用户",
    "email": "邮箱", "phone": "手机",
    "ip": "IP", "ip_address": "IP", "location": "位置", "region": "地区",
    "device": "设备", "device_name": "设备", "host": "主机", "hostname": "主机",
    "title": "标题", "subject": "标题", "name": "名称",
    "message": "消息", "msg": "消息", "text": "内容", "content": "内容",
    "detail": "详情", "description": "描述", "desc": "描述", "markdown": "内容",
    "error": "错误", "error_message": "错误", "reason": "原因", "cause": "原因",
    "time": "时间", "timestamp": "时间", "created_at": "时间", "ts": "时间",
    "date": "日期", "duration": "耗时", "cost": "耗时", "count": "数量",
    "url": "链接", "link": "链接", "src": "来源", "source": "来源",
    "app": "应用", "app_name": "应用", "service": "服务", "module": "模块",
    "task": "任务", "job": "任务", "code": "代码", "http_code": "HTTP 状态",
    "badge": "徽标", "battery": "电量", "shop": "店铺",
}

# 渲染时的排序优先级（越靠前越先出现），其余字段保持原始顺序
PRIORITY = [
    "level", "severity", "priority",
    "event", "event_type", "type", "action",
    "name", "title", "subject", "status", "state", "result",
    "account", "account_name", "user", "username",
    "ip", "device", "host",
    "message", "msg", "text", "error", "error_message", "reason",
    "time", "timestamp", "created_at", "url", "link",
]

TITLE_KEYS = ("title", "subject", "name", "event_name")
# 当 body 里只有这些「纯内容」字段时，直接当正文，不再拆成 key: value
PURE_CONTENT_KEYS = ("content", "text", "markdown", "body")
MESSAGE_KEYS = ("message", "msg", "detail", "description", "desc")

NOISE_KEYS = {"signature", "sign", "nonce", "timestamp_sign", "encrypt"}

# 这些字段一律打码，避免把密码/令牌/cookie 推到企业微信里留痕
SENSITIVE_HINTS = ("password", "passwd", "pwd", "secret", "token", "cookie",
                   "authorization", "api_key", "apikey", "private_key", "session")
MASK_SENSITIVE = _env("QYWX_MASK_SENSITIVE", "1").lower() in ("1", "true", "yes", "on")


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in SENSITIVE_HINTS)


def _label(key: str) -> str:
    return LABELS.get(key, key)


def _looks_like_epoch(key: str, value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    if not any(t in key for t in ("time", "ts", "date", "at")):
        return False
    # 兼容秒级与毫秒级时间戳
    return 1_000_000_000 <= float(value) <= 4_000_000_000_000


def _fmt_scalar(key: str, value: Any) -> str:
    if value is None:
        return ""
    if MASK_SENSITIVE and key and _is_sensitive(key):
        return "***已隐藏***"
    if isinstance(value, bool):
        return "是" if value else "否"
    if _looks_like_epoch(key, value):
        ts = float(value)
        if ts > 4_000_000_000:  # 毫秒
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return str(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value).strip()
    if len(text) > MAX_VALUE:
        text = text[:MAX_VALUE] + "…"
    return text


def _ordered_keys(obj: dict) -> list[str]:
    def rank(k: str) -> tuple[int, int]:
        if k in PRIORITY:
            return (0, PRIORITY.index(k))
        return (1, 0)

    return sorted(obj.keys(), key=rank)


def _flatten(obj: Any, lines: list[str], prefix: str = "", depth: int = 0) -> None:
    if depth > 3:
        lines.append(prefix + _fmt_scalar("", obj))
        return

    if isinstance(obj, dict):
        for key in _ordered_keys(obj):
            if str(key).lower() in NOISE_KEYS:
                continue
            value = obj[key]
            label = _label(str(key))

            if isinstance(value, dict):
                if not value:
                    continue
                lines.append(f"{prefix}{label}:")
                _flatten(value, lines, prefix + "  ", depth + 1)
            elif isinstance(value, list):
                if not value:
                    continue
                if all(not isinstance(v, (dict, list)) for v in value):
                    joined = "、".join(_fmt_scalar(key, v) for v in value if _fmt_scalar(key, v))
                    if joined:
                        lines.append(f"{prefix}{label}: {joined}")
                else:
                    lines.append(f"{prefix}{label}:")
                    for item in value:
                        if isinstance(item, dict):
                            sub: list[str] = []
                            _flatten(item, sub, "", depth + 1)
                            if not sub:
                                continue
                            lines.append(f"{prefix}  - {sub[0]}")
                            lines.extend(f"{prefix}    {s}" for s in sub[1:])
                        elif isinstance(item, list):
                            _flatten(item, lines, prefix + "  ", depth + 1)
                        else:
                            lines.append(f"{prefix}  - {_fmt_scalar(key, item)}")
            else:
                text = _fmt_scalar(str(key), value)
                if text:
                    lines.append(f"{prefix}{label}: {text}")

    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _flatten(item, lines, prefix, depth + 1)
                lines.append(prefix + "-")
            else:
                lines.append(f"{prefix}- {_fmt_scalar('', item)}")
    else:
        text = _fmt_scalar("", obj)
        if text:
            lines.append(prefix + text)


def _compose(body: Any) -> tuple[str, str]:
    """返回 (title, content)，title 可能为空字符串。"""
    # 1) 纯字符串 / 纯 JSON 数组
    if isinstance(body, str):
        return "", body.strip()
    if not isinstance(body, dict):
        lines: list[str] = []
        _flatten(body, lines)
        return "", "\n".join(lines)

    body = {k: v for k, v in body.items() if str(k).lower() not in NOISE_KEYS}

    # 2) 顶层显式标题
    title = ""
    for key in TITLE_KEYS:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            title = value.strip()
            break

    # 3) 只有一个内容字段（message/content/text…）→ 直接当正文，不加“消息:”前缀
    usable = {k: v for k, v in body.items() if v not in (None, "", [], {})}
    if len(usable) == 1:
        only_key, only_value = next(iter(usable.items()))
        if only_key in PURE_CONTENT_KEYS + MESSAGE_KEYS and isinstance(only_value, str):
            return title, only_value.strip()

    # 4) 只有 1~2 个字段且是纯内容字段 → 直接当正文
    if len(usable) <= 2:
        for key in PURE_CONTENT_KEYS:
            value = usable.get(key)
            if isinstance(value, str) and value.strip():
                return title, value.strip()

    # 5) 其余情况全部展开成 key: value（跳过与标题重复的字段）
    lines: list[str] = []
    raw = dict(body)
    if title:
        for key in TITLE_KEYS:
            raw.pop(key, None)
        if not raw:
            return title, title
    _flatten(raw, lines)

    if len(lines) > MAX_LINES:
        rest = len(lines) - MAX_LINES
        lines = lines[:MAX_LINES] + [f"…（其余 {rest} 行已省略）"]

    return title, "\n".join(lines)


def truncate_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节截断，且不切坏半个汉字。"""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    if limit <= 3:
        return data[:limit].decode("utf-8", "ignore")
    return data[: limit - 3].decode("utf-8", "ignore") + "…"


# --------------------------------------------------------------------------- #
# 企业微信 API 客户端（token 缓存 + 失效重试）
# --------------------------------------------------------------------------- #

_tokens: dict[tuple[str, str], tuple[str, float]] = {}
_token_lock = threading.Lock()
TOKEN_ERRCODES = {40014, 42001, 41001}


def _fetch_token(secret: str) -> str:
    resp = requests.get(
        f"{API_BASE}/cgi-bin/gettoken",
        params={"corpid": CORP_ID, "corpsecret": secret},
        timeout=HTTP_TIMEOUT,
    )
    data = resp.json()
    if data.get("errcode"):
        raise UpstreamError(
            f"gettoken 失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}"
        )
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 7200))
    _tokens[(CORP_ID, secret)] = (token, time.time() + max(60, expires_in - TOKEN_SAFETY))
    return token


def get_token(secret: str, refresh: bool = False) -> str:
    key = (CORP_ID, secret)
    with _token_lock:
        if not refresh:
            cached = _tokens.get(key)
            if cached and cached[1] > time.time():
                return cached[0]
        return _fetch_token(secret)


def call_wecom(payload: dict, secret: str) -> dict:
    token = get_token(secret)
    resp = requests.post(
        f"{API_BASE}/cgi-bin/message/send",
        params={"access_token": token},
        json=payload,
        timeout=HTTP_TIMEOUT,
    )
    data = resp.json()
    # token 失效类错误：强制刷新后重试一次
    if data.get("errcode") in TOKEN_ERRCODES:
        log.warning("access_token 失效(errcode=%s)，刷新后重试", data.get("errcode"))
        token = get_token(secret, refresh=True)
        resp = requests.post(
            f"{API_BASE}/cgi-bin/message/send",
            params={"access_token": token},
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
        data = resp.json()
    return data


# --------------------------------------------------------------------------- #
# 请求处理
# --------------------------------------------------------------------------- #

_rate_bucket: dict[str, deque] = {}
_rate_lock = threading.Lock()


def client_ip() -> str:
    """取来源 IP（用于限流与日志）。

    只有显式开启 QYWX_TRUST_PROXY 才采信 X-Forwarded-For，否则任何人加个
    请求头就能伪造无限多个桶、绕开限流。
    """
    if TRUST_PROXY:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote_addr or ""


def check_rate_limit() -> None:
    if RATE_LIMIT <= 0:
        return
    who = client_ip() or "-"
    now = time.time()
    with _rate_lock:
        bucket = _rate_bucket.setdefault(who, deque())
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT:
            raise RateLimited(f"请求过于频繁（每分钟上限 {RATE_LIMIT} 次）")
        bucket.append(now)


def auth_ok(body_obj: Any = None) -> bool:
    if not SECRET_KEY:
        return ALLOW_NO_AUTH
    candidates = []
    if request.args.get("key"):
        candidates.append(request.args.get("key", ""))
    for header in ("X-Webhook-Key", "X-Api-Key", "X-Qywx-Key"):
        value = request.headers.get(header)
        if value:
            candidates.append(value.strip())
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        candidates.append(auth[7:].strip())
    # 兼容原版：POST JSON 里带 "key"
    if isinstance(body_obj, dict):
        body_key = body_obj.get("key")
        if isinstance(body_key, str) and body_key:
            candidates.append(body_key)
    return any(hmac.compare_digest(c, SECRET_KEY) for c in candidates if c)


def read_body() -> Any:
    if request.is_json:
        parsed = request.get_json(silent=True)
        if parsed is not None:
            return parsed
    if request.form:
        return request.form.to_dict()
    raw = request.get_data(cache=True, as_text=True).strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def pick(name: str, default: Any = None, body_obj: Any = None) -> Any:
    """取值优先级：URL query > body._qywx > body 顶层同名字段 > 环境变量默认值。

    后两级是为了兼容原版「POST JSON 直接传参」的用法，同时让 webhook 发送方
    在 body 里塞 title/content 也能被识别。
    """
    value = request.args.get(name)
    if value in (None, ""):
        if isinstance(body_obj, dict):
            extra = body_obj.get("_qywx")
            if isinstance(extra, dict) and extra.get(name) not in (None, ""):
                value = extra.get(name)
    if value in (None, ""):
        if isinstance(body_obj, dict):
            raw = body_obj.get(name)
            if raw not in (None, "") and not isinstance(raw, (dict, list)):
                value = raw
    if value in (None, ""):
        return default
    return value


def build_payload(msgtype: int, agentid: str, touser: str, title: str,
                  content: str, picurl: str, redirect_url: str, media_id: str,
                  btntxt: str = "") -> dict:
    if msgtype == 1:
        return {
            "touser": touser,
            "msgtype": "text",
            "agentid": agentid,
            "text": {"content": content},
        }
    if msgtype == 2:  # 扩展：文本卡片（title 限 128 字节，description 限 512 字节）
        description = content
        if "<div" not in description:
            # 企业微信文本卡片不渲染 <br/>（会原样显示），换行须用 div 分行；
            # 已带 div 的 HTML 描述原样透传
            lines = [
                f'<div class="normal">{_html.escape(line) or " "}</div>'
                for line in description.split("\n")
            ]
            # div 包裹会膨胀字节数，逐行累加确保不超 512 字节上限
            description = ""
            for line in lines:
                if len((description + line).encode("utf-8")) > 512:
                    break
                description += line
            if not description and lines:
                inner = truncate_bytes(_html.escape(content.split("\n")[0]), 512 - 27)
                description = f'<div class="normal">{inner}</div>'
        return {
            "touser": touser,
            "msgtype": "textcard",
            "agentid": agentid,
            "textcard": {
                "title": title,
                "description": description,
                "url": redirect_url,
                "btntxt": btntxt or DEFAULT_BTNTXT,
            },
        }
    if msgtype == 3:
        return {
            "touser": touser,
            "msgtype": "news",
            "agentid": agentid,
            "news": {
                "articles": [
                    {
                        "title": title,
                        "description": content,
                        "url": redirect_url,
                        "picurl": picurl,
                    }
                ]
            },
        }
    if msgtype == 4:
        html = content
        if "<" not in html:
            html = "<p>" + html.replace("\n", "<br/>") + "</p>"
        return {
            "touser": touser,
            "msgtype": "mpnews",
            "agentid": agentid,
            "mpnews": {
                "articles": [
                    {
                        "title": title,
                        "thumb_media_id": media_id,
                        "author": "",
                        "content_source_url": redirect_url,
                        "content": html,
                    }
                ]
            },
        }
    if msgtype == 5:  # 扩展：markdown（企业微信客户端支持）
        return {
            "touser": touser,
            "msgtype": "markdown",
            "agentid": agentid,
            "markdown": {"content": content},
        }
    raise BadRequest(f"msgtype 只能是 1/2/3/4/5，收到 {msgtype}")


def process(body_obj: Any, allow_dry: bool = True) -> dict:
    check_rate_limit()

    def as_int(name: str, default: Any) -> int:
        raw = pick(name, default, body_obj)
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            raise BadRequest(f"参数 {name} 必须是整数，收到 {raw!r}")

    msgtype = as_int("msgtype", DEFAULT_MSGTYPE)
    num = as_int("num", DEFAULT_NUM)
    # touser 与 toparty/totag 是并集关系：显式给了部门/标签又没给 touser 时，
    # 不应再回落成默认的 @all，否则等于全公司群发。
    touser_raw = pick("touser", None, body_obj)
    touser = str(touser_raw).strip() if touser_raw not in (None, "") else ""
    toparty = str(pick("toparty", "", body_obj)).strip()
    totag = str(pick("totag", "", body_obj)).strip()
    if not touser and not toparty and not totag:
        touser = DEFAULT_TOUSER
    picurl = str(pick("picurl", "", body_obj)).strip()
    # redirect_url 与 url 等价（textcard/news 都叫 url，这里统一接住）
    redirect_url = (str(pick("redirect_url", "", body_obj)).strip()
                    or str(pick("url", "", body_obj)).strip())
    media_id = str(pick("media_id", "", body_obj)).strip()
    btntxt = str(pick("btntxt", "", body_obj)).strip() or DEFAULT_BTNTXT
    no_title = str(pick("no_title", "0", body_obj)).lower() in ("1", "true", "yes", "on")
    dry = allow_dry and str(pick("dry", "0", body_obj)).lower() in ("1", "true", "yes", "on")

    if not 1 <= num <= len(AGENT_IDS):
        raise BadRequest(f"num={num} 超出范围：当前配置了 {len(AGENT_IDS)} 个应用")
    if num > len(SECRETS):
        raise BadRequest("QYWX_AGENTID 与 QYWX_SECRET 数量不一致，secret 不足")

    body_title, body_content = _compose(body_obj)
    title = str(pick("title", "", body_obj)).strip() or body_title or "最新消息"
    content = str(pick("content", "", body_obj)).strip() or body_content
    if not content:
        raise BadRequest("没有可发送的内容：请检查 webhook 请求体，或用 ?content= 显式指定")

    title = truncate_bytes(title, TITLE_LIMIT)
    content = truncate_bytes(content, CONTENT_LIMIT.get(msgtype, 2048))

    if msgtype == 1 and not no_title and (body_title or pick("title", "", body_obj)):
        content = truncate_bytes(f"【{title}】\n{content}", CONTENT_LIMIT[1])

    if msgtype == 2 and not redirect_url:
        # 企业微信对 textcard 的 url 是硬性要求：缺失会直接被拒（errcode=41010 missing url）
        raise BadRequest("msgtype=2(textcard) 必须提供 redirect_url（或等价参数 url）："
                         "企业微信会以 41010 missing url 拒绝整个请求")
    if msgtype == 4 and not media_id:
        raise BadRequest("msgtype=4(mpnews) 必须提供 media_id（图文缩略图素材 ID）")

    payload = build_payload(msgtype, AGENT_IDS[num - 1], touser, title, content,
                            picurl, redirect_url, media_id, btntxt)

    # 部门/标签投递：本企业实测 touser=<userid> 会被企业微信静默丢弃（errcode=0 但不投递），
    # toparty 与 @all 正常，故提供这两条通道作为可靠替代。
    if not touser:
        payload.pop("touser", None)
    if toparty:
        payload["toparty"] = toparty
    if totag:
        payload["totag"] = totag
    if payload.get("touser") and payload["touser"] != "@all" and not toparty:
        log.warning("touser=%s 走精确 userid 投递；本企业实测该通道静默失效"
                    "（errcode=0 但不投递），建议改用 toparty=<部门ID>",
                    payload["touser"])

    result = {
        "ok": True,
        "version": VERSION,
        "buildtime": BUILDTIME,
        "num": num,
        "agentid": AGENT_IDS[num - 1],
        "msgtype": msgtype,
        "msgtype_name": MSGTYPE_NAMES.get(msgtype),
        "dry": dry,
        "rendered": {"title": title, "content": content},
        "payload": payload,
    }

    if dry:
        result["wecom"] = {"errcode": None, "errmsg": "dry-run，未调用企业微信"}

    # ?debug=1 时把收到的原始 body 回显出来，方便摸清发送方的 JSON 结构
    if str(pick("debug", "0", body_obj)).lower() in ("1", "true", "yes", "on"):
        try:
            echo = json.dumps(body_obj, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            echo = str(body_obj)
        result["received"] = echo[:4000]

    if dry:
        return result

    data = call_wecom(payload, SECRETS[num - 1])
    result["wecom"] = data
    if data.get("errcode") not in (0, None):
        result["ok"] = False
        raise UpstreamError(
            f"企业微信返回失败: errcode={data.get('errcode')} errmsg={data.get('errmsg')}",
            result,
        )
    return result


def _config_problems() -> list[str]:
    """返回所有会让请求失败的配置问题；空列表 = 配置齐全。"""
    problems: list[str] = []
    if not CORP_ID:
        problems.append("QYWX_CORPID 未设置")
    if not AGENT_IDS:
        problems.append("QYWX_AGENTID 未设置")
    if not SECRETS:
        problems.append("QYWX_SECRET 未设置")
    if AGENT_IDS and any(not a.strip() for a in AGENT_IDS):
        problems.append("QYWX_AGENTID 含空值")
    if SECRETS and any(not s.strip() for s in SECRETS):
        problems.append("QYWX_SECRET 含空值")
    if AGENT_IDS and SECRETS and len(AGENT_IDS) != len(SECRETS):
        problems.append(f"QYWX_AGENTID({len(AGENT_IDS)}) 与 "
                        f"QYWX_SECRET({len(SECRETS)}) 数量不一致")
    if not SECRET_KEY and not ALLOW_NO_AUTH:
        problems.append("QYWX_SECRET_KEY 未设置（且未开 QYWX_ALLOW_NO_AUTH）")
    return problems


def _config_ready() -> None:
    problems = _config_problems()
    if problems:
        raise ConfigError("配置不完整：" + "；".join(problems))


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #


@app.get("/healthz")
def healthz():
    problems = _config_problems()
    body = {
        "ok": not problems,
        "version": VERSION,
        "buildtime": BUILDTIME,
        "apps": len(AGENT_IDS),
        "auth": bool(SECRET_KEY),
        "api_base": API_BASE,
    }
    if problems:
        # 配置缺失时容器不能被判 healthy：否则编排层以为服务可用，实际请求全 503。
        body["problems"] = problems
        return jsonify(body), 503
    return jsonify(body)


@app.get("/")
def index():
    return jsonify({
        "service": "qywx-push-gateway (webhook edition)",
        "version": VERSION,
        "buildtime": BUILDTIME,
        "endpoints": {
            "POST /webhook": "接收任意 JSON webhook 并推送到企业微信（推荐）",
            "GET|POST /wechat": "原版接口，参数全部走 query / JSON body",
            "GET /healthz": "健康检查",
        },
        "params": ["key", "num", "touser", "toparty", "totag",
                   "msgtype(1=text/2=textcard/3=news/4=mpnews/5=markdown)",
                   "title", "content", "picurl", "redirect_url(或 url)", "media_id",
                   "btntxt", "dry", "no_title"],
    })


@app.errorhandler(RateLimited)
def _handle_rate_limited(exc: RateLimited):
    resp = jsonify({"ok": False, "error": str(exc), "errcode": -1})
    resp.headers["Retry-After"] = "60"
    return resp, 429


@app.get("/webhook")
def webhook_help():
    """浏览器/探活工具直接打开时给个明确提示，而不是空白 405。"""
    return jsonify({
        "ok": False,
        "error": "GET 不支持：/webhook 只接受 POST（JSON body）",
        "hint": "只想验证网络是否通，请访问 /healthz；要发消息请用 POST /webhook?key=...",
        "example": ("curl -X POST 'http://<host>:5105/webhook?key=你的安全码&touser=@all' "
                    "-H 'Content-Type: application/json' -d '{\"message\":\"test\"}'"),
    }), 405


@app.post("/webhook")
def webhook():
    body_obj = read_body()
    if not auth_ok(body_obj):
        return jsonify({"ok": False, "error": "unauthorized：key 缺失或不匹配"}), 401
    _config_ready()
    try:
        result = process(body_obj)
        sent_to = result["payload"].get("touser") or ""
        if result["payload"].get("toparty"):
            sent_to += f" toparty={result['payload']['toparty']}"
        if result["payload"].get("totag"):
            sent_to += f" totag={result['payload']['totag']}"
        log.info("webhook ok num=%s msgtype=%s to=%s dry=%s",
                 result["num"], result["msgtype"], sent_to.strip() or "-", result["dry"])
        return jsonify(result)
    except BadRequest as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except ConfigError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503
    except UpstreamError as exc:
        payload = {"ok": False, "error": str(exc)}
        if len(exc.args) > 1 and isinstance(exc.args[1], dict):
            payload.update(exc.args[1])
        return jsonify(payload), 502
    except requests.RequestException as exc:
        log.exception("调用企业微信失败")
        return jsonify({"ok": False, "error": f"网络错误: {exc}"}), 502


@app.route("/wechat", methods=["GET", "POST"])
def wechat():
    """原版兼容接口：GET/POST + query/JSON 参数。"""
    body_obj = read_body()
    if not auth_ok(body_obj):
        return jsonify({"ok": False, "error": "非法请求：key 与 QYWX_SECRET_KEY 不一致"}), 401
    _config_ready()
    try:
        result = process(body_obj)
        out = dict(result)
        wecom = out.get("wecom") or {}
        out.update({
            "errcode": wecom.get("errcode"),
            "errmsg": wecom.get("errmsg"),
        })
        return jsonify(out)
    except BadRequest as exc:
        return jsonify({"ok": False, "error": str(exc), "errcode": -1}), 400
    except ConfigError as exc:
        return jsonify({"ok": False, "error": str(exc), "errcode": -1}), 503
    except UpstreamError as exc:
        payload = {"ok": False, "error": str(exc)}
        if len(exc.args) > 1 and isinstance(exc.args[1], dict):
            payload.update(exc.args[1])
            payload["errcode"] = (exc.args[1].get("wecom") or {}).get("errcode")
        return jsonify(payload), 502
    except requests.RequestException as exc:
        return jsonify({"ok": False, "error": f"网络错误: {exc}", "errcode": -1}), 502


if __name__ == "__main__":
    if not SECRET_KEY:
        log.warning("QYWX_SECRET_KEY 未设置：将拒绝所有请求（可设 QYWX_ALLOW_NO_AUTH=1 放开）")
    if len(AGENT_IDS) != len(SECRETS):
        log.warning("QYWX_AGENTID(%d) 与 QYWX_SECRET(%d) 数量不一致",
                    len(AGENT_IDS), len(SECRETS))
    log.info("%s 启动：bind=%s:%s, apps=%d, api_base=%s",
             VERSION, BIND, PORT, len(AGENT_IDS), API_BASE)
    app.run(host=BIND, port=PORT, threaded=True)
