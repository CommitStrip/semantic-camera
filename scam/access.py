"""access.py —— 分级授权：谁能看统计、谁能看事件、谁能看原始证据。

设计取向：

- **默认不改变现状**：未启用时一律按管理员处理（本机单用户场景），
  这样既有部署不会因为新增权限层而突然打不开；
- 启用后按能力分级：viewer 只看统计，analyst 可看事件与描述，admin 才能
  看原始画面/录像并修改配置；
- **原始证据是最敏感的一层**——"看到统计"和"看到别人的脸"不是一回事，
  所以证据单独作为一个能力，而不是顺着事件权限一起给。
"""

from __future__ import annotations

import hmac
import os

CAPABILITIES = ("stats", "events", "evidence", "config")

ROLE_CAPABILITIES = {
    "viewer": frozenset({"stats"}),
    "analyst": frozenset({"stats", "events"}),
    "admin": frozenset(CAPABILITIES),
}

ENTITY = "scam.access-session/v1"


def build_tokens(access_cfg):
    """把配置里的令牌表展开成 {token: role}；环境变量优先，避免明文落盘。"""
    access_cfg = access_cfg or {}
    tokens = {}
    env_map = access_cfg.get("token_env") or {}
    if isinstance(env_map, dict):
        for role, name in env_map.items():
            if role not in ROLE_CAPABILITIES or not isinstance(name, str):
                continue
            value = os.environ.get(name)
            if value:
                tokens[value] = role
    plain = access_cfg.get("tokens") or {}
    if isinstance(plain, dict):
        for token, role in plain.items():
            if isinstance(token, str) and role in ROLE_CAPABILITIES:
                tokens[token] = role
    return tokens


def resolve(access_cfg, headers):
    """从请求头解析出会话。未启用时返回管理员（兼容本机单用户）。"""
    enabled = bool((access_cfg or {}).get("enabled"))
    session = {"schema": ENTITY, "enabled": enabled, "role": "admin",
               "actor": "local", "reason": "access_disabled"}
    if not enabled:
        return session
    token = _token_from(headers)
    if not token:
        session.update({"role": None, "actor": None, "reason": "missing_token"})
        return session
    for candidate, role in build_tokens(access_cfg).items():
        if hmac.compare_digest(str(candidate), str(token)):
            session.update({"role": role, "actor": "%s:%s" % (role,
                                                              _mask(token)),
                            "reason": "ok"})
            return session
    session.update({"role": None, "actor": None, "reason": "unknown_token"})
    return session


def _token_from(headers):
    if not headers:
        return None
    try:
        bearer = headers.get("Authorization") or ""
    except Exception:  # noqa: BLE001
        bearer = ""
    if bearer.lower().startswith("bearer "):
        return bearer[7:].strip() or None
    try:
        direct = headers.get("X-Api-Token")
    except Exception:  # noqa: BLE001
        direct = None
    return (direct or "").strip() or None


def _mask(token):
    text = str(token)
    return text[:2] + "***" + text[-2:] if len(text) > 6 else "***"


def allowed(session, capability):
    if not (session or {}).get("enabled"):
        return True
    role = (session or {}).get("role")
    return capability in ROLE_CAPABILITIES.get(role, frozenset())


def render_text(session):
    if not (session or {}).get("enabled"):
        return "授权未启用：按本机管理员处理（单用户场景）"
    role = session.get("role")
    if not role:
        return "未通过授权：%s" % (session.get("reason") or "unknown")
    caps = sorted(ROLE_CAPABILITIES.get(role, frozenset()))
    return "角色 %s（%s），可访问：%s" % (role, session.get("actor"),
                                     "、".join(caps))
