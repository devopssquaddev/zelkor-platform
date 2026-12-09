"""Offline: which ERRORs the UAT window sweep accepts as caused on purpose by other gate tests."""
from tests.test_uat_window_hygiene import expected_log, expected_observation


def _obs(name, status):
    return {"level": "ERROR", "name": name, "statusMessage": status}


def test_s91_denied_path_403_is_expected(monkeypatch):
    monkeypatch.setenv("ZELKOR_HTTP_API", "echo")
    assert expected_observation(_obs("http GET echo", "upstream 403"))


def test_other_http_api_errors_are_not_expected(monkeypatch):
    monkeypatch.setenv("ZELKOR_HTTP_API", "echo")
    assert not expected_observation(_obs("http GET echo", "upstream 500"))
    assert not expected_observation(_obs("http GET billing", "upstream 403"))
    assert not expected_observation(_obs("http POST echo", "upstream 403"))


def test_lab_model_tool_retry_failure_is_expected():
    line = ('{"timestamp": "2026-12-08T14:04:12.279Z", "level": "ERROR", "logger": "zelkor-runtime-pydantic-ai", '
            '"message": "task failed: UnexpectedModelBehavior: Tool \'aigateway__call\' exceeded max retries count of 1"}')
    assert expected_log(line)


def test_other_runtime_failures_are_not_expected():
    line = ('{"level": "ERROR", "logger": "zelkor-runtime-pydantic-ai", '
            '"message": "task failed: ConnectError: [Errno 111] Connection refused"}')
    assert not expected_log(line)
    assert not expected_log('{"level": "ERROR", "message": "UnexpectedModelBehavior somewhere else"}')
