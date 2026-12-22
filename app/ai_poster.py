from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any, Callable

import httpx

from app.config import BotSettings, now_shanghai

logger = logging.getLogger(__name__)

TOPICS: tuple[str, ...] = (
    "天气季节",
    "美食",
    "运动",
    "读书电影音乐",
    "科技日常",
    "心情随笔",
    "城市生活",
)

WEEKDAY_CN: tuple[str, ...] = (
    "星期一",
    "星期二",
    "星期三",
    "星期四",
    "星期五",
    "星期六",
    "星期日",
)

FORBIDDEN_WORDS: tuple[str, ...] = (
    "抽奖",
    "转发",
    "关注我",
    "http",
    "https",
    "t.cn",
    "www.",
)

MIN_CONTENT_LENGTH = 20
MAX_CONTENT_LENGTH = 80
MAX_TOPICS_ALLOWED = 1

_TOPIC_RE = re.compile(r"#[^#\n]{1,40}#")
_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("『", "』"),
)


def pick_topic(now: datetime | None = None, recent_count: int = 0) -> str:
    """Deterministically rotate through daily topics."""
    dt = now or now_shanghai()
    idx = (dt.toordinal() + max(0, recent_count)) % len(TOPICS)
    return TOPICS[idx]


def build_prompt(
    now: datetime | None = None,
    recent_contents: list[str] | None = None,
    topic: str | None = None,
) -> list[dict[str, str]]:
    """Build OpenAI-compatible chat messages for generating one original daily Weibo post."""
    dt = now or now_shanghai()
    recent = [c.strip() for c in (recent_contents or []) if c and c.strip()][:10]
    chosen_topic = (topic or "").strip() or pick_topic(dt, len(recent))
    weekday_str = WEEKDAY_CN[dt.weekday()]
    date_context = f"{dt.year}年{dt.month}月{dt.day}日 {weekday_str}"

    system_msg = (
        "你是一个普通中文微博用户，擅长写自然、松弛、有生活气息的日常原创微博。"
        "你只输出一条可直接发布的微博正文，不要输出解释、前缀、序号、引号或 Markdown 格式。"
    )

    user_lines = [
        f"今天背景参考：{date_context}（仅用于把握季节与工作日/周末氛围，正文中不要直接报日期或星期几）。",
        f"本次主题方向：{chosen_topic}（可在天气季节/美食/运动/读书电影音乐/科技日常/心情随笔/城市生活体系下自然发挥）。",
        "写作要求：",
        "1. 中文日常口吻，真实自然，字数严格控制在 20 到 80 字之间。",
        "2. 禁止出现抽奖、转发、关注我、广告推广、任何网址链接（http/t.cn等）以及 @他人。",
        "3. 不要堆砌话题，不带话题或最多带 1 个自然相关的 #话题#。",
        "4. 禁止政治敏感内容，不要虚构具体行程、航班或具体打卡地点。",
        "5. 只输出最终微博正文，不要加引号或 Markdown 符号。",
    ]

    if recent:
        user_lines.append("以下是近期已发过的原创微博，请避免主题、句式和表达重复：")
        for idx, item in enumerate(recent, start=1):
            user_lines.append(f"{idx}. {item}")

    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": "\n".join(user_lines)},
    ]


def sanitize_content(raw: str) -> str:
    """Clean model output by removing markdown syntax, wrapping quotes, and excess whitespace."""
    text = (raw or "").strip()
    if not text:
        return ""

    # Strip fenced code blocks (e.g. ```text ... ```)
    fence_match = re.match(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?```$", text, flags=re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()

    # Remove common markdown formatting while preserving Weibo #topic# tags
    lines: list[str] = []
    for line in text.splitlines():
        cleaned_line = line.strip()
        # Strip markdown headings (e.g. "# Title", "## Title") without touching "#话题#"
        cleaned_line = re.sub(r"^#{1,6}\s+", "", cleaned_line)
        # Strip markdown blockquotes / list bullets
        cleaned_line = re.sub(r"^(?:>\s+|[-*•]\s+|\d+\.\s+)", "", cleaned_line)
        if cleaned_line:
            lines.append(cleaned_line)
    text = " ".join(lines)

    # Strip inline markdown links [label](url) -> label, bold/italic/code
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)

    # Collapse excess whitespace
    text = re.sub(r"\s+", " ", text).strip()

    # Iteratively strip matching surrounding quotes
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for left, right in _QUOTE_PAIRS:
            if text.startswith(left) and text.endswith(right):
                text = text[len(left) : len(text) - len(right)].strip()
                changed = True
                break

    return re.sub(r"\s+", " ", text).strip()


def is_content_valid(content: str) -> tuple[bool, str]:
    """Validate sanitized Weibo post content against length and forbidden-content rules."""
    text = (content or "").strip()
    if not text:
        return False, "生成内容为空"

    length = len(text)
    if length < MIN_CONTENT_LENGTH:
        return False, f"内容过短（{length}字，要求至少{MIN_CONTENT_LENGTH}字）"
    if length > MAX_CONTENT_LENGTH:
        return False, f"内容过长（{length}字，要求不超过{MAX_CONTENT_LENGTH}字）"

    lower = text.lower()
    for word in FORBIDDEN_WORDS:
        if word.lower() in lower:
            return False, f"包含禁用词：{word}"

    if "@" in text:
        return False, "包含禁止的 @ 提及"

    topics = _TOPIC_RE.findall(text)
    if len(topics) > MAX_TOPICS_ALLOWED:
        return False, f"话题过多（{len(topics)}个，最多允许{MAX_TOPICS_ALLOWED}个）"

    return True, "ok"


class AIPoster:
    """Generates original daily Weibo posts via OpenAI-compatible chat completion APIs."""

    def __init__(
        self,
        *,
        timeout: float = 25.0,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.timeout = timeout
        self._client_factory = client_factory

    def _create_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return httpx.AsyncClient(timeout=self.timeout)

    async def _call_endpoint(
        self,
        *,
        api_base: str,
        model: str,
        api_key: str,
        messages: list[dict[str, str]],
        label: str,
    ) -> str:
        base = (api_base or "").strip().rstrip("/")
        model_name = (model or "").strip()
        key = (api_key or "").strip()

        if not base or not model_name:
            raise RuntimeError(f"{label}接口地址或模型未配置")
        if not key:
            raise RuntimeError(f"{label}接口未配置环境变量 API Key")

        url = f"{base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": 0.9,
            "max_tokens": 200,
        }

        try:
            async with self._create_client() as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise RuntimeError(f"{label}接口请求超时") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"{label}接口网络错误: {type(exc).__name__}") from exc

        if resp.status_code != 200:
            raise RuntimeError(f"{label}接口返回 HTTP {resp.status_code}")

        try:
            data = resp.json()
            raw_content = str(data["choices"][0]["message"]["content"])
        except Exception as exc:
            raise RuntimeError(f"{label}接口响应格式异常") from exc

        cleaned = sanitize_content(raw_content)
        ok, reason = is_content_valid(cleaned)
        if not ok:
            raise RuntimeError(f"{label}接口内容校验未通过: {reason}")
        return cleaned

    async def generate(
        self,
        settings: BotSettings,
        *,
        recent_contents: list[str] | None = None,
        now: datetime | None = None,
        topic: str | None = None,
    ) -> tuple[str, str]:
        """Generate a valid original post, falling back to secondary API on primary failure."""
        messages = build_prompt(now=now, recent_contents=recent_contents, topic=topic)

        primary_key = os.getenv("AI_POST_API_KEY", "").strip()
        fallback_key = os.getenv("AI_POST_FALLBACK_API_KEY", "").strip()

        errors: list[str] = []

        try:
            content = await self._call_endpoint(
                api_base=settings.ai_post_api_base,
                model=settings.ai_post_model,
                api_key=primary_key,
                messages=messages,
                label="主",
            )
            return content, settings.ai_post_model
        except Exception as exc:
            logger.warning("AI primary endpoint failed (%s): %s", settings.ai_post_model, exc)
            errors.append(str(exc))

        try:
            content = await self._call_endpoint(
                api_base=settings.ai_post_fallback_api_base,
                model=settings.ai_post_fallback_model,
                api_key=fallback_key,
                messages=messages,
                label="备用",
            )
            return content, settings.ai_post_fallback_model
        except Exception as exc:
            logger.warning(
                "AI fallback endpoint failed (%s): %s", settings.ai_post_fallback_model, exc
            )
            errors.append(str(exc))

        raise RuntimeError("；".join(errors))
