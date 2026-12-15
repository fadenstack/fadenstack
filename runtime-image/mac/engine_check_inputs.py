"""Start the built engine with every media switch on and send refusal probes only.

  engine_check_inputs.py --runtime-python <build>/stage/runtime/venv/bin/python --inputs-model <snapshot folder>
                         --out <engine-check.json>

The engine is the built one, started with ``--enable-scale-out``, ``--limit-mm-per-prompt`` video, audio and image 1
and ``VLLM_METAL_MULTIMODAL_MODE=multimodal-native`` (it selects how a model is loaded; the audio and video limits
stay 0). The model is a local snapshot the operator names; the engine runs offline and nothing is downloaded. Seven
probes are sent: chat ``video_url`` and ``audio_url``, the same two in the chat batch route, and token-in ``features``
declaring video, audio and image. Nothing is generated: each probe must answer 400 with exactly the fixed text, and
the start log must hold the "audio and video limits are 0" line. The result is written to ``--out``; the exit code is
1 when any probe or the log line fails, or the engine did not start.

``build_mac_runtime.sh --release`` runs this and stops on a failure or when it was not run.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

REFUSAL = "This engine accepts text and images only."
LIMITS_LINE = "audio and video limits are 0"
MODEL_NAME = "inputs-check"
#: Refusal happens before anything is decoded, so the probes carry a few made-up bytes, not a media file.
FAKE_MEDIA = base64.b64encode(b"not a media file").decode()
TEXT = {"type": "text", "text": "Describe it."}
VIDEO = {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{FAKE_MEDIA}"}}
AUDIO = {"type": "audio_url", "audio_url": {"url": f"data:audio/wav;base64,{FAKE_MEDIA}"}}


def probes() -> list[tuple[str, str, dict]]:
    """(route, case, body) of every probe, in the order they are sent."""
    chat = {"model": MODEL_NAME, "max_tokens": 4}
    cases = [
        ("/v1/chat/completions", "video_url", {**chat, "messages": [{"role": "user", "content": [VIDEO, TEXT]}]}),
        ("/v1/chat/completions", "audio_url", {**chat, "messages": [{"role": "user", "content": [AUDIO, TEXT]}]}),
        ("/v1/chat/completions/batch", "video_url in a batch", {**chat, "messages": [[{"role": "user", "content": [VIDEO, TEXT]}]]}),
        ("/v1/chat/completions/batch", "audio_url in a batch", {**chat, "messages": [[{"role": "user", "content": [AUDIO, TEXT]}]]}),
    ]
    for declared in ("video", "audio", "image"):
        cases.append((
            "/inference/v1/generate", f"features ({declared} declared)",
            {
                "model": MODEL_NAME, "token_ids": [9707, 11, 1879], "sampling_params": {"max_tokens": 4},
                "features": {"mm_hashes": {declared: ["x"]}, "mm_placeholders": {declared: [{"offset": 0, "length": 1}]}},
            },
        ))
    return cases


def probe_result(route: str, case: str, status: int, body: str) -> dict:
    try:
        message = json.loads(body).get("error", {}).get("message")
    except (ValueError, AttributeError):
        message = None
    return {"route": route, "case": case, "status": status, "message": message, "exact_text": status == 400 and message == REFUSAL}


def verdict(result: dict) -> list[str]:
    """What is wrong with a result: the engine did not start, a probe is missing, or answers other than 400 with the exact text,
    or the log line is missing. Empty when the check passed."""
    if not result.get("started"):
        return [f"the engine did not start ({result.get('start', 'no reason given')})"]
    problems = []
    expected = [(route, case) for route, case, _ in probes()]
    got = [(p.get("route"), p.get("case")) for p in result.get("probes", [])]
    if got != expected:
        problems.append(f"the probes sent are {got}, expected {expected}")
    for p in result.get("probes", []):
        if p.get("status") != 400 or p.get("message") != REFUSAL:
            problems.append(f"{p.get('route')} {p.get('case')}: answered {p.get('status')} with {p.get('message')!r}, expected 400 with {REFUSAL!r}")
    if not result.get("log_limits_line"):
        problems.append(f"the start log has no line with {LIMITS_LINE!r}")
    return problems


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_post(url: str, body: dict) -> tuple[int, str]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, response.read().decode(errors="replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")


def http_ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001
        return False


def engine_command(runtime_python: Path, model: Path, port: int) -> list[str]:
    return [
        str(runtime_python), "-I", "-B", "-m", "vllm.entrypoints.openai.api_server", "--model", str(model),
        "--served-model-name", MODEL_NAME, "--host", "127.0.0.1", "--port", str(port),
        "--gpu-memory-utilization", "0.30", "--max-model-len", "4096", "--max-num-seqs", "2",
        "--enable-scale-out", "--limit-mm-per-prompt", '{"video": 1, "audio": 1, "image": 1}',
    ]


def engine_environment(base: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in base.items() if k in ("PATH", "HOME", "TMPDIR", "LANG")}
    env.update({
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "VLLM_METAL_MULTIMODAL_MODE": "multimodal-native",
        "VLLM_NO_USAGE_STATS": "1", "DO_NOT_TRACK": "1",
    })
    return env


def run_check(
    runtime_python: Path,
    model: Path,
    work: Path,
    *,
    start: Callable[[list[str], dict[str, str], Path], subprocess.Popen] | None = None,
    post: Callable[[str, dict], tuple[int, str]] = http_post,
    ready: Callable[[str], bool] = http_ready,
    stop: Callable[[subprocess.Popen], None] | None = None,
    wait_seconds: float = 600,
) -> dict:
    """Start the engine, send the probes, stop the engine, return the result. The boundaries (start and stop a process, HTTP
    post, HTTP ready) can be replaced; the verdict does not depend on them."""
    port = _free_port()
    log_path = work / "engine.log"
    command = engine_command(runtime_python, model, port)
    result: dict = {
        "ran": True, "started": False, "switches": {
            "enable_scale_out": True, "limit_mm_per_prompt": {"video": 1, "audio": 1, "image": 1},
            "VLLM_METAL_MULTIMODAL_MODE": "multimodal-native",
        },
        "probes": [],
    }
    process = (start or _start)(command, engine_environment(dict(os.environ)), log_path)
    try:
        started = time.time()
        while time.time() - started < wait_seconds:
            if process.poll() is not None:
                result["start"] = f"the engine exited with {process.returncode}"
                break
            if ready(f"http://127.0.0.1:{port}/health"):
                result["started"] = True
                break
            time.sleep(1)
        else:
            result["start"] = "the engine was not ready in time"
        if result["started"]:
            for route, case, body in probes():
                status, text = post(f"http://127.0.0.1:{port}{route}", body)
                result["probes"].append(probe_result(route, case, status, text))
    finally:
        (stop or _stop)(process)
    log = log_path.read_text(errors="replace") if log_path.exists() else ""
    result["log_limits_line"] = [line.strip()[:200] for line in log.splitlines() if LIMITS_LINE in line][:2]
    result["problems"] = verdict(result)
    result["ok"] = not result["problems"]
    return result


def _start(command: list[str], env: dict[str, str], log_path: Path) -> subprocess.Popen:
    log = log_path.open("wb")
    return subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGINT)
        process.wait(60)
    except (subprocess.TimeoutExpired, ProcessLookupError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runtime-python", type=Path, required=True)
    parser.add_argument("--inputs-model", type=Path, required=True, help="a local model snapshot folder (nothing is downloaded)")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.inputs_model.is_dir():
        print(f"engine_check_inputs: {args.inputs_model.name} is not a folder", file=sys.stderr)
        return 1
    if not args.runtime_python.is_file():
        print(f"engine_check_inputs: {args.runtime_python.name} is not a file", file=sys.stderr)
        return 1
    result = run_check(args.runtime_python, args.inputs_model, args.out.parent)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for line in result["problems"]:
        print(f"FAIL {line}", file=sys.stderr)
    if result["ok"]:
        print(f"ok  {len(result['probes'])} probes answered 400 with the fixed text; the start log holds the limits line")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
