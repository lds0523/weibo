from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from app.config import STORAGE_STATE_PATH, now_shanghai
from app.parser import TOPIC_REGEX, WeiboPost, parse_draw_time_from_lottery_page, parse_weibo_time

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

LOGIN_ERROR_HINTS = ("未登录", "请先登录", "登录已过期", "login", "passport")
RISK_ERROR_HINTS = (
    "验证码",
    "频繁",
    "操作异常",
    "安全验证",
    "风控",
    "解冻",
    "行为异常",
    "系统繁忙",
    "发微博太快",
    "关注已达上限",
)


class SessionExpiredError(RuntimeError):
    """Raised when Weibo session/cookie is invalid or expired."""


class RiskControlError(RuntimeError):
    """Raised when Weibo triggers CAPTCHA or rate-limit/risk protection."""


def _safe_nonnegative_int(value: Any) -> int:
    """Safely parse a count field that may be int, float, or numeric string."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return 0
        try:
            return max(0, int(text))
        except ValueError:
            try:
                return max(0, int(float(text)))
            except ValueError:
                return 0
    return 0


class WeiboWebClient:
    """Lightweight HTTP client for Weibo Web APIs using Playwright storage_state cookies."""

    def __init__(self, storage_path: Path = STORAGE_STATE_PATH) -> None:
        self.storage_path = storage_path

    def has_cookies(self) -> bool:
        if not self.storage_path.exists():
            return False
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
            cookie_map = {
                c.get("name", ""): c.get("value", "")
                for c in data.get("cookies", [])
                if c.get("value")
            }
            sub = cookie_map.get("SUB", "")
            if not sub:
                return False
            # Reject Weibo guest/visitor cookies (_2Ak...) that lack real SSO markers
            if sub.startswith("_2Ak") and not (
                cookie_map.get("SSOLoginState") or cookie_map.get("ALF")
            ):
                return False
            return True
        except Exception:
            return False

    def _build_cookie_jar(self) -> tuple[httpx.Cookies, str]:
        if not self.storage_path.exists():
            raise SessionExpiredError("尚未登录微博（缺少会话文件）")

        data = json.loads(self.storage_path.read_text(encoding="utf-8"))
        jar = httpx.Cookies()
        xsrf_token = ""
        has_sub = False
        for c in data.get("cookies", []):
            name = c.get("name", "")
            value = c.get("value", "")
            domain = c.get("domain", ".weibo.com")
            path = c.get("path", "/")
            if not name:
                continue
            jar.set(name, value, domain=domain, path=path)
            if name == "XSRF-TOKEN" and value:
                xsrf_token = value
            if name == "SUB" and value:
                has_sub = True

        if not has_sub:
            raise SessionExpiredError("会话文件中缺少有效 SUB Cookie，请重新扫码登录")

        return jar, xsrf_token

    def _client(self) -> httpx.AsyncClient:
        jar, xsrf_token = self._build_cookie_jar()
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://weibo.com/",
            "X-Requested-With": "XMLHttpRequest",
        }
        if xsrf_token:
            headers["X-XSRF-TOKEN"] = xsrf_token

        return httpx.AsyncClient(
            cookies=jar,
            headers=headers,
            timeout=20.0,
            follow_redirects=True,
        )

    def _inspect_response(self, resp: httpx.Response, payload: dict[str, Any] | None = None) -> None:
        final_url = str(resp.url).lower()
        if any(k in final_url for k in ("passport.weibo.com", "login.sina.com", "newlogin")):
            raise SessionExpiredError("微博会话已跳转至登录页，请重新扫码登录")
        if any(k in final_url for k in ("captcha", "verify", "security")):
            raise RiskControlError("触发微博安全验证/验证码页面，已自动暂停")

        if resp.status_code in (401,):
            raise SessionExpiredError(f"微博接口返回 {resp.status_code}，登录态失效")
        if resp.status_code in (403, 418, 429):
            raise RiskControlError(f"微博接口返回 {resp.status_code}，疑似触发限流或风控")

        if payload is not None:
            ok = payload.get("ok")
            msg = str(payload.get("msg") or payload.get("message") or payload.get("error") or "")
            if ok == 0 or payload.get("error_code"):
                lower_msg = msg.lower()
                if any(h in lower_msg for h in LOGIN_ERROR_HINTS):
                    raise SessionExpiredError(f"微博登录失效: {msg}")
                if any(h in msg for h in RISK_ERROR_HINTS):
                    raise RiskControlError(f"触发微博风控限制: {msg}")

    async def verify_session(self) -> tuple[bool, str, str]:
        """Strictly verify current cookie session and return (ok, uid, screen_name)."""
        if not self.has_cookies():
            return False, "", ""
        try:
            async with self._client() as client:
                # 1) Check m.weibo.cn/api/config for authoritative login flag & uid
                uid = ""
                name = ""
                logged_in = False
                try:
                    cfg_resp = await client.get(
                        "https://m.weibo.cn/api/config",
                        headers={"Referer": "https://m.weibo.cn/"},
                    )
                    if cfg_resp.status_code == 200:
                        cfg_data = cfg_resp.json().get("data") or {}
                        if cfg_data.get("login") and cfg_data.get("uid"):
                            logged_in = True
                            uid = str(cfg_data["uid"])
                except Exception:
                    pass

                # 2) Verify against authenticated desktop API (mentions)
                check_resp = await client.get(
                    "https://weibo.com/ajax/statuses/mentions",
                    params={"page": 1, "count": 1},
                )
                if check_resp.status_code == 200:
                    check_data = check_resp.json()
                    self._inspect_response(check_resp, check_data)
                    if check_data.get("ok") == 1:
                        logged_in = True

                if not logged_in:
                    return False, "", ""

                # 3) Fetch real screen_name if uid is known
                if uid:
                    try:
                        prof = await client.get(
                            "https://weibo.com/ajax/profile/info",
                            params={"uid": uid},
                        )
                        if prof.status_code == 200:
                            user = (prof.json().get("data") or {}).get("user") or {}
                            name = str(user.get("screen_name") or "")
                    except Exception:
                        pass

                return True, uid, name or (f"UID:{uid}" if uid else "已登录用户")
        except (SessionExpiredError, RiskControlError):
            raise
        except Exception as exc:
            logger.warning("verify_session error: %s", exc)
            return False, "", ""

    async def search_posts(
        self, keyword: str, page: int = 1, max_age_hours: int = 48
    ) -> list[WeiboPost]:
        """Search latest Weibo posts via s.weibo.com web search."""
        now = now_shanghai()
        start = now - timedelta(hours=max_age_hours)
        timescope = f"custom:{start.strftime('%Y-%m-%d-%H')}:{now.strftime('%Y-%m-%d-%H')}"
        url = (
            f"https://s.weibo.com/weibo?q={quote(keyword)}"
            f"&xsort=time&suball=1&timescope={quote(timescope)}&Refer=g&page={page}"
        )

        async with self._client() as client:
            resp = await client.get(
                url,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://s.weibo.com/",
                },
            )
            self._inspect_response(resp)
            html = resp.text

        if "抱歉，未找到" in html:
            return []

        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select("div.card-wrap[mid]")
        posts: list[WeiboPost] = []

        for card in cards:
            mid = (card.get("mid") or "").strip()
            if not mid:
                continue

            # Prefer expanded full text if present
            txt_el = card.select_one('p.txt[node-type="feed_list_content_full"]') or card.select_one(
                'p.txt[node-type="feed_list_content"]'
            )
            if not txt_el:
                continue

            text = txt_el.get_text(" ", strip=True)
            urls: list[str] = []
            has_lottery_card = False

            for a in card.select("a[href]"):
                href = a.get("href") or ""
                link_text = a.get_text(strip=True)
                if href:
                    if href.startswith("//"):
                        href = "https:" + href
                    urls.append(href)
                if (
                    "抽奖详情" in link_text
                    or "lottery.media.weibo.com" in href
                    or "event.weibo.com" in href
                ):
                    has_lottery_card = True

            author_el = card.select_one("a.name")
            author_name = author_el.get_text(strip=True) if author_el else ""
            author_uid = ""
            if author_el and author_el.get("href"):
                m = re.search(r"weibo\.com/(?:u/)?(\d+)", str(author_el.get("href")))
                if m:
                    author_uid = m.group(1)

            time_el = card.select_one("div.from a")
            raw_time = time_el.get_text(strip=True) if time_el else ""
            post_url = ""
            mblogid = ""
            if time_el and time_el.get("href"):
                href = str(time_el.get("href"))
                if href.startswith("//"):
                    href = "https:" + href
                post_url = href.split("?")[0]
                m_id = re.search(r"/(\d+)/([A-Za-z0-9]+)", post_url)
                if m_id:
                    if not author_uid:
                        author_uid = m_id.group(1)
                    mblogid = m_id.group(2)

            posts.append(
                WeiboPost(
                    mid=mid,
                    mblogid=mblogid,
                    author_uid=author_uid,
                    author_name=author_name,
                    text=text,
                    created_at=parse_weibo_time(raw_time, now=now),
                    post_url=post_url or f"https://weibo.com/{author_uid}/{mblogid or mid}",
                    urls=urls,
                    has_lottery_card=has_lottery_card,
                )
            )

        return posts

    async def fetch_post_detail(self, mid_or_mblogid: str) -> WeiboPost | None:
        """Fetch full untruncated Weibo post detail via weibo.com ajax API."""
        async with self._client() as client:
            resp = await client.get(
                "https://weibo.com/ajax/statuses/show",
                params={"id": mid_or_mblogid, "locale": "zh-CN"},
            )
            self._inspect_response(resp)
            data = resp.json()
            self._inspect_response(resp, data)
            if not data or data.get("ok") == 0:
                return None

            user = data.get("user") or {}
            mid = str(data.get("mid") or data.get("id") or mid_or_mblogid)
            mblogid = str(data.get("mblogid") or "")
            author_uid = str(user.get("id") or "")
            author_name = str(user.get("screen_name") or "")
            text = str(data.get("text_raw") or data.get("text") or "")

            if data.get("isLongText") and mid:
                try:
                    long_resp = await client.get(
                        "https://weibo.com/ajax/statuses/longtext",
                        params={"id": mid},
                    )
                    self._inspect_response(long_resp)
                    long_payload = long_resp.json()
                    self._inspect_response(long_resp, long_payload)
                    if isinstance(long_payload, dict) and long_payload.get("ok") != 0:
                        long_data = long_payload.get("data") or {}
                        long_text = str(long_data.get("longTextContent") or "").strip()
                        if long_text:
                            text = long_text
                except (SessionExpiredError, RiskControlError):
                    raise
                except Exception as exc:
                    logger.warning("fetch longtext failed for mid=%s: %s", mid, exc)

        urls: list[str] = []
        extra_topics: list[str] = []
        has_lottery_card = False
        for u in data.get("url_struct") or []:
            short_url = str(u.get("short_url") or "").strip()
            ori = str(u.get("ori_url") or u.get("long_url") or short_url or "")
            title = str(u.get("url_title") or "")
            if ori:
                urls.append(ori)
            if short_url and TOPIC_REGEX.fullmatch(short_url):
                extra_topics.append(short_url)
            if (
                "抽奖详情" in title
                or "lottery.media.weibo.com" in ori
                or "event.weibo.com" in ori
            ):
                has_lottery_card = True

        page_info = data.get("page_info") or {}
        page_url = str(page_info.get("page_url") or "")
        if page_url:
            urls.append(page_url)
            if "lottery" in page_url:
                has_lottery_card = True

        return WeiboPost(
            mid=mid,
            mblogid=mblogid,
            author_uid=author_uid,
            author_name=author_name,
            text=text,
            created_at=parse_weibo_time(data.get("created_at")),
            post_url=f"https://weibo.com/{author_uid}/{mblogid or mid}",
            urls=urls,
            extra_topics=extra_topics,
            has_lottery_card=has_lottery_card,
            already_following=bool(user.get("following")),
            reposts_count=_safe_nonnegative_int(data.get("reposts_count")),
            comments_count=_safe_nonnegative_int(data.get("comments_count")),
            attitudes_count=_safe_nonnegative_int(data.get("attitudes_count")),
        )

    async def get_uid_by_screen_name(self, screen_name: str) -> str | None:
        """Resolve a Weibo screen_name to its numeric UID via profile info API."""
        clean = (screen_name or "").strip().lstrip("@").strip()
        if not clean:
            return None

        async with self._client() as client:
            resp = await client.get(
                "https://weibo.com/ajax/profile/info",
                params={"screen_name": clean},
            )
            self._inspect_response(resp)
            if resp.status_code >= 400:
                return None
            try:
                data = resp.json()
            except Exception:
                return None
            self._inspect_response(resp, data)
            if not isinstance(data, dict) or data.get("ok") != 1:
                return None
            user = (data.get("data") or {}).get("user") or {}
            uid = user.get("idstr") or user.get("id") or ""
            return str(uid) if uid else None

    async def fetch_lottery_draw_time(self, url: str) -> datetime | None:
        """Fetch a lottery detail page (HTML or JSON) and parse its draw/deadline time."""
        target_url = (url or "").strip()
        if target_url.startswith("//"):
            target_url = "https:" + target_url
        if not target_url.startswith(("http://", "https://")):
            return None

        async with self._client() as client:
            resp = await client.get(
                target_url,
                headers={
                    "Accept": "text/html,application/json,text/plain,*/*",
                    "Referer": "https://weibo.com/",
                },
            )
            self._inspect_response(resp)
            if resp.status_code >= 400:
                return None
            return parse_draw_time_from_lottery_page(resp.text)

    async def post_original(self, content: str) -> str:
        """Publish an original Weibo post and return its mid (or empty string if unavailable)."""
        async with self._client() as client:
            resp = await client.post(
                "https://weibo.com/ajax/statuses/update",
                data={
                    "content": content,
                    "visible": "0",
                    "pic_id": "",
                    "share_id": "",
                },
            )
            self._inspect_response(resp)
            data = resp.json()
            self._inspect_response(resp, data)
            if data.get("ok") != 1:
                raise RuntimeError(f"发微博失败: {data.get('msg') or data}")
            payload_data = data.get("data") or {}
            if isinstance(payload_data, dict):
                mid = payload_data.get("idstr") or payload_data.get("id") or ""
                return str(mid) if mid else ""
            return ""

    async def repost_post(self, mid: str, comment: str) -> None:
        """Repost a Weibo post."""
        async with self._client() as client:
            resp = await client.post(
                "https://weibo.com/ajax/statuses/normal_repost",
                data={
                    "id": mid,
                    "comment": comment,
                    "pic_id": "",
                    "is_repost": "0",
                    "comment_ori": "0",
                    "is_comment": "0",
                    "visible": "0",
                    "share_id": "",
                },
            )
            data = resp.json()
            self._inspect_response(resp, data)
            if data.get("ok") != 1:
                raise RuntimeError(f"转发失败: {data.get('msg') or data}")

    async def comment_post(self, mid: str, comment: str) -> None:
        """Comment on a Weibo post."""
        async with self._client() as client:
            resp = await client.post(
                "https://weibo.com/ajax/comments/create",
                data={
                    "id": mid,
                    "comment": comment,
                    "pic_id": "",
                    "is_repost": "0",
                    "comment_ori": "0",
                    "is_comment_base": "1",
                },
            )
            data = resp.json()
            self._inspect_response(resp, data)
            if data.get("ok") != 1:
                raise RuntimeError(f"评论失败: {data.get('msg') or data}")

    async def like_post(self, mid: str) -> None:
        """Like a Weibo post via desktop ajax endpoint."""
        async with self._client() as client:
            resp = await client.post(
                "https://weibo.com/ajax/statuses/setLike",
                json={"id": str(mid)},
            )
            data = resp.json()
            self._inspect_response(resp, data)
            if "ok" in data and data.get("ok") != 1:
                msg = str(data.get("msg") or "")
                if "已赞" not in msg:
                    raise RuntimeError(f"点赞失败: {msg or data}")

    async def follow_user(self, uid: str) -> None:
        """Follow a Weibo user by UID."""
        async with self._client() as client:
            resp = await client.post(
                "https://weibo.com/ajax/friendships/create",
                json={"friend_uid": str(uid), "lpageName": "profile"},
            )
            data = resp.json()
            self._inspect_response(resp, data)
            # Some responses return user object directly without 'ok'
            if "ok" in data and data.get("ok") != 1:
                msg = str(data.get("msg") or "")
                if "已关注" not in msg:
                    raise RuntimeError(f"关注失败: {msg or data}")

    async def unfollow_user(self, uid: str) -> None:
        """Unfollow a Weibo user by UID (note Weibo's 'destory' spelling)."""
        async with self._client() as client:
            resp = await client.post(
                "https://weibo.com/ajax/friendships/destory",
                json={"uid": str(uid)},
            )
            data = resp.json()
            self._inspect_response(resp, data)
            if "ok" in data and data.get("ok") != 1:
                msg = str(data.get("msg") or "")
                if "未关注" not in msg:
                    raise RuntimeError(f"取关失败: {msg or data}")

    async def fetch_notifications_and_dms(self) -> list[dict[str, str]]:
        """Fetch recent mentions, received comments, and DM previews for win monitoring."""
        items: list[dict[str, str]] = []
        async with self._client() as client:
            # 1) @Mentions
            try:
                resp = await client.get(
                    "https://weibo.com/ajax/statuses/mentions",
                    params={"page": 1, "count": 20},
                )
                data = resp.json()
                self._inspect_response(resp, data)
                for s in (data.get("data") or {}).get("statuses") or []:
                    user = s.get("user") or {}
                    mid = str(s.get("mid") or s.get("id") or "")
                    items.append(
                        {
                            "alert_key": f"mention:{mid}",
                            "source": "@我的微博",
                            "sender": str(user.get("screen_name") or "未知用户"),
                            "content": str(s.get("text_raw") or s.get("text") or ""),
                            "url": f"https://weibo.com/{user.get('id', '')}/{s.get('mblogid', mid)}",
                        }
                    )
            except (SessionExpiredError, RiskControlError):
                raise
            except Exception as exc:
                logger.debug("fetch mentions failed: %s", exc)

            # 2) Received comments
            try:
                resp = await client.get(
                    "https://weibo.com/ajax/statuses/receiveComments",
                    params={"page": 1, "count": 20},
                )
                data = resp.json()
                self._inspect_response(resp, data)
                for c in (data.get("data") or {}).get("comments") or []:
                    user = c.get("user") or {}
                    cid = str(c.get("id") or "")
                    items.append(
                        {
                            "alert_key": f"comment:{cid}",
                            "source": "收到的评论",
                            "sender": str(user.get("screen_name") or "未知用户"),
                            "content": str(c.get("text_raw") or c.get("text") or ""),
                            "url": "https://weibo.com/at/comment",
                        }
                    )
            except (SessionExpiredError, RiskControlError):
                raise
            except Exception as exc:
                logger.debug("fetch receiveComments failed: %s", exc)

            # 3) Direct Message contacts preview
            try:
                resp = await client.get(
                    "https://api.weibo.com/webim/2/direct_messages/contacts.json",
                    params={"source": "209678993", "count": 20},
                    headers={"Referer": "https://api.weibo.com/chat"},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    for contact in data.get("contacts") or []:
                        user = contact.get("user") or {}
                        msg = contact.get("message") or {}
                        msg_id = str(msg.get("id") or contact.get("timestamp") or "")
                        content = str(msg.get("content") or "")
                        if msg_id and content:
                            items.append(
                                {
                                    "alert_key": f"dm:{msg_id}",
                                    "source": "微博私信",
                                    "sender": str(user.get("screen_name") or "私信通知"),
                                    "content": content,
                                    "url": "https://api.weibo.com/chat",
                                }
                            )
            except Exception as exc:
                logger.debug("fetch webim contacts failed: %s", exc)

        return items
