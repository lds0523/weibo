from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.config import BotSettings, TIMEZONE
from app.database import Database
from app.notifier import PushDeerNotifier
from app.parser import evaluate_post, generate_comment_text, requires_like
from app.weibo_client import RiskControlError, SessionExpiredError, WeiboWebClient

logger = logging.getLogger(__name__)


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _in_active_hours(settings: BotSettings, hour: int) -> bool:
    start = settings.active_hour_start
    end = settings.active_hour_end
    if start <= end:
        return start <= hour <= end
    # Wrap-around window e.g. 22 -> 6
    return hour >= start or hour <= end


class BotScheduler:
    """Coordinates lottery discovery/participation, win monitoring, and delayed unfollow."""

    def __init__(
        self,
        db: Database,
        client: WeiboWebClient,
        notifier: PushDeerNotifier,
    ) -> None:
        self.db = db
        self.client = client
        self.notifier = notifier
        self.scheduler = AsyncIOScheduler(timezone=TIMEZONE)

        self._lottery_lock = asyncio.Lock()
        self._win_lock = asyncio.Lock()
        self._unfollow_lock = asyncio.Lock()
        self._running_lottery = False

    def start(self) -> None:
        self.reschedule()
        if not self.scheduler.running:
            self.scheduler.start()
            self.db.add_log("INFO", "scheduler", "后台调度器已启动")

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    def reschedule(self) -> None:
        settings = self.db.load_settings()
        self.scheduler.add_job(
            self.run_lottery_cycle,
            trigger=IntervalTrigger(minutes=settings.search_interval_minutes),
            id="lottery_cycle",
            replace_existing=True,
            kwargs={"force": False},
        )
        self.scheduler.add_job(
            self.run_win_check,
            trigger=IntervalTrigger(minutes=settings.win_check_interval_minutes),
            id="win_check",
            replace_existing=True,
            kwargs={"force": False},
        )
        self.scheduler.add_job(
            self.run_unfollow_cleanup,
            trigger=IntervalTrigger(hours=6),
            id="unfollow_cleanup",
            replace_existing=True,
            kwargs={"force": False},
        )

    @property
    def is_lottery_running(self) -> bool:
        return self._running_lottery

    async def _handle_critical_error(
        self,
        settings: BotSettings,
        *,
        is_session_expired: bool,
        reason: str,
    ) -> None:
        updates: dict[str, Any] = {
            "paused": True,
            "pause_reason": reason,
        }
        if is_session_expired:
            updates["logged_in"] = False

        self.db.update_runtime_state(**updates)
        self.db.add_log("ERROR", "risk", f"任务已自动暂停：{reason}")

        title = "【微博抽奖助手】登录已失效，任务暂停" if is_session_expired else "【微博抽奖助手】触发风控/验证码，任务暂停"
        body = (
            f"**原因**：{reason}\n\n"
            f"**时间**：{_now_str()}\n\n"
            "请打开 Web 管理面板处理（重新扫码登录或确认账号状态后点击「恢复运行」）。"
        )
        ok, msg = await self.notifier.send(settings, title, body)
        self.db.add_log("INFO" if ok else "WARN", "notify", f"告警推送结果：{msg}")

    async def run_lottery_cycle(self, force: bool = False) -> dict[str, Any]:
        """Run one search -> filter -> participate cycle."""
        if self._lottery_lock.locked():
            return {"status": "busy", "message": "已有抽奖扫描任务正在运行中"}

        async with self._lottery_lock:
            self._running_lottery = True
            try:
                settings = self.db.load_settings()
                state = self.db.get_runtime_state()

                if not force and not settings.enabled:
                    return {"status": "skipped", "message": "自动任务未开启"}
                if state.get("paused"):
                    return {
                        "status": "paused",
                        "message": f"任务处于暂停状态：{state.get('pause_reason')}",
                    }
                if not force and not _in_active_hours(settings, datetime.now().hour):
                    return {"status": "skipped", "message": "当前不在设定的活跃时段内"}

                if not self.client.has_cookies():
                    self.db.add_log("WARN", "lottery", "尚未登录微博，跳过本次扫描")
                    return {"status": "unauthenticated", "message": "请先扫码登录微博"}

                today_count = self.db.count_today_participated()
                if not settings.dry_run and today_count >= settings.daily_limit:
                    self.db.add_log(
                        "INFO",
                        "lottery",
                        f"今日已参与 {today_count}/{settings.daily_limit} 条，达到每日上限",
                    )
                    return {"status": "limit_reached", "message": "已达今日参与上限"}

                keywords = [k.strip() for k in settings.search_keywords if k.strip()]
                if not keywords:
                    return {"status": "skipped", "message": "未配置搜索关键词"}

                random.shuffle(keywords)
                processed_this_run = 0
                skipped_this_run = 0
                mode_label = "[演练模式]" if settings.dry_run else "[正式模式]"
                self.db.add_log("INFO", "lottery", f"{mode_label} 开始新一轮抽奖扫描，关键词数：{len(keywords)}")

                for kw in keywords:
                    if processed_this_run >= settings.max_posts_per_run:
                        break
                    if not settings.dry_run and (today_count + processed_this_run) >= settings.daily_limit:
                        break

                    try:
                        candidates = await self.client.search_posts(
                            kw, page=1, max_age_hours=settings.max_post_age_hours
                        )
                    except SessionExpiredError as exc:
                        await self._handle_critical_error(
                            settings, is_session_expired=True, reason=str(exc)
                        )
                        return {"status": "paused", "message": str(exc)}
                    except RiskControlError as exc:
                        await self._handle_critical_error(
                            settings, is_session_expired=False, reason=str(exc)
                        )
                        return {"status": "paused", "message": str(exc)}
                    except Exception as exc:
                        self.db.add_log("WARN", "lottery", f"搜索关键词 [{kw}] 失败: {exc}")
                        continue

                    for post in candidates:
                        if processed_this_run >= settings.max_posts_per_run:
                            break
                        if not settings.dry_run and (today_count + processed_this_run) >= settings.daily_limit:
                            break
                        if self.db.is_post_seen(post.mid):
                            continue

                        # Fetch full untruncated post detail when possible
                        detail = None
                        try:
                            detail = await self.client.fetch_post_detail(post.mblogid or post.mid)
                        except SessionExpiredError as exc:
                            await self._handle_critical_error(
                                settings, is_session_expired=True, reason=str(exc)
                            )
                            return {"status": "paused", "message": str(exc)}
                        except RiskControlError as exc:
                            await self._handle_critical_error(
                                settings, is_session_expired=False, reason=str(exc)
                            )
                            return {"status": "paused", "message": str(exc)}
                        except Exception:
                            detail = None

                        target = detail or post
                        # Preserve lottery card flag if either search card or detail saw it
                        target.has_lottery_card = target.has_lottery_card or post.has_lottery_card

                        ok, reason = evaluate_post(target, settings)
                        if not ok:
                            skipped_this_run += 1
                            self.db.record_post(
                                mid=target.mid,
                                mblogid=target.mblogid,
                                author_uid=target.author_uid,
                                author_name=target.author_name,
                                post_url=target.post_url,
                                text_snippet=target.text,
                                status="skipped",
                                reason=reason,
                            )
                            continue

                        comment_text = generate_comment_text(target.text, settings)
                        need_like = requires_like(target.text, settings)

                        if settings.dry_run:
                            processed_this_run += 1
                            self.db.record_post(
                                mid=target.mid,
                                mblogid=target.mblogid,
                                author_uid=target.author_uid,
                                author_name=target.author_name,
                                post_url=target.post_url,
                                text_snippet=target.text,
                                comment_text=comment_text,
                                did_repost=False,
                                did_comment=False,
                                did_follow=False,
                                did_like=False,
                                status="dry_run",
                                reason=f"演练模式命中（未实际发送，需点赞={need_like}）",
                            )
                            self.db.add_log(
                                "INFO",
                                "lottery",
                                f"[演练命中] @{target.author_name} ({target.mid}) | 需点赞={need_like} | 拟发文案: {comment_text}",
                            )
                            await asyncio.sleep(random.uniform(1.0, 2.0))
                            continue

                        # Real participation: follow -> like (if required) -> repost -> comment
                        did_follow = False
                        did_like = False
                        did_repost = False
                        did_comment = False
                        try:
                            if settings.do_follow and target.author_uid and not target.already_following:
                                await self.client.follow_user(target.author_uid)
                                did_follow = True
                                self.db.record_auto_follow(
                                    target.author_uid, target.author_name, target.mid
                                )
                                await asyncio.sleep(random.uniform(1.5, 3.5))

                            if need_like:
                                await self.client.like_post(target.mid)
                                did_like = True
                                await asyncio.sleep(random.uniform(1.5, 3.5))

                            if settings.do_repost:
                                await self.client.repost_post(target.mid, comment_text)
                                did_repost = True
                                await asyncio.sleep(random.uniform(2.0, 5.0))

                            if settings.do_comment:
                                await self.client.comment_post(target.mid, comment_text)
                                did_comment = True

                            processed_this_run += 1
                            self.db.record_post(
                                mid=target.mid,
                                mblogid=target.mblogid,
                                author_uid=target.author_uid,
                                author_name=target.author_name,
                                post_url=target.post_url,
                                text_snippet=target.text,
                                comment_text=comment_text,
                                did_repost=did_repost,
                                did_comment=did_comment,
                                did_follow=did_follow,
                                did_like=did_like,
                                status="success",
                                reason="参与成功",
                            )
                            self.db.add_log(
                                "INFO",
                                "lottery",
                                f"参与成功：@{target.author_name} ({target.mid}) | 转发={did_repost} 评论={did_comment} 关注={did_follow} 点赞={did_like}",
                            )
                        except SessionExpiredError as exc:
                            await self._handle_critical_error(
                                settings, is_session_expired=True, reason=str(exc)
                            )
                            return {"status": "paused", "message": str(exc)}
                        except RiskControlError as exc:
                            await self._handle_critical_error(
                                settings, is_session_expired=False, reason=str(exc)
                            )
                            return {"status": "paused", "message": str(exc)}
                        except Exception as exc:
                            self.db.record_post(
                                mid=target.mid,
                                mblogid=target.mblogid,
                                author_uid=target.author_uid,
                                author_name=target.author_name,
                                post_url=target.post_url,
                                text_snippet=target.text,
                                comment_text=comment_text,
                                did_repost=did_repost,
                                did_comment=did_comment,
                                did_follow=did_follow,
                                did_like=did_like,
                                status="failed",
                                reason=str(exc),
                            )
                            self.db.add_log(
                                "WARN",
                                "lottery",
                                f"参与失败 ({target.mid}): {exc}",
                            )

                        # Conservative human-like delay between posts
                        low = min(settings.min_delay_seconds, settings.max_delay_seconds)
                        high = max(settings.min_delay_seconds, settings.max_delay_seconds)
                        delay = random.uniform(low, high)
                        self.db.add_log("INFO", "lottery", f"随机等待 {delay:.1f} 秒后继续...")
                        await asyncio.sleep(delay)

                    # Short pause between search keywords
                    await asyncio.sleep(random.uniform(3.0, 6.0))

                self.db.update_runtime_state(last_run_at=_now_str())
                summary = f"{mode_label} 本轮扫描完成：命中 {processed_this_run} 条，过滤跳过 {skipped_this_run} 条"
                self.db.add_log("INFO", "lottery", summary)
                return {
                    "status": "ok",
                    "processed": processed_this_run,
                    "skipped": skipped_this_run,
                    "message": summary,
                }
            finally:
                self._running_lottery = False

    async def run_win_check(self, force: bool = False) -> dict[str, Any]:
        """Check Weibo mentions, comments, and DMs for win keywords."""
        if self._win_lock.locked():
            return {"status": "busy", "message": "中奖检测正在运行"}

        async with self._win_lock:
            settings = self.db.load_settings()
            state = self.db.get_runtime_state()
            if not force and not settings.win_check_enabled:
                return {"status": "skipped", "message": "中奖监测未开启"}
            if state.get("paused") and not force:
                return {"status": "paused", "message": "任务已暂停"}
            if not self.client.has_cookies():
                return {"status": "unauthenticated", "message": "未登录微博"}

            try:
                items = await self.client.fetch_notifications_and_dms()
            except SessionExpiredError as exc:
                await self._handle_critical_error(
                    settings, is_session_expired=True, reason=str(exc)
                )
                return {"status": "paused", "message": str(exc)}
            except RiskControlError as exc:
                await self._handle_critical_error(
                    settings, is_session_expired=False, reason=str(exc)
                )
                return {"status": "paused", "message": str(exc)}
            except Exception as exc:
                self.db.add_log("WARN", "win_check", f"拉取通知/私信失败: {exc}")
                return {"status": "error", "message": str(exc)}

            new_wins = 0
            for item in items:
                content = item.get("content", "")
                matched_kw = next(
                    (kw for kw in settings.win_keywords if kw and kw in content),
                    None,
                )
                if not matched_kw:
                    continue

                is_new = self.db.record_win_alert(
                    alert_key=item["alert_key"],
                    source=item["source"],
                    sender=item["sender"],
                    content=content,
                    url=item.get("url", ""),
                    notified=True,
                )
                if is_new:
                    new_wins += 1
                    title = f"🎉【微博中奖提醒】来自 {item['sender']}"
                    body = (
                        f"- **来源**：{item['source']}\n"
                        f"- **发送者**：{item['sender']}\n"
                        f"- **命中词**：`{matched_kw}`\n"
                        f"- **内容**：{content}\n"
                        f"- **链接**：{item.get('url') or '请打开微博查看'}"
                    )
                    ok, msg = await self.notifier.send(settings, title, body)
                    self.db.add_log(
                        "INFO",
                        "win_check",
                        f"发现疑似中奖消息 ({item['source']} - {item['sender']})，推送结果：{msg}",
                    )

            self.db.update_runtime_state(last_win_check_at=_now_str())
            return {
                "status": "ok",
                "checked": len(items),
                "new_wins": new_wins,
                "message": f"检查 {len(items)} 条消息，新增疑似中奖提醒 {new_wins} 条",
            }

    async def run_unfollow_cleanup(self, force: bool = False) -> dict[str, Any]:
        """Unfollow accounts that were auto-followed more than N days ago."""
        if self._unfollow_lock.locked():
            return {"status": "busy", "message": "取关清理任务正在运行"}

        async with self._unfollow_lock:
            settings = self.db.load_settings()
            state = self.db.get_runtime_state()
            if not force and not settings.auto_unfollow_enabled:
                return {"status": "skipped", "message": "自动延迟取关未开启"}
            if state.get("paused") and not force:
                return {"status": "paused", "message": "任务已暂停"}
            if not self.client.has_cookies():
                return {"status": "unauthenticated", "message": "未登录微博"}

            due = self.db.get_due_unfollows(
                older_than_days=settings.unfollow_after_days,
                limit=settings.unfollow_batch_limit,
            )
            if not due:
                self.db.update_runtime_state(last_unfollow_at=_now_str())
                return {"status": "ok", "unfollowed": 0, "message": "暂无到期需要清理的自动关注账号"}

            done = 0
            for row in due:
                uid = row["uid"]
                name = row.get("screen_name") or uid
                if settings.dry_run:
                    self.db.add_log("INFO", "unfollow", f"[演练] 到期拟取关 @{name} ({uid})")
                    done += 1
                    continue
                try:
                    await self.client.unfollow_user(uid)
                    self.db.mark_unfollowed(uid)
                    done += 1
                    self.db.add_log("INFO", "unfollow", f"已自动取关过期抽奖博主：@{name} ({uid})")
                    await asyncio.sleep(random.uniform(5.0, 15.0))
                except SessionExpiredError as exc:
                    await self._handle_critical_error(
                        settings, is_session_expired=True, reason=str(exc)
                    )
                    return {"status": "paused", "message": str(exc)}
                except RiskControlError as exc:
                    await self._handle_critical_error(
                        settings, is_session_expired=False, reason=str(exc)
                    )
                    return {"status": "paused", "message": str(exc)}
                except Exception as exc:
                    self.db.add_log("WARN", "unfollow", f"取关 @{name} ({uid}) 失败: {exc}")

            self.db.update_runtime_state(last_unfollow_at=_now_str())
            return {
                "status": "ok",
                "unfollowed": done,
                "message": f"本次清理自动关注 {done} 个",
            }
