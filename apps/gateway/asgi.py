"""Gateway process entry point.

    uvicorn --factory apps.gateway.asgi:create_app --host 0.0.0.0 --port 8100

The gateway is the only process holding provider credentials and the
governance database identity (architecture §4.1). DB_USER/DB_PASSWORD are the
`app` role; GOVERNANCE_DB_PASSWORD is the `governance` role.
"""

from fastapi import FastAPI
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from apps.gateway.main import create_app_from_env
from core.foundation.config import DatabaseSettings
from core.foundation.database import create_database_engine


class GovernanceDatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None, extra="ignore", frozen=True, hide_input_in_errors=True
    )

    governance_db_user: str = Field(default="governance", min_length=1)
    governance_db_password: SecretStr = Field(min_length=1)


def create_app() -> FastAPI:
    app_settings = DatabaseSettings()
    governance = GovernanceDatabaseSettings()
    app_engine = create_database_engine(app_settings)
    governance_engine = create_database_engine(
        app_settings.model_copy(
            update={
                "db_user": governance.governance_db_user,
                "db_password": governance.governance_db_password,
            }
        )
    )
    return create_app_from_env(app_engine, governance_engine)
