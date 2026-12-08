from fastapi import Depends, HTTPException, status
from fastapi.security import APIKeyCookie
from sqlmodel import Session

from app.api.auth.service import InvalidOrExpiredTokenError, get_user_from_token
from app.core.config import settings
from app.db.engine import get_session
from app.db.models import User

cookie_scheme = APIKeyCookie(name=settings.auth.auth_cookie_name, auto_error=False)

AUTH_CHALLENGE_HEADERS = {"WWW-Authenticate": "Bearer"}


def get_current_user_from_token(*, session: Session, token: str) -> User:
    try:
        return get_user_from_token(session=session, token=token)
    except InvalidOrExpiredTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalidOrExpiredToken",
            headers=AUTH_CHALLENGE_HEADERS,
        ) from exc


def _resolve_current_user(*, access_token: str | None, session: Session) -> User:
    if access_token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missingAuthenticationToken",
            headers=AUTH_CHALLENGE_HEADERS,
        )

    return get_current_user_from_token(session=session, token=access_token)


def is_access_restricted(user: User) -> bool:
    """Soft-launch gate: an account the allowlist doesn't cover. Admins are
    always exempt, since they must keep managing the app during the gate."""
    return not user.is_admin and not settings.is_login_allowed(user.email)


def get_current_user(
    access_token: str | None = Depends(cookie_scheme),
    session: Session = Depends(get_session),
) -> User:
    """Resolves the session and blocks a gated account from every route that
    depends on this -- except /auth/me, which uses
    get_current_user_any_access so a gated resident can still see why."""
    user = _resolve_current_user(access_token=access_token, session=session)
    if is_access_restricted(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="accessRestricted"
        )
    return user


def get_current_user_any_access(
    access_token: str | None = Depends(cookie_scheme),
    session: Session = Depends(get_session),
) -> User:
    """Like get_current_user but does not block a gated account."""
    return _resolve_current_user(access_token=access_token, session=session)


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="adminPrivilegesRequired",
        )
    return current_user
