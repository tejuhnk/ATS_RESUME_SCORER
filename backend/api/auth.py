import hashlib
import logging
import threading
import time

import httpx
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.core.config import SUPABASE_ANON_KEY, SUPABASE_JWT_SECRET, SUPABASE_URL

logger = logging.getLogger('ats_resume_scorer')

_bearer_scheme = HTTPBearer(auto_error=False)

_ASYMMETRIC_ALGS = ['ES256', 'RS256']

# Short-lived cache of tokens Supabase Auth has rejected, keyed by a SHA-256
# digest of the token (raw tokens are never stored or logged). Only negative
# results are cached, so a legitimate token is introspected on every request.
_REVOKED_CACHE_TTL_SECONDS = 300
_revoked_cache: dict[str, float] = {}
_revoked_cache_lock = threading.Lock()


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _remember_revocation(digest: str) -> None:
    with _revoked_cache_lock:
        _revoked_cache[digest] = time.time()


def _is_known_revoked(digest: str) -> bool:
    with _revoked_cache_lock:
        seen_at = _revoked_cache.get(digest)
    return seen_at is not None and (time.time() - seen_at) < _REVOKED_CACHE_TTL_SECONDS


def _introspect_token(token: str) -> dict:
    """Ask Supabase Auth whether the bearer token still identifies a live session.

    Local JWT validation proves cryptographic validity, not revocation status;
    this call closes that gap. Failures fail closed — a token is never accepted
    when revocation could not be verified.
    """
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        logger.error('Auth introspection is not configured (SUPABASE_URL / SUPABASE_ANON_KEY)')
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Cannot verify session — auth service is not configured',
        )

    digest = _token_digest(token)
    if _is_known_revoked(digest):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Session revoked or no longer valid',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    url = f"{SUPABASE_URL.rstrip('/')}/auth/v1/user"
    try:
        response = httpx.get(
            url,
            headers={'apikey': SUPABASE_ANON_KEY, 'Authorization': f'Bearer {token}'},
            timeout=10.0,
        )
    except Exception as exc:
        logger.warning(f'Supabase Auth unreachable during token verification: {type(exc).__name__}')
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Cannot verify session — auth service unavailable',
        )

    if response.status_code == 200:
        try:
            return response.json()
        except ValueError:
            logger.warning('Supabase Auth returned a malformed user payload')
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail='Cannot verify session — auth service returned invalid data',
            )

    if response.status_code in (401, 403):
        _remember_revocation(digest)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Session revoked or no longer valid',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    logger.warning(f'Supabase Auth token verification returned HTTP {response.status_code}')
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail='Cannot verify session — auth service unavailable',
    )

_jwks_client: jwt.PyJWKClient | None = None


def _get_jwks_client() -> jwt.PyJWKClient | None:
    global _jwks_client
    if _jwks_client is not None:
        return _jwks_client
    if not SUPABASE_URL:
        return None
    jwks_url = f"{SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
    _jwks_client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)
    return _jwks_client


def _verify_token(token: str) -> dict:
    header = jwt.get_unverified_header(token)
    alg = header.get('alg')

    if alg in _ASYMMETRIC_ALGS:
        jwks_client = _get_jwks_client()
        if jwks_client is None:
            raise jwt.InvalidTokenError(
                'SUPABASE_URL not configured — cannot fetch JWKS to verify token'
            )
        signing_key = jwks_client.get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            signing_key,
            algorithms=_ASYMMETRIC_ALGS,
            audience='authenticated',
        )

    if alg == 'HS256':
        if not SUPABASE_JWT_SECRET:
            raise jwt.InvalidTokenError(
                'HS256 token received but SUPABASE_JWT_SECRET is not configured'
            )
        return jwt.decode(
            token,
            SUPABASE_JWT_SECRET,
            algorithms=['HS256'],
            audience='authenticated',
        )

    raise jwt.InvalidTokenError(f'Unsupported JWT algorithm: {alg}')


def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> str:
    if creds is None or not creds.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Missing Authorization: Bearer <token> header',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    if not SUPABASE_URL and not SUPABASE_JWT_SECRET:
        logger.error('Neither SUPABASE_URL (for JWKS) nor SUPABASE_JWT_SECRET configured — cannot verify tokens')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Auth not configured on the server',
        )

    try:
        payload = _verify_token(creds.credentials)
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Token expired — sign in again',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f'Invalid token: {exc}',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    except Exception as exc:
        # PyJWKClient can raise network errors fetching JWKS; surface them as 401
        # so a misconfigured backend doesn't look like a 500 to the user.
        logger.warning(f'JWT verification failed: {exc}')
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f'Token verification failed: {exc}',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    user_id = payload.get('sub')
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Token missing subject claim',
        )

    # Signature/audience/expiry are proven; now confirm the session is still
    # accepted by Supabase Auth so revoked (logged-out) tokens get a 401 too.
    auth_user = _introspect_token(creds.credentials)
    introspected_id = auth_user.get('id')
    if introspected_id and introspected_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Token subject does not match the authenticated user',
        )

    return user_id
