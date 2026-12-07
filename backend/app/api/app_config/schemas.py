from pydantic import BaseModel


class AppConfigOut(BaseModel):
    test_mode: bool
