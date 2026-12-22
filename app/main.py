from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.auth_browser import QRLoginManager
from app.config import ADMIN_PASSWORD, BotSettings, now_shanghai
from app.database import Database
from app.notifier import PushDeerNotifier
from app.scheduler import BotScheduler, plan_ai_posts_for_date
from app.weibo_client import RiskControlError, SessionExpiredError, WeiboWebClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

STATIC_DIR = Path(__file__).parent / "static"

db = Database()
weibo_client = WeiboWebClient()
notifier = PushDeerNotifier()
qr_manager = QRLoginManager(db=db)
bot_scheduler = BotScheduler(db=db, client=weibo_client, notifier=notifier)


def _session_token() -> str:
    return hmac.new(
        ADMIN_PASSWORD.encode("utf-8"),
        b"weibo-lottery-bot-admin",
        hashlib.sha256,
    ).hexdigest()


def require_auth(request: Request) -> None:
    cookie_tok = request.cookies.get("wlb_token", "")
    header_tok = request.headers.get("X-Admin-Token", "")
    expected = _session_token()
    if hmac.compare_digest(cookie_tok, expected) or hmac.compare_digest(header_tok, expected):
        return
    raise HTTPException(status_code=401, detail="未登录管理后台")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bot_scheduler.start()
    yield
    await qr_manager.cancel()
    bot_scheduler.shutdown()


app = FastAPI(title="Weibo Lottery Bot", lifespan=lifespan)


class LoginRequest(BaseModel):
    password: str


class CookieImportRequest(BaseModel):
    cookie: str


class PushDeerTestRequest(BaseModel):
    pushdeer_key: str | None = None
    pushdeer_endpoint: str | None = None


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/login")
async def admin_login(body: LoginRequest, response: Response) -> dict[str, Any]:
    if not hmac.compare_digest(body.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="管理密码错误")
    token = _session_token()
    response.set_cookie(
        key="wlb_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=7 * 24 * 3600,
    )
    return {"ok": True, "token": token}


@app.post("/api/logout")
async def admin_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie("wlb_token")
    return {"ok": True}


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def get_status() -> dict[str, Any]:
    settings = db.load_settings()
    runtime = db.get_runtime_state()
    today_plan = plan_ai_posts_for_date(now_shanghai().date(), settings)
    return {
        "runtime": runtime,
        "enabled": settings.enabled,
        "dry_run": settings.dry_run,
        "has_cookies": weibo_client.has_cookies(),
        "is_running_lottery": bot_scheduler.is_lottery_running,
        "today_participated": db.count_today_participated(),
        "daily_limit": settings.daily_limit,
        "active_auto_follows": db.count_active_auto_follows(),
        "ai_post_today": db.count_today_original_posts(),
        "ai_post_plan": [dt.strftime("%H:%M") for dt in today_plan],
        "qr": qr_manager.get_state(),
    }


@app.post("/api/auth/qr/start", dependencies=[Depends(require_auth)])
async def start_qr() -> dict[str, Any]:
    return await qr_manager.start_login()


@app.get("/api/auth/qr/status", dependencies=[Depends(require_auth)])
async def qr_status() -> dict[str, Any]:
    return qr_manager.get_state()


@app.post("/api/auth/qr/cancel", dependencies=[Depends(require_auth)])
async def cancel_qr() -> dict[str, Any]:
    await qr_manager.cancel()
    return qr_manager.get_state()


@app.post("/api/auth/cookie", dependencies=[Depends(require_auth)])
async def import_cookie(body: CookieImportRequest) -> dict[str, Any]:
    ok, msg = qr_manager.import_cookie_string(body.cookie)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


@app.post("/api/auth/verify", dependencies=[Depends(require_auth)])
async def verify_weibo_session() -> dict[str, Any]:
    try:
        ok, uid, name = await weibo_client.verify_session()
        db.update_runtime_state(
            logged_in=ok,
            account_uid=uid,
            account_name=name,
        )
        if ok:
            db.add_log("INFO", "auth", f"会话校验有效：@{name} ({uid})")
        return {"ok": ok, "uid": uid, "name": name}
    except (SessionExpiredError, RiskControlError) as exc:
        db.update_runtime_state(logged_in=False)
        return {"ok": False, "message": str(exc)}


@app.get("/api/settings", dependencies=[Depends(require_auth)])
async def get_settings() -> dict[str, Any]:
    return db.load_settings().to_dict()


@app.put("/api/settings", dependencies=[Depends(require_auth)])
async def update_settings(new_settings: BotSettings) -> dict[str, Any]:
    db.save_settings(new_settings)
    bot_scheduler.reschedule()
    db.add_log("INFO", "config", "已更新运行配置并重载调度周期")
    return {"ok": True, "settings": new_settings.to_dict()}


@app.post("/api/control/resume", dependencies=[Depends(require_auth)])
async def resume_bot() -> dict[str, Any]:
    db.update_runtime_state(paused=False, pause_reason="")
    db.add_log("INFO", "control", "已手动解除暂停状态，恢复调度")
    return {"ok": True}


@app.post("/api/control/run-now", dependencies=[Depends(require_auth)])
async def trigger_lottery_now() -> dict[str, Any]:
    if bot_scheduler.is_lottery_running:
        return {"ok": False, "message": "当前已有扫描任务在运行"}
    asyncio.create_task(bot_scheduler.run_lottery_cycle(force=True))
    return {"ok": True, "message": "已触发一轮抽奖扫描任务，请在日志中查看进度"}


@app.post("/api/control/check-wins", dependencies=[Depends(require_auth)])
async def trigger_win_check() -> dict[str, Any]:
    res = await bot_scheduler.run_win_check(force=True)
    return {"ok": res.get("status") == "ok", **res}


@app.post("/api/control/unfollow-now", dependencies=[Depends(require_auth)])
async def trigger_unfollow() -> dict[str, Any]:
    res = await bot_scheduler.run_unfollow_cleanup(force=True)
    return {"ok": res.get("status") == "ok", **res}


@app.post("/api/control/ai-post-now", dependencies=[Depends(require_auth)])
async def trigger_ai_post_now() -> dict[str, Any]:
    res = await bot_scheduler.run_ai_post_cycle(force=True)
    return {"ok": res.get("status") in ("ok", "dry_run"), **res}


@app.post("/api/notify/test", dependencies=[Depends(require_auth)])
async def test_pushdeer(body: PushDeerTestRequest) -> dict[str, Any]:
    settings = db.load_settings()
    if body.pushdeer_key is not None:
        settings.pushdeer_key = body.pushdeer_key
    if body.pushdeer_endpoint is not None:
        settings.pushdeer_endpoint = body.pushdeer_endpoint

    ok, msg = await notifier.send(
        settings,
        "【微博抽奖助手】PushDeer 测试通知",
        "恭喜！你的 **PushDeer** 推送配置已连通，后续中奖提醒、Cookie 失效和风控告警都将推送到这里。",
    )
    return {"ok": ok, "message": msg}


@app.get("/api/participated", dependencies=[Depends(require_auth)])
async def list_participated(limit: int = 80, status: str | None = None) -> dict[str, Any]:
    return {"items": db.list_participated(limit=limit, status=status)}


@app.get("/api/follows", dependencies=[Depends(require_auth)])
async def list_follows(limit: int = 80) -> dict[str, Any]:
    return {"items": db.list_auto_follows(limit=limit)}


@app.get("/api/wins", dependencies=[Depends(require_auth)])
async def list_wins(limit: int = 50) -> dict[str, Any]:
    return {"items": db.list_win_alerts(limit=limit)}


@app.get("/api/logs", dependencies=[Depends(require_auth)])
async def list_logs(limit: int = 120) -> dict[str, Any]:
    return {"items": db.list_logs(limit=limit)}
