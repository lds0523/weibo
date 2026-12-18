from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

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
from app.scheduler import BotScheduler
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
    assert "#年末数码福利#" in comment
    assert "来接好运啦！" in comment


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
    ) -> None:
        self.pages = pages or {}
        self.uid_map = uid_map or {}
        self.draw_times = draw_times or {}
        self.searched_pages: list[tuple[str, int, int]] = []
        self.followed_uids: list[str] = []
        self.liked_mids: list[str] = []
        self.reposted_mids: list[str] = []
        self.commented_mids: list[str] = []

    def has_cookies(self) -> bool:
        return True

    async def search_posts(
        self, keyword: str, page: int = 1, max_age_hours: int = 48
    ) -> list[WeiboPost]:
        self.searched_pages.append((keyword, page, max_age_hours))
        return list(self.pages.get(page, []))

    async def fetch_post_detail(self, mid_or_mblogid: str) -> WeiboPost | None:
        return None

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
            ),
        ],
        3: [
            WeiboPost(
                mid="p3_1",
                author_uid="u31",
                author_name="博主31",
                text="第3页新抽奖 @微博抽奖平台",
                draw_time=future_draw,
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
    assert [p[2] for p in client.searched_pages] == [48, 48, 48]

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
