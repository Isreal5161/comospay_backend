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
    assert "SOGO_API_KEY" in missing_key["missing_configuration"]
    assert "SOGO_API_BASE_URL" in missing_key["missing_configuration"][1]
    assert missing_key["sandbox_fallback_blocked"] is True

    invalid_endpoint = runtime_configuration_status(
        "sogo",
        settings_obj=Settings(
            _env_file=None,
            sogo_api_key=SecretStr("sogo-test-secret"),
            sogo_api_base_url="https://unverified.example/v1",
        ),
    )
    assert invalid_endpoint["runtime_configuration_ready"] is False
    assert any("SOGO_API_BASE_URL" in item for item in invalid_endpoint["missing_configuration"])
    assert "SOGO_SELL_PARTNER_APPROVAL" in invalid_endpoint["missing_configuration"]


def test_flutterwave_readiness_requires_its_secret_key():
    status = runtime_configuration_status(
        "flutterwave",
        settings_obj=Settings(_env_file=None),
    )
    assert status["runtime_configuration_ready"] is False
    assert status["missing_configuration"] == ["FLUTTERWAVE_SECRET_KEY"]


def test_aidapay_rejects_www_endpoint_but_accepts_documented_apex():
    rejected = runtime_configuration_status(
        "aidapay",
        settings_obj=Settings(
            _env_file=None,
            aidapay_api_key=SecretStr("aidapay-key"),
            aidapay_account_pin=SecretStr("1234"),
            aidapay_base_url="https://www.aidapay.ng/api/v1",
        ),
    )
    assert rejected["production_endpoint_validated"] is False
    assert any("apex production endpoint" in item for item in rejected["missing_configuration"])

    accepted = runtime_configuration_status(
        "aidapay",
        settings_obj=Settings(
            _env_file=None,
            aidapay_api_key=SecretStr("aidapay-key"),
            aidapay_account_pin=SecretStr("1234"),
            aidapay_base_url="https://aidapay.ng/api/v1",
        ),
    )
    assert accepted["runtime_configuration_ready"] is True
    assert accepted["production_endpoint_validated"] is True


def test_vtugate_requires_documented_production_endpoint():
    accepted = runtime_configuration_status(
        "vtugate",
        settings_obj=Settings(
            _env_file=None,
            vtugate_api_key=SecretStr("vtugate-key"),
            vtugate_base_url="https://api.vtugate.com",
        ),
    )
    assert accepted["runtime_configuration_ready"] is True

    rejected = runtime_configuration_status(
        "vtugate",
        settings_obj=Settings(
            _env_file=None,
            vtugate_api_key=SecretStr("vtugate-key"),
            vtugate_base_url="https://sandbox.vtugate.example",
        ),
    )
    assert rejected["production_endpoint_validated"] is False


def test_sogo_requires_explicit_live_endpoint_and_live_key_prefix():
    status = runtime_configuration_status(
        "sogo",
        settings_obj=Settings(
            _env_file=None,
            sogo_api_base_url="https://api.sogo.africa/v1",
            sogo_api_key=SecretStr("sogo_sk_live_example"),
        ),
    )
    assert status["sandbox_fallback_blocked"] is False
    assert status["partner_approval_required"] is True
    assert "SOGO_SELL_PARTNER_APPROVAL" in status["missing_configuration"]
    assert status["production_endpoint_validated"] is True
    assert status["runtime_configuration_ready"] is False

    sandbox_key = runtime_configuration_status(
        "sogo",
        settings_obj=Settings(
            _env_file=None,
            sogo_api_base_url="https://api.sogo.africa/v1",
            sogo_api_key=SecretStr("sogo_sk_test_example"),
        ),
    )
    assert any("live key prefix" in item for item in sandbox_key["missing_configuration"])


def test_clubkonnect_and_vtung_remain_unsupported():
    club = runtime_configuration_status("clubconnect", settings_obj=Settings(_env_file=None))
    vtung = runtime_configuration_status("vtung", settings_obj=Settings(_env_file=None))
    assert club["unsupported_integration"] is True
    assert club["production_readiness_ready"] is False
    assert vtung["unsupported_integration"] is True
    assert vtung["production_readiness_ready"] is False


def test_flutterwave_accepts_only_documented_production_host_and_live_secret():
    accepted = runtime_configuration_status(
        "flutterwave",
        settings_obj=Settings(
            _env_file=None,
            flutterwave_secret_key=SecretStr("FLWSECK-live-example"),
            flutterwave_base_url="https://api.flutterwave.com/v3",
        ),
    )
    assert accepted["runtime_configuration_ready"] is True

    test_secret = runtime_configuration_status(
        "flutterwave",
        settings_obj=Settings(
            _env_file=None,
            flutterwave_secret_key=SecretStr("FLWSECK_TEST-example"),
        ),
    )
    assert any("live secret key" in item for item in test_secret["missing_configuration"])
