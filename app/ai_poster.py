from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any, Callable

import httpx

from app.config import BotSettings, SHANGHAI_TZ, now_shanghai

logger = logging.getLogger(__name__)

STYLE_SAD = "伤痛文案"
STYLE_FUNNY = "搞笑文案"
STYLES: tuple[str, ...] = (STYLE_SAD, STYLE_FUNNY)

STYLE_TOPICS: dict[str, tuple[str, ...]] = {
    STYLE_SAD: (
        "错过",
        "告别",
        "旧物",
        "婚礼重逢",
        "异地",
        "暗恋无果",
        "前任痕迹",
    ),
    STYLE_FUNNY: (
        "打工人日常",
        "干饭与外卖",
        "减肥与熬夜",
        "手机与社死",
        "天气吐槽",
        "生活反转",
    ),
}

TOPICS: tuple[str, ...] = STYLE_TOPICS[STYLE_SAD] + STYLE_TOPICS[STYLE_FUNNY]

TIME_PERIODS: tuple[tuple[int, int, str], ...] = (
    (0, 5, "凌晨"),
    (5, 9, "早上"),
    (9, 11, "上午"),
    (11, 14, "中午"),
    (14, 17, "下午"),
    (17, 19, "傍晚"),
    (19, 22, "晚上"),
    (22, 24, "深夜"),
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


def _to_shanghai(now: datetime | None = None) -> datetime:
    """Normalize a datetime to Asia/Shanghai (Beijing time)."""
    if now is None:
        return now_shanghai()
    if now.tzinfo is None:
        return now.replace(tzinfo=SHANGHAI_TZ)
    return now.astimezone(SHANGHAI_TZ)


def get_time_period(now: datetime | None = None) -> str:
    """Return Chinese time-of-day label based on Asia/Shanghai hour."""
    dt = _to_shanghai(now)
    hour = dt.hour
    for start, end, label in TIME_PERIODS:
        if start <= hour < end:
            return label
    return "深夜"


def pick_style(now: datetime | None = None, recent_count: int = 0) -> str:
    """Deterministically alternate between copywriting styles by date and recent post count."""
    dt = _to_shanghai(now)
    idx = (dt.toordinal() + max(0, recent_count)) % len(STYLES)
    return STYLES[idx]


def pick_topic(
    now: datetime | None = None,
    recent_count: int = 0,
    style: str | None = None,
) -> str:
    """Deterministically rotate through daily topics tailored to the chosen style."""
    dt = _to_shanghai(now)
    chosen_style = (style or "").strip() or pick_style(dt, recent_count)
    topics = STYLE_TOPICS.get(chosen_style, TOPICS)
    step = (dt.toordinal() + max(0, recent_count)) // len(STYLES)
    return topics[step % len(topics)]


def _resolve_style(
    now: datetime | None = None,
    recent_contents: list[str] | None = None,
    style: str | None = None,
) -> tuple[datetime, list[str], str]:
    """Resolve normalized Shanghai time, sanitized recent contents, and effective style."""
    dt = _to_shanghai(now)
    recent = [c.strip() for c in (recent_contents or []) if c and c.strip()][:10]
    chosen_style = (style or "").strip() or pick_style(dt, len(recent))
    if chosen_style not in STYLE_TOPICS:
        chosen_style = pick_style(dt, len(recent))
    return dt, recent, chosen_style


def build_prompt(
    now: datetime | None = None,
    recent_contents: list[str] | None = None,
    topic: str | None = None,
    style: str | None = None,
) -> list[dict[str, str]]:
    """Build OpenAI-compatible chat messages for generating one original daily Weibo post."""
    dt, recent, chosen_style = _resolve_style(
        now=now, recent_contents=recent_contents, style=style
    )
    chosen_topic = (topic or "").strip() or pick_topic(dt, len(recent), style=chosen_style)
    weekday_str = WEEKDAY_CN[dt.weekday()]
    date_context = f"{dt.year}年{dt.month}月{dt.day}日 {weekday_str}"
    time_period = get_time_period(dt)

    if chosen_style == STYLE_SAD:
        system_msg = (
            "你是一个普通中文微博用户，本次需要写一条【伤痛文案】风格的原创微博。"
            "定位为爱情遗憾伤痛文学，小众一点，像文学作品里摘出来的一句，克制、具体、有画面，不要堆形容词，"
            "字数尽量控制在30-60字。"
            "不要烂大街网红伤感语录，不要鸡汤，不要文艺治愈日常风。"
            "严禁低俗、严禁自残自杀相关内容、不要极端绝望，保持伤感但克制。"
            "你只输出一条可直接发布的微博正文，不要输出解释、前缀、序号、引号或 Markdown 格式。"
        )
        style_guidance = (
            "本次风格要求：【伤痛文案】——爱情遗憾伤痛文学，小众一点，像文学作品里摘出来的一句，"
            "克制、具体、有画面，不要堆形容词，字数尽量控制在30-60字；"
            "不要烂大街网红伤感语录、不要鸡汤、不要文艺治愈日常风；"
            "安全边界：严禁低俗内容、严禁任何自残/自杀/轻生相关表达、不要极端绝望，保持「伤感但克制」；"
            "参考感觉示例（仅参考克制质感与画面感，不要照抄）："
            "「他走后第三年，碗柜里那副筷子我还是没拆封，只是每次开柜门，都先摸一下。」"
        )
    else:
        system_msg = (
            "你是一个普通中文微博用户，本次需要写一条【搞笑文案】风格的原创微博。"
            "口语短平快，像随手发的段子，字数尽量控制在30-60字。"
            "笑点来自自嘲、反转或生活真相；不要堆比喻、不要文艺腔、不要硬凑网络热梗。"
            "你只输出一条可直接发布的微博正文，不要输出解释、前缀、序号、引号或 Markdown 格式。"
        )
        style_guidance = (
            "本次风格要求：【搞笑文案】——口语短平快、30-60字，像随手发的日常段子；"
            "笑点来自自嘲/反转/生活真相，不要堆比喻、不要文艺腔、不要硬凑网络热梗，也不要说教或低俗擦边；"
            "参考感觉示例（仅参考节奏和口吻，不要照抄）："
            "「闹钟响了八遍我都没起，最后是被自己定的第八个闹钟备注气醒的，备注写着：再不起扣钱。」"
        )

    style_topic_pool = "/".join(STYLE_TOPICS[chosen_style])
    user_lines = [
        f"今天背景参考：{date_context}，当前时段：{time_period}（仅用于把握季节、工作日/周末与时段氛围；正文中不要直接报日期、星期几或具体几点）。",
        style_guidance,
        f"本次主题方向：{chosen_topic}（服务于当前风格，可在{style_topic_pool}等方向下自然发挥）。",
        "写作要求：",
        f"1. 内容与情绪须与当前时段（{time_period}）相符，禁止早上说晚安、晚上说早安、白天写深夜等时段错位表达，正文中不要直接报几点。",
        "2. 中文口语自然，字数严格控制在 20 到 80 字之间。",
        "3. 禁止出现抽奖、转发、关注我、广告推广、任何网址链接（http/t.cn等）以及 @他人。",
        "4. 不要堆砌话题，不带话题或最多带 1 个自然相关的 #话题#。",
        "5. 禁止政治敏感内容，不要虚构具体行程、航班或具体打卡地点。",
        "6. 只输出最终微博正文，不要加引号或 Markdown 符号。",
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


def is_content_valid(
    content: str,
    *,
    max_length: int = MAX_CONTENT_LENGTH,
) -> tuple[bool, str]:
    """Validate sanitized Weibo post content against length and forbidden-content rules."""
    text = (content or "").strip()
    if not text:
        return False, "生成内容为空"

    length = len(text)
    if length < MIN_CONTENT_LENGTH:
        return False, f"内容过短（{length}字，要求至少{MIN_CONTENT_LENGTH}字）"
    if length > max_length:
        return False, f"内容过长（{length}字，要求不超过{max_length}字）"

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
        style: str | None = None,
    ) -> tuple[str, str]:
        """Generate a valid original post: both styles prefer the fallback endpoint
        (e.g. DeepSeek) with automatic failover to the primary endpoint."""
        _, _, chosen_style = _resolve_style(
            now=now, recent_contents=recent_contents, style=style
        )

        messages = build_prompt(
            now=now,
            recent_contents=recent_contents,
            topic=topic,
            style=chosen_style,
        )

        primary_key = os.getenv("AI_POST_API_KEY", "").strip()
        fallback_key = os.getenv("AI_POST_FALLBACK_API_KEY", "").strip()

        primary_endpoint = (
            settings.ai_post_api_base,
            settings.ai_post_model,
            primary_key,
            "主",
        )
        fallback_endpoint = (
            settings.ai_post_fallback_api_base,
            settings.ai_post_fallback_model,
            fallback_key,
            "备用",
        )

        # Routing semantics: 备用接口=首选生成（如 DeepSeek），主接口=故障备用；首选失败自动切主接口
        endpoints = [fallback_endpoint, primary_endpoint]

        errors: list[str] = []
        for idx, (api_base, model, api_key, label) in enumerate(endpoints):
            try:
                content = await self._call_endpoint(
                    api_base=api_base,
                    model=model,
                    api_key=api_key,
                    messages=messages,
                    label=label,
                )
                logger.info(
                    "AI post generated via %s endpoint (style=%s, model=%s)",
                    label,
                    chosen_style,
                    model,
                )
                return content, model
            except Exception as exc:
                role = "preferred" if idx == 0 else "failover"
                logger.warning(
                    "AI %s (%s) endpoint failed (style=%s, model=%s): %s",
                    role,
                    label,
                    chosen_style,
                    model,
                    exc,
                )
                errors.append(str(exc))

        raise RuntimeError("；".join(errors))
