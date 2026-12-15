"""Public release commands with recorded inventory facts and fixture OSV responses."""

import importlib.util
import io
import json
from pathlib import Path
from urllib.request import Request

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
SPEC = importlib.util.spec_from_file_location("mac_supply_chain", MAC / "supply_chain.py")
assert SPEC is not None and SPEC.loader is not None
supply_chain = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(supply_chain)

REPO = "https://github.com/openssl/openssl"
LIBRARY = {
    "name": "OpenSSL",
    "version": "4.1.1",
    "version_source": "assumed from the fixture wheel",
    "shipped_by": "opencv-python",
    "files": ["venv/lib/python3.12/site-packages/cv2/.dylibs/libssl.4.dylib"],
    "osv": {
        "ecosystem": "GIT", "repo": REPO, "tag": "openssl-4.1.1",
        "marker_tag": "openssl-3.0.1", "marker_id": "CVE-2022-0778",
    },
}


def _inventory(path: Path, *entries: dict) -> Path:
    path.write_text(json.dumps({"libraries": entries}), encoding="utf-8")
    return path


class FixtureOSV:
    def __init__(self, responses: list[tuple[str, dict | None, dict]]) -> None:
        self.responses = iter(responses)

    def __call__(self, request: Request, *, timeout: float) -> io.BytesIO:
        url, payload, response = next(self.responses)
        assert request.full_url == f"https://api.osv.dev/v1/{url}"
        assert 0 < timeout <= 30
        assert request.get_method() == ("POST" if payload is not None else "GET")
        assert (json.loads(request.data) if request.data is not None else None) == payload
        if payload is not None:
            assert request.get_header("Content-type") == "application/json"
        return io.BytesIO(json.dumps(response).encode())

    def assert_complete(self) -> None:
        assert next(self.responses, None) is None


def _queries(shipped: dict, marker: dict) -> list[tuple[str, dict | None, dict]]:
    package = {"name": REPO, "ecosystem": "GIT"}
    return [
        ("query", {"package": package, "version": "openssl-4.1.1"}, shipped),
        ("query", {"package": package, "version": "openssl-3.0.1"}, marker),
    ]


@pytest.mark.parametrize("marker_ids", [["CVE-2022-0778"], [], ["CVE-2022-0000"]])
def test_native_scan_requires_the_known_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], marker_ids: list[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    output.write_text('{"results": []}', encoding="utf-8")
    marker = {"vulns": [{"id": vid} for vid in marker_ids]} if marker_ids else {}
    opener = FixtureOSV(_queries({}, marker))

    result = supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener)

    opener.assert_complete()
    captured = capsys.readouterr()
    if marker_ids == ["CVE-2022-0778"]:
        assert result == 0, captured.err
        report = json.loads(output.read_text(encoding="utf-8"))
        assert report["results"] == []
        assert report["assumed_versions"] == [{
            "name": "OpenSSL", "version": "4.1.1", "shipped_by": "opencv-python",
            "version_source": "assumed from the fixture wheel",
        }]
    else:
        assert result == 1
        assert not output.exists()
        assert "OpenSSL" in captured.err
        assert "CVE-2022-0778" in captured.err
