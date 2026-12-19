from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import unquote

from bs4 import BeautifulSoup

from app.config import BotSettings, SHANGHAI_TZ, now_shanghai

MAX_EXTRA_FOLLOWS = 5
MAX_TOPICS = 10
EXCLUDED_FOLLOW_NAMES = {"微博抽奖平台"}

FRIEND_TAG_REGEX = re.compile(
    r"(@|艾特|圈)\s*(一下|个|位|你的|你的?好|一位|两位|三位|[1-9]位|几位|好友|朋友|小伙伴|闺蜜|搭子|铁子)"
    r"|带话题并\s*@"
    r"|@\s*[^\s，。,！!；;]{0,6}(好友|朋友|小伙伴|闺蜜|搭子)"
)

TOPIC_REGEX = re.compile(r"#([^#\n]{1,40})#")
HUATI_URL_REGEX = re.compile(
    r"https?://(?:www\.)?huati\.weibo\.com/k/([^/?#\s]+)",
    re.I,
)

LOTTERY_LINK_DOMAINS = (
    "lottery.media.weibo.com",
    "event.weibo.com",
    "lottery.weibo.com",
)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]\)）]+")

# Follow-context parsing helpers
_MENTION_TOKEN_RE = re.compile(
    r"[@＠]([^\s@＠#，。,、；;！!？?：:（）()【】\[\]「」『』<>《》\"'“”‘’+＋&＆/／~～]+)"
)
_FOLLOW_PREFIX_TRIGGER_RE = re.compile(
    r"(?:同时|一并|一起|都|均需?|记得|务必|请|需要?|先)?关注"
    r"\s*(?:一下|下|我|博主|本博|本号|本账号|以下(?:账号|博主)?|这[俩两三位几](?:个|位)?(?:账号|博主)?)?"
    r"\s*(?:以及|还有|[和与及跟并同加]|[:：+＋&＆、，,])?\s*(?=[@＠])"
)
_FOLLOW_CHAIN_SEP_RE = re.compile(
    r"(?:\s*(?:[,，、+＋&＆/／]|以及|还有|[和与及跟并同加]|再?关注)\s*|\s+)(?=[@＠])"
)
_FOLLOW_SUFFIX_TRIGGER_RE = re.compile(
    r"(?:双关注|三关注|四关注|一起关注|同时关注|都要关注|均需?关注|一并关注|共同关注|记得关注|都关注)"
)
_TRAILING_CONJ_AT_RE = re.compile(r"(?:并且|以及|还有|[和与及跟并同加])$")
_TRAILING_CTA_RE = re.compile(
    r"(?:双关注|三关注|四关注|一起关注|同时关注|都要关注|一并关注|共同关注|记得关注|即可参与|即可|并转发|并点赞|并评论)$"
)

# Draw-time parsing helpers
_PERIOD_WORDS = r"(?:凌晨|早上|早晨|早间|早|上午|中午|下午|午后|傍晚|晚上|晚间|夜里|今夜|今晚|明晚|后晚|晚|AM|PM|am|pm)"
_PM_PERIODS = {"下午", "午后", "傍晚", "晚上", "晚间", "晚", "今晚", "明晚", "后晚", "夜里", "今夜", "pm", "PM"}
_CLOCK_PART = r"(?:\d{1,2}\s*:\s*\d{2}(?::\d{2})?|\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分?|\s*半)?)"
_OPT_TIME_PART = rf"(?:\s*(?:左右|前后)?\s*{_PERIOD_WORDS}?\s*{_CLOCK_PART})?"
_REQ_TIME_PART = rf"(?:\s*{_PERIOD_WORDS}?\s*{_CLOCK_PART})"

_FULL_DATE_EXPR = rf"\d{{4}}\s*[年\-/\.]\s*\d{{1,2}}\s*[月\-/\.]\s*\d{{1,2}}\s*[日号]?{_OPT_TIME_PART}"
_CN_MD_EXPR = rf"\d{{1,2}}\s*月\s*\d{{1,2}}\s*[日号]?{_OPT_TIME_PART}"
_SLASH_MD_EXPR = rf"\d{{1,2}}[\-/]\d{{1,2}}{_OPT_TIME_PART}"
_DOT_MD_EXPR = rf"\d{{1,2}}\.\d{{1,2}}{_REQ_TIME_PART}"
_REL_DAY_EXPR = rf"(?:今天|今日|今晚|今夜|今早|明天|明日|明晚|明早|后天|后日|后晚|大后天){_OPT_TIME_PART}"
_DATE_OR_REL_EXPR = rf"(?:{_FULL_DATE_EXPR}|{_CN_MD_EXPR}|{_SLASH_MD_EXPR}|{_DOT_MD_EXPR}|{_REL_DAY_EXPR})"

_DRAW_PREFIX_RE = re.compile(
    rf"(?:开奖时间|开奖日期|抽奖时间|活动截止时间|活动截止|截止时间|截止日期|截至时间|开奖|截止|截至)"
    rf"\s*[:：是为于至到]?\s*({_DATE_OR_REL_EXPR})"
)
_DRAW_SUFFIX_RE = re.compile(
    rf"({_DATE_OR_REL_EXPR})\s*(?:左右|整|前后|前)?\s*(?:由\s*@?微博抽奖平台\s*)?(?:自动|正式|准时|统一)?\s*(?:开奖|截止|截至|开抽)"
)
_DRAW_KEY_RE = re.compile(
    r"(draw_time|lottery_time|open_time|end_time|deadline|award_time|expire_time|finish_time|开奖时间|截止时间)",
    re.I,
)
_RAW_KV_RE = re.compile(
    r"""["']?(?:draw_time|lottery_time|open_time|end_time|deadline|award_time|expire_time|finish_time|开奖时间|截止时间)["']?\s*[:=]\s*["']?([^"',}\n<]{4,40})["']?""",
    re.I,
)
_RAW_TS_NEAR_KW_RE = re.compile(
    r"(?:开奖时间|开奖|截止时间|截止|截至)[^0-9]{0,20}(\d{13}|\d{10})"
)
_WINDOW_DATA_RE = re.compile(
    r"(?<![A-Za-z0-9_$])(?:window\s*\.\s*)?__DATA__\s*=\s*"
)

_MIN_TS_SEC = 1_577_836_800  # 2020-01-01 UTC
_MAX_TS_SEC = 2_524_608_000  # 2050-01-01 UTC


def ensure_shanghai(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware in Asia/Shanghai."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(SHANGHAI_TZ)


@dataclass
class WeiboPost:
    mid: str
    mblogid: str = ""
    author_uid: str = ""
    author_name: str = ""
    text: str = ""
    created_at: datetime | None = None
    draw_time: datetime | None = None
    post_url: str = ""
    urls: list[str] = field(default_factory=list)
    extra_topics: list[str] = field(default_factory=list)
    has_lottery_card: bool = False
    already_following: bool = False
    reposts_count: int = 0
    comments_count: int = 0
    attitudes_count: int = 0


def parse_weibo_time(raw: str | None, now: datetime | None = None) -> datetime | None:
    """Parse RFC-2822, ISO, or Weibo Chinese relative timestamps as Asia/Shanghai datetimes."""
    if not raw:
        return None
    text = raw.strip()
    ref = ensure_shanghai(now) if now is not None else now_shanghai()

    # 1) RFC-2822 e.g. 'Fri Dec 18 10:20:00 +0800 2026'
    try:
        dt = parsedate_to_datetime(text)
        return ensure_shanghai(dt)
    except Exception:
        pass

    # 1b) ISO-8601 e.g. '2026-12-20T20:00:00+08:00'
    try:
        iso_dt = datetime.fromisoformat(text)
        return ensure_shanghai(iso_dt)
    except Exception:
        pass

    # 2) Chinese relative formats from s.weibo.com
    if "刚刚" in text:
        return ref

    m = re.search(r"(\d+)\s*秒前", text)
    if m:
        return ref - timedelta(seconds=int(m.group(1)))

    m = re.search(r"(\d+)\s*分钟前", text)
    if m:
        return ref - timedelta(minutes=int(m.group(1)))

    m = re.search(r"(\d+)\s*小时前", text)
    if m:
        return ref - timedelta(hours=int(m.group(1)))

    m = re.search(r"今天\s*(\d{1,2}):(\d{2})", text)
    if m:
        return ref.replace(
            hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0
        )

    m = re.search(r"昨天\s*(\d{1,2}):(\d{2})", text)
    if m:
        y = ref - timedelta(days=1)
        return y.replace(
            hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0
        )

    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})", text)
    if m:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            tzinfo=SHANGHAI_TZ,
        )

    m = re.search(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})", text)
    if m:
        candidate = datetime(
            ref.year,
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            tzinfo=SHANGHAI_TZ,
        )
        if candidate > ref + timedelta(days=1):
            candidate = candidate.replace(year=ref.year - 1)
        return candidate

    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)
    if m:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4) or 0),
            int(m.group(5) or 0),
            int(m.group(6) or 0),
            tzinfo=SHANGHAI_TZ,
        )

    return None


def _timestamp_to_shanghai(val: int | float) -> datetime | None:
    if _MIN_TS_SEC <= val <= _MAX_TS_SEC:
        return datetime.fromtimestamp(float(val), tz=SHANGHAI_TZ)
    if _MIN_TS_SEC * 1000 <= val <= _MAX_TS_SEC * 1000:
        return datetime.fromtimestamp(float(val) / 1000.0, tz=SHANGHAI_TZ)
    return None


def _resolve_month_day_year(
    month: int, day: int, hour: int, minute: int, second: int, anchor: datetime
) -> datetime | None:
    candidates: list[datetime] = []
    for yr in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            candidates.append(
                datetime(yr, month, day, hour, minute, second, tzinfo=SHANGHAI_TZ)
            )
        except ValueError:
            continue
    if not candidates:
        return None
    return min(candidates, key=lambda dt: abs((dt - anchor).total_seconds()))


def _parse_time_component(
    time_str: str, default_period: str = ""
) -> tuple[int, int, int, int] | None:
    """Parse clock part into (hour, minute, second, extra_days). Returns None if no clock found."""
    period = default_period
    pm = re.search(_PERIOD_WORDS, time_str)
    if pm:
        period = pm.group(0)

    hour: int | None = None
    minute = 0
    second = 0

    m_colon = re.search(r"(\d{1,2})\s*:\s*(\d{2})(?::(\d{2}))?", time_str)
    if m_colon:
        hour = int(m_colon.group(1))
        minute = int(m_colon.group(2))
        second = int(m_colon.group(3) or 0)
    else:
        m_cn = re.search(r"(\d{1,2})\s*[点时](?:\s*(\d{1,2})\s*分?|\s*(半))?", time_str)
        if m_cn:
            hour = int(m_cn.group(1))
            if m_cn.group(3):
                minute = 30
            elif m_cn.group(2):
                minute = int(m_cn.group(2))

    if hour is None:
        return None

    if period in _PM_PERIODS and 1 <= hour <= 11:
        hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0

    extra_days = 0
    if hour == 24 and minute == 0 and second == 0:
        hour = 0
        extra_days = 1

    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return hour, minute, second, extra_days


def _parse_datetime_expr(expr: str, anchor: datetime) -> datetime | None:
    """Parse an extracted date/time expression anchored to `anchor` (Asia/Shanghai)."""
    s = (expr or "").strip()
    if not s:
        return None

    # 1) Full date YYYY-M-D / YYYY年M月D日
    m_full = re.match(
        r"^(\d{4})\s*[年\-/\.]\s*(\d{1,2})\s*[月\-/\.]\s*(\d{1,2})\s*[日号]?(.*)$", s
    )
    if m_full:
        year, month, day = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        rest = m_full.group(4) or ""
        t = _parse_time_component(rest)
        hour, minute, second, extra_days = t if t else (23, 59, 0, 0)
        try:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI_TZ)
            return dt + timedelta(days=extra_days)
        except ValueError:
            return None

    # 2) Month-Day (12月20日, 12-20, 12/20, 12.20)
    m_md = re.match(
        r"^(\d{1,2})\s*(?:月\s*(\d{1,2})\s*[日号]?|[\-/\.]\s*(\d{1,2}))(.*)$", s
    )
    if m_md:
        month = int(m_md.group(1))
        day = int(m_md.group(2) or m_md.group(3))
        rest = m_md.group(4) or ""
        t = _parse_time_component(rest)
        hour, minute, second, extra_days = t if t else (23, 59, 0, 0)
        dt = _resolve_month_day_year(month, day, hour, minute, second, anchor)
        return (dt + timedelta(days=extra_days)) if dt else None

    # 3) Relative day (今天/今晚/明天/后天/大后天)
    m_rel = re.match(
        r"^(今天|今日|今晚|今夜|今早|明天|明日|明晚|明早|后天|后日|后晚|大后天)(.*)$", s
    )
    if m_rel:
        word = m_rel.group(1)
        rest = m_rel.group(2) or ""
        if word.startswith("大后"):
            day_offset = 3
        elif word.startswith("后"):
            day_offset = 2
        elif word.startswith("明"):
            day_offset = 1
        else:
            day_offset = 0

        default_period = "晚" if word.endswith(("晚", "夜")) else ""
        t = _parse_time_component(rest, default_period=default_period)
        hour, minute, second, extra_days = t if t else (23, 59, 0, 0)
        base_day = anchor + timedelta(days=day_offset + extra_days)
        return base_day.replace(hour=hour, minute=minute, second=second, microsecond=0)

    return None


def parse_draw_time_from_text(
    text: str,
    *,
    created_at: datetime | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """Extract lottery draw/deadline time only from explicit draw/deadline contexts."""
    if not text or not text.strip():
        return None

    ref = ensure_shanghai(now) if now is not None else now_shanghai()
    anchor = ensure_shanghai(created_at) if created_at is not None else ref

    matches: list[tuple[int, datetime]] = []
    for regex in (_DRAW_PREFIX_RE, _DRAW_SUFFIX_RE):
        for m in regex.finditer(text):
            dt = _parse_datetime_expr(m.group(1), anchor)
            if dt is not None:
                matches.append((m.start(), dt))

    if not matches:
        return None
    matches.sort(key=lambda item: item[0])
    return matches[0][1]


def _parse_json_datetime_value(val: Any, anchor: datetime) -> datetime | None:
    """Parse a JSON scalar value (timestamp or datetime string) in Asia/Shanghai."""
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return _timestamp_to_shanghai(val)
    if isinstance(val, str):
        sv = val.strip()
        if not sv:
            return None
        if sv.isdigit():
            dt = _timestamp_to_shanghai(int(sv))
            if dt is not None:
                return dt
        return parse_weibo_time(sv, now=anchor) or _parse_datetime_expr(sv, anchor)
    return None


def _extract_draw_time_from_json_obj(obj: Any, anchor: datetime) -> datetime | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _DRAW_KEY_RE.search(str(k)):
                dt = _parse_json_datetime_value(v, anchor)
                if dt is not None:
                    return dt

        # Handle label/value pairs e.g. {"title": "开奖时间", "value": "2026-12-20 20:00"}
        label = str(obj.get("label") or obj.get("title") or obj.get("name") or "")
        if any(kw in label for kw in ("开奖", "截止", "截至")):
            for vk in ("value", "text", "content", "time", "desc"):
                dt = _parse_json_datetime_value(obj.get(vk), anchor)
                if dt is not None:
                    return dt

        for v in obj.values():
            dt = _extract_draw_time_from_json_obj(v, anchor)
            if dt is not None:
                return dt
    elif isinstance(obj, list):
        for item in obj:
            dt = _extract_draw_time_from_json_obj(item, anchor)
            if dt is not None:
                return dt
    return None


def _extract_draw_time_from_window_data(body: str, anchor: datetime) -> datetime | None:
    """Extract draw time from embedded `window.__DATA__ = {...}` JSON."""
    decoder = json.JSONDecoder()
    for m in _WINDOW_DATA_RE.finditer(body):
        pos = m.end()
        if pos < len(body) and body[pos] == "(":
            pos += 1
            while pos < len(body) and body[pos].isspace():
                pos += 1
        if pos >= len(body) or body[pos] != "{":
            continue
        try:
            payload, _ = decoder.raw_decode(body, pos)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue

        items = payload.get("list")
        if isinstance(items, list):
            draw_times: list[datetime] = []
            for item in items:
                if isinstance(item, dict) and "time" in item:
                    dt = _parse_json_datetime_value(item.get("time"), anchor)
                    if dt is not None:
                        draw_times.append(dt)
            if draw_times:
                return max(draw_times)

        dt = _extract_draw_time_from_json_obj(payload, anchor)
        if dt is not None:
            return dt
    return None


def parse_draw_time_from_lottery_page(
    body: str,
    *,
    created_at: datetime | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """Parse draw/deadline time from a lottery detail page (JSON or HTML)."""
    if not body or not body.strip():
        return None

    ref = ensure_shanghai(now) if now is not None else now_shanghai()
    anchor = ensure_shanghai(created_at) if created_at is not None else ref
    stripped = body.lstrip()

    # 1) Direct JSON payload
    if stripped.startswith(("{", "[")):
        try:
            payload = json.loads(stripped)
            dt = _extract_draw_time_from_json_obj(payload, anchor)
            if dt is not None:
                return dt
        except Exception:
            pass

    # 2) Embedded window.__DATA__ JSON payload (e.g. lottery.media.weibo.com)
    dt = _extract_draw_time_from_window_data(body, anchor)
    if dt is not None:
        return dt

    # 3) HTML visible text or plain text
    if "<" in body and ">" in body:
        soup = BeautifulSoup(body, "html.parser")
        visible_text = soup.get_text(" ", strip=True)
        dt = parse_draw_time_from_text(visible_text, created_at=anchor, now=ref)
        if dt is not None:
            return dt
    else:
        dt = parse_draw_time_from_text(body, created_at=anchor, now=ref)
        if dt is not None:
            return dt

    # 3) Embedded JS/JSON fields or unix timestamps near draw/deadline keywords
    for m in _RAW_KV_RE.finditer(body):
        val = m.group(1).strip()
        if val.isdigit():
            dt = _timestamp_to_shanghai(int(val))
            if dt is not None:
                return dt
        dt = parse_weibo_time(val, now=anchor) or _parse_datetime_expr(val, anchor)
        if dt is not None:
            return dt

    for m in _RAW_TS_NEAR_KW_RE.finditer(body):
        dt = _timestamp_to_shanghai(int(m.group(1)))
        if dt is not None:
            return dt

    return None


def extract_lottery_detail_urls(post: WeiboPost) -> list[str]:
    """Extract Weibo lottery detail page URLs from post.urls and post.text."""
    candidates: list[str] = list(post.urls or [])
    if post.text:
        candidates.extend(_URL_IN_TEXT_RE.findall(post.text))

    result: list[str] = []
    seen: set[str] = set()
    for raw_url in candidates:
        u = (raw_url or "").strip()
        if not u:
            continue
        if u.startswith("//"):
            u = "https:" + u
        if not u.startswith(("http://", "https://")):
            continue
        lower = u.lower()
        if any(domain in lower for domain in LOTTERY_LINK_DOMAINS):
            if u not in seen:
                seen.add(u)
                result.append(u)
    return result


def _consume_mention_chain_with_end(text: str, start_idx: int) -> tuple[list[str], int]:
    """Consume contiguous @mention tokens starting at `start_idx`, returning (names, end_pos)."""
    names: list[str] = []
    cursor = start_idx
    last_end = start_idx
    n = len(text)

    while cursor < n:
        m = _MENTION_TOKEN_RE.match(text, cursor)
        if not m:
            break

        raw_name = m.group(1)
        end_pos = m.end()

        # Handle glued conjunction directly before next @ (e.g. '关注@XXX和@eee')
        if end_pos < n and text[end_pos] in "@＠":
            conj_m = _TRAILING_CONJ_AT_RE.search(raw_name)
            if conj_m and conj_m.start() > 0:
                raw_name = raw_name[: conj_m.start()]
                end_pos -= len(conj_m.group(0))
        else:
            cta_m = _TRAILING_CTA_RE.search(raw_name)
            if cta_m and cta_m.start() > 0:
                raw_name = raw_name[: cta_m.start()]
                end_pos -= len(cta_m.group(0))

        clean = raw_name.strip()
        if clean:
            names.append(clean)
        last_end = end_pos

        sep_m = _FOLLOW_CHAIN_SEP_RE.match(text, end_pos)
        if not sep_m:
            break
        cursor = sep_m.end()

    return names, last_end


def extract_follow_targets(
    text: str,
    *,
    exclude_names: set[str] | None = None,
    limit: int = MAX_EXTRA_FOLLOWS,
) -> list[str]:
    """Extract @screen_name targets from explicit follow contexts in lottery text."""
    if not text or limit <= 0:
        return []

    excluded = set(EXCLUDED_FOLLOW_NAMES)
    if exclude_names:
        for name in exclude_names:
            cleaned = (name or "").strip().lstrip("@").strip()
            if cleaned:
                excluded.add(cleaned)

    raw_targets: list[str] = []

    # 1) Prefix context: 关注@XXX @eee / 同时关注@XXX、@eee / 关注@XXX和@eee
    for trig in _FOLLOW_PREFIX_TRIGGER_RE.finditer(text):
        chain, _ = _consume_mention_chain_with_end(text, trig.end())
        raw_targets.extend(chain)

    # 2) Suffix context: @XXX @eee 双关注 / @XXX、@eee 一起关注
    for suf in _FOLLOW_SUFFIX_TRIGGER_RE.finditer(text):
        clause_start = max(
            text.rfind("\n", 0, suf.start()),
            text.rfind("。", 0, suf.start()),
            text.rfind("！", 0, suf.start()),
            text.rfind("!", 0, suf.start()),
            text.rfind("；", 0, suf.start()),
            text.rfind(";", 0, suf.start()),
        ) + 1
        trimmed = text[clause_start : suf.start()].rstrip()
        for m in _MENTION_TOKEN_RE.finditer(trimmed):
            chain, end_pos = _consume_mention_chain_with_end(trimmed, m.start())
            if chain and end_pos == len(trimmed):
                raw_targets.extend(chain)
                break

    result: list[str] = []
    seen: set[str] = set()
    for name in raw_targets:
        if name in excluded or name in seen:
            continue
        seen.add(name)
        result.append(name)
        if len(result) >= limit:
            break

    return result


def evaluate_post(
    post: WeiboPost,
    settings: BotSettings,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Determine if a post satisfies all lottery filtering rules."""
    ref = ensure_shanghai(now) if now is not None else now_shanghai()
    text = post.text or ""
    combined_search = text + " " + " ".join(post.urls)

    if not text.strip():
        return False, "微博正文为空"

    created_at = ensure_shanghai(post.created_at) if post.created_at is not None else None
    draw_time = (
        ensure_shanghai(post.draw_time)
        if post.draw_time is not None
        else parse_draw_time_from_text(text, created_at=created_at, now=ref)
    )

    # 1) Time check: prioritize draw_time if known; otherwise fallback to post age limit (default 48h)
    if draw_time is not None:
        if draw_time <= ref:
            return False, f"开奖时间已过（{draw_time.strftime('%Y-%m-%d %H:%M')}）"
    elif created_at is not None:
        age = ref - created_at
        if age > timedelta(hours=settings.max_post_age_hours):
            hours_old = int(age.total_seconds() // 3600)
            return False, f"发布超过时效限制（已发布约 {hours_old} 小时）"

    # 2) Official lottery marker verification
    if settings.require_official_marker:
        has_marker = post.has_lottery_card or any(
            marker and marker in combined_search for marker in settings.official_markers
        )
        if not has_marker:
            return False, "未包含官方抽奖标识（如 @微博抽奖平台 或 抽奖详情）"

    # 3) Blacklist check (e.g. 晒单/拼单/下单)
    for kw in settings.blacklist_keywords:
        if kw and kw in text:
            return False, f"命中黑名单关键词: {kw}"

    # 4) Skip posts requiring @friends
    for pat in settings.skip_friend_tag_patterns:
        if pat and pat in text:
            return False, f"需要@好友（命中: {pat}）"
    if FRIEND_TAG_REGEX.search(text):
        return False, "需要@好友（规则匹配）"

    # 5) Skip complex quiz / essay requirements
    for pat in settings.skip_quiz_patterns:
        if pat and pat in text:
            return False, f"需要复杂答题或互动（命中: {pat}）"

    # 6) Skip posts whose reposts, comments, and likes are all at/below threshold
    threshold = settings.min_engagement_threshold
    if (
        threshold > 0
        and post.reposts_count <= threshold
        and post.comments_count <= threshold
        and post.attitudes_count <= threshold
    ):
        return (
            False,
            f"转评赞过低（转{post.reposts_count}/评{post.comments_count}/赞{post.attitudes_count}，均不超过{threshold}）",
        )

    return True, "符合抽奖条件"


def extract_required_topics(
    text: str,
    extra_topics: list[str] | None = None,
    urls: list[str] | None = None,
) -> list[str]:
    """Extract unique hashtags from text (preferred), extra_topics, and huati URLs in order, up to MAX_TOPICS."""
    result: list[str] = []
    seen: set[str] = set()

    def _add(raw_name: str) -> bool:
        clean = raw_name.strip()
        if not clean:
            return False
        tag = f"#{clean}#"
        if tag in seen:
            return False
        seen.add(tag)
        result.append(tag)
        return len(result) >= MAX_TOPICS

    for t in TOPIC_REGEX.findall(text or ""):
        if _add(t):
            return result

    for item in extra_topics or []:
        for t in TOPIC_REGEX.findall(item or ""):
            if _add(t):
                return result

    for url in urls or []:
        m = HUATI_URL_REGEX.search(url or "")
        if not m:
            continue
        decoded = unquote(m.group(1)).strip().strip("#")
        if decoded and _add(decoded):
            return result

    return result


def requires_like(post_text: str, settings: BotSettings) -> bool:
    """Return True if liking is enabled for lottery participation."""
    return bool(settings.do_like)


def generate_comment_text(
    post_text: str,
    settings: BotSettings,
    rng: random.Random | None = None,
    extra_topics: list[str] | None = None,
    urls: list[str] | None = None,
) -> str:
    """Generate a natural, varied comment/repost text from the template pool."""
    r = rng or random
    templates = [t.strip() for t in settings.comment_templates if t.strip()]
    base = r.choice(templates) if templates else "转发接好运！"

    emojis = settings.random_emojis or [""]
    emoji = r.choice(emojis)

    parts = [base]
    if emoji:
        parts.append(emoji)

    if settings.include_required_topics:
        topics = extract_required_topics(
            post_text, extra_topics=extra_topics, urls=urls
        )
        if topics:
            parts.insert(0, " ".join(topics))

    return " ".join(p for p in parts if p).strip()
