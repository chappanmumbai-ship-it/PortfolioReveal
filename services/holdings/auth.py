from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Header, HTTPException

from services.holdings.db import connect

hasher = PasswordHasher()


def secret() -> str:
    value = os.environ.get("SESSION_SECRET")
    if not value:
        raise RuntimeError("SESSION_SECRET is not set")
    return value


def hash_password(password: str) -> str:
    return hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False


def issue_token(user_id: str, organisation_id: str) -> str:
    payload = {
        "sub": user_id,
        "org": organisation_id,
        "exp": datetime.now(timezone.utc) + timedelta(days=7),
    }
    return jwt.encode(payload, secret(), algorithm="HS256")


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "Sign in again."}) from exc


def current_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "Sign in first."})
    claims = decode_token(authorization.removeprefix("Bearer ").strip())
    return {"user_id": claims["sub"], "organisation_id": claims["org"]}


def register(email: str, password: str, organisation_name: str) -> dict:
    email = email.strip().lower()
    if "@" not in email or len(password) < 8:
        raise HTTPException(status_code=400, detail={"code": "invalid", "message": "Use an email and a password of at least 8 characters."})
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    with connect() as conn:
        existing = conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail={"code": "email_taken", "message": "That email is already registered."})
        conn.execute("INSERT INTO organisations (id, name) VALUES (%s, %s)", (org_id, organisation_name.strip() or "Personal"))
        conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES (%s, %s, %s)",
            (user_id, email, hash_password(password)),
        )
        conn.execute(
            "INSERT INTO memberships (organisation_id, user_id, role) VALUES (%s, %s, 'owner')",
            (org_id, user_id),
        )
        conn.commit()
    return {"token": issue_token(str(user_id), str(org_id)), "organisation_id": str(org_id)}


def login(email: str, password: str) -> dict:
    email = email.strip().lower()
    with connect() as conn:
        user = conn.execute("SELECT id, password_hash FROM users WHERE email = %s", (email,)).fetchone()
        if not user or not verify_password(user["password_hash"], password):
            raise HTTPException(status_code=401, detail={"code": "unauthorized", "message": "Email or password is wrong."})
        membership = conn.execute(
            "SELECT organisation_id FROM memberships WHERE user_id = %s ORDER BY role LIMIT 1",
            (user["id"],),
        ).fetchone()
    return {"token": issue_token(str(user["id"]), str(membership["organisation_id"]))}
