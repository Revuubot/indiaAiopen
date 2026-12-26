from __future__ import annotations

import datetime as dt
import hmac
from typing import Optional

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

_bearer = HTTPBearer(auto_error=False)


def verify_admin_credentials(username: str, password: str, expected_user: str, expected_pass: str) -> bool:
    u_ok = hmac.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))
    p_ok = hmac.compare_digest(password.encode("utf-8"), expected_pass.encode("utf-8"))
    return u_ok and p_ok


def create_access_token(username: str, secret_key: str, expires_hours: int = 24) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "sub": username,
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(hours=expires_hours)).timestamp()),
    }
    return jwt.encode(payload, secret_key, algorithm="HS256")


def decode_access_token(token: str, secret_key: str) -> Optional[str]:
    try:
        data = jwt.decode(token, secret_key, algorithms=["HS256"])
        sub = data.get("sub")
        return str(sub) if sub else None
    except jwt.PyJWTError:
        return None


async def require_ops_user(
    request: Request,
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> str:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    secret = request.app.state.settings.app_secret_key
    user = decode_access_token(creds.credentials, secret)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    return user
