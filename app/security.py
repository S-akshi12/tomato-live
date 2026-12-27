import hashlib
import hmac
import os
import time
import uuid

import jwt
from fastapi import Depends, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import config, db
from .errors import APIError

bearer = HTTPBearer(auto_error=False)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def token(user_id: str, role: str) -> str:
    return jwt.encode({"sub": user_id, "role": role, "exp": int(time.time()) + 86400},
                      config.JWT_SECRET, algorithm="HS256")


def decode(raw: str | None) -> dict:
    if not raw:
        raise APIError(401, "UNAUTHENTICATED", "Bearer token required")
    try:
        return jwt.decode(raw, config.JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise APIError(401, "UNAUTHENTICATED", "Invalid or expired token")


def require(*roles: str):
    def dep(cred: HTTPAuthorizationCredentials | None = Depends(bearer)):
        claims = decode(cred.credentials if cred else None)
        if roles and claims["role"] not in roles:
            raise APIError(403, "FORBIDDEN", f"Requires role: {', '.join(roles)}")
        return claims
    return dep


def stream_user(cred: HTTPAuthorizationCredentials | None = Depends(bearer),
                access_token: str | None = Query(None, alias="token")):
    """Header auth, or ?token= for browser EventSource."""
    return decode(cred.credentials if cred else access_token)


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_password(password: str, stored: str) -> bool:
    salt = bytes.fromhex(stored.split(":")[0])
    return hmac.compare_digest(hash_password(password, salt), stored)


async def rate_limit(key: str, limit: int, window_s: int = 60):
    bucket = f"rl:{key}:{int(time.time()) // window_s}"
    async with db.redis.pipeline() as p:
        p.incr(bucket)
        p.expire(bucket, window_s)
        count, _ = await p.execute()
    if count > limit:
        raise APIError(429, "RATE_LIMITED", "Too many requests, retry shortly")
