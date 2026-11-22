"""«Faqat Tepaga!» runlari: start, finish, state va leaderboard.

Barcha yozuv endpointlari `initData`ni talab qiladi (`resolve_user_id`;
mehmon rejimi faqat `ALLOW_GUEST_AUTH=true` bo'lgan lokal muhitda ishlaydi).
Tanga berish `ONLYUP_AWARD_ENABLED` bilan boshqariladi: o'chirilgan holda
runlar qabul qilinadi va rekord yangilanadi, lekin balans o'zgarmaydi.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.auth import TelegramUser, resolve_user_id, telegram_user
from api.security import enforce_rate_limit, user_lock
from core.onlyup import OnlyUpError, get_onlyup_store

router = APIRouter()


class StartRequest(BaseModel):
    mode: str = "classic"
    user_id: int | None = None


class FinishRequest(BaseModel):
    run_id: str
    token: str = ""
    mode: str | None = None
    height: float = 0
    coins: int = 0
    duration: float = 0
    falls: int = 0
    speedrun_200: float | None = None
    user_id: int | None = None


def _http_error(exc: OnlyUpError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/onlyup/run/start")
async def onlyup_start(
    payload: StartRequest | None = None,
    user: TelegramUser | None = Depends(telegram_user),
) -> dict[str, Any]:
    """Yangi run ochadi: `run_id`, HMAC token va server vaqti."""
    resolved_id = resolve_user_id(user, payload.user_id if payload else None)
    enforce_rate_limit("onlyup", resolved_id)
    async with user_lock(resolved_id):
        try:
            return get_onlyup_store().start_run(
                resolved_id, payload.mode if payload else "classic"
            )
        except OnlyUpError as exc:
            raise _http_error(exc) from exc


@router.post("/api/onlyup/run/finish")
async def onlyup_finish(
    payload: FinishRequest,
    user: TelegramUser | None = Depends(telegram_user),
) -> dict[str, Any]:
    """Runni yuboradi: anti-cheat, tanga shifti va rekord yangilanishi."""
    resolved_id = resolve_user_id(user, payload.user_id)
    enforce_rate_limit("onlyup_finish", resolved_id)
    async with user_lock(resolved_id):
        try:
            return get_onlyup_store().finish_run(
                resolved_id,
                payload.run_id,
                payload.token,
                mode=payload.mode,
                height=payload.height,
                coins=payload.coins,
                duration=payload.duration,
                falls=payload.falls,
                speedrun_200=payload.speedrun_200,
            )
        except OnlyUpError as exc:
            raise _http_error(exc) from exc


@router.get("/api/onlyup/state")
async def onlyup_state(
    user_id: int | None = None,
    user: TelegramUser | None = Depends(telegram_user),
) -> dict[str, Any]:
    """Shaxsiy rekord, speedrun, bugungi tanga va balans."""
    resolved_id = resolve_user_id(user, user_id)
    return get_onlyup_store().state(resolved_id)


@router.get("/api/onlyup/leaderboard")
async def onlyup_leaderboard(period: str = "all", limit: int = 10) -> dict[str, Any]:
    """Eng baland rekordlar (`all`) yoki haftaning eng baland runlari (`week`)."""
    try:
        return get_onlyup_store().leaderboard(period, limit)
    except OnlyUpError as exc:
        raise _http_error(exc) from exc
