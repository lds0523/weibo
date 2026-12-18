from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from app.config import BotSettings

FRIEND_TAG_REGEX = re.compile(
    r"(@|艾特|圈)\s*(一下|个|位|你的|你的?好|一位|两位|三位|[1-9]位|几位|好友|朋友|小伙伴|闺蜜|搭子|铁子)"
    r"|带话题并\s*@"
    r"|@\s*[^\s，。,！!；;]{0,6}(好友|朋友|小伙伴|闺蜜|搭子)"
)

TOPIC_REGEX = re.compile(r"#([^#\n]{1,40})#")

GENERIC_TOPICS = {
    "转发抽奖",
    "抽奖",
    "微博抽奖平台",
    "转评抽",
    "转评赞",
    "粉丝福利",
    "福利",
    "宠粉",
}


@dataclass
class WeiboPost:
    mid: str
    mblogid: str = ""
    author_uid: str = ""
    author_name: str = ""
    text: str = ""
    created_at: datetime | None = None
    post_url: str = ""
    urls: list[str] = field(default_factory=list)
    has_lottery_card: bool = False
    already_following: bool = False


def parse_weibo_time(raw: str | None, now: datetime | None = None) -> datetime | None:
    """Parse RFC-2822 timestamps or Weibo Chinese relative timestamps."""
    if not raw:
        return None
    text = raw.strip()
    ref = now or datetime.now()

    # 1) RFC-2822 e.g. 'Fri Dec 18 10:20:00 +0800 2026'
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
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
        )

    m = re.search(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})", text)
    if m:
        candidate = datetime(
            ref.year,
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
        )
        if candidate > ref + timedelta(days=1):
            candidate = candidate.replace(year=ref.year - 1)
        return candidate

    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?", text)
    if m:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4) or 0),
            int(m.group(5) or 0),
        )

    return None


def evaluate_post(
    post: WeiboPost,
    settings: BotSettings,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Determine if a post satisfies all lottery filtering rules."""
    ref = now or datetime.now()
    text = post.text or ""
    combined_search = text + " " + " ".join(post.urls)

    if not text.strip():
        return False, "微博正文为空"

    # 1) Freshness check (default: within 24h)
    if post.created_at is not None:
        age = ref - post.created_at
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

    return True, "符合抽奖条件"


def extract_required_topics(text: str) -> list[str]:
    """Extract hashtags that the lottery post likely asks participants to include."""
    topics = TOPIC_REGEX.findall(text or "")
    if not topics:
        return []

    # Check if the post explicitly asks to include a hashtag/topic
    explicit_topic_hint = any(
        hint in text for hint in ("带话题", "带#", "带 #", "加话题", "带上话题")
    )

    result: list[str] = []
    for t in topics:
        clean = t.strip()
        if not clean:
            continue
        if clean in GENERIC_TOPICS and not explicit_topic_hint:
            continue
        tag = f"#{clean}#"
        if tag not in result:
            result.append(tag)
        if len(result) >= 2:
            break

    # If the post explicitly asks for a topic, include up to 2 topics;
    # otherwise include at most 1 non-generic topic if present.
    return result if explicit_topic_hint else result[:1]


def requires_like(post_text: str, settings: BotSettings) -> bool:
    """Return True if the lottery post asks participants to like the post."""
    if not settings.do_like_when_required:
        return False
    text = post_text or ""
    if any(pat and pat in text for pat in settings.like_trigger_patterns):
        return True
    return bool(re.search(r"(转.{0,2}赞|赞.{0,2}转|评.{0,2}赞|赞.{0,2}评)", text))


def generate_comment_text(
    post_text: str,
    settings: BotSettings,
    rng: random.Random | None = None,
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
        topics = extract_required_topics(post_text)
        if topics:
            parts.insert(0, " ".join(topics))

    return " ".join(p for p in parts if p).strip()
