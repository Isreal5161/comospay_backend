from pydantic import SecretStr

from app.config.settings import Settings
from app.services.provider_runtime_configuration import (
    runtime_configuration_status,
    service_integration_statuses,
)


def test_service_integration_status_distinguishes_configuration_from_implementation():
    settings = Settings(
        _env_file=None,
        flutterwave_secret_key=SecretStr("flutterwave-test-secret"),
        smtp_host="mail.example.test",
        smtp_username="mailer",
        smtp_password=SecretStr("smtp-test-secret"),
        cloudinary_cloud_name="test-cloud",
        cloudinary_api_key="test-api-key",
        cloudinary_api_secret=SecretStr("cloudinary-test-secret"),
        paystack_secret_key=SecretStr("paystack-test-secret"),
    )

    statuses = {
        item["code"]: item
        for item in service_integration_statuses(settings_obj=settings)
    }

    assert statuses["flutterwave"]["implementation_status"] == "implemented"
    assert statuses["flutterwave"]["configuration_ready"] is True
    assert statuses["flutterwave"]["connection_test_supported"] is True
    assert statuses["smtp"]["configuration_ready"] is True
    assert statuses["smtp"]["connection_test_supported"] is True
    assert statuses["cloudinary"]["configuration_ready"] is True
    assert statuses["paystack"]["configuration_ready"] is True
    assert statuses["paystack"]["implementation_status"] == "unavailable"
    assert statuses["termii"]["implementation_status"] == "unavailable"
    assert "flutterwave-test-secret" not in repr(statuses)
    assert "smtp-test-secret" not in repr(statuses)
    assert "cloudinary-test-secret" not in repr(statuses)


def test_service_integration_status_reports_missing_configuration_and_incomplete_smtp_auth():
    statuses = {
        item["code"]: item
        for item in service_integration_statuses(settings_obj=Settings(_env_file=None))
    }

    assert statuses["flutterwave"]["missing_configuration"] == ["FLUTTERWAVE_SECRET_KEY"]
    assert statuses["smtp"]["missing_configuration"] == [
        "SMTP_HOST",
        "SMTP_FROM_EMAIL or SMTP_USERNAME",
    ]
    smtp_with_username_only = Settings(
        _env_file=None,
        smtp_host="mail.example.test",
        smtp_username="mailer",
    )
    smtp_status = {
        item["code"]: item
        for item in service_integration_statuses(settings_obj=smtp_with_username_only)
    }["smtp"]
    assert smtp_status["missing_configuration"] == ["SMTP_PASSWORD"]


def test_sogo_readiness_requires_credentials_and_a_documented_endpoint():
    missing_key = runtime_configuration_status(
        "sogo",
        settings_obj=Settings(_env_file=None),
    )
    assert missing_key["runtime_configuration_ready"] is False
    assert missing_key["missing_configuration"] == ["SOGO_API_KEY"]

    invalid_endpoint = runtime_configuration_status(
        "sogo",
        settings_obj=Settings(
            _env_file=None,
            sogo_api_key=SecretStr("sogo-test-secret"),
            sogo_api_base_url="https://unverified.example/v1",
        ),
    )
    assert invalid_endpoint["runtime_configuration_ready"] is False
    assert invalid_endpoint["missing_configuration"] == [
        "SOGO_API_BASE_URL (must be the documented live or sandbox endpoint)"
    ]


def test_flutterwave_readiness_requires_its_secret_key():
    status = runtime_configuration_status(
        "flutterwave",
        settings_obj=Settings(_env_file=None),
    )
    assert status["runtime_configuration_ready"] is False
    assert status["missing_configuration"] == ["FLUTTERWAVE_SECRET_KEY"]
