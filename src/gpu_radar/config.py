"""Process configuration. No file reads or credential discovery on import."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr

CODE_DIR = Path(__file__).resolve().parents[2]
_CREDENTIAL_NAMES = (
    "COMPSHARE_PUBLIC_KEY",
    "COMPSHARE_PRIVATE_KEY",
    "ALIYUN_ACCESS_KEY_ID",
    "ALIYUN_ACCESS_KEY_SECRET",
    "TENCENT_SECRET_ID",
    "TENCENT_SECRET_KEY",
    "WECHAT_APP_ID",
    "WECHAT_APP_SECRET",
    "WECHAT_OPENID",
    "WECHAT_TEMPLATE_ID",
    "PUSHPLUS_TOKEN",
    "QQ_EMAIL_PASSWORD",
)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    mode: Literal["watch", "simulate", "auto_snipe"] = "watch"
    data_dir: Path = CODE_DIR / "data"
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: Literal[8765] = 8765
    credentials: dict[str, SecretStr] = Field(default_factory=dict, repr=False, exclude=True)

    @classmethod
    def from_env(
        cls, *, code_dir: Path = CODE_DIR, environ: Mapping[str, str] | None = None
    ) -> Self:
        """Process overrides one local file. Never merge two credential sets."""
        local = code_dir / ".env"
        source = local if local.exists() else code_dir.parent / ".env"
        env: dict[str, str] = {}
        if source.is_file():
            values = dotenv_values(source, encoding="utf-8-sig", interpolate=False)
            env.update({k: v for k, v in values.items() if v is not None})
        env.update(os.environ if environ is None else environ)
        data_dir = code_dir / env.get("GPU_RADAR_DATA_DIR", "data")
        return cls.model_validate(
            {
                "mode": env.get("GPU_RADAR_MODE", "watch"),
                "data_dir": data_dir,
                "credentials": {
                    key: SecretStr(env[key]) for key in _CREDENTIAL_NAMES if env.get(key)
                },
            }
        )
