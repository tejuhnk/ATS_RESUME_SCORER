from typing import Any, Dict, List

import requests
import streamlit as st

from frontend.services import supabase_client


DEFAULT_BACKEND_URL = "http://localhost:8000"


def _backend_url() -> str:
    try:
        return st.secrets["backend"]["url"]
    except (KeyError, FileNotFoundError):
        return DEFAULT_BACKEND_URL


def _auth_headers(access_token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def _clear_auth_state() -> None:
    """Drop the unusable session so the user is sent back to sign-in."""
    for k in ("access_token", "refresh_token", "user_id", "user_email"):
        st.session_state[k] = None
    st.session_state.auth_error = "Session expired — please sign in again."
    sid = None
    try:
        sid = st.query_params.get("sid")
        if sid:
            st.query_params.pop("sid", None)
    except Exception:
        pass
    supabase_client.forget_session(sid)


def _apply_session(session: Dict[str, Any]) -> None:
    st.session_state.access_token  = session.get("access_token")
    st.session_state.refresh_token = session.get("refresh_token")
    st.session_state.user_id       = session.get("user_id")
    st.session_state.user_email    = session.get("email")


def _current_sid() -> str | None:
    try:
        return st.query_params.get("sid")
    except Exception:
        return None


def _authed_request(method: str, path: str, access_token: str, **kwargs) -> requests.Response:
    """Call the backend with bearer auth, refreshing the token once on a 401.

    The retry is strictly single-shot, so a permanently bad session cannot loop.
    Before refreshing we re-read st.session_state: if a concurrent request in
    the same Streamlit session already rotated the token, we simply retry with
    the newer token instead of rotating the same refresh token twice.
    """
    url = f"{_backend_url()}{path}"
    kwargs.setdefault("timeout", 30)
    response = requests.request(method, url, headers=_auth_headers(access_token), **kwargs)

    if response.status_code != 401:
        return response

    latest_token = st.session_state.get("access_token")
    if latest_token and latest_token != access_token:
        kwargs.pop("headers", None)
        return requests.request(method, url, headers=_auth_headers(latest_token), **kwargs)

    refreshed = supabase_client.refresh_session_tokens(
        access_token,
        st.session_state.get("refresh_token"),
        sid=_current_sid(),
    )
    if "error" in refreshed or not refreshed.get("access_token"):
        _clear_auth_state()
        response.raise_for_status()
        return response

    _apply_session(refreshed)
    kwargs.pop("headers", None)
    return requests.request(
        method, url, headers=_auth_headers(refreshed["access_token"]), **kwargs
    )


def health_check() -> Dict[str, Any]:
    response = requests.get(f"{_backend_url()}/api/v1/health", timeout=10)
    response.raise_for_status()
    return response.json()


def analyze_resume(
    resume_file,
    access_token: str,
    job_description: str = "",
) -> Dict[str, Any]:
    files = {
        "resume": (resume_file.name, resume_file.getvalue(), resume_file.type),
    }
    data = {"job_description": job_description}
    response = _authed_request(
        "POST", "/api/v1/analyze-resume", access_token,
        files=files, data=data, timeout=180,
    )
    response.raise_for_status()
    return response.json()


def get_history(access_token: str) -> List[Dict[str, Any]]:
    response = _authed_request("GET", "/api/v1/history", access_token, timeout=30)
    response.raise_for_status()
    return response.json()


def delete_history_entry(analysis_id: str, access_token: str) -> None:
    response = _authed_request(
        "DELETE", f"/api/v1/history/{analysis_id}", access_token, timeout=30
    )
    response.raise_for_status()


def generate_pdf(analysis_data: Dict[str, Any], access_token: str) -> bytes:
    response = _authed_request(
        "POST", "/api/v1/generate-pdf", access_token, json=analysis_data, timeout=60
    )
    response.raise_for_status()
    return response.content


def get_history_pdf(analysis_id: str, access_token: str) -> bytes:
    response = _authed_request(
        "GET", f"/api/v1/history/{analysis_id}/pdf", access_token, timeout=60
    )
    response.raise_for_status()
    return response.content
