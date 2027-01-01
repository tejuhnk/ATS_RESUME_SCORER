import os
import logging
import secrets
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional
import httpx
import streamlit as st
from supabase import Client, create_client

logger = logging.getLogger('ats_resume_scorer')


try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / '.env')
except ImportError:
    pass


def _secret(key: str, section: str = 'supabase') -> str:
    """Read from env (.env / host) first, then st.secrets[section][key], then top-level st.secrets[key]."""
    val = os.getenv(key, '').strip()
    if val:
        return val
    try:
        section_data = st.secrets.get(section)
        if section_data is not None and key in section_data:
            return str(section_data[key]).strip()
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        # Missing or unreadable secrets.toml (e.g. StreamlitSecretNotFoundError)
        return ''
    return ''


def _get_supabase_config() -> tuple[str, str]:
    """Resolve current Supabase URL and anon key (avoids stale empty values from early import)."""
    return _secret('SUPABASE_URL'), _secret('SUPABASE_ANON_KEY')


SUPABASE_URL = _secret('SUPABASE_URL')
SUPABASE_ANON_KEY = _secret('SUPABASE_ANON_KEY')


def _missing_config() -> str | None:
    url, key = _get_supabase_config()
    missing = [name for name, val in (('SUPABASE_URL', url), ('SUPABASE_ANON_KEY', key)) if not val]
    if missing:
        return (
            f"Supabase is not configured — missing {', '.join(missing)}. "
            "Set SUPABASE_URL and SUPABASE_ANON_KEY in .env (local) or "
            ".streamlit/secrets.toml / Streamlit Cloud Secrets (top-level or under [supabase])."
        )
    return None


@st.cache_resource
def get_client() -> Client | None:
    """Cached singleton REST/auth client, shared across Streamlit sessions.

    Never used to decide who the current user is: session identity lives in
    st.session_state plus the per-session store below, keyed by an opaque sid,
    so two browser sessions cannot see each other's credentials.
    """
    if _missing_config():
        return None
    url, key = _get_supabase_config()
    return create_client(url, key)


# ── Cross-refresh session store ────────────────────────────────────────────────
# st.session_state dies on browser refresh, so sign-in sessions are mirrored
# here, keyed by an opaque sid carried in the page URL (?sid=...). Values hold
# tokens; they never appear in logs. Bounded so stale entries cannot accumulate.
_SESSION_STORE_MAX = 100
_session_store: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_store_lock = threading.Lock()


def remember_session(session: Dict[str, Any]) -> str:
    """Persist a sign-in result under a fresh opaque sid; returns the sid."""
    sid = secrets.token_urlsafe(32)
    with _store_lock:
        _session_store[sid] = {
            'access_token':  session.get('access_token'),
            'refresh_token': session.get('refresh_token'),
            'user_id':       session.get('user_id'),
            'email':         session.get('email'),
        }
        while len(_session_store) > _SESSION_STORE_MAX:
            _session_store.popitem(last=False)
    return sid


def get_stored_session(sid: Optional[str]) -> Optional[Dict[str, Any]]:
    if not sid:
        return None
    with _store_lock:
        entry = _session_store.get(sid)
        return dict(entry) if entry else None


def update_stored_session(sid: Optional[str], session: Dict[str, Any]) -> None:
    """Refresh tokens/user fields for one sid (used after token refresh)."""
    if not sid:
        return
    with _store_lock:
        if sid in _session_store:
            _session_store[sid].update({
                'access_token':  session.get('access_token'),
                'refresh_token': session.get('refresh_token'),
                'user_id':       session.get('user_id'),
                'email':         session.get('email'),
            })


def forget_session(sid: Optional[str]) -> None:
    if not sid:
        return
    with _store_lock:
        _session_store.pop(sid, None)


# ── Supabase Auth REST helpers (explicit-token, shared-client-safe) ──────────
# All calls pass the caller's own token, so the cached client's internal
# session storage is never consulted and sessions stay isolated per sid.
def _auth_url(path: str) -> str:
    url, _ = _get_supabase_config()
    return f"{url.rstrip('/')}/auth/v1/{path}"


def _auth_headers(token: Optional[str] = None) -> Dict[str, str]:
    _, key = _get_supabase_config()
    headers = {'apikey': key}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    return headers


def _validate_access_token(access_token: str) -> Optional[Dict[str, Any]]:
    """Return the Supabase user payload for a live access token, else None."""
    err = _missing_config()
    if err or not access_token:
        return None
    try:
        resp = httpx.get(_auth_url('user'), headers=_auth_headers(access_token), timeout=15)
        if resp.status_code == 200:
            return resp.json()
        return None
    except Exception as exc:
        logger.warning(f'access token validation call failed: {type(exc).__name__}')
        return None


def _refresh_tokens(access_token: str, refresh_token: str) -> Dict[str, Any]:
    """Exchange a refresh token for a fresh session via Supabase Auth.

    Serialized by _store_lock so concurrent backend callers cannot rotate the
    same refresh token twice. Never logs token values.
    """
    err = _missing_config()
    if err:
        return {'error': err}
    with _store_lock:
        try:
            resp = httpx.post(
                _auth_url('token?grant_type=refresh_token'),
                headers={'apikey': _get_supabase_config()[1], 'Content-Type': 'application/json'},
                json={'refresh_token': refresh_token},
                timeout=15,
            )
            if resp.status_code != 200:
                logger.warning(f'refresh_token exchange rejected with HTTP {resp.status_code}')
                return {'error': 'Session expired — please sign in again.'}
            data = resp.json()
            user = data.get('user') or {}
            return {
                'access_token':  data.get('access_token'),
                'refresh_token': data.get('refresh_token'),
                'user_id':       user.get('id'),
                'email':         user.get('email'),
            }
        except Exception as exc:
            logger.warning(f'refresh_token exchange failed: {type(exc).__name__}')
            return {'error': 'Session expired — please sign in again.'}


def restore_session(sid: Optional[str]) -> Dict[str, Any]:
    """Rebuild session state after a browser refresh, given the sid from the URL.

    Trusts nothing blindly: the access token is verified against Supabase Auth,
    and only a successful verification (or a successful refresh) yields a session.
    """
    entry = get_stored_session(sid)
    if not entry or not entry.get('access_token'):
        forget_session(sid)
        return {'error': 'Session expired — please sign in again.'}

    user = _validate_access_token(entry['access_token'])
    if user is not None:
        return {
            'access_token':  entry['access_token'],
            'refresh_token': entry['refresh_token'],
            'user_id':       user.get('id') or entry.get('user_id'),
            'email':         user.get('email') or entry.get('email'),
        }

    # Access token expired/invalid — try one refresh before giving up.
    refreshed = _refresh_tokens(entry['access_token'], entry.get('refresh_token') or '')
    if 'error' in refreshed or not refreshed.get('access_token'):
        forget_session(sid)
        return {'error': 'Session expired — please sign in again.'}
    update_stored_session(sid, refreshed)
    return refreshed


def refresh_session_tokens(access_token: Optional[str], refresh_token: Optional[str],
                           sid: Optional[str] = None) -> Dict[str, Any]:
    """Public wrapper used by api_client when the backend answers 401."""
    if not refresh_token:
        return {'error': 'Session expired — please sign in again.'}
    result = _refresh_tokens(access_token or '', refresh_token)
    if 'error' in result:
        return result
    update_stored_session(sid, result)
    return result


def revoke_session(access_token: Optional[str]) -> None:
    """Revoke the caller's own Supabase Auth session; failures are non-fatal."""
    err = _missing_config()
    if err or not access_token:
        return
    try:
        httpx.post(_auth_url('logout'), headers=_auth_headers(access_token), timeout=15)
    except Exception as exc:
        logger.warning(f'session revoke failed: {type(exc).__name__}')



def _session_dict(session, user) -> Dict[str, Any]:
    return {
        'access_token':  session.access_token,
        'refresh_token': session.refresh_token,
        'user_id':       user.id,
        'email':         user.email,
    }


def sign_in_with_password(email: str, password: str) -> Dict[str, Any]:
    err = _missing_config()
    if err:
        return {'error': err}
    try:
        resp = get_client().auth.sign_in_with_password(
            {'email': email, 'password': password}
        )
        if not resp.session or not resp.user:
            return {'error': 'Invalid credentials'}
        return _session_dict(resp.session, resp.user)
    except Exception as exc:
        logger.warning(f'sign_in_with_password failed: {exc}')
        return {'error': _humanize(exc)}


def sign_up_with_password(email: str, password: str) -> Dict[str, Any]:
    err = _missing_config()
    if err:
        return {'error': err}
    try:
        resp = get_client().auth.sign_up({'email': email, 'password': password})
        if resp.session and resp.user:
            return _session_dict(resp.session, resp.user)
        if resp.user:
            return {'pending_confirmation': True, 'email': email}
        return {'error': 'Sign-up failed'}
    except Exception as exc:
        logger.warning(f'sign_up failed: {exc}')
        return {'error': _humanize(exc)}


def sign_out(access_token: Optional[str] = None, sid: Optional[str] = None) -> None:
    """Sign the current user out.

    When the caller's own tokens are supplied, only that session is revoked
    (via Supabase Auth REST) and only its store entry dropped, so logging out
    never disturbs another browser session. The legacy no-argument path keeps
    the old shared-client behavior for callers that have no tokens.
    """
    err = _missing_config()
    if err:
        return
    forget_session(sid)
    if access_token:
        revoke_session(access_token)
        return
    try:
        get_client().auth.sign_out()
    except Exception as exc:
        logger.warning(f'sign_out failed: {exc}')


def _humanize(exc: Exception) -> str:
    msg = str(exc)
    # supabase errors arrive as "<status>: {json blob}" — surface the human bit
    if 'invalid_grant' in msg.lower() or 'invalid login' in msg.lower():
        return 'Wrong email or password'
    if 'user already registered' in msg.lower() or 'already been registered' in msg.lower():
        return 'An account with this email already exists — try signing in'
    if 'password should be at least' in msg.lower():
        return 'Password too short (Supabase default is 6 characters)'
    return msg
