import pytest

from ark.errors import ArkError
from ark.settings import load_settings


def test_server_requires_long_token_and_key() -> None:
    with pytest.raises(ArkError, match="ARK_TOKEN"):
        load_settings({"ARK_TOKEN": "short", "ARK_SECRET_KEY": "k" * 32}).require_server()
    with pytest.raises(ArkError, match="ARK_SECRET_KEY"):
        load_settings({"ARK_TOKEN": "t" * 32, "ARK_SECRET_KEY": "short"}).require_server()
    with pytest.raises(ArkError, match="ARK_TOKEN_PREVIOUS"):
        load_settings(
            {"ARK_TOKEN": "t" * 32, "ARK_TOKEN_PREVIOUS": "x", "ARK_SECRET_KEY": "k" * 32}
        ).require_server()
    load_settings({"ARK_TOKEN": "t" * 32, "ARK_SECRET_KEY": "k" * 32}).require_server()


def test_offline_commands_need_no_secrets() -> None:
    settings = load_settings({})
    assert settings.token is None
    assert str(settings.backup_dir) == "/backups"


CLOUD = {
    "ARK_CLOUD_ENDPOINT": "https://s3.example.com",
    "ARK_CLOUD_BUCKET": "backups",
    "ARK_CLOUD_ACCESS_KEY_ID": "id",
    "ARK_CLOUD_SECRET_ACCESS_KEY": "secret",
}


def test_cloud_requires_a_recipient() -> None:
    with pytest.raises(ArkError, match="ARK_AGE_RECIPIENT"):
        load_settings(CLOUD)


def test_cloud_must_be_complete() -> None:
    with pytest.raises(ArkError, match="ARK_CLOUD_BUCKET"):
        load_settings({**CLOUD, "ARK_CLOUD_BUCKET": "", "ARK_AGE_RECIPIENT": "age1x"})


def test_cloud_settings_hide_the_secret() -> None:
    settings = load_settings({**CLOUD, "ARK_AGE_RECIPIENT": "age1x", "ARK_APP": "myapp"})
    assert settings.cloud is not None
    assert settings.cloud.prefix == "myapp/"
    assert settings.cloud.lock_days == 30
    assert "secret" not in repr(settings.cloud)


def test_empty_values_mean_the_defaults() -> None:
    """Compose passes `${NAME:-}` as an empty string; it must count as unset."""
    empty = {
        name: ""
        for name in (
            "ARK_CLOUD_LOCK_DAYS",
            "ARK_CLOUD_PREFIX",
            "ARK_CLOUD_REGION",
            "ARK_PORT",
            "ARK_LOG_LEVEL",
            "ARK_BACKUP_DIR",
            "ARK_STATE_DIR",
            "ARK_SOURCES_ROOT",
            "ARK_PG_BIN",
        )
    }
    settings = load_settings({**CLOUD, **empty, "ARK_APP": "docman", "ARK_AGE_RECIPIENT": "age1x"})
    assert settings.cloud is not None
    assert settings.cloud.lock_days == 30
    assert settings.cloud.prefix == "docman/"
    assert settings.cloud.region == "us-east-1"
    assert settings.port == 8080 and settings.log_level == "INFO"
    assert str(settings.backup_dir) == "/backups" and str(settings.state_dir) == "/state"
    assert str(settings.sources_root) == "/sources"
    assert str(settings.pg_bin) == "/usr/lib/postgresql/18/bin"


def test_an_invalid_log_level_is_refused() -> None:
    with pytest.raises(ArkError) as refused:
        load_settings({"ARK_LOG_LEVEL": "loud"})
    assert refused.value.code == "invalid_settings"
    assert load_settings({"ARK_LOG_LEVEL": "debug"}).log_level == "DEBUG"
