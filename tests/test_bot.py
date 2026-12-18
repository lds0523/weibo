from __future__ import annotations

import random
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.config import BotSettings
from app.database import Database
from app.parser import (
    WeiboPost,
    evaluate_post,
    extract_required_topics,
    generate_comment_text,
    parse_weibo_time,
    requires_like,
)


def test_evaluate_post_accepts_valid_official_lottery():
    settings = BotSettings()
    now = datetime(2026, 12, 18, 12, 0, 0)
    post = WeiboPost(
        mid="10001",
        author_uid="12345",
        author_name="数码博主",
        text="转发加关注抽一位送耳机！明天开奖 @微博抽奖平台",
        created_at=now - timedelta(hours=3),
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is True
    assert "符合" in reason


def test_evaluate_post_accepts_lottery_detail_link():
    settings = BotSettings()
    now = datetime(2026, 12, 18, 12, 0, 0)
    post = WeiboPost(
        mid="10002",
        text="转评抽送50元红包 抽奖详情",
        created_at=now - timedelta(hours=1),
        has_lottery_card=True,
    )
    ok, _ = evaluate_post(post, settings, now=now)
    assert ok is True


def test_evaluate_post_rejects_missing_official_marker():
    settings = BotSettings()
    now = datetime(2026, 12, 18, 12, 0, 0)
    post = WeiboPost(
        mid="10003",
        text="随便转发抽一个人送礼",
        created_at=now - timedelta(hours=1),
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is False
    assert "官方抽奖标识" in reason


def test_evaluate_post_rejects_expired_post():
    settings = BotSettings(max_post_age_hours=24)
    now = datetime(2026, 12, 18, 12, 0, 0)
    post = WeiboPost(
        mid="10004",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=26),
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is False
    assert "时效" in reason


def test_evaluate_post_rejects_blacklist_shaidan():
    settings = BotSettings()
    now = datetime(2026, 12, 18, 12, 0, 0)
    post = WeiboPost(
        mid="10005",
        text="转发抽奖 @微博抽奖平台 中奖后需要晒单返现",
        created_at=now - timedelta(hours=2),
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is False
    assert "黑名单" in reason


def test_evaluate_post_rejects_friend_tag_and_quiz():
    settings = BotSettings()
    now = datetime(2026, 12, 18, 12, 0, 0)

    friend_post = WeiboPost(
        mid="10006",
        text="转发并@一位好友 抽送礼盒 @微博抽奖平台",
        created_at=now - timedelta(hours=2),
    )
    ok1, reason1 = evaluate_post(friend_post, settings, now=now)
    assert ok1 is False
    assert "@好友" in reason1

    quiz_post = WeiboPost(
        mid="10007",
        text="猜一猜新品价格，答对抽一位送主机 @微博抽奖平台",
        created_at=now - timedelta(hours=2),
    )
    ok2, reason2 = evaluate_post(quiz_post, settings, now=now)
    assert ok2 is False
    assert "答题" in reason2


def test_extract_topics_and_generate_comment():
    settings = BotSettings(
        comment_templates=["来接好运啦！"],
        random_emojis=["[锦鲤附体]"],
        include_required_topics=True,
    )
    post_text = "带话题#年末数码福利# 转发并评论抽一位送键盘 @微博抽奖平台"
    topics = extract_required_topics(post_text)
    assert topics == ["#年末数码福利#"]

    comment = generate_comment_text(post_text, settings, rng=random.Random(42))
    assert "#年末数码福利#" in comment
    assert "来接好运啦！" in comment


def test_requires_like_detection():
    settings = BotSettings()
    assert requires_like("关注+转评赞抽一位送耳机 @微博抽奖平台", settings) is True
    assert requires_like("转发并点赞这条微博即可参与 @微博抽奖平台", settings) is True
    assert requires_like("转+赞抽送50元红包 @微博抽奖平台", settings) is True
    assert requires_like("转发加关注抽一位送礼盒 @微博抽奖平台", settings) is False


def test_parse_weibo_time_variants():
    ref = datetime(2026, 12, 18, 12, 0, 0)
    assert parse_weibo_time("刚刚", now=ref) == ref
    assert parse_weibo_time("15分钟前", now=ref) == ref - timedelta(minutes=15)
    assert parse_weibo_time("今天 09:30", now=ref) == datetime(2026, 12, 18, 9, 30, 0)
    assert parse_weibo_time("12月17日 20:15", now=ref) == datetime(2026, 12, 17, 20, 15, 0)


def test_database_roundtrip_and_auto_follow_isolation(tmp_path: Path):
    db = Database(db_path=tmp_path / "test.db")
    settings = db.load_settings()
    settings.pushdeer_key = "PDU_TEST_KEY"
    db.save_settings(settings)

    reloaded = db.load_settings()
    assert reloaded.pushdeer_key == "PDU_TEST_KEY"

    assert db.is_post_seen("mid_1") is False
    db.record_post(mid="mid_1", author_uid="u1", author_name="博主A", status="success")
    assert db.is_post_seen("mid_1") is True
    assert db.count_today_participated() == 1

    db.record_auto_follow("u1", "博主A", "mid_1")
    assert db.count_active_auto_follows() == 1
    db.mark_unfollowed("u1")
    assert db.count_active_auto_follows() == 0

    assert db.record_win_alert(alert_key="dm:1", source="私信", sender="官方", content="恭喜中奖") is True
    assert db.record_win_alert(alert_key="dm:1", source="私信", sender="官方", content="恭喜中奖") is False
