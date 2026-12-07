from fastapi import APIRouter

from app.api.app_config.schemas import AppConfigOut
from app.core.config import settings

router = APIRouter(prefix="/app-config", tags=["app-config"])


@router.get("", response_model=AppConfigOut)
def get_app_config() -> AppConfigOut:
    """Public: the login and signup pages need it before there is a session."""
    return AppConfigOut(test_mode=settings.test_mode)
