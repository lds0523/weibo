from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import BotSettings

logger = logging.getLogger(__name__)


class PushDeerNotifier:
    """Send Markdown notifications via PushDeer API."""

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = timeout

    async def send(
        self,
        settings: BotSettings,
        title: str,
        markdown_body: str = "",
    ) -> tuple[bool, str]:
        pushkey = (settings.pushdeer_key or "").strip()
        if not pushkey:
            return False, "未配置 PushDeer Key，跳过推送"

        endpoint = (
            settings.pushdeer_endpoint or "https://api2.pushdeer.com/message/push"
        ).strip()

        payload: dict[str, Any] = {
            "pushkey": pushkey,
            "text": title,
            "desp": markdown_body,
            "type": "markdown",
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(endpoint, data=payload)
                resp.raise_for_status()
                data = resp.json()
                if data.get("code") == 0:
                    return True, "PushDeer 推送成功"
                err = data.get("error") or str(data)
                logger.warning("PushDeer returned non-zero code: %s", err)
                return False, f"PushDeer 返回异常: {err}"
        except Exception as exc:
            logger.exception("PushDeer send failed")
            return False, f"PushDeer 请求失败: {exc}"
