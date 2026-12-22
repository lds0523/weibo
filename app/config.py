from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator


DATA_DIR = Path(os.getenv("DATA_DIR", "./data")).resolve()
DB_PATH = DATA_DIR / "weibo_lottery.db"
STORAGE_STATE_PATH = DATA_DIR / "storage_state.json"

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "weibo123456")
APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = int(os.getenv("APP_PORT", "8080"))
TIMEZONE = "Asia/Shanghai"
SHANGHAI_TZ = ZoneInfo(TIMEZONE)


def now_shanghai() -> datetime:
    """Return current timezone-aware datetime in Asia/Shanghai."""
    return datetime.now(SHANGHAI_TZ)


class BotSettings(BaseModel):
    """Runtime-configurable settings persisted in SQLite."""

    # Scheduler / control
    enabled: bool = False
    dry_run: bool = False
    search_interval_minutes: int = Field(default=30, ge=5, le=720)
    active_hour_start: int = Field(default=8, ge=0, le=23)
    active_hour_end: int = Field(default=23, ge=0, le=23)

    # Pacing & anti-risk
    daily_limit: int = Field(default=40, ge=1, le=200)
    min_delay_seconds: int = Field(default=30, ge=5, le=600)
    max_delay_seconds: int = Field(default=120, ge=10, le=900)
    max_posts_per_run: int = Field(default=8, ge=1, le=50)
    max_search_pages: int = Field(default=3, ge=1, le=20)

    # Discovery & filters
    search_keywords: list[str] = Field(
        default_factory=lambda: [
            "转发抽奖 @微博抽奖平台",
            "转评抽 @微博抽奖平台",
            "抽一位 微博抽奖平台",
            "抽奖详情 转发",
            "每日一抽",
            "转发抽奖",
            "转评抽",
        ]
    )
    search_window_hours: int = Field(default=168, ge=1, le=720)
    max_post_age_hours: int = Field(default=48, ge=1, le=168)
    min_engagement_threshold: int = Field(default=5, ge=0)
    require_official_marker: bool = True
    official_markers: list[str] = Field(
        default_factory=lambda: [
            "@微博抽奖平台",
            "微博抽奖平台",
            "抽奖详情",
            "lottery.media.weibo.com",
            "event.weibo.com",
        ]
    )
    blacklist_keywords: list[str] = Field(
        default_factory=lambda: [
            "晒单",
            "拼单",
            "下单",
            "实付",
            "订单截图",
            "购买记录",
            "代抽",
            "刷单",
            "砍价",
            "助力",
            "拉新",
            "互关",
            "骗子",
        ]
    )
    skip_friend_tag_patterns: list[str] = Field(
        default_factory=lambda: [
            "@好友",
            "@一位好友",
            "@1位好友",
            "@两位好友",
            "@2位好友",
            "@三位好友",
            "@3位好友",
            "艾特好友",
            "艾特一位",
            "艾特你的",
            "圈好友",
            "带话题并@",
        ]
    )
    skip_quiz_patterns: list[str] = Field(
        default_factory=lambda: [
            "猜一猜",
            "竞猜",
            "答对",
            "正确答案",
            "回答问题",
            "评论区写下你的理由",
            "写下你的故事",
            "字以上",
            "选出最走心",
        ]
    )

    # Actions
    do_repost: bool = True
    do_comment: bool = True
    do_follow: bool = True
    do_like: bool = True
    include_required_topics: bool = True

    # Comment/repost templates
    comment_templates: list[str] = Field(
        default_factory=lambda: [
            "来接好运啦！",
            "冲冲冲，希望能中！",
            "参与一下，祝自己好运～",
            "许愿中奖，吸吸欧气！",
            "支持一下，蹲一个好运！",
            "来凑个热闹，希望抽中我！",
            "沾沾喜气，祝大家好运！",
            "冲鸭！这次一定中！",
            "转发接好运，谢谢博主！",
            "蹲一个中奖名额～",
        ]
    )
    random_emojis: list[str] = Field(
        default_factory=lambda: [
            "[打call]",
            "[锦鲤附体]",
            "[求关注]",
            "[心]",
            "[耶]",
            "[哇]",
            "[哈哈]",
            "[赞]",
            "",
        ]
    )

    # Auto-unfollow cleanup
    auto_unfollow_enabled: bool = True
    unfollow_after_days: int = Field(default=14, ge=1, le=90)
    unfollow_batch_limit: int = Field(default=15, ge=1, le=50)

    # Win monitoring
    win_check_enabled: bool = True
    win_check_interval_minutes: int = Field(default=30, ge=5, le=360)
    win_keywords: list[str] = Field(
        default_factory=lambda: [
            "中奖",
            "恭喜你",
            "恭喜中奖",
            "已被抽中",
            "微博抽奖平台",
            "领奖",
            "收货地址",
        ]
    )

    # PushDeer notifications
    pushdeer_key: str = Field(default_factory=lambda: os.getenv("PUSHDEER_KEY", ""))
    pushdeer_endpoint: str = Field(
        default_factory=lambda: os.getenv(
            "PUSHDEER_ENDPOINT", "https://api2.pushdeer.com/message/push"
        )
    )

    # AI original posting (API keys are read strictly from env vars, never stored here)
    ai_post_enabled: bool = False
    ai_post_min_per_day: int = Field(default=1, ge=1, le=5)
    ai_post_max_per_day: int = Field(default=3, ge=1, le=5)
    ai_post_api_base: str = "http://8.217.58.136:7863/v1"
    ai_post_model: str = "global:deepseek-v4.1-flash"
    ai_post_fallback_api_base: str = "https://api.siliconflow.cn/v1"
    ai_post_fallback_model: str = "Qwen/Qwen2.5-7B-Instruct"

    @model_validator(mode="after")
    def _validate_ai_post_range(self) -> BotSettings:
        if self.ai_post_min_per_day > self.ai_post_max_per_day:
            raise ValueError("ai_post_min_per_day 不能大于 ai_post_max_per_day")
        return self

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()
