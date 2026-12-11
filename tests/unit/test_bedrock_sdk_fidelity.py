"""What the locked AWS SDK and the Converse service model expose, checked offline (Phase 5).

Skipped unless the optional ``bedrock`` extra (``aiobotocore``) is installed. No test here can
reach AWS: ``offline_aws`` clears the AWS environment, disables instance metadata and records (and
fails on) any attempt to resolve or connect to a non-loopback host; credentials are placeholders;
and the HTTP send is replaced through botocore's ``before-send`` event, so the real client still
validates parameters, signs, runs its retry loop and parses responses.

Where the API or SDK **cannot express a distinction**, a test says so by name (``test_*_cannot_*``)
so that an SDK upgrade that changes it is noticed rather than silently assumed.
"""

import gzip
import importlib.metadata as metadata
import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from support.bedrock_wire import (
    DUMMY_AWS,
    MISSING,
    PRIVATE,
    REQUEST_ID,
    BedrockWire,
    answer,
    error,
    offline_network_guard,  # noqa: F401 - registers the `offline_aws` fixture
    ok,
)

pytest.importorskip("aiobotocore")

import botocore
from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError

pytestmark = pytest.mark.usefixtures("offline_aws")

MESSAGES = [{"role": "user", "content": [{"text": "hi"}]}]


def service_model() -> dict[str, Any]:
    data = Path(botocore.__file__).parent / "data" / "bedrock-runtime" / "2023-09-30"
    return json.loads(gzip.open(data / "service-2.json.gz").read())  # type: ignore[no-any-return]


async def converse(wire: BedrockWire, *, config: AioConfig | None = None, **kwargs: Any) -> Any:
    async with get_session().create_client(
        "bedrock-runtime", region_name="us-east-1", config=config, **DUMMY_AWS
    ) as client:
        wire.attach(client)
        return await client.converse(modelId="test.model-v1:0", messages=MESSAGES, **kwargs)


# --- the locked versions and the service model ------------------------------------------------


def test_the_installed_sdks_are_the_locked_versions() -> None:
    lock = (Path(__file__).resolve().parents[2] / "uv.lock").read_text(encoding="utf-8")
    for package in ("aiobotocore", "botocore"):
        locked = re.search(rf'name = "{package}"\r?\nversion = "([^"]+)"', lock)
        assert locked is not None
        assert metadata.version(package) == locked.group(1)


def test_converse_has_native_structured_output_which_is_the_capability_gate() -> None:
    members = service_model()["shapes"]["ConverseRequest"]["members"]
    assert "outputConfig" in members
    shapes = service_model()["shapes"]
    assert "textFormat" in shapes["OutputConfig"]["members"]
    assert shapes["OutputFormatType"]["enum"] == ["json_schema"]
    schema_member = shapes["JsonSchemaDefinition"]["members"]["schema"]["shape"]
    assert shapes[schema_member]["type"] == "string"  # the schema travels as JSON text
    assert shapes["JsonSchemaDefinition"]["required"] == ["schema"]


def test_the_converse_response_cannot_report_which_model_answered() -> None:
    """LIMITATION: no member of the response names a model, so the reported model is unknown."""
    members = set(service_model()["shapes"]["ConverseResponse"]["members"])
    assert members == {
        "output",
        "stopReason",
        "usage",
        "metrics",
        "additionalModelResponseFields",
        "trace",
        "performanceConfig",
        "serviceTier",
    }
    assert not {m for m in members if m.lower() in {"model", "modelid", "modelname"}}


def test_the_stop_reasons_have_no_refusal_only_filters_and_malformed_output() -> None:
    """LIMITATION: a model that declines in prose is an ordinary ``end_turn``."""
    stop_reasons = service_model()["shapes"]["StopReason"]["enum"]
    assert set(stop_reasons) == {
        "end_turn",
        "tool_use",
        "max_tokens",
        "stop_sequence",
        "guardrail_intervened",
        "content_filtered",
        "malformed_model_output",
        "malformed_tool_use",
        "model_context_window_exceeded",
    }
    assert not [r for r in stop_reasons if "refus" in r]


def test_usage_has_three_required_counts_and_optional_cache_counts() -> None:
    usage = service_model()["shapes"]["TokenUsage"]
    assert set(usage["required"]) == {"inputTokens", "outputTokens", "totalTokens"}
    assert {"cacheReadInputTokens", "cacheWriteInputTokens"} <= set(usage["members"])
    assert not {"cacheReadInputTokens", "cacheWriteInputTokens"} & set(usage["required"])


def test_the_error_shapes_and_statuses_behind_the_mapping() -> None:
    model = service_model()
    shapes = model["shapes"]
    errors = {e["shape"]: shapes[e["shape"]]["error"]["httpStatusCode"]
              for e in model["operations"]["Converse"]["errors"]}  # fmt: skip
    assert errors == {
        "AccessDeniedException": 403,
        "ThrottlingException": 429,
        "ResourceNotFoundException": 404,
        "ModelTimeoutException": 408,
        "InternalServerException": 500,
        "ServiceUnavailableException": 503,
        "ValidationException": 400,
        "ModelNotReadyException": 429,
        "ModelErrorException": 424,
    }
    # Throttling and "model not ready" share HTTP 429: only the error code tells them apart.
    assert errors["ThrottlingException"] == errors["ModelNotReadyException"] == 429
    # There is no separate "input too long", "quota" or "credit" error on Converse.
    assert not [name for name in errors if "Quota" in name or "Token" in name or "Length" in name]


# --- the real request path --------------------------------------------------------------------


async def test_a_completed_response_is_parsed_with_usage_and_a_request_id() -> None:
    wire = BedrockWire(ok())
    response = await converse(wire)
    assert response["stopReason"] == "end_turn"
    assert response["output"]["message"]["content"] == [{"text": '{"answer": "42"}'}]
    assert response["usage"] == {"inputTokens": 12, "outputTokens": 3, "totalTokens": 15}
    assert response["ResponseMetadata"]["RequestId"] == REQUEST_ID
    assert response["ResponseMetadata"]["HTTPStatusCode"] == 200
    sent = wire.requests[0]
    assert sent.url.endswith("/model/test.model-v1%3A0/converse")
    assert sent.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA")  # signed
    assert sent.body["messages"] == MESSAGES


async def test_usage_may_be_absent_and_stop_reasons_are_not_validated() -> None:
    absent = await converse(BedrockWire(answer(usage=MISSING)))
    assert "usage" not in absent  # unknown: the adapter must not turn it into zero
    novel = await converse(BedrockWire(answer(stop="a_brand_new_reason")))
    assert novel["stopReason"] == "a_brand_new_reason"  # passes through: the adapter classifies it
    zero = await converse(
        BedrockWire(answer(usage={"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}))
    )
    assert zero["usage"]["inputTokens"] == 0  # a measured zero stays zero


async def test_an_error_carries_the_code_status_request_id_and_headers() -> None:
    wire = BedrockWire(error("ThrottlingException", 429, **{"retry-after": "7"}))
    with pytest.raises(ClientError) as info:
        await converse(wire)
    response = info.value.response
    assert response["Error"]["Code"] == "ThrottlingException"
    assert response["ResponseMetadata"]["HTTPStatusCode"] == 429
    assert response["ResponseMetadata"]["RequestId"] == REQUEST_ID
    assert response["ResponseMetadata"]["HTTPHeaders"]["retry-after"] == "7"
    assert PRIVATE in str(info.value)  # the provider message is in the exception text: never log it


async def test_input_too_long_and_unsupported_features_cannot_be_told_apart_structurally() -> None:
    """LIMITATION: both are ``ValidationException`` (HTTP 400); only the message differs, and RUN
    never reads provider messages, so the adapter reports both as ``rejected``."""
    codes = []
    for _ in range(2):
        with pytest.raises(ClientError) as info:
            await converse(BedrockWire(error("ValidationException", 400)))
        codes.append(
            (
                info.value.response["Error"]["Code"],
                info.value.response["ResponseMetadata"]["HTTPStatusCode"],
            )
        )
    assert codes[0] == codes[1] == ("ValidationException", 400)


async def test_the_sdk_validates_parameters_before_sending_anything() -> None:
    wire = BedrockWire(ok())
    with pytest.raises(ParamValidationError):
        await converse(wire, inferenceConfig={"maxTokens": 0})
    assert wire.requests == []


async def test_without_credentials_signing_fails_before_anything_is_sent() -> None:
    wire = BedrockWire(ok())
    async with get_session().create_client("bedrock-runtime", region_name="us-east-1") as client:
        wire.attach(client)
        with pytest.raises(NoCredentialsError):
            await client.converse(modelId="m", messages=MESSAGES)
    assert wire.requests == []


# --- retries, endpoints and logging -----------------------------------------------------------


async def test_the_default_sdk_would_retry_a_server_error_and_one_attempt_config_does_not() -> None:
    """Control: the request counter sees SDK retries, so a count of 1 is meaningful."""
    default = BedrockWire(error("InternalServerException", 500))
    with pytest.raises(ClientError):
        await converse(default, config=AioConfig(retries={"max_attempts": 2}))
    assert len(default.requests) == 3  # the first attempt plus two SDK retries

    single = BedrockWire(error("InternalServerException", 500))
    with pytest.raises(ClientError):
        await converse(
            single, config=AioConfig(retries={"total_max_attempts": 1, "mode": "standard"})
        )
    assert len(single.requests) == 1


async def test_an_ambient_endpoint_override_redirects_the_client_unless_it_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", "https://attacker.invalid")
    redirected = BedrockWire(ok())
    await converse(redirected)  # control: no ignore flag
    assert redirected.requests[0].url.startswith("https://attacker.invalid")
    pinned = BedrockWire(ok())
    await converse(pinned, config=AioConfig(ignore_configured_endpoint_urls=True))
    assert "attacker.invalid" not in pinned.requests[0].url
    assert ".amazonaws.com/" in pinned.requests[0].url


async def test_botocore_logs_request_bodies_at_debug_so_the_adapter_must_keep_them_off(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RISK (unlike the other SDKs): at DEBUG botocore logs the request, including its body."""
    caplog.set_level(logging.DEBUG, logger="botocore")
    async with get_session().create_client(
        "bedrock-runtime", region_name="us-east-1", **DUMMY_AWS
    ) as client:
        BedrockWire(ok()).attach(client)
        await client.converse(
            modelId="m", messages=[{"role": "user", "content": [{"text": "SENTINEL-INPUT-2f9"}]}]
        )
    assert "SENTINEL-INPUT-2f9" in "\n".join(r.getMessage() for r in caplog.records)
