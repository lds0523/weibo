from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.ai_poster import (
    AIPoster,
    MAX_CONTENT_LENGTH,
    STYLE_FUNNY,
    STYLE_SAD,
    STYLE_TOPICS,
    STYLES,
    build_prompt,
    get_time_period,
    is_content_valid,
    pick_style,
    pick_topic,
    sanitize_content,
)
from app.config import BotSettings, SHANGHAI_TZ
from app.database import Database
from app.notifier import PushDeerNotifier
from app.parser import (
    WeiboPost,
    evaluate_post,
    extract_follow_targets,
    extract_lottery_detail_urls,
    extract_required_topics,
    generate_comment_text,
    parse_draw_time_from_lottery_page,
    parse_draw_time_from_text,
    parse_weibo_time,
    requires_like,
)
from app.scheduler import BotScheduler, plan_ai_posts_for_date
from app.weibo_client import RiskControlError, SessionExpiredError, WeiboWebClient


def _sh(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI_TZ)


def test_evaluate_post_accepts_valid_official_lottery():
    settings = BotSettings()
    now = _sh(2026, 12, 18, 12, 0)
    post = WeiboPost(
        mid="10001",
        author_uid="12345",
        author_name="数码博主",
        text="转发加关注抽一位送耳机！明天开奖 @微博抽奖平台",
        created_at=now - timedelta(hours=3),
        reposts_count=20,
        comments_count=10,
        attitudes_count=30,
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is True
    assert "符合" in reason


def test_evaluate_post_accepts_lottery_detail_link():
    settings = BotSettings()
    now = _sh(2026, 12, 18, 12, 0)
    post = WeiboPost(
        mid="10002",
        text="转评抽送50元红包 抽奖详情",
        created_at=now - timedelta(hours=1),
        has_lottery_card=True,
        reposts_count=6,
        comments_count=1,
        attitudes_count=1,
    )
    ok, _ = evaluate_post(post, settings, now=now)
    assert ok is True


def test_evaluate_post_rejects_missing_official_marker():
    settings = BotSettings()
    now = _sh(2026, 12, 18, 12, 0)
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
    now = _sh(2026, 12, 18, 12, 0)
    post = WeiboPost(
        mid="10004",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=26),
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is False
    assert "时效" in reason


def test_evaluate_post_default_48_hours_fallback():
    settings = BotSettings()
    assert settings.max_post_age_hours == 48
    now = _sh(2026, 12, 18, 12, 0)

    within_48h = WeiboPost(
        mid="10048a",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=36),
        reposts_count=6,
    )
    ok1, _ = evaluate_post(within_48h, settings, now=now)
    assert ok1 is True

    over_48h = WeiboPost(
        mid="10048b",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=50),
    )
    ok2, reason2 = evaluate_post(over_48h, settings, now=now)
    assert ok2 is False
    assert "时效" in reason2


def test_evaluate_post_rejects_blacklist_shaidan():
    settings = BotSettings()
    now = _sh(2026, 12, 18, 12, 0)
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
    now = _sh(2026, 12, 18, 12, 0)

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
    assert comment == "#年末数码福利# 来接好运啦！ [锦鲤附体]"


def test_extract_all_topics_without_hint_and_generic_kept():
    settings = BotSettings(
        comment_templates=["转发接好运！"],
        random_emojis=["[锦鲤附体]"],
        include_required_topics=True,
    )
    post_text = "#海信# #有爱科技也动情# #有爱来信# #转发抽奖# 转评抽送好礼 @微博抽奖平台"
    topics = extract_required_topics(post_text)
    assert topics == ["#海信#", "#有爱科技也动情#", "#有爱来信#", "#转发抽奖#"]

    comment = generate_comment_text(post_text, settings, rng=random.Random(1))
    assert comment == "#海信# #有爱科技也动情# #有爱来信# #转发抽奖# 转发接好运！ [锦鲤附体]"


def test_extract_topics_dedup_supertopic_and_cap_at_10():
    # Dedup preserving original order, including whitespace variant & supertopic format
    post_text = "#海信# #抽奖# # 海信 # #海信[超话]# #抽奖# #微博抽奖平台#"
    assert extract_required_topics(post_text) == [
        "#海信#",
        "#抽奖#",
        "#海信[超话]#",
        "#微博抽奖平台#",
    ]

    # Whitespace-only hashtags are ignored
    assert extract_required_topics("测试 #   # #有效话题#") == ["#有效话题#"]

    # More than 10 unique topics -> only keep first 10
    many_topics = " ".join(f"#话题{i}#" for i in range(1, 14))
    extracted = extract_required_topics(many_topics)
    assert len(extracted) == 10
    assert extracted == [f"#话题{i}#" for i in range(1, 11)]


def test_generate_comment_topics_disabled_or_absent():
    post_text = "#海信# #有爱科技也动情# #有爱来信# 转发抽奖 @微博抽奖平台"
    off_settings = BotSettings(
        comment_templates=["来接好运啦！"],
        random_emojis=["[锦鲤附体]"],
        include_required_topics=False,
    )
    assert generate_comment_text(post_text, off_settings, rng=random.Random(1)) == "来接好运啦！ [锦鲤附体]"

    on_settings = BotSettings(
        comment_templates=["来接好运啦！"],
        random_emojis=["[锦鲤附体]"],
        include_required_topics=True,
    )
    no_topic_post = "转发并评论抽一位送键盘 @微博抽奖平台"
    assert generate_comment_text(no_topic_post, on_settings, rng=random.Random(1)) == "来接好运啦！ [锦鲤附体]"


def test_default_like_and_legacy_settings_compat(tmp_path: Path):
    settings = BotSettings()
    assert settings.do_like is True
    # Default likes even without trigger words
    assert requires_like("转发加关注抽一位送礼盒 @微博抽奖平台", settings) is True
    assert requires_like("关注+转评赞抽一位送耳机 @微博抽奖平台", settings) is True

    # Can be toggled off
    off_settings = BotSettings(do_like=False)
    assert requires_like("转发并点赞这条微博 @微博抽奖平台", off_settings) is False

    # Legacy DB JSON with do_like_when_required and missing do_like
    db = Database(db_path=tmp_path / "legacy.db")
    db.set_kv(
        "bot_settings",
        {
            "enabled": True,
            "do_like_when_required": False,
            "max_post_age_hours": 24,
        },
    )
    loaded = db.load_settings()
    assert loaded.enabled is True
    assert loaded.do_like is True
    assert loaded.max_post_age_hours == 24
    assert loaded.max_search_pages == 3


def test_parse_weibo_time_variants():
    ref = _sh(2026, 12, 18, 12, 0)
    t_now = parse_weibo_time("刚刚", now=ref)
    assert t_now == ref
    assert t_now.tzinfo == SHANGHAI_TZ

    assert parse_weibo_time("15分钟前", now=ref) == ref - timedelta(minutes=15)
    assert parse_weibo_time("今天 09:30", now=ref) == _sh(2026, 12, 18, 9, 30)
    assert parse_weibo_time("12月17日 20:15", now=ref) == _sh(2026, 12, 17, 20, 15)

    # RFC-2822 in +0900 (Tokyo) should convert to +0800 (Shanghai)
    rfc = parse_weibo_time("Fri Dec 18 13:00:00 +0900 2026")
    assert rfc is not None
    assert rfc.utcoffset() == timedelta(hours=8)
    assert rfc.hour == 12


def test_extract_follow_targets_variants():
    assert extract_follow_targets("关注@XXX @eee 转发抽奖 @微博抽奖平台") == ["XXX", "eee"]
    assert extract_follow_targets("关注@XXX和@eee 转发抽奖 @微博抽奖平台") == ["XXX", "eee"]
    assert extract_follow_targets("同时关注@XXX、@eee 抽送礼盒 @微博抽奖平台") == ["XXX", "eee"]
    assert extract_follow_targets("@XXX @eee 双关注 转发抽奖 @微博抽奖平台") == ["XXX", "eee"]
    assert extract_follow_targets("关注博主和@AAA、@BBB 即可参与 @微博抽奖平台") == ["AAA", "BBB"]
    assert extract_follow_targets("关注@一加 @小米 转发抽奖 @微博抽奖平台") == ["一加", "小米"]
    assert extract_follow_targets("关注@一加和@小米 转发抽奖 @微博抽奖平台") == ["一加", "小米"]

    # Exclude @微博抽奖平台, author_name, and non-follow @mentions
    text = (
        "感谢 @赞助商A 赞助奖品！关注@博主本人 @合作方1 @合作方2 "
        "转发并@微博抽奖平台 开奖"
    )
    assert extract_follow_targets(text, exclude_names={"博主本人"}) == ["合作方1", "合作方2"]

    # Dedup and cap at 5 extra accounts
    many = "关注@A @B @A @C @D @E @F @G 转发抽奖 @微博抽奖平台"
    assert extract_follow_targets(many) == ["A", "B", "C", "D", "E"]


def test_parse_draw_time_from_text_and_beijing_tz():
    now = _sh(2026, 12, 18, 12, 0)

    assert parse_draw_time_from_text(
        "开奖时间：2026年12月20日 20:00 @微博抽奖平台", now=now
    ) == _sh(2026, 12, 20, 20, 0)

    assert parse_draw_time_from_text(
        "转发抽奖，12月20日20点开奖 @微博抽奖平台", now=now
    ) == _sh(2026, 12, 20, 20, 0)

    assert parse_draw_time_from_text(
        "明天 20:00 开奖 @微博抽奖平台", created_at=now, now=now
    ) == _sh(2026, 12, 19, 20, 0)

    assert parse_draw_time_from_text(
        "后天 18:30 开奖 @微博抽奖平台", created_at=now, now=now
    ) == _sh(2026, 12, 20, 18, 30)

    assert parse_draw_time_from_text(
        "今天 20:00 开奖 @微博抽奖平台", created_at=now, now=now
    ) == _sh(2026, 12, 18, 20, 0)

    assert parse_draw_time_from_text(
        "今晚8点开奖 @微博抽奖平台", created_at=now, now=now
    ) == _sh(2026, 12, 18, 20, 0)

    assert parse_draw_time_from_text(
        "活动截止 12-20 20:00 @微博抽奖平台", now=now
    ) == _sh(2026, 12, 20, 20, 0)

    # Relative day must anchor to post created_at, not current time
    old_post_time = _sh(2026, 12, 15, 10, 0)
    assert parse_draw_time_from_text(
        "明天 20:00 开奖 @微博抽奖平台", created_at=old_post_time, now=now
    ) == _sh(2026, 12, 16, 20, 0)

    # Non-draw times must NOT be parsed as draw_time
    assert parse_draw_time_from_text(
        "今天下午3点喝奶茶，活动时间：12月1日-12月10日，新品将于12月25日上市 @微博抽奖平台",
        now=now,
    ) is None


def test_parse_draw_time_from_lottery_page_html_and_json():
    now = _sh(2026, 12, 18, 12, 0)

    html = "<html><body><div class='info'>开奖时间：2026年12月22日 21:00</div></body></html>"
    assert parse_draw_time_from_lottery_page(html, now=now) == _sh(2026, 12, 22, 21, 0)

    # 2026-12-20 20:00:00+08:00 == 1797768000
    expected_dt = _sh(2026, 12, 20, 20, 0)
    ts = int(expected_dt.timestamp())
    json_body = f'{{"ok": 1, "data": {{"draw_time": {ts}}}}}'
    assert parse_draw_time_from_lottery_page(json_body, now=now) == expected_dt

    script_html = f"<html><script>window.__DATA__ = {{\"end_time\": {ts * 1000}}};</script></html>"
    assert parse_draw_time_from_lottery_page(script_html, now=now) == expected_dt


def test_evaluate_post_draw_time_rules():
    settings = BotSettings(max_post_age_hours=48)
    # Inject a Tokyo-timezone `now` (2026-12-20 20:30 +09:00 == 19:30 +08:00 Beijing)
    tokyo_tz = timezone(timedelta(hours=9))
    now_tokyo = datetime(2026, 12, 20, 20, 30, tzinfo=tokyo_tz)

    # 1) Old post (> 48h), but draw_time is 20:00 Beijing (30 min in the future!) -> ACCEPT
    future_draw_post = WeiboPost(
        mid="20001",
        text="长期抽奖活动，开奖时间：2026年12月20日 20:00 @微博抽奖平台",
        created_at=_sh(2026, 12, 10, 12, 0),
        reposts_count=6,
    )
    ok1, _ = evaluate_post(future_draw_post, settings, now=now_tokyo)
    assert ok1 is True

    # 2) Fresh post (2h old), but draw_time already passed (19:00 Beijing) -> REJECT
    past_draw_post = WeiboPost(
        mid="20002",
        text="快闪抽奖，今天 19:00 开奖 @微博抽奖平台",
        created_at=_sh(2026, 12, 20, 17, 30),
    )
    ok2, reason2 = evaluate_post(past_draw_post, settings, now=now_tokyo)
    assert ok2 is False
    assert "开奖时间已过" in reason2

    # 3) Explicit draw_time from detail page overrides age limit
    detail_draw_post = WeiboPost(
        mid="20003",
        text="转发抽奖 抽奖详情",
        created_at=_sh(2026, 12, 1, 10, 0),
        draw_time=_sh(2026, 12, 25, 20, 0),
        has_lottery_card=True,
        reposts_count=6,
    )
    ok3, _ = evaluate_post(detail_draw_post, settings, now=now_tokyo)
    assert ok3 is True


def test_parse_draw_time_from_window_data_real_fixture_and_evaluate():
    # Real lottery.media.weibo.com/lottery/h5/history/list structure (anonymized)
    # Includes `|| '';`, braces/escaped quotes inside string values, and weibo.created_at
    real_page_html = """<!doctype html>
<html>
<head><title>微博抽奖</title></head>
<body>
<div id="app"></div>
<script>
window.__DATA__ = {
  "total": 1,
  "list": [
    {
      "name": "现金66元/人",
      "total": 1,
      "amount": 6600,
      "type": 3,
      "filter": "<p>(1) 转发微博</p><p>(2) 关注我 {含花括号} 和 \\"转义引号\\"</p>",
      "time": "2026年12月17日 22:00",
      "status": 1,
      "result_url": "https://lottery.media.weibo.com/lottery/h5/result/new?id=1001&pageid=2002"
    }
  ],
  "weibo": {
    "mid": "5377057370409577",
    "created_at": "2026-12-17 10:17:21",
    "text": "转发抽奖，无开奖时间文本 {测试} 抽奖详情"
  },
  "cur_page": "1",
  "total_page": 1
} || '';
</script>
</body>
</html>"""

    draw_dt = parse_draw_time_from_lottery_page(real_page_html, now=_sh(2026, 12, 19, 5, 24))
    assert draw_dt == _sh(2026, 12, 17, 22, 0)
    assert draw_dt.tzinfo == SHANGHAI_TZ

    # Post published within 48h (2026-12-17 10:17) evaluated at 2026-12-19 05:24 (~43h old),
    # must be skipped because populated draw_time (2026-12-17 22:00) already passed.
    settings = BotSettings(max_post_age_hours=48)
    post = WeiboPost(
        mid="5377057370409577",
        author_name="示例博主",
        text="转发抽奖，不过多条件 抽奖详情",
        created_at=_sh(2026, 12, 17, 10, 17),
        draw_time=draw_dt,
        has_lottery_card=True,
    )
    ok, reason = evaluate_post(post, settings, now=_sh(2026, 12, 19, 5, 24))
    assert ok is False
    assert "开奖时间已过" in reason


def test_parse_draw_time_window_data_multi_prize_timestamps_and_non_draw_guard():
    # 1) Multi-prize list picks the latest draw time
    multi_prize_html = """<script>
    window.__DATA__ = {
      "total": 2,
      "list": [
        {"name": "一等奖", "time": "2026年12月17日 22:00", "status": 1},
        {"name": "二等奖", "time": "2026年12月20日 21:30", "status": 0}
      ],
      "weibo": {"created_at": "2026-12-17 10:17:21"}
    } || '';
    </script>"""
    assert parse_draw_time_from_lottery_page(multi_prize_html) == _sh(2026, 12, 20, 21, 30)

    # 2) Supports numeric/string unix timestamps (seconds and milliseconds) in __DATA__.list[].time
    expected_ts_dt = _sh(2026, 12, 21, 20, 0)
    ts_sec = int(expected_ts_dt.timestamp())
    ts_html = f"""<script>
    window.__DATA__ = {{
      "list": [
        {{"name": "奖品A", "time": {ts_sec - 3600}}},
        {{"name": "奖品B", "time": "{ts_sec * 1000}"}}
      ]
    }} || '';
    </script>"""
    assert parse_draw_time_from_lottery_page(ts_html) == expected_ts_dt

    # 3) Do NOT treat generic `time` or `created_at` in arbitrary JSON (or empty list __DATA__) as draw time
    arbitrary_json = '{"total": 1, "list": [{"time": "2026年12月25日 20:00"}], "weibo": {"created_at": "2026-12-17 10:17:21"}}'
    assert parse_draw_time_from_lottery_page(arbitrary_json) is None

    empty_list_window_data = """<script>
    window.__DATA__ = {"total": 0, "list": [], "weibo": {"created_at": "2026-12-17 10:17:21"}} || '';
    </script>"""
    assert parse_draw_time_from_lottery_page(empty_list_window_data) is None


def test_extract_lottery_detail_urls():
    post = WeiboPost(
        mid="30001",
        text="来抽奖 https://event.weibo.com/12345 记得关注",
        urls=[
            "//lottery.media.weibo.com/lottery/h5/history/list?mid=30001",
            "https://weibo.com/123/abc",
        ],
    )
    assert extract_lottery_detail_urls(post) == [
        "https://lottery.media.weibo.com/lottery/h5/history/list?mid=30001",
        "https://event.weibo.com/12345",
    ]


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


class FakeWeiboClient:
    def __init__(
        self,
        *,
        pages: dict[int, list[WeiboPost]] | None = None,
        uid_map: dict[str, str | Exception | None] | None = None,
        draw_times: dict[str, datetime | Exception | None] | None = None,
        details: dict[str, WeiboPost | None] | None = None,
    ) -> None:
        self.pages = pages or {}
        self.uid_map = uid_map or {}
        self.draw_times = draw_times or {}
        self.searched_pages: list[tuple[str, int, int]] = []
        self.detail_calls: list[str] = []
        self.details = details or {}
        self.followed_uids: list[str] = []
        self.liked_mids: list[str] = []
        self.reposted_mids: list[str] = []
        self.commented_mids: list[str] = []
        self.original_posts: list[str] = []
        self.post_original_error: Exception | None = None
        self.post_original_mid: str = "orig_mid_001"

    def has_cookies(self) -> bool:
        return True

    async def search_posts(
        self, keyword: str, page: int = 1, max_age_hours: int = 48
    ) -> list[WeiboPost]:
        self.searched_pages.append((keyword, page, max_age_hours))
        return list(self.pages.get(page, []))

    async def fetch_post_detail(self, mid_or_mblogid: str) -> WeiboPost | None:
        self.detail_calls.append(str(mid_or_mblogid))
        return self.details.get(str(mid_or_mblogid))

    async def fetch_lottery_draw_time(self, url: str) -> datetime | None:
        val = self.draw_times.get(url)
        if isinstance(val, Exception):
            raise val
        return val

    async def get_uid_by_screen_name(self, screen_name: str) -> str | None:
        val = self.uid_map.get(screen_name)
        if isinstance(val, Exception):
            raise val
        return val

    async def follow_user(self, uid: str) -> None:
        self.followed_uids.append(str(uid))

    async def like_post(self, mid: str) -> None:
        self.liked_mids.append(str(mid))

    async def repost_post(self, mid: str, comment: str) -> None:
        self.reposted_mids.append(str(mid))

    async def comment_post(self, mid: str, comment: str) -> None:
        self.commented_mids.append(str(mid))

    async def post_original(self, content: str) -> str:
        if self.post_original_error is not None:
            raise self.post_original_error
        self.original_posts.append(content)
        return self.post_original_mid


@pytest.mark.asyncio
async def test_scheduler_pagination_finds_new_candidates_across_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.scheduler.asyncio.sleep", fast_sleep)

    db = Database(db_path=tmp_path / "sched_page.db")
    settings = BotSettings(
        enabled=True,
        dry_run=True,
        search_keywords=["转发抽奖 @微博抽奖平台"],
        max_search_pages=3,
        max_posts_per_run=2,
    )
    db.save_settings(settings)

    # Mark page 1 posts as already seen
    db.record_post(mid="p1_1", status="success")
    db.record_post(mid="p1_2", status="skipped")

    future_draw = datetime.now(SHANGHAI_TZ) + timedelta(days=2)
    pages = {
        1: [
            WeiboPost(mid="p1_1", text="旧帖1 @微博抽奖平台", draw_time=future_draw),
            WeiboPost(mid="p1_2", text="旧帖2 @微博抽奖平台", draw_time=future_draw),
        ],
        2: [
            WeiboPost(
                mid="p2_1",
                author_uid="u21",
                author_name="博主21",
                text="第2页新抽奖 关注@ExtraA @微博抽奖平台",
                draw_time=future_draw,
                reposts_count=6,
            ),
        ],
        3: [
            WeiboPost(
                mid="p3_1",
                author_uid="u31",
                author_name="博主31",
                text="第3页新抽奖 @微博抽奖平台",
                draw_time=future_draw,
                reposts_count=6,
            ),
        ],
        4: [
            WeiboPost(
                mid="p4_1",
                author_uid="u41",
                author_name="博主41",
                text="第4页不应搜到 @微博抽奖平台",
                draw_time=future_draw,
            ),
        ],
    }

    client = FakeWeiboClient(pages=pages)
    scheduler = BotScheduler(db=db, client=client, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res = await scheduler.run_lottery_cycle(force=True)

    assert res["status"] == "ok"
    assert res["processed"] == 2
    assert res["seen_skipped"] == 2
    assert "已见跳过 2 条" in res["message"]
    assert [p[1] for p in client.searched_pages] == [1, 2, 3]
    assert [p[2] for p in client.searched_pages] == [168, 168, 168]

    # Verify dry_run log/record reflects default like
    posts = db.list_participated(status="dry_run")
    assert len(posts) == 2
    assert all("将点赞=True" in p["reason"] for p in posts)
    logs = db.list_logs(limit=20)
    assert any("将点赞=True" in l["message"] for l in logs)


@pytest.mark.asyncio
async def test_scheduler_multi_follow_dedup_failures_and_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.scheduler.asyncio.sleep", fast_sleep)

    db = Database(db_path=tmp_path / "sched_follow.db")
    settings = BotSettings(
        enabled=True,
        dry_run=False,
        do_follow=True,
        do_like=True,
        search_keywords=["kw"],
        max_search_pages=1,
    )
    db.save_settings(settings)

    future_draw = datetime.now(SHANGHAI_TZ) + timedelta(days=1)
    post1 = WeiboPost(
        mid="m_multi",
        author_uid="100",
        author_name="主博主",
        text="同时关注@别名同主博主 @品牌A @找不到的人 @品牌B @微博抽奖平台",
        draw_time=future_draw,
        reposts_count=6,
    )
    client = FakeWeiboClient(
        pages={1: [post1]},
        uid_map={
            "别名同主博主": "100",  # same UID as author -> deduplicated
            "品牌A": "201",
            "找不到的人": None,  # lookup failed -> warn & skip without failing post
            "品牌B": "202",
        },
    )
    scheduler = BotScheduler(db=db, client=client, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res = await scheduler.run_lottery_cycle(force=True)

    assert res["status"] == "ok"
    assert res["processed"] == 1
    assert client.followed_uids == ["100", "201", "202"]
    assert client.liked_mids == ["m_multi"]
    assert client.reposted_mids == ["m_multi"]
    assert client.commented_mids == ["m_multi"]

    # Every newly followed account is recorded in auto_follows
    follows = {f["uid"]: f for f in db.list_auto_follows()}
    assert set(follows.keys()) == {"100", "201", "202"}

    # When do_follow is False, NO accounts are followed (neither author nor extra)
    settings.do_follow = False
    db.save_settings(settings)
    post2 = WeiboPost(
        mid="m_nofollow",
        author_uid="300",
        author_name="博主2",
        text="关注@品牌C @品牌D 转发抽奖 @微博抽奖平台",
        draw_time=future_draw,
        reposts_count=6,
    )
    client2 = FakeWeiboClient(pages={1: [post2]}, uid_map={"品牌C": "301", "品牌D": "302"})
    scheduler2 = BotScheduler(db=db, client=client2, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res2 = await scheduler2.run_lottery_cycle(force=True)
    assert res2["status"] == "ok"
    assert res2["processed"] == 1
    assert client2.followed_uids == []
    assert client2.liked_mids == ["m_nofollow"]


@pytest.mark.asyncio
async def test_scheduler_lottery_link_fallback_and_risk_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.scheduler.asyncio.sleep", fast_sleep)

    db = Database(db_path=tmp_path / "sched_draw.db")
    db.save_settings(
        BotSettings(enabled=True, dry_run=True, search_keywords=["kw"], max_search_pages=1)
    )

    now = datetime.now(SHANGHAI_TZ)
    # Lottery detail fetch fails -> falls back to 48h rule and still accepts fresh post
    post_fallback = WeiboPost(
        mid="m_fb",
        author_uid="500",
        author_name="博主FB",
        text="转发抽奖 抽奖详情",
        created_at=now - timedelta(hours=10),
        urls=["https://lottery.media.weibo.com/fail"],
        has_lottery_card=True,
        reposts_count=6,
    )
    # Detail link returns past draw_time -> rejected even though created_at is fresh
    post_expired_link = WeiboPost(
        mid="m_exp",
        author_uid="501",
        author_name="博主EXP",
        text="转发抽奖 抽奖详情",
        created_at=now - timedelta(hours=2),
        urls=["https://lottery.media.weibo.com/past"],
        has_lottery_card=True,
    )

    client = FakeWeiboClient(
        pages={1: [post_fallback, post_expired_link]},
        draw_times={
            "https://lottery.media.weibo.com/fail": RuntimeError("network error"),
            "https://lottery.media.weibo.com/past": now - timedelta(hours=1),
        },
    )
    scheduler = BotScheduler(db=db, client=client, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res = await scheduler.run_lottery_cycle(force=True)
    assert res["processed"] == 1
    assert res["skipped"] == 1

    # RiskControlError during get_uid_by_screen_name must still pause the bot
    db2 = Database(db_path=tmp_path / "sched_risk.db")
    db2.save_settings(
        BotSettings(enabled=True, dry_run=False, search_keywords=["kw"], max_search_pages=1)
    )
    post_risk = WeiboPost(
        mid="m_risk",
        author_uid="600",
        author_name="博主R",
        text="关注@触发风控号 @微博抽奖平台",
        already_following=True,
        draw_time=now + timedelta(hours=5),
        reposts_count=6,
    )
    client_risk = FakeWeiboClient(
        pages={1: [post_risk]},
        uid_map={"触发风控号": RiskControlError("触发微博风控")},
    )
    scheduler_risk = BotScheduler(db=db2, client=client_risk, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res_risk = await scheduler_risk.run_lottery_cycle(force=True)
    assert res_risk["status"] == "paused"
    assert db2.get_runtime_state()["paused"] is True


@pytest.mark.asyncio
async def test_weibo_client_uid_lookup_and_lottery_page_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage = tmp_path / "storage_state.json"
    storage.write_text('{"cookies": [{"name": "SUB", "value": "valid_sub"}]}', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ajax/profile/info":
            name = request.url.params.get("screen_name", "")
            if name == "found_user":
                return httpx.Response(200, json={"ok": 1, "data": {"user": {"idstr": "987654"}}})
            if name == "missing_user":
                return httpx.Response(200, json={"ok": 0, "msg": "用户不存在"})
            if name == "expired_user":
                return httpx.Response(200, json={"ok": 0, "msg": "请先登录"})
            if name == "risk_user":
                return httpx.Response(429, text="rate limited")
        if request.url.host == "lottery.media.weibo.com":
            if request.url.path == "/ok_html":
                return httpx.Response(200, text="<div>开奖时间：2026年12月25日 20:00</div>")
            return httpx.Response(404, text="not found")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = WeiboWebClient(storage_path=storage)

    def mock_client_factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(client, "_client", mock_client_factory)

    assert await client.get_uid_by_screen_name("found_user") == "987654"
    assert await client.get_uid_by_screen_name("missing_user") is None
    with pytest.raises(SessionExpiredError):
        await client.get_uid_by_screen_name("expired_user")
    with pytest.raises(RiskControlError):
        await client.get_uid_by_screen_name("risk_user")

    assert await client.fetch_lottery_draw_time("https://lottery.media.weibo.com/ok_html") == _sh(
        2026, 12, 25, 20, 0
    )
    assert await client.fetch_lottery_draw_time("https://lottery.media.weibo.com/missing") is None


@pytest.mark.asyncio
async def test_fetch_post_detail_longtext_and_url_struct_topics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage = tmp_path / "storage_state.json"
    storage.write_text('{"cookies": [{"name": "SUB", "value": "valid_sub"}]}', encoding="utf-8")

    longtext_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ajax/statuses/show":
            req_id = request.url.params.get("id", "")
            if req_id == "long_mblogid":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "mid": "5377412323345642",
                        "mblogid": "long_mblogid",
                        "isLongText": True,
                        "text_raw": "锦湖轮胎福利活动，带话题",
                        "user": {"id": 1001, "screen_name": "锦湖轮胎官方微博"},
                        "url_struct": [
                            {
                                "short_url": "#转发抽奖[超话]#",
                                "ori_url": "https://huati.weibo.com/k/转发抽奖",
                                "url_title": "转发抽奖超话",
                            },
                            {
                                "short_url": "http://t.cn/abc",
                                "ori_url": "https://huati.weibo.com/43590",
                                "url_title": "非话题链接",
                            },
                        ],
                    },
                )
            if req_id == "fail_mid":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "mid": "900001",
                        "isLongText": True,
                        "text_raw": "截断正文 #保留话题#",
                        "user": {"id": 1002, "screen_name": "测试号"},
                    },
                )
            if req_id == "empty_mid":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "mid": "900002",
                        "isLongText": True,
                        "text_raw": "空长文回退 #原始话题#",
                        "user": {"id": 1003, "screen_name": "测试号2"},
                    },
                )
            if req_id == "login_mid":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "mid": "900003",
                        "isLongText": True,
                        "text_raw": "截断正文",
                        "user": {"id": 1004, "screen_name": "测试号3"},
                    },
                )
        if request.url.path == "/ajax/statuses/longtext":
            req_id = request.url.params.get("id", "")
            longtext_ids.append(req_id)
            if req_id == "5377412323345642":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "data": {
                            "longTextContent": "锦湖轮胎福利活动，带话题 #传奇米兰锦湖相见# 转发抽奖 @微博抽奖平台"
                        },
                    },
                )
            if req_id == "900001":
                return httpx.Response(500, text="server error")
            if req_id == "900002":
                return httpx.Response(200, json={"ok": 1, "data": {"longTextContent": "   "}})
            if req_id == "900003":
                return httpx.Response(200, json={"ok": 0, "msg": "登录已过期"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = WeiboWebClient(storage_path=storage)
    monkeypatch.setattr(client, "_client", lambda: httpx.AsyncClient(transport=transport))

    # 1) Long text fetched with numeric mid, full text & url_struct topic extracted
    post = await client.fetch_post_detail("long_mblogid")
    assert post is not None
    assert longtext_ids == ["5377412323345642"]
    assert post.text == "锦湖轮胎福利活动，带话题 #传奇米兰锦湖相见# 转发抽奖 @微博抽奖平台"
    assert post.extra_topics == ["#转发抽奖[超话]#"]
    topics = extract_required_topics(post.text, extra_topics=post.extra_topics, urls=post.urls)
    assert topics == ["#传奇米兰锦湖相见#", "#转发抽奖[超话]#", "#转发抽奖#"]

    # 2) Long text HTTP failure falls back to truncated text_raw without raising
    fallback_post = await client.fetch_post_detail("fail_mid")
    assert fallback_post is not None
    assert fallback_post.text == "截断正文 #保留话题#"
    assert extract_required_topics(fallback_post.text) == ["#保留话题#"]

    # 3) Empty longTextContent falls back to text_raw
    empty_post = await client.fetch_post_detail("empty_mid")
    assert empty_post is not None
    assert empty_post.text == "空长文回退 #原始话题#"

    # 4) SessionExpiredError in longtext still propagates
    with pytest.raises(SessionExpiredError):
        await client.fetch_post_detail("login_mid")


def test_extract_topics_huati_url_fallback_and_dedup():
    settings = BotSettings(
        comment_templates=["来接好运啦！"],
        random_emojis=["[锦鲤附体]"],
        include_required_topics=True,
    )

    # No # in text, huati /k/ links (raw & URL-encoded) included; numeric ID link ignored
    urls = [
        "https://huati.weibo.com/43590",
        "https://huati.weibo.com/k/转发抽奖",
        "https://huati.weibo.com/k/%E4%BC%A0%E5%A5%87%E7%B1%B3%E5%85%B0?from=501",
        "https://huati.weibo.com/k/",
    ]
    comment = generate_comment_text(
        "转发抽一位送好礼 @微博抽奖平台",
        settings,
        rng=random.Random(1),
        urls=urls,
    )
    assert comment == "#转发抽奖# #传奇米兰# 来接好运啦！ [锦鲤附体]"

    # Same topic already in text -> no duplicate, body topics stay first
    topics = extract_required_topics(
        "#正文话题# 转发抽奖 #传奇米兰#",
        extra_topics=["#正文话题#", "#补充话题#"],
        urls=[
            "https://huati.weibo.com/k/传奇米兰",
            "https://huati.weibo.com/k/补充话题",
            "https://huati.weibo.com/k/链接话题",
            "https://huati.weibo.com/43590",
        ],
    )
    assert topics == ["#正文话题#", "#传奇米兰#", "#补充话题#", "#链接话题#"]

    # Combined cap across text + extra_topics + urls stays at 10
    many = extract_required_topics(
        " ".join(f"#T{i}#" for i in range(1, 7)),
        extra_topics=[f"#E{i}#" for i in range(1, 4)],
        urls=[f"https://huati.weibo.com/k/U{i}" for i in range(1, 5)],
    )
    assert len(many) == 10
    assert many == [
        "#T1#",
        "#T2#",
        "#T3#",
        "#T4#",
        "#T5#",
        "#T6#",
        "#E1#",
        "#E2#",
        "#E3#",
        "#U1#",
    ]


def test_search_window_hours_default_and_legacy_settings_compat(tmp_path: Path):
    settings = BotSettings()
    assert settings.search_window_hours == 168

    # Old persisted settings missing the new field fall back to 168
    legacy_payload = settings.to_dict()
    legacy_payload.pop("search_window_hours")
    db = Database(db_path=tmp_path / "legacy_settings.db")
    db.set_kv("bot_settings", legacy_payload)
    loaded = db.load_settings()
    assert loaded.search_window_hours == 168
    assert loaded.max_post_age_hours == 48


def test_default_search_keywords_include_platform_and_broad_terms():
    keywords = BotSettings().search_keywords
    for kw in [
        "转发抽奖 @微博抽奖平台",
        "转评抽 @微博抽奖平台",
        "抽一位 微博抽奖平台",
        "抽奖详情 转发",
        "每日一抽",
        "转发抽奖",
        "转评抽",
    ]:
        assert kw in keywords


def test_evaluate_post_future_draw_ignores_48h_age_limit():
    settings = BotSettings()
    now = _sh(2026, 12, 20, 12, 0)
    old_with_future_draw = WeiboPost(
        mid="old_future",
        text="12月15日发的抽奖 12月25日开奖 @微博抽奖平台",
        created_at=now - timedelta(days=5),
        draw_time=now + timedelta(days=5),
        reposts_count=6,
    )
    ok, _ = evaluate_post(old_with_future_draw, settings, now=now)
    assert ok is True

    old_without_draw = WeiboPost(
        mid="old_nodraw",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=50),
    )
    ok2, reason2 = evaluate_post(old_without_draw, settings, now=now)
    assert ok2 is False
    assert "时效" in reason2


@pytest.mark.asyncio
async def test_scheduler_uses_search_window_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.scheduler.asyncio.sleep", fast_sleep)

    db = Database(db_path=tmp_path / "sched_window.db")
    db.save_settings(
        BotSettings(
            enabled=True,
            dry_run=True,
            search_keywords=["kw"],
            max_search_pages=1,
            max_post_age_hours=24,
            search_window_hours=72,
        )
    )
    client = FakeWeiboClient()
    scheduler = BotScheduler(db=db, client=client, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res = await scheduler.run_lottery_cycle(force=True)
    assert res["status"] == "ok"
    assert client.searched_pages == [("kw", 1, 72)]


@pytest.mark.asyncio
async def test_scheduler_prefilter_skips_unmarked_posts_before_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.scheduler.asyncio.sleep", fast_sleep)

    db = Database(db_path=tmp_path / "sched_prefilter.db")
    db.save_settings(
        BotSettings(
            enabled=True,
            dry_run=True,
            search_keywords=["kw"],
            max_search_pages=1,
            require_official_marker=True,
        )
    )
    now = datetime.now(SHANGHAI_TZ)
    future_draw = now + timedelta(days=1)
    post_no_marker = WeiboPost(
        mid="no_marker",
        text="每日一抽 转发抽奖 送礼物",
        created_at=now - timedelta(hours=1),
        urls=["https://weibo.com/123/abc"],
    )
    post_lottery_url = WeiboPost(
        mid="lottery_url",
        text="转发抽奖",
        created_at=now - timedelta(hours=1),
        urls=["https://lottery.weibo.com/detail/1"],
    )
    post_text_marker = WeiboPost(
        mid="text_marker",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=1),
        reposts_count=6,
    )
    client = FakeWeiboClient(
        pages={1: [post_no_marker, post_lottery_url, post_text_marker]},
        details={
            "lottery_url": WeiboPost(
                mid="lottery_url",
                text="转发抽奖 抽奖详情",
                draw_time=future_draw,
                has_lottery_card=True,
                reposts_count=6,
            )
        },
    )
    scheduler = BotScheduler(db=db, client=client, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res = await scheduler.run_lottery_cycle(force=True)

    assert res["status"] == "ok"
    assert res["processed"] == 2
    assert res["skipped"] == 1
    assert "no_marker" not in client.detail_calls
    assert "lottery_url" in client.detail_calls
    assert "text_marker" in client.detail_calls

    skipped = db.list_participated(status="skipped")
    assert len(skipped) == 1
    assert skipped[0]["mid"] == "no_marker"
    assert "搜索阶段无官方抽奖标识" in skipped[0]["reason"]


@pytest.mark.asyncio
async def test_scheduler_prefilter_allows_tcn_short_links_to_fetch_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.scheduler.asyncio.sleep", fast_sleep)

    db = Database(db_path=tmp_path / "sched_prefilter_tcn.db")
    db.save_settings(
        BotSettings(
            enabled=True,
            dry_run=True,
            search_keywords=["kw"],
            max_search_pages=1,
            require_official_marker=True,
        )
    )
    # Already-seen post with t.cn link must still be skipped before prefilter/detail
    db.record_post(mid="seen_tcn", status="success")

    now = datetime.now(SHANGHAI_TZ)
    future_draw = now + timedelta(days=1)

    post_seen_tcn = WeiboPost(
        mid="seen_tcn",
        text="转发抽奖",
        created_at=now - timedelta(hours=1),
        urls=["http://t.cn/SEEN1234"],
    )
    post_http_tcn_lottery = WeiboPost(
        mid="tcn_http_lottery",
        text="转发抽扫地机一台！",
        created_at=now - timedelta(hours=1),
        urls=["http://t.cn/AXQXbvcg"],
    )
    post_https_tcn_non_lottery = WeiboPost(
        mid="tcn_https_normal",
        text="新品评测链接分享",
        created_at=now - timedelta(hours=1),
        urls=["https://t.cn/NORMAL99"],
    )
    post_no_marker_no_tcn = WeiboPost(
        mid="no_marker_no_tcn",
        text="普通转发福利活动",
        created_at=now - timedelta(hours=1),
        urls=["https://weibo.com/123/abc", "https://not.cn/fake"],
    )
    post_official_marker = WeiboPost(
        mid="has_official",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=1),
        reposts_count=10,
    )

    client = FakeWeiboClient(
        pages={
            1: [
                post_seen_tcn,
                post_http_tcn_lottery,
                post_https_tcn_non_lottery,
                post_no_marker_no_tcn,
                post_official_marker,
            ]
        },
        details={
            "tcn_http_lottery": WeiboPost(
                mid="tcn_http_lottery",
                text="转发抽扫地机一台！",
                created_at=now - timedelta(hours=1),
                draw_time=future_draw,
                urls=["https://lottery.media.weibo.com/lottery/h5/history/list?mid=tcn_http_lottery"],
                has_lottery_card=True,
                reposts_count=20,
            ),
            "tcn_https_normal": WeiboPost(
                mid="tcn_https_normal",
                text="新品评测链接分享",
                created_at=now - timedelta(hours=1),
                urls=["https://example.com/review"],
                has_lottery_card=False,
                reposts_count=20,
            ),
        },
    )

    scheduler = BotScheduler(db=db, client=client, notifier=PushDeerNotifier())  # type: ignore[arg-type]
    res = await scheduler.run_lottery_cycle(force=True)

    assert res["status"] == "ok"
    assert res["seen_skipped"] == 1
    assert res["processed"] == 2
    assert res["skipped"] == 2

    # t.cn candidates and official-marker candidate enter detail fetch; seen & unmarked-without-tcn do not
    assert "seen_tcn" not in client.detail_calls
    assert "no_marker_no_tcn" not in client.detail_calls
    assert "tcn_http_lottery" in client.detail_calls
    assert "tcn_https_normal" in client.detail_calls
    assert "has_official" in client.detail_calls

    dry_run_mids = {p["mid"] for p in db.list_participated(status="dry_run")}
    assert dry_run_mids == {"tcn_http_lottery", "has_official"}

    skipped_by_mid = {p["mid"]: p["reason"] for p in db.list_participated(status="skipped")}
    assert set(skipped_by_mid.keys()) == {"no_marker_no_tcn", "tcn_https_normal"}
    assert "搜索阶段无官方抽奖标识" in skipped_by_mid["no_marker_no_tcn"]
    assert "未包含官方抽奖标识" in skipped_by_mid["tcn_https_normal"]


def test_evaluate_post_filters_low_engagement_and_reports_counts():
    settings = BotSettings()
    now = _sh(2026, 12, 18, 12, 0)
    post = WeiboPost(
        mid="low_111",
        text="抽奖详情 转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=1),
        has_lottery_card=True,
        reposts_count=1,
        comments_count=1,
        attitudes_count=1,
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is False
    assert "转评赞过低" in reason
    assert "转1/评1/赞1" in reason
    assert "5" in reason


def test_evaluate_post_engagement_filter_boundary_and_any_metric_above():
    settings = BotSettings(min_engagement_threshold=5)
    now = _sh(2026, 12, 18, 12, 0)

    # All three exactly equal to threshold -> filtered
    at_threshold = WeiboPost(
        mid="eq_555",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=1),
        reposts_count=5,
        comments_count=5,
        attitudes_count=5,
    )
    ok_eq, reason_eq = evaluate_post(at_threshold, settings, now=now)
    assert ok_eq is False
    assert "转5/评5/赞5" in reason_eq

    # Any single metric above threshold -> not filtered by this rule
    for counts in ((6, 1, 1), (1, 6, 1), (1, 1, 6)):
        post = WeiboPost(
            mid=f"above_{counts}",
            text="转发抽奖 @微博抽奖平台",
            created_at=now - timedelta(hours=1),
            reposts_count=counts[0],
            comments_count=counts[1],
            attitudes_count=counts[2],
        )
        ok, reason = evaluate_post(post, settings, now=now)
        assert ok is True
        assert "转评赞过低" not in reason


def test_evaluate_post_engagement_filter_disabled_when_threshold_zero():
    settings = BotSettings(min_engagement_threshold=0)
    now = _sh(2026, 12, 18, 12, 0)
    post = WeiboPost(
        mid="zero_off",
        text="转发抽奖 @微博抽奖平台",
        created_at=now - timedelta(hours=1),
        reposts_count=0,
        comments_count=0,
        attitudes_count=0,
    )
    ok, reason = evaluate_post(post, settings, now=now)
    assert ok is True
    assert "转评赞过低" not in reason


def test_min_engagement_threshold_default_and_legacy_settings_compat(tmp_path: Path):
    settings = BotSettings()
    assert settings.min_engagement_threshold == 5

    legacy_payload = settings.to_dict()
    legacy_payload.pop("min_engagement_threshold")
    db = Database(db_path=tmp_path / "legacy_engagement.db")
    db.set_kv("bot_settings", legacy_payload)
    loaded = db.load_settings()
    assert loaded.min_engagement_threshold == 5


@pytest.mark.asyncio
async def test_fetch_post_detail_parses_engagement_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage = tmp_path / "storage_state.json"
    storage.write_text('{"cookies": [{"name": "SUB", "value": "valid_sub"}]}', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ajax/statuses/show":
            req_id = request.url.params.get("id", "")
            if req_id == "string_counts":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "mid": "880001",
                        "mblogid": "string_counts",
                        "text_raw": "转发抽奖 @微博抽奖平台",
                        "user": {"id": 2001, "screen_name": "计数测试号"},
                        "reposts_count": "6",
                        "comments_count": 1,
                        "attitudes_count": "12",
                    },
                )
            if req_id == "missing_counts":
                return httpx.Response(
                    200,
                    json={
                        "ok": 1,
                        "mid": "880002",
                        "mblogid": "missing_counts",
                        "text_raw": "转发抽奖 @微博抽奖平台",
                        "user": {"id": 2002, "screen_name": "缺失计数号"},
                    },
                )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = WeiboWebClient(storage_path=storage)
    monkeypatch.setattr(client, "_client", lambda: httpx.AsyncClient(transport=transport))

    parsed = await client.fetch_post_detail("string_counts")
    assert parsed is not None
    assert parsed.reposts_count == 6
    assert parsed.comments_count == 1
    assert parsed.attitudes_count == 12

    missing = await client.fetch_post_detail("missing_counts")
    assert missing is not None
    assert missing.reposts_count == 0
    assert missing.comments_count == 0
    assert missing.attitudes_count == 0


# ---------- AI Original Posting Tests ----------


def test_ai_post_settings_defaults_validation_and_legacy_compat(tmp_path: Path):
    settings = BotSettings()
    assert settings.ai_post_enabled is False
    assert settings.ai_post_min_per_day == 1
    assert settings.ai_post_max_per_day == 3
    assert settings.ai_post_api_base == "http://8.217.58.136:7863/v1"
    assert settings.ai_post_model == "global:deepseek-v4.1-flash"
    assert settings.ai_post_fallback_api_base == "https://api.siliconflow.cn/v1"
    assert settings.ai_post_fallback_model == "Qwen/Qwen2.5-7B-Instruct"

    # API keys must never be part of BotSettings
    dumped = settings.to_dict()
    assert not any("api_key" in k.lower() for k in dumped)

    # Range and min <= max validation
    with pytest.raises(ValidationError):
        BotSettings(ai_post_min_per_day=4, ai_post_max_per_day=2)
    with pytest.raises(ValidationError):
        BotSettings(ai_post_min_per_day=0, ai_post_max_per_day=3)
    with pytest.raises(ValidationError):
        BotSettings(ai_post_min_per_day=1, ai_post_max_per_day=6)

    # Legacy DB JSON missing new AI fields loads with defaults
    db = Database(db_path=tmp_path / "legacy_ai.db")
    db.set_kv("bot_settings", {"enabled": True})
    loaded = db.load_settings()
    assert loaded.ai_post_enabled is False
    assert loaded.ai_post_min_per_day == 1
    assert loaded.ai_post_max_per_day == 3


def test_plan_ai_posts_for_date_deterministic_range_gap_and_active_hours():
    settings = BotSettings(
        active_hour_start=8,
        active_hour_end=22,
        ai_post_min_per_day=1,
        ai_post_max_per_day=3,
    )

    # Deterministic across repeated calls
    d = date(2026, 12, 23)
    plan1 = plan_ai_posts_for_date(d, settings)
    plan2 = plan_ai_posts_for_date(d, settings)
    assert plan1 == plan2

    # Check across 30 consecutive dates
    for offset in range(30):
        cur_date = date(2026, 12, 1) + timedelta(days=offset)
        plan = plan_ai_posts_for_date(cur_date, settings)
        assert settings.ai_post_min_per_day <= len(plan) <= settings.ai_post_max_per_day
        assert plan == sorted(plan)
        for dt in plan:
            assert dt.date() == cur_date
            assert dt.tzinfo == SHANGHAI_TZ
            assert settings.active_hour_start <= dt.hour <= settings.active_hour_end
        for prev, nxt in zip(plan, plan[1:]):
            assert (nxt - prev) >= timedelta(hours=2)

    # Wrap-around active hours (e.g. 22..6)
    wrap_settings = BotSettings(
        active_hour_start=22,
        active_hour_end=6,
        ai_post_min_per_day=2,
        ai_post_max_per_day=3,
    )
    wrap_plan = plan_ai_posts_for_date(date(2026, 12, 23), wrap_settings)
    assert 2 <= len(wrap_plan) <= 3
    for dt in wrap_plan:
        assert dt.hour >= 22 or dt.hour <= 6
    for prev, nxt in zip(wrap_plan, wrap_plan[1:]):
        assert (nxt - prev) >= timedelta(hours=2)


def test_ai_poster_style_rotation_time_period_and_safety():
    day1 = _sh(2026, 12, 23, 10, 30)
    day2 = _sh(2026, 12, 24, 10, 30)

    # 1) Style rotation alternates deterministically so adjacent posts differ
    styles_same_day = [pick_style(day1, recent_count=i) for i in range(6)]
    assert set(styles_same_day) == set(STYLES)
    for prev, nxt in zip(styles_same_day, styles_same_day[1:]):
        assert prev != nxt

    # Adjacent days with the same recent_count also alternate
    assert pick_style(day1, recent_count=0) != pick_style(day2, recent_count=0)

    # Topics match the chosen style and rotate across multiple posts
    assert STYLE_TOPICS[STYLE_SAD] == (
        "错过",
        "告别",
        "旧物",
        "婚礼重逢",
        "异地",
        "暗恋无果",
        "前任痕迹",
    )
    sad_topics = {
        pick_topic(day1, recent_count=i, style=STYLE_SAD)
        for i in range(0, 14, 2)
    }
    funny_topics = {
        pick_topic(day1, recent_count=i, style=STYLE_FUNNY)
        for i in range(1, 12, 2)
    }
    assert sad_topics == set(STYLE_TOPICS[STYLE_SAD])
    assert funny_topics.issubset(set(STYLE_TOPICS[STYLE_FUNNY]))
    assert len(sad_topics) == 7
    assert len(funny_topics) >= 3

    # 2) Time period covers all 8 Beijing time periods and converts non-Beijing timezones
    expected_periods = [
        (2, "凌晨"),
        (7, "早上"),
        (10, "上午"),
        (12, "中午"),
        (15, "下午"),
        (18, "傍晚"),
        (20, "晚上"),
        (23, "深夜"),
    ]
    for hour, label in expected_periods:
        assert get_time_period(_sh(2026, 12, 23, hour, 15)) == label

    # UTC 00:30 == Beijing 08:30 -> 早上; Tokyo (+09:00) 23:30 == Beijing 22:30 -> 深夜
    assert get_time_period(datetime(2026, 12, 23, 0, 30, tzinfo=timezone.utc)) == "早上"
    tokyo_tz = timezone(timedelta(hours=9))
    assert get_time_period(datetime(2026, 12, 23, 23, 30, tzinfo=tokyo_tz)) == "深夜"

    # 3) Prompts include style instructions, time period, anti-mismatch & no exact clock time
    sad_msgs = build_prompt(now=_sh(2026, 12, 23, 23, 10), style=STYLE_SAD)
    sad_sys = sad_msgs[0]["content"]
    sad_user = sad_msgs[1]["content"]
    assert STYLE_SAD in sad_sys
    assert STYLE_SAD in sad_user
    assert "深夜" in sad_user
    assert "不要直接报几点" in sad_user
    assert "早上说晚安" in sad_user
    assert "晚上说早安" in sad_user
    # New sad style literary phrasing & reference example
    assert "爱情遗憾伤痛文学" in sad_sys and "爱情遗憾伤痛文学" in sad_user
    assert "小众一点" in sad_sys and "小众一点" in sad_user
    assert "不要烂大街网红伤感语录" in sad_sys and "不要烂大街网红伤感语录" in sad_user
    assert "不要鸡汤" in sad_sys and "不要鸡汤" in sad_user
    assert "像文学作品里摘出来的一句" in sad_sys and "像文学作品里摘出来的一句" in sad_user
    assert "不要堆形容词" in sad_sys and "不要堆形容词" in sad_user
    assert "30-60字" in sad_sys and "30-60字" in sad_user
    assert "他走后第三年，碗柜里那副筷子我还是没拆封，只是每次开柜门，都先摸一下。" in sad_user
    assert "不要照抄" in sad_user
    # Safety boundary for sad style (no self-harm / suicide / extreme despair, restrained sadness)
    assert "自残" in sad_user and "自杀" in sad_user
    assert "极端绝望" in sad_sys and "极端绝望" in sad_user
    assert "伤感但克制" in sad_sys and "伤感但克制" in sad_user
    assert "自残" in sad_sys

    funny_msgs = build_prompt(now=_sh(2026, 12, 23, 8, 20), style=STYLE_FUNNY)
    funny_sys = funny_msgs[0]["content"]
    funny_user = funny_msgs[1]["content"]
    assert STYLE_FUNNY in funny_sys
    assert STYLE_FUNNY in funny_user
    assert "早上" in funny_user
    assert "段子" in funny_user
    assert "短平快" in funny_sys and "短平快" in funny_user
    assert "30-60字" in funny_sys and "30-60字" in funny_user
    assert "自嘲" in funny_user and "反转" in funny_user and "生活真相" in funny_user
    assert "不要堆比喻" in funny_sys and "不要堆比喻" in funny_user
    assert "不要文艺腔" in funny_sys and "不要文艺腔" in funny_user
    assert "不要硬凑网络热梗" in funny_sys and "不要硬凑网络热梗" in funny_user
    assert "闹钟响了八遍" in funny_user and "再不起扣钱" in funny_user
    assert "不要照抄" in funny_user
    assert "不要直接报几点" in funny_user

    # Adjacent recent_contents lengths produce different styles in build_prompt
    m0 = build_prompt(now=day1, recent_contents=[])
    m1 = build_prompt(now=day1, recent_contents=["上一条微博内容"])
    assert (STYLE_SAD in m0[1]["content"]) != (STYLE_SAD in m1[1]["content"])


def test_ai_poster_build_prompt_sanitize_and_validation():
    ref = _sh(2026, 12, 23, 10, 30)  # Wednesday
    msgs = build_prompt(
        now=ref,
        recent_contents=["昨晚下班顺路买了烤红薯，热乎乎的真香。"],
        topic="美食",
    )
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    user_text = msgs[1]["content"]
    assert "2026年12月23日 星期三" in user_text
    assert "不要直接报日期" in user_text
    assert "美食" in user_text
    assert "烤红薯" in user_text

    # sanitize_content removes quotes, markdown, code fences, excess spaces; keeps #topic#
    raw = '```text\n> “**今天下班路上** 买了一杯热美式，   风有点凉但心情还不错 #日常#”\n```'
    cleaned = sanitize_content(raw)
    assert cleaned == "今天下班路上 买了一杯热美式， 风有点凉但心情还不错 #日常#"

    ok, _ = is_content_valid(cleaned)
    assert ok is True

    # Length boundaries
    ok_short, reason_short = is_content_valid("今天天气真好")
    assert ok_short is False
    assert "过短" in reason_short

    ok_long, reason_long = is_content_valid("今" * 81)
    assert ok_long is False
    assert "过长" in reason_long

    # Forbidden words, @mention, and >1 topic
    for bad in [
        "今天去吃火锅顺便参与了一个超级划算的抽奖活动真的太开心了",
        "刚看到一个特别有意思的段子忍不住转发给大家一起乐呵一下",
        "每天坚持晨跑五公里感觉精神好了很多欢迎大家关注我一起打卡",
        "刚刚发现一家宝藏咖啡店菜单在这里 http://example.com 真的推荐",
        "晚上和朋友去散步顺便 @小明 一起聊聊最近新出的电影和音乐",
        "周末在家整理书架顺手泡了壶热茶 #读书# #生活记录# 感觉很放松",
    ]:
        valid, _ = is_content_valid(bad)
        assert valid is False, f"Expected invalid: {bad}"


@pytest.mark.asyncio
async def test_ai_poster_primary_fallback_and_key_not_leaked(
    monkeypatch: pytest.MonkeyPatch,
):
    primary_secret = "sk-primary-secret-never-log"
    fallback_secret = "sk-fallback-secret-never-log"
    monkeypatch.setenv("AI_POST_API_KEY", primary_secret)
    monkeypatch.setenv("AI_POST_FALLBACK_API_KEY", fallback_secret)

    settings = BotSettings(
        ai_post_api_base="https://primary.test/v1",
        ai_post_model="primary-model",
        ai_post_fallback_api_base="https://fallback.test/v1",
        ai_post_fallback_model="fallback-model",
    )

    valid_fallback = "他走后第三年，阳台上那盆薄荷早就枯了，浇水壶却一直没挪过地方。"
    valid_primary = "傍晚下班路过街角面包店，刚出炉的黄油香气让人想起以前一起等车的时候。"

    sad_now = _sh(2026, 12, 24, 12, 0)
    assert pick_style(sad_now, 0) == STYLE_SAD

    # Case 1: Preferred (fallback) endpoint succeeds
    calls: list[str] = []

    def handler_ok(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": f'"{valid_fallback}"'}}]},
        )

    poster_ok = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_ok)),
    )
    content, model = await poster_ok.generate(settings, now=sad_now)
    assert content == valid_fallback
    assert model == "fallback-model"
    assert calls == ["fallback.test"]

    # Case 2: Preferred (fallback) HTTP 500 -> primary failover succeeds
    calls2: list[str] = []

    def handler_500(request: httpx.Request) -> httpx.Response:
        calls2.append(request.url.host)
        if request.url.host == "fallback.test":
            return httpx.Response(500, text="internal error")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": valid_primary}}]},
        )

    poster_500 = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_500)),
    )
    content2, model2 = await poster_500.generate(settings, now=sad_now)
    assert content2 == valid_primary
    assert model2 == "primary-model"
    assert calls2 == ["fallback.test", "primary.test"]

    # Case 3: Preferred (fallback) timeout -> primary failover succeeds
    def handler_timeout(request: httpx.Request) -> httpx.Response:
        if request.url.host == "fallback.test":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": valid_primary}}]},
        )

    poster_timeout = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_timeout)),
    )
    content3, model3 = await poster_timeout.generate(settings, now=sad_now)
    assert content3 == valid_primary
    assert model3 == "primary-model"

    # Case 4: Preferred (fallback) returns forbidden content -> primary failover succeeds
    def handler_invalid(request: httpx.Request) -> httpx.Response:
        if request.url.host == "fallback.test":
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "快来转发抽奖赢大奖，关注我每天抽红包！"}}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": valid_primary}}]},
        )

    poster_invalid = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_invalid)),
    )
    content4, model4 = await poster_invalid.generate(settings, now=sad_now)
    assert content4 == valid_primary
    assert model4 == "primary-model"

    # Case 5: Both fail -> raises RuntimeError without leaking API keys
    def handler_both_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    poster_fail = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_both_fail)),
    )
    with pytest.raises(RuntimeError) as exc_info:
        await poster_fail.generate(settings, now=sad_now)
    err_str = str(exc_info.value)
    assert primary_secret not in err_str
    assert fallback_secret not in err_str


@pytest.mark.asyncio
async def test_ai_poster_style_based_model_routing(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AI_POST_API_KEY", "sk-failover-primary")
    monkeypatch.setenv("AI_POST_FALLBACK_API_KEY", "sk-preferred-fallback")

    settings = BotSettings(
        ai_post_api_base="https://failover-primary.test/v1",
        ai_post_model="custom-failover-model",
        ai_post_fallback_api_base="https://preferred-fallback.test/v1",
        ai_post_fallback_model="custom-preferred-model",
    )

    funny_text = "刚点完外卖显示还有三分钟送达，我赶紧把睡衣换好，结果骑手发消息说刚出餐。"
    sad_text = "搬家那天翻出两张过期的电影票，票根上的字全褪白了，我还是夹回了书里。"

    funny_now = _sh(2026, 12, 23, 12, 0)
    sad_now = _sh(2026, 12, 24, 12, 0)
    assert pick_style(funny_now, 0) == STYLE_FUNNY
    assert pick_style(sad_now, 0) == STYLE_SAD

    # 1) Funny style prefers fallback endpoint
    calls_funny: list[str] = []

    def handler_funny_ok(request: httpx.Request) -> httpx.Response:
        calls_funny.append(request.url.host)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": funny_text}}]},
        )

    poster_funny = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_funny_ok))
    )
    content_f, model_f = await poster_funny.generate(settings, now=funny_now)
    assert content_f == funny_text
    assert model_f == "custom-preferred-model"
    assert calls_funny == ["preferred-fallback.test"]

    # 2) Sad style also prefers fallback endpoint
    calls_sad: list[str] = []

    def handler_sad_ok(request: httpx.Request) -> httpx.Response:
        calls_sad.append(request.url.host)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": sad_text}}]},
        )

    poster_sad = AIPoster(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler_sad_ok))
    )
    content_s, model_s = await poster_sad.generate(settings, now=sad_now)
    assert content_s == sad_text
    assert model_s == "custom-preferred-model"
    assert calls_sad == ["preferred-fallback.test"]

    # 3) Funny style preferred (fallback) fails -> automatically fails over to primary
    calls_funny_failover: list[str] = []

    def handler_funny_failover(request: httpx.Request) -> httpx.Response:
        calls_funny_failover.append(request.url.host)
        if request.url.host == "preferred-fallback.test":
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": funny_text}}]},
        )

    poster_funny_fo = AIPoster(
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler_funny_failover)
        )
    )
    content_fo, model_fo = await poster_funny_fo.generate(settings, now=funny_now)
    assert content_fo == funny_text
    assert model_fo == "custom-failover-model"
    assert calls_funny_failover == ["preferred-fallback.test", "failover-primary.test"]

    # 4) Sad style preferred (fallback) fails -> automatically fails over to primary
    calls_sad_failover: list[str] = []

    def handler_sad_failover(request: httpx.Request) -> httpx.Response:
        calls_sad_failover.append(request.url.host)
        if request.url.host == "preferred-fallback.test":
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": sad_text}}]},
        )

    poster_sad_fo = AIPoster(
        client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler_sad_failover)
        )
    )
    content_s_fo, model_s_fo = await poster_sad_fo.generate(settings, now=sad_now)
    assert content_s_fo == sad_text
    assert model_s_fo == "custom-failover-model"
    assert calls_sad_failover == ["preferred-fallback.test", "failover-primary.test"]

    # 5) Both fail -> tries fallback then primary, then raises RuntimeError
    for test_now in (funny_now, sad_now):
        calls_both_fail: list[str] = []

        def handler_both_fail(request: httpx.Request) -> httpx.Response:
            calls_both_fail.append(request.url.host)
            return httpx.Response(500, text="err")

        poster_both_fail = AIPoster(
            client_factory=lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(handler_both_fail)
            )
        )
        with pytest.raises(RuntimeError):
            await poster_both_fail.generate(settings, now=test_now)
        assert calls_both_fail == ["preferred-fallback.test", "failover-primary.test"]


@pytest.mark.asyncio
async def test_weibo_client_post_original_mock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    storage = tmp_path / "storage_state.json"
    storage.write_text('{"cookies": [{"name": "SUB", "value": "valid_sub"}]}', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/ajax/statuses/update"
        body = request.content.decode("utf-8")
        if "case_idstr" in body:
            return httpx.Response(200, json={"ok": 1, "data": {"idstr": "5123456789"}})
        if "case_id" in body:
            return httpx.Response(200, json={"ok": 1, "data": {"id": 5987654321}})
        if "case_empty" in body:
            return httpx.Response(200, json={"ok": 1, "data": {}})
        if "case_risk" in body:
            return httpx.Response(200, json={"ok": 0, "msg": "发微博太快，请稍后再试"})
        return httpx.Response(200, json={"ok": 0, "msg": "内容重复"})

    client = WeiboWebClient(storage_path=storage)
    monkeypatch.setattr(
        client, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )

    assert await client.post_original("case_idstr") == "5123456789"
    assert await client.post_original("case_id") == "5987654321"
    assert await client.post_original("case_empty") == ""
    with pytest.raises(RiskControlError):
        await client.post_original("case_risk")
    with pytest.raises(RuntimeError):
        await client.post_original("case_err")


def test_database_original_posts_crud_and_counts(tmp_path: Path):
    db = Database(db_path=tmp_path / "orig.db")
    db.record_original_post(
        content="昨天的原创微博内容用于验证跨天隔离统计",
        mid="m_yest",
        status="success",
        created_at="2026-12-22 15:00:00",
    )
    db.record_original_post(
        content="今天第一条成功原创微博记录内容测试",
        mid="m_today_1",
        status="success",
        created_at="2026-12-23 09:30:00",
    )
    db.record_original_post(
        content="今天第二条成功原创微博记录内容测试",
        mid="m_today_2",
        status="success",
        created_at="2026-12-23 14:15:00",
    )
    db.record_original_post(
        content="",
        mid="",
        status="failed",
        error="timeout",
        created_at="2026-12-23 15:00:00",
    )

    assert db.count_today_original_posts(date_str="2026-12-23") == 2
    assert db.count_today_original_failures(date_str="2026-12-23") == 1
    assert db.count_today_original_posts(date_str="2026-12-22") == 1

    recent = db.list_recent_original_contents(limit=2)
    assert recent == [
        "今天第二条成功原创微博记录内容测试",
        "今天第一条成功原创微博记录内容测试",
    ]
    assert db.get_last_original_post_time() == _sh(2026, 12, 23, 14, 15, 0)


class FakeAIPoster:
    def __init__(self, text: str = "下午泡了杯热乌龙茶，窗外阳光斜斜照在桌角，难得偷得半刻清闲。") -> None:
        self.text = text
        self.calls: int = 0
        self.error: Exception | None = None

    async def generate(
        self,
        settings: BotSettings,
        *,
        recent_contents: list[str] | None = None,
        now: datetime | None = None,
        topic: str | None = None,
        style: str | None = None,
    ) -> tuple[str, str]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.text, settings.ai_post_model


@pytest.mark.asyncio
async def test_scheduler_ai_post_decisions_and_guards(tmp_path: Path):
    db = Database(db_path=tmp_path / "ai_sched.db")
    settings = BotSettings(
        ai_post_enabled=True,
        ai_post_min_per_day=2,
        ai_post_max_per_day=3,
        active_hour_start=8,
        active_hour_end=22,
        dry_run=False,
    )
    db.save_settings(settings)

    target_day = date(2026, 12, 23)
    plan = plan_ai_posts_for_date(target_day, settings)
    assert len(plan) >= 2

    client = FakeWeiboClient()
    poster = FakeAIPoster()
    scheduler = BotScheduler(
        db=db,
        client=client,  # type: ignore[arg-type]
        notifier=PushDeerNotifier(),
        ai_poster=poster,  # type: ignore[arg-type]
    )

    # 1) Before first planned time -> skipped
    before_first = plan[0] - timedelta(minutes=1)
    if before_first.hour < settings.active_hour_start:
        before_first = _sh(2026, 12, 23, settings.active_hour_start, 0)
    if before_first < plan[0]:
        res_early = await scheduler.run_ai_post_cycle(force=False, now=before_first)
        assert res_early["status"] == "skipped"
        assert client.original_posts == []

    # 2) Paused -> rejected both for scheduled and force=True
    db.update_runtime_state(paused=True, pause_reason="风控暂停")
    res_paused = await scheduler.run_ai_post_cycle(force=False, now=plan[0] + timedelta(minutes=5))
    assert res_paused["status"] == "paused"
    res_paused_force = await scheduler.run_ai_post_cycle(force=True, now=plan[0] + timedelta(minutes=5))
    assert res_paused_force["status"] == "paused"
    assert client.original_posts == []
    db.update_runtime_state(paused=False, pause_reason="")

    # 3) Dry-run -> generates & logs, does NOT call post_original, does NOT increment success count
    settings.dry_run = True
    db.save_settings(settings)
    res_dry = await scheduler.run_ai_post_cycle(force=False, now=plan[0] + timedelta(minutes=5))
    assert res_dry["status"] == "dry_run"
    assert res_dry["content"] == poster.text
    assert client.original_posts == []
    assert db.count_today_original_posts(date_str="2026-12-23") == 0

    # 4) Real run at plan[1] + 5m (even though 2 planned slots passed, posts at most 1)
    settings.dry_run = False
    db.save_settings(settings)
    t_post1 = plan[1] + timedelta(minutes=5)
    res_ok = await scheduler.run_ai_post_cycle(force=False, now=t_post1)
    assert res_ok["status"] == "ok"
    assert len(client.original_posts) == 1
    assert db.count_today_original_posts(date_str="2026-12-23") == 1

    # 5) Within 90 minutes of previous success -> skipped even though passed_count (2) > today_success (1)
    res_gap = await scheduler.run_ai_post_cycle(
        force=False, now=t_post1 + timedelta(minutes=30)
    )
    assert res_gap["status"] == "skipped"
    assert "90" in res_gap["message"]
    assert len(client.original_posts) == 1

    # 6) 3 failures today -> skipped
    for i in range(3):
        db.record_original_post(
            content="",
            status="failed",
            error=f"err_{i}",
            created_at=f"2026-12-23 10:0{i}:00",
        )
    res_fail_cap = await scheduler.run_ai_post_cycle(
        force=False, now=t_post1 + timedelta(minutes=100)
    )
    assert res_fail_cap["status"] == "skipped"
    assert "失败" in res_fail_cap["message"]

    # 7) RiskControlError during post_original -> pauses bot via _handle_critical_error
    client.post_original_error = RiskControlError("触发风控限制")
    res_risk = await scheduler.run_ai_post_cycle(force=True, now=t_post1 + timedelta(minutes=110))
    assert res_risk["status"] == "paused"
    assert db.get_runtime_state()["paused"] is True


@pytest.mark.asyncio
async def test_scheduler_ai_post_mutex_with_lottery_lock(tmp_path: Path):
    db = Database(db_path=tmp_path / "ai_mutex.db")
    db.save_settings(BotSettings(ai_post_enabled=True))
    client = FakeWeiboClient()
    poster = FakeAIPoster()
    scheduler = BotScheduler(
        db=db,
        client=client,  # type: ignore[arg-type]
        notifier=PushDeerNotifier(),
        ai_poster=poster,  # type: ignore[arg-type]
    )

    async with scheduler._lottery_lock:
        res = await scheduler.run_ai_post_cycle(force=True)
        assert res["status"] == "busy"
    assert poster.calls == 0


@pytest.mark.asyncio
async def test_api_status_and_ai_post_now_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app import main as app_main

    test_db = Database(db_path=tmp_path / "api_test.db")
    test_db.save_settings(BotSettings(ai_post_enabled=True, dry_run=True))
    fake_client = FakeWeiboClient()
    fake_poster = FakeAIPoster(text="午后阳光正好，泡了一杯热茶听着歌，感觉整个人都慢下来了。")
    test_scheduler = BotScheduler(
        db=test_db,
        client=fake_client,  # type: ignore[arg-type]
        notifier=PushDeerNotifier(),
        ai_poster=fake_poster,  # type: ignore[arg-type]
    )

    monkeypatch.setattr(app_main, "db", test_db)
    monkeypatch.setattr(app_main, "weibo_client", fake_client)
    monkeypatch.setattr(app_main, "bot_scheduler", test_scheduler)

    token = app_main._session_token()
    transport = httpx.ASGITransport(app=app_main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        # Unauthenticated request rejected
        r_unauth = await ac.post("/api/control/ai-post-now")
        assert r_unauth.status_code == 401

        headers = {"X-Admin-Token": token}

        # /api/status includes ai_post_today and ai_post_plan
        r_status = await ac.get("/api/status", headers=headers)
        assert r_status.status_code == 200
        st_data = r_status.json()
        assert st_data["ai_post_today"] == 0
        assert isinstance(st_data["ai_post_plan"], list)
        assert 1 <= len(st_data["ai_post_plan"]) <= 3

        # /api/control/ai-post-now in dry_run generates content without publishing
        r_dry = await ac.post("/api/control/ai-post-now", headers=headers)
        assert r_dry.status_code == 200
        dry_data = r_dry.json()
        assert dry_data["ok"] is True
        assert dry_data["status"] == "dry_run"
        assert dry_data["content"] == fake_poster.text
        assert fake_client.original_posts == []

        # Paused state rejects manual trigger
        test_db.update_runtime_state(paused=True, pause_reason="风控暂停")
        r_paused = await ac.post("/api/control/ai-post-now", headers=headers)
        assert r_paused.status_code == 200
        paused_data = r_paused.json()
        assert paused_data["ok"] is False
        assert paused_data["status"] == "paused"
