"""The engine input check: the probes, the verdict and what ``--release`` does with the result.

No engine is started: the process start, stop and the HTTP calls are replaced by fakes that answer as the
built engine did on the real run of 15 Dec 2026 (seven probes, each 400 with the fixed text).

    python -m pytest runtime-image/tests/test_mac_engine_check_inputs.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
SPEC = importlib.util.spec_from_file_location("engine_check_inputs", MAC / "engine_check_inputs.py")
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

TEXT = "This engine accepts text and images only."
ROUTES = [
    ("/v1/chat/completions", "video_url"),
    ("/v1/chat/completions", "audio_url"),
    ("/v1/chat/completions/batch", "video_url in a batch"),
    ("/v1/chat/completions/batch", "audio_url in a batch"),
    ("/inference/v1/generate", "features (video declared)"),
    ("/inference/v1/generate", "features (audio declared)"),
    ("/inference/v1/generate", "features (image declared)"),
]
LOG = "INFO vllm_metal platform: audio and video limits are 0 (this engine accepts text and images only)\n"


def refusal(text: str = TEXT) -> str:
    return json.dumps({"error": {"message": text, "type": "BadRequestError", "code": 400}})


def good_result() -> dict:
    return {
        "started": True,
        "probes": [check.probe_result(route, case, 400, refusal()) for route, case in ROUTES],
        "log_limits_line": ["audio and video limits are 0"],
    }


class FakeProcess:
    pid = 0

    def __init__(self, exit_code=None) -> None:
        self.exit_code = self.returncode = exit_code

    def poll(self):
        return self.exit_code

    def wait(self, timeout=None):
        return self.exit_code


def run_fake(tmp_path, answer=lambda route, body: (400, refusal()), log=LOG, exit_code=None, ready=True):
    sent = []
    seen = {}

    def start(command, env, log_path):
        seen.update(command=command, env=env)
        log_path.write_text(log)
        return FakeProcess(exit_code)

    def post(url, body):
        route = url.split(str(seen["command"][seen["command"].index("--port") + 1]), 1)[1]
        sent.append((route, body))
        return answer(route, body)

    result = check.run_check(
        Path("/runtime/venv/bin/python"), Path("/models/snapshot"), tmp_path,
        start=start, post=post, ready=lambda url: ready, stop=lambda process: None, wait_seconds=1,
    )
    return result, sent, seen


# -- the probe list -------------------------------------------------------------------------------

def test_the_probes_are_these_seven_in_this_order() -> None:
    assert [(route, case) for route, case, _ in check.probes()] == ROUTES


def test_each_probe_carries_the_media_or_the_declaration_it_is_named_for() -> None:
    bodies = {case: body for _, case, body in check.probes()}
    for case, kind in (("video_url", "video_url"), ("audio_url", "audio_url")):
        assert bodies[case]["messages"][0]["content"][0]["type"] == kind
    for case, kind in (("video_url in a batch", "video_url"), ("audio_url in a batch", "audio_url")):
        assert bodies[case]["messages"][0][0]["content"][0]["type"] == kind
    for declared in ("video", "audio", "image"):
        features = bodies[f"features ({declared} declared)"]["features"]
        assert list(features["mm_placeholders"]) == [declared] and list(features["mm_hashes"]) == [declared]


def test_the_probes_ask_for_four_tokens_at_most_and_hold_only_made_up_bytes_as_media() -> None:
    for _, _, body in check.probes():
        text = json.dumps(body)
        assert '"max_tokens": 4' in text
        for url in ("data:video/mp4;base64,bm90IGEgbWVkaWEgZmlsZQ==", "data:audio/wav;base64,bm90IGEgbWVkaWEgZmlsZQ=="):
            text = text.replace(url, "")
        assert "data:" not in text


# -- the verdict ----------------------------------------------------------------------------------

def test_seven_exact_refusals_and_the_log_line_pass() -> None:
    assert check.verdict(good_result()) == []


@pytest.mark.parametrize("status", [200, 401, 404, 422, 500])
def test_a_probe_that_does_not_answer_400_fails(status) -> None:
    result = good_result()
    result["probes"][2] = check.probe_result(*ROUTES[2], status, refusal())
    problems = check.verdict(result)
    assert len(problems) == 1 and f"answered {status}" in problems[0]


@pytest.mark.parametrize(
    "message",
    [TEXT + " ", TEXT.rstrip("."), TEXT.lower(), "This engine accepts text and images only; speech-to-text models are not served.",
     "This model takes images and video as one combined input, which this engine does not accept. Send text only.", "", None],
)
def test_a_400_with_any_other_text_fails(message) -> None:
    result = good_result()
    result["probes"][5] = check.probe_result(*ROUTES[5], 400, json.dumps({"error": {"message": message}}))
    assert len(check.verdict(result)) == 1


def test_an_answer_that_is_not_json_fails() -> None:
    result = good_result()
    result["probes"][0] = check.probe_result(*ROUTES[0], 400, "<html>Bad request</html>")
    assert check.verdict(result)[0].endswith("expected 400 with 'This engine accepts text and images only.'")


@pytest.mark.parametrize("drop", range(7))
def test_a_probe_that_was_not_sent_fails(drop) -> None:
    result = good_result()
    del result["probes"][drop]
    assert any("the probes sent are" in p for p in check.verdict(result))


def test_probes_in_another_order_fail() -> None:
    result = good_result()
    result["probes"].reverse()
    assert any("the probes sent are" in p for p in check.verdict(result))


def test_a_start_log_without_the_limits_line_fails() -> None:
    result = good_result()
    result["log_limits_line"] = []
    assert check.verdict(result) == ["the start log has no line with 'audio and video limits are 0'"]


def test_an_engine_that_did_not_start_fails_whatever_else_is_in_the_result() -> None:
    result = {**good_result(), "started": False, "start": "the engine exited with 1"}
    assert check.verdict(result) == ["the engine did not start (the engine exited with 1)"]


# -- the run, with the boundaries replaced -----------------------------------------------------------

def test_the_engine_is_started_offline_with_every_media_switch_on_from_the_named_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "x")
    monkeypatch.setenv("HF_TOKEN", "y")
    result, _, seen = run_fake(tmp_path)
    command, env = seen["command"], seen["env"]
    assert command[:5] == ["/runtime/venv/bin/python", "-I", "-B", "-m", "vllm.entrypoints.openai.api_server"]
    assert command[command.index("--model") + 1] == "/models/snapshot"
    assert "--enable-scale-out" in command
    assert json.loads(command[command.index("--limit-mm-per-prompt") + 1]) == {"video": 1, "audio": 1, "image": 1}
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert env["VLLM_METAL_MULTIMODAL_MODE"] == "multimodal-native"
    assert env["HF_HUB_OFFLINE"] == "1" and env["TRANSFORMERS_OFFLINE"] == "1"
    assert "SECRET_TOKEN" not in env and "HF_TOKEN" not in env
    assert result["ok"] is True and result["ran"] is True and result["problems"] == []


def test_a_run_that_gets_seven_exact_refusals_and_the_log_line_is_ok(tmp_path) -> None:
    result, sent, _ = run_fake(tmp_path)
    assert [(route) for route, _ in sent] == [route for route, _ in ROUTES]
    assert result["ok"] is True
    assert result["log_limits_line"] == ["INFO vllm_metal platform: audio and video limits are 0 (this engine accepts text and images only)"]
    assert [p["exact_text"] for p in result["probes"]] == [True] * 7


def test_a_run_where_one_probe_is_answered_200_is_not_ok(tmp_path) -> None:
    result, _, _ = run_fake(tmp_path, answer=lambda route, body: (200, "{}") if "audio" in json.dumps(body) and route == "/v1/chat/completions" else (400, refusal()))
    assert result["ok"] is False and "answered 200" in result["problems"][0]


def test_a_run_without_the_limits_line_in_the_log_is_not_ok(tmp_path) -> None:
    result, _, _ = run_fake(tmp_path, log="INFO started\n")
    assert result["ok"] is False and "limits" in result["problems"][0]


def test_an_engine_that_exits_before_it_is_ready_sends_no_probe_and_is_not_ok(tmp_path) -> None:
    result, sent, _ = run_fake(tmp_path, exit_code=1, ready=False)
    assert sent == [] and result["ok"] is False and result["started"] is False
    assert result["problems"] == ["the engine did not start (the engine exited with 1)"]


def test_an_engine_that_is_never_ready_is_not_ok(tmp_path) -> None:
    result, sent, _ = run_fake(tmp_path, ready=False)
    assert sent == [] and result["ok"] is False and "not ready in time" in result["problems"][0]


def test_the_command_refuses_a_missing_model_folder_and_runtime_python(tmp_path, capsys) -> None:
    out = tmp_path / "engine-check.json"
    python = tmp_path / "python"
    python.write_text("")
    assert check.main(["--runtime-python", str(python), "--inputs-model", str(tmp_path / "nope"), "--out", str(out)]) == 1
    assert check.main(["--runtime-python", str(tmp_path / "none"), "--inputs-model", str(tmp_path), "--out", str(out)]) == 1
    assert not out.exists()
    assert "is not a folder" in capsys.readouterr().err
