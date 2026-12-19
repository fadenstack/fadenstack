"""Step E5g: the remaining upstream texts: tarball pins, cuts, runtime parts, compiler_builtins' two texts, the new hosts and their one
redirect, the compiled-in lists of 12 binaries and the breaks cover and check must find.

    python -m pytest runtime-image/tests/test_mac_third_party_e5g.py
"""

from __future__ import annotations

import copy
import io
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path

import pytest

import test_mac_rust_std_e5f as std
import test_mac_third_party as base
from test_mac_third_party import APACHE, MAC, MIT

tp = base.tp
COMMITTED = MAC / "third-party"
UPSTREAM = MAC / "upstream-texts.json"
SITE = "venv/lib/python3.12/site-packages"
PY = "python/cpython-3.12.16-macos-aarch64-none"


def committed() -> list[dict]:
    return json.loads((COMMITTED / "index.json").read_text())


def spec() -> dict:
    return json.loads(UPSTREAM.read_text())


def upstream_entries() -> list[dict]:
    return [e for e in committed() if e["kind"] == "upstream"]


def entry_of(component: str, file: str | None = None) -> dict:
    found = [e for e in upstream_entries() if e["component"] == component and (file is None or e["file"] == file)]
    assert len(found) == 1, (component, file, len(found))
    return found[0]


def text_of(component: str, file: str | None = None) -> dict:
    found = [t for t in spec()["texts"] if t["component"] == component and (file is None or t["file"] == file)]
    assert len(found) == 1, (component, file, len(found))
    return found[0]


def fake_runtime(tmp_path: Path, *, cpython: str = "3.12.16", torch: str = "2.16.0.dev20261130", grpcio: str = "1.86.0") -> Path:
    """A tree with the folders, dist-infos, binaries and licence files that the committed upstream-texts.json names."""
    runtime = tmp_path / "runtime"
    site = runtime / SITE
    document = spec()
    for key, item in document["compiled_in"].items():
        owner = tp.owner_of(item) or ("wheel", key)
        if owner[0] == "wheel":
            name, version = owner[1].split(" ")
            version = torch if name == "torch" else grpcio if name == "grpcio" else version
            info = site / f"{name.replace('-', '_')}-{version}.dist-info"
            info.mkdir(parents=True, exist_ok=True)
            (info / "METADATA").write_text("x")
        else:
            (runtime / "python" / f"cpython-{cpython}-macos-aarch64-none").mkdir(parents=True, exist_ok=True)
        parts = {p["binary"] for p in item["parts"] if "binary" in p} | {o["binary"] for o in item.get("empty", [])}
        folder = any(path.startswith(item["binary"] + "/") for path in parts)
        if folder:
            (runtime / item["binary"]).mkdir(parents=True, exist_ok=True)
        for relative in parts | ({item["binary"]} if not folder else set()):
            (runtime / relative).parent.mkdir(parents=True, exist_ok=True)
            (runtime / relative).write_bytes(b"x")
        for part in item["parts"]:
            if part["text"].startswith("wheel:"):
                target = site / part["text"][len("wheel:"):].replace("grpcio-1.86.0", f"grpcio-{grpcio}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text((target.read_text() if target.exists() else "") + f"\n{part['named_as']}\n")
    for text in document["texts"]:
        for relative in text["inside"]:
            target = runtime / relative
            if relative.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    target.write_bytes(b"x")
    if torch != "2.16.0.dev20261130":
        shutil.rmtree(site / "torch-2.16.0.dev20261130.dist-info")
    if cpython != "3.12.16":
        (runtime / "python/cpython-3.12.16-macos-aarch64-none").rename(runtime / f"python/cpython-{cpython}-macos-aarch64-none")
    return runtime


def problems_of(runtime: Path, entries: list[dict] | None = None, upstream: Path = UPSTREAM) -> list[str]:
    return tp.upstream_problems(runtime, COMMITTED, committed() if entries is None else entries, upstream)


def with_input(tmp_path: Path, change) -> Path:
    document = spec()
    change(document)
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "upstream-texts.json"
    path.write_text(json.dumps(document))
    return path


# -- hosts and the one redirect ----------------------------------------------------------------------------------------------

def test_the_new_hosts_are_allowed_and_http_or_a_port_is_not() -> None:
    for host in ("www.bytereef.org", "sourceware.org", "mpg123.org", "developer.apple.com", "downloads.sourceforge.net"):
        assert host in tp.ALLOWED_HOSTS
    with pytest.raises(tp.ThirdPartyError, match="may be read"):
        tp.http_fetch("http://downloads.sourceforge.net/project/lame/lame/3.100/lame-3.100.tar.gz")
    with pytest.raises(tp.ThirdPartyError, match="may be read"):
        tp.http_fetch("https://downloads.sourceforge.net:444/x")
    with pytest.raises(tp.ThirdPartyError, match="may be read"):
        tp.http_fetch("https://master.dl.sourceforge.net/project/x")


def _redirect(source: str, target: str, code: int = 302):
    request = urllib.request.Request(source)
    return tp._MirrorRedirect().redirect_request(request, None, code, "Found", {}, target)


def test_downloads_sourceforge_may_redirect_to_its_own_mirror_and_nowhere_else() -> None:
    sf = "https://downloads.sourceforge.net/project/lame/lame/3.100/lame-3.100.tar.gz"
    ok = _redirect(sf, "https://deac-fra.dl.sourceforge.net/project/lame/lame/3.100/lame-3.100.tar.gz?viasf=1&fid=eb3e")
    assert ok is not None and ok.full_url.startswith("https://deac-fra.dl.sourceforge.net/") and ok.get_header("User-agent") == "osv-triage"
    for target in ("http://deac-fra.dl.sourceforge.net/x", "https://example.com/x", "https://deac-fra.dl.sourceforge.net:8443/x",
                   "https://user@deac-fra.dl.sourceforge.net/x", "https://evil-dl.sourceforge.net.example.com/x", "https://dl.sourceforge.net/x",
                   "https://sourceforge.net/x"):
        assert _redirect(sf, target) is None, target
    assert _redirect("https://deac-fra.dl.sourceforge.net/x", "https://other.dl.sourceforge.net/x") is None  # the mirror itself may not redirect
    assert _redirect("https://sourceware.org/pub/bzip2/bzip2-1.0.8.tar.gz", "https://deac-fra.dl.sourceforge.net/x") is None
    assert tp._NoRedirect().redirect_request() is None


def test_only_sourceforge_gets_the_redirecting_opener(monkeypatch) -> None:
    seen = []

    def build(handler):
        seen.append(handler)
        raise OSError("stop")
    monkeypatch.setattr(tp, "build_opener", build)
    monkeypatch.setattr(tp.time, "sleep", lambda _: None)
    for url in ("https://downloads.sourceforge.net/project/x", "https://mpg123.org/download/x"):
        with pytest.raises(OSError):
            tp.http_fetch(url)
    assert seen[0] is tp._MirrorRedirect and seen[-1] is tp._NoRedirect


# -- cut ----------------------------------------------------------------------------------------------------------------------

LINES = b"one\ntwo\nthree\nfour\nfive\n"


def _cut(a: int, b: int, data: bytes = LINES) -> dict:
    return {"from_line": a, "to_line": b, "file_sha256": tp.sha256_bytes(data), "file_size": len(data)}


def test_a_cut_keeps_the_lines_as_sed_counts_them() -> None:
    assert tp.apply_cut(LINES, _cut(2, 4), "x") == b"two\nthree\nfour\n"
    assert tp.apply_cut(LINES, _cut(5, 5), "x") == b"five\n"
    last = b"a\nb\nno newline"
    assert tp.apply_cut(last, _cut(2, 3, last), "x") == b"b\nno newline"
    assert tp.sed_lines(b"") == [] and tp.sed_lines(b"\n") == [b"\n"]


def test_a_cut_of_another_file_or_past_its_end_stops() -> None:
    with pytest.raises(tp.ThirdPartyError, match="not the one of the cut"):
        tp.apply_cut(LINES + b"x", _cut(1, 2), "x")
    with pytest.raises(tp.ThirdPartyError, match="not the one of the cut"):
        tp.apply_cut(LINES, {**_cut(1, 2), "file_sha256": "0" * 64}, "x")
    with pytest.raises(tp.ThirdPartyError, match="the file has 5 lines"):
        tp.apply_cut(LINES, _cut(2, 6), "x")


@pytest.mark.parametrize("cut", [{"from_line": 0, "to_line": 2}, {"from_line": 3, "to_line": 2, "file_sha256": "a" * 64, "file_size": 5}, "1-2",
                                 {"from_line": 1, "to_line": 2, "file_sha256": "short", "file_size": 5}, {"from_line": True, "to_line": 2, "file_sha256": "a" * 64, "file_size": 5}])
def test_a_cut_that_is_not_well_formed_stops_the_input(tmp_path, cut) -> None:
    assert tp.cut_problems("x", cut)
    with pytest.raises(tp.ThirdPartyError, match="cut"):
        tp.load_upstream(with_input(tmp_path, lambda d: d["texts"][0].update(cut=cut)))


def _input(tmp_path: Path, texts: list[dict]) -> Path:
    path = tmp_path / "upstream-texts.json"
    path.write_text(json.dumps({"texts": texts, "compiled_in": {}}))
    return path


def _text(data: bytes, **kw) -> dict:
    text = {"wheel": "w 1.0", "inside": ["venv/x.so"], "component": "Lib (in w)", "version": "1.0", "version_from": "test", "licence": "MIT",
            "file": "LICENSE", "url": "https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/LICENSE", "size": len(data),
            "sha256": tp.sha256_bytes(data), "notice": False, "pin": "a" * 40}
    text.update(kw)
    return text


def _run(tmp_path: Path, texts: list[dict], answers: dict):
    found, unresolved = [], []
    tp._collect_upstream(lambda url: answers.get(url), _input(tmp_path, texts), lambda entry, data: found.append((entry, data)), unresolved)
    return found, unresolved


def test_collect_fetches_the_file_checks_it_and_keeps_the_cut(tmp_path) -> None:
    whole = b"// header\n" + MIT + b"\nint main(void);\n"
    count = len(tp.sed_lines(MIT)) + 1
    cut = {"from_line": 2, "to_line": 1 + count, "file_sha256": tp.sha256_bytes(whole), "file_size": len(whole)}
    kept = tp.apply_cut(whole, cut, "x")
    text = _text(kept, cut=cut, file="src/x.h", url="https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/src/x.h")
    found, _ = _run(tmp_path, [text], {text["url"]: whole})
    assert found[0][1] == kept and found[0][0]["cut"] == cut and found[0][0]["text_of"] == ["MIT"]
    wrong = _text(kept, cut={**cut, "from_line": 3}, url=text["url"], file="src/x.h")
    with pytest.raises(tp.ThirdPartyError, match="not those of upstream-texts.json"):
        _run(tmp_path, [wrong], {text["url"]: whole})
    other = _text(kept, cut={**cut, "file_sha256": "0" * 64}, url=text["url"], file="src/x.h")
    with pytest.raises(tp.ThirdPartyError, match="not the one of the cut"):
        _run(tmp_path, [other], {text["url"]: whole})


# -- tarball pins, zip archives, runtime parts ---------------------------------------------------------------------------------

def _archive(tmp_path: Path, name: str, members: dict[str, bytes], mode: str = "w:gz") -> bytes:
    path = tmp_path / name
    base.tar_gz("lib-1.0", members, path, mode)
    return path.read_bytes()


def _tarball_text(data: bytes, blob: bytes, url: str, **kw) -> dict:
    tarball = {"url": url, "size": len(blob), "sha256": tp.sha256_bytes(blob), "member": "lib-1.0/COPYING"}
    text = _text(data, url=url, file="COPYING", read_from="tarball", tarball=tarball, pin_kind="tarball", pin=tarball["sha256"],
                 no_git_reason="released as tarballs only")
    text.update(kw)
    return text


def test_a_source_without_git_is_pinned_by_the_sha256_of_its_archive_and_read_from_it(tmp_path) -> None:
    blob = _archive(tmp_path, "a.tar.gz", {"COPYING": MIT})
    url = "https://www.bytereef.org/software/x/lib-1.0.tar.gz"
    text = _tarball_text(MIT, blob, url)
    found, _ = _run(tmp_path, [text], {url: blob})
    entry = found[0][0]
    assert entry["pin_kind"] == "tarball" and entry["pin"] == tp.sha256_bytes(blob) and entry["source"]["tarball"]["sha256"] == entry["pin"]
    assert tp.pin_problems("x", entry) == [] and tp.commit_problems("x", entry) == []


def test_a_tarball_pin_that_is_not_the_sha256_of_the_tarball_stops_the_input_and_cover(tmp_path) -> None:
    blob = _archive(tmp_path, "a.tar.gz", {"COPYING": MIT})
    url = "https://www.bytereef.org/software/x/lib-1.0.tar.gz"
    for pin in ("c" * 64, "a" * 40, None, 5):
        text = _tarball_text(MIT, blob, url, pin=pin)
        assert tp.pin_problems("x", text)
        with pytest.raises(tp.ThirdPartyError, match="pin"):
            tp.load_upstream(_input(tmp_path, [text]))
    assert tp.pin_problems("x", _tarball_text(MIT, blob, url, no_git_reason=""))
    assert tp.pin_problems("x", _tarball_text(MIT, blob, url, pin_kind="fossil"))
    with pytest.raises(tp.ThirdPartyError, match="read from the tarball"):
        tp.load_upstream(_input(tmp_path, [_tarball_text(MIT, blob, url, read_from=None)]))
    ok = tp.pin_problems("x", _tarball_text(MIT, blob, url))
    assert ok == []


def test_a_zip_archive_is_read_member_by_member(tmp_path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("metal-cpp/LICENSE.txt", APACHE)
        archive.writestr("metal-cpp/README.md", b"x")
    blob = buffer.getvalue()
    assert tp.read_zip_member(blob, "metal-cpp/LICENSE.txt", "z") == APACHE
    assert tp.read_archive_member(blob, "https://developer.apple.com/metal/cpp/files/metal-cpp_26.zip", "metal-cpp/LICENSE.txt", "z") == APACHE
    with pytest.raises(tp.ThirdPartyError, match="has no member"):
        tp.read_zip_member(blob, "metal-cpp/NOTICE", "z")
    with pytest.raises(tp.ThirdPartyError, match="not a zip"):
        tp.read_zip_member(b"not a zip", "x", "z")
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr("../x", b"x")
        archive.writestr("a/LICENSE", MIT)
    with pytest.raises(tp.ThirdPartyError, match="unsafe"):
        tp.read_zip_member(evil.getvalue(), "a/LICENSE", "z")
    url = "https://developer.apple.com/metal/cpp/files/metal-cpp_26.zip"
    text = _tarball_text(APACHE, blob, url, licence="Apache-2.0", downloaded="2026-12-18")
    text["tarball"]["member"] = "metal-cpp/LICENSE.txt"
    found, _ = _run(tmp_path, [text], {url: blob})
    assert found[0][1] == APACHE and found[0][0]["downloaded"] == "2026-12-18"


def test_a_text_has_a_wheel_or_a_runtime_part_and_a_runtime_part_needs_its_folder(tmp_path) -> None:
    runtime_part = {"name": "cpython", "version": "3.12.16"}
    text = _text(MIT, runtime_part=runtime_part)
    del text["wheel"]
    tp.load_upstream(_input(tmp_path, [text]))
    with pytest.raises(tp.ThirdPartyError, match="wheel or a runtime_part"):
        tp.load_upstream(_input(tmp_path, [dict(text, wheel="w 1.0")]))
    with pytest.raises(tp.ThirdPartyError, match="wheel or a runtime_part"):
        tp.load_upstream(_input(tmp_path, [{k: v for k, v in text.items() if k != "runtime_part"}]))
    runtime = tmp_path / "runtime"
    assert "no python/cpython-3.12.16" in tp.owner_problem(runtime, ("runtime_part", "cpython 3.12.16"))
    (runtime / "python/cpython-3.12.15-macos-aarch64-none").mkdir(parents=True)
    assert "upstream texts are for cpython 3.12.16, the tree has cpython-3.12.15-macos-aarch64-none" in tp.owner_problem(runtime, ("runtime_part", "cpython 3.12.16"))
    (runtime / "python/cpython-3.12.16-macos-aarch64-none").mkdir()
    assert tp.owner_problem(runtime, ("runtime_part", "cpython 3.12.16")) is None
    assert "not a known part" in tp.owner_problem(runtime, ("runtime_part", "ruby 3.3"))


def test_the_new_fingerprints_know_their_texts() -> None:
    assert "LGPL-2.0" in tp.identify(b"GNU LIBRARY GENERAL PUBLIC LICENSE\n Version 2, June 1991\n")
    assert "TCL" in tp.identify(b"The authors hereby grant permission to use, copy, modify, distribute, and license this software and its documentation for any purpose")
    assert "libpng-2.0" in tp.identify(b"PNG Reference Library License version 2\n")
    assert "bzip2-1.0.6" in tp.identify(b'This program, "bzip2", the associated library "libbzip2"... The origin of this software must not be misrepresented')


# -- the committed input and index ----------------------------------------------------------------------------------------------

def test_every_committed_text_has_a_full_pin_or_a_tarball_pin_and_an_allowed_https_host() -> None:
    document = spec()
    assert len(document["texts"]) == 81
    for text in document["texts"]:
        assert tp.pin_problems(text["component"], text) == [], text["component"]
        host = text["url"].split("/")[2]
        assert text["url"].startswith("https://") and host in tp.ALLOWED_HOSTS, text["url"]
        if text.get("pin_kind") == "tarball":
            assert text["read_from"] == "tarball" and text["no_git_reason"] and text["pin"] == text["tarball"]["sha256"] and len(text["pin"]) == 64
        else:
            assert tp.COMMIT.fullmatch(text["pin"]), text["component"]
            if "raw.githubusercontent.com" in text["url"]:
                assert text["pin"] in text["url"], text["url"]
        assert ("wheel" in text) != ("runtime_part" in text)


def test_the_cpython_incorporated_software_section_is_the_cut_of_license_rst() -> None:
    text = text_of("CPython incorporated software (in libpython)")
    assert text["cut"] == {"from_line": 298, "to_line": 1105, "file_sha256": "341832873fd316a37927e79385093fbbfd40a467428480835fe435a80cadf4e5", "file_size": 54130}
    assert text["sha256"] == "d4f3b2147ce2d4b6a4671b208523669923778b9a3f609aab753c41d34540698a" and text["size"] == 38036
    assert text["url"] == "https://raw.githubusercontent.com/python/cpython/2c2462afc5d978d31f3d073001fc202d269917ff/Doc/license.rst"
    assert text["pin"] == "2c2462afc5d978d31f3d073001fc202d269917ff" and text["pin_tag_object"] == "0faab99157caf193e238b566bb207aeda2b47afa" and text["pin_tag"] == "v3.12.16"
    assert text["licence"] == "LicenseRef-CPython-incorporated-software" and "per-library entries are the texts that apply" in text["note"]
    assert text["runtime_part"] == {"name": "cpython", "version": "3.12.16"}
    entry = entry_of("CPython incorporated software (in libpython)")
    data = (COMMITTED / entry["path"]).read_bytes()
    assert len(tp.sed_lines(data)) == 808 and tp.sha256_bytes(data) == text["sha256"] and entry["cut"] == text["cut"]


def test_libcxx_fp16_metal_cpp_and_the_other_pins_of_the_brief() -> None:
    cxx = text_of("libc++ (in torchvision)")
    assert cxx["pin"] == "7a941dfb2877a0b8cf30323fefa85ad019e0b0f5" and cxx["pin_tag"] == "llvmorg-23.1.4" and cxx["pin_tag_object"] == "f2c432f21b5e6f96157b1720857b472dc487fa49"
    assert cxx["version"] == "23.1.x (patch level not determined)" and cxx["size"] == 16703 and len(cxx["same_text_at"]) == 9
    assert cxx["sha256"] == "539dd7aed86e8a4f12cbdd0e6c50c189c7d74847e4fecc64ce2c6ee3a01da38b"
    assert text_of("libc++ (in torchaudio)")["sha256"] == cxx["sha256"]
    fp16 = text_of("FP16 (in libmlx's gguflib)")
    assert fp16["version"] == "not determined" and fp16["pin"] == "782eea126dc5c755827be751a099eb01826175cf"
    assert "ba1d31f5eed2eb4a69e4dea3870a68c7c95f998f" in fp16["note"] and "bd4ecbda94c5108712a238e276252819b384f4cb" in fp16["note"]
    metal = text_of("metal-cpp (in libmlx)")
    assert metal["downloaded"] == "2026-12-18" and metal["note"] == "not pinned by mlx" and metal["pin"].startswith("4df3c078") and metal["pin"].endswith("a3a4")
    assert metal["tarball"]["url"].endswith("metal-cpp_26.zip") and metal["tarball"]["member"] == "metal-cpp/LICENSE.txt"
    assert text_of("PortAudio")["note"].endswith("(sha256 47efbf42c77c19a05d22e627d42873e991ec0c1357219c0d74ce6a2948cb2def)")
    assert not [t for t in spec()["texts"] if "snapshot" in t["component"].lower()]
    for name in ("expm1f Metal kernel (in libmlx and mlx.metallib)", "cexpf Metal kernel (in libmlx and mlx.metallib)"):
        item = text_of(name)
        assert item["inside"][-1].endswith("mlx/lib/mlx.metallib") and item["note"] == "mlx.metallib was not examined; listed because the kernels are compiled into it"
        assert item["cut"]["file_sha256"] and tp.upstream_words_ok(item, (COMMITTED / entry_of(name)["path"]).read_bytes())


def test_the_public_suffix_list_has_the_mpl_text_and_shares_its_file_with_option_ext() -> None:
    entry = entry_of("Public Suffix List (in Tcl 9.0.5's cookiejar)")
    assert entry["licence"] == "MPL-2.0" and entry["sha256"] == "66a3107d5ad6a058aab753eaac2047ccb2ed0e39465dd0fe5844da3e300d5172" and entry["size"] if "size" in entry else True
    assert entry["mpl_source_form"] == "the file itself (public_suffix_list.dat.gz); its header names MPL-2.0 and its URL" and entry["notice_table"] == "MPL"
    assert entry["pin"] == "d55ac0cfb7319178f9a0fa26a12a5d259a553226" and entry["version"] == "as shipped in Tcl 9.0.5 (the list states no version)"
    assert entry["inside"] == [f"{PY}/lib/tcl9.0/cookiejar0.2/public_suffix_list.dat.gz"]
    option_ext = [e for e in committed() if e["component"] == "option-ext" and e["sha256"] == entry["sha256"]]
    assert option_ext and all(e["path"] == entry["path"] for e in option_ext) and entry["path"].startswith("crates/option-ext-0.2.0/")


def test_alac_and_the_intel_itt_texts_of_the_brief() -> None:
    alac = entry_of("ALAC (in libsndfile)")
    assert alac["licence"] == "Apache-2.0" and alac["sha256"] == "a337314dd82d26791112c1e5a85725b2eb92f5b7e6f9102fa4eaa2903f77518f" and alac["version"] == "not determined"
    assert alac["pin"] == "c38887c5c5e64a4b31108733bd79ca9b2496d987" and "APSL 2.0" in alac["note"] and "2b3810237b71d58aa249168748c600afdc82a8e4" in alac["version_from"]
    itt = entry_of("Intel ITT API (in libtorch_cpu and libomp)")
    assert itt["licence"] == "GPL-2.0-only OR BSD-3-Clause" and itt["chosen"] == "BSD-3-Clause" and itt["pin"] == "0c57540822deb5dae43bef6c1cc9b3be4772a033"
    assert [i.rsplit("/", 1)[-1] for i in itt["inside"]] == ["libtorch_cpu.dylib", "libomp.dylib"]
    xbyak = text_of("Xbyak_aarch64 (in oneDNN 3.14.1, in libtorch_cpu)")
    assert xbyak["cut"]["from_line"] == 303 and xbyak["cut"]["to_line"] == 497 and xbyak["size"] == 10812 and xbyak["pin"] == "a190d4ab9b001e930d91a9c323089602b6c3d730"
    assert xbyak["sha256"] == "8b7a8e1ff2d5aeb6be43cfe9c7cc95d45392fc0c5b7c9d5590c1de6db687f703"
    kleidi = text_of("KleidiAI (in libtorch_cpu)")
    assert kleidi["pin"] == "f68e4feebff1599632cdd900d1acf3ba9808aece" and kleidi["version"].startswith("commit f68e4feebff1599632cdd900d1acf3ba9808aece (") and kleidi["sha256"].startswith("074e6e32") and "610 files under kai/" in kleidi["note"]
    dlpack = text_of("DLPack (in libtorch_cpu and libtorch_python)")
    assert dlpack["pin"] == "84d107bf416c6bab9ae68ad285876600d230490d" and dlpack["size"] == 11345 and "modified copy" in dlpack["version_from"]
    assert all(t["wheel"] == "torch 2.16.0.dev20261130" for t in (xbyak, kleidi, dlpack))


# -- compiler_builtins (item 1) ----------------------------------------------------------------------------------------------------

def _cb() -> list[dict]:
    return [e for e in committed() if e["kind"] == "rust-std" and e["component"] == "compiler_builtins" and e["file"] in tp.COMPILER_BUILTINS_TEXTS]


def test_compiler_builtins_has_its_two_texts_for_all_eight_toolchains_and_compliances_words() -> None:
    found = _cb()
    assert {e["file"] for e in found} == set(tp.COMPILER_BUILTINS_TEXTS)
    sizes = {e["file"]: e for e in found}
    assert sizes["library/compiler-builtins/LICENSE.txt"]["sha256"].startswith("ab6eec6caf0fa577")
    assert sizes["library/compiler-builtins/libm/LICENSE.txt"]["sha256"].startswith("3823dda7cf046602")
    assert len((COMMITTED / sizes["library/compiler-builtins/LICENSE.txt"]["path"]).read_bytes()) == 15078
    assert len((COMMITTED / sizes["library/compiler-builtins/libm/LICENSE.txt"]["path"]).read_bytes()) == 14088
    for entry in found:
        assert entry["link_caveat"] == "may be linked; not provable in stripped modules"
        assert entry["listed_by"].startswith("in the target's rust-std component (rust-std 1.92.0, ") and "linked" not in entry["listed_by"]
        assert [t["version"] for t in entry["toolchains"]] == ["1.92.0", "1.95.0", "1.97.1", "1.98.1", "1.99.0", "1.99.1", "1.100.0", "1.100.1"]
        assert all(t["url"].startswith("https://static.rust-lang.org/dist/") and len(t["xz_hash"]) == 64 for t in entry["source"]["tarballs"])
        assert tp.commit_problems("x", entry) == []


def _cb_problems(tmp_path: Path, change) -> list[str]:
    entries = copy.deepcopy(committed())
    change(entries)
    doc = std.document()
    version, item = std.first_toolchain(doc)
    return [p for p in std._problems(tmp_path, doc, entries, item["commit"]) if "compiler_builtins" in p]


def test_the_committed_compiler_builtins_entries_pass_cover(tmp_path) -> None:
    assert _cb_problems(tmp_path, lambda entries: None) == []


@pytest.mark.parametrize("relative", list(("library/compiler-builtins/LICENSE.txt", "library/compiler-builtins/libm/LICENSE.txt")))
def test_compiler_builtins_without_one_of_its_texts_fails_cover(tmp_path, relative) -> None:
    problems = _cb_problems(tmp_path, lambda entries: entries.__setitem__(slice(None), [e for e in entries if e.get("file") != relative or e["component"] != "compiler_builtins"]))
    assert any(f"0 rust-std entries for {relative}" in p for p in problems)


def test_compiler_builtins_without_the_field_or_with_other_words_fails_cover(tmp_path) -> None:
    for value in (None, "linked", "may be linked"):
        def change(entries, value=value):
            for entry in entries:
                if entry.get("component") == "compiler_builtins" and "link_caveat" in entry:
                    entry.pop("link_caveat") if value is None else entry.update(link_caveat=value)
        assert any("needs link_caveat" in p for p in _cb_problems(tmp_path / str(value), change))


def test_compiler_builtins_with_the_wrong_tarball_or_listed_by_fails_cover(tmp_path) -> None:
    def tarball(entries):
        for entry in entries:
            if entry.get("component") == "compiler_builtins" and "link_caveat" in entry:
                next(t for t in entry["source"]["tarballs"] if t["version"] == "1.99.1")["xz_hash"] = "0" * 64
    assert any("does not name the rust-src tarball" in p for p in _cb_problems(tmp_path / "a", tarball))

    def listed(entries):
        for entry in entries:
            if entry.get("component") == "compiler_builtins" and "link_caveat" in entry:
                entry["listed_by"] = "linked into the module"
    assert any("listed_by" in p for p in _cb_problems(tmp_path / "b", listed))


# -- cover of the upstream entries and the compiled-in lists ---------------------------------------------------------------------------

def test_the_committed_upstream_entries_and_compiled_in_lists_pass_cover(tmp_path) -> None:
    assert problems_of(fake_runtime(tmp_path)) == []


def test_the_committed_index_has_the_new_counts() -> None:
    entries = upstream_entries()
    assert len(entries) == 81
    assert all(e["source"]["kind"] == "upstream" and e["source"]["url"] for e in entries)
    assert all(e["path"].startswith(("upstream/", "crates/", "native/")) for e in entries)


def test_a_wrong_cut_line_is_found_by_cover_and_by_collect(tmp_path) -> None:
    runtime = fake_runtime(tmp_path)
    for field, value in (("from_line", 299), ("to_line", 1104)):
        path = with_input(tmp_path / field, lambda d: next(t for t in d["texts"] if t["component"].startswith("CPython incorporated")).get("cut").update({field: value}))
        problems = problems_of(runtime, upstream=path)
        assert any("the cut of the index is" in p for p in problems)
    entries = copy.deepcopy(committed())
    for e in entries:
        if e.get("cut") and e["cut"]["from_line"] == 298:
            e["cut"]["to_line"] = 1104
    problems = problems_of(runtime, entries)
    assert any("the cut of the index is" in p for p in problems)
    assert any("the cut is lines 298-1104 (807 lines), the stored text has 808" in p for p in problems)


def test_a_stored_text_with_another_number_of_lines_than_its_cut_fails_cover(tmp_path) -> None:
    folder = tmp_path / "folder"
    shutil.copytree(COMMITTED, folder)
    entry = entry_of("CPython incorporated software (in libpython)")
    target = folder / entry["path"]
    target.write_bytes(target.read_bytes() + b"one more line\n")
    problems = tp.upstream_problems(fake_runtime(tmp_path), folder, committed(), UPSTREAM)
    assert any("the stored text has 809" in p for p in problems)
    assert any(entry["path"] in p and "sha256 differs" in p for p in tp.check(folder))


def test_a_tarball_pin_that_is_not_the_archives_sha256_fails_cover(tmp_path) -> None:
    entries = copy.deepcopy(committed())
    for e in entries:
        if e.get("component") == "bzip2 (in _bz2)":
            e["pin"] = "c" * 64
    assert any("bzip2" in p and "is not the sha256 of the tarball" in p for p in problems_of(fake_runtime(tmp_path), entries))
    entries = copy.deepcopy(committed())
    for e in entries:
        if e.get("component") == "bzip2 (in _bz2)":
            e.pop("no_git_reason")
    assert any("bzip2" in p and "needs no_git_reason" in p for p in problems_of(fake_runtime(tmp_path / "b"), entries))


def test_a_runtime_part_whose_version_differs_from_the_tree_stops_cover(tmp_path) -> None:
    problems = problems_of(fake_runtime(tmp_path, cpython="3.12.17"))
    assert any("upstream texts are for cpython 3.12.16, the tree has cpython-3.12.17-macos-aarch64-none" in p for p in problems)
    assert sum("upstream texts are for cpython 3.12.16" in p for p in problems) >= 20


def test_a_torch_dist_info_of_another_version_stops_cover(tmp_path) -> None:
    problems = problems_of(fake_runtime(tmp_path, torch="2.17.0"))
    assert any("upstream texts are for torch 2.16.0.dev20261130, the tree has torch 2.17.0" in p for p in problems)


def test_the_public_suffix_list_without_mpl_source_form_or_notice_table_fails_cover(tmp_path) -> None:
    for field in ("mpl_source_form", "notice_table"):
        entries = copy.deepcopy(committed())
        for e in entries:
            if e.get("component", "").startswith("Public Suffix List"):
                e.pop(field)
        assert any("Public Suffix List" in p and "needs mpl_source_form" in p for p in problems_of(fake_runtime(tmp_path / field), entries))


def test_an_or_with_a_gpl_option_needs_chosen_and_its_text(tmp_path) -> None:
    entries = copy.deepcopy(committed())
    for e in entries:
        if e.get("component", "").startswith("Intel ITT API"):
            e.pop("chosen")
    assert any("Intel ITT API" in p and "no single chosen licence" in p for p in problems_of(fake_runtime(tmp_path), entries))
    entries = copy.deepcopy(committed())
    for e in entries:
        if e.get("component", "").startswith("Intel ITT API"):
            e["chosen"] = "GPL-2.0-only"
    assert any("Intel ITT API" in p and "chosen" in p for p in problems_of(fake_runtime(tmp_path / "b"), entries))


def _list(tmp_path: Path, change) -> list[str]:
    return problems_of(fake_runtime(tmp_path), upstream=with_input(tmp_path, change))


def test_a_compiled_in_part_without_a_text_fails_cover(tmp_path) -> None:
    def drop(document):
        document["texts"] = [t for t in document["texts"] if t["component"] != "bzip2 (in _bz2)"]
    problems = problems_of(fake_runtime(tmp_path), [e for e in committed() if e["component"] != "bzip2 (in _bz2)"], with_input(tmp_path, drop))
    assert any("bzip2" in p and "the index has no upstream entry" in p for p in problems)

    def invent(document):
        document["compiled_in"]["cpython 3.12.16 _bz2.cpython-312-darwin.so"]["parts"].append(
            {"part": "invented", "component": "Invented (in _bz2)", "text": "upstream", "checked_by": "x"})
    assert any("Invented" in p and "the index has no upstream entry" in p for p in _list(tmp_path / "i", invent))


def test_a_part_with_no_text_needs_its_why_and_a_wheel_text_its_named_as(tmp_path) -> None:
    def no_why(document):
        for part in document["compiled_in"]["cpython 3.12.16 _sqlite3.cpython-312-darwin.so"]["parts"]:
            part.pop("why")
    assert any("text is 'none' and says no why" in p for p in _list(tmp_path / "a", no_why))

    def wrong_name(document):
        part = next(p for p in document["compiled_in"]["torch 2.16.0.dev20261130"]["parts"] if p["part"] == "onnx")
        part["named_as"] = "a name the text does not have"
    assert any("onnx" in p and "does not contain 'a name the text does not have'" in p for p in _list(tmp_path / "b", wrong_name))


def test_an_upstream_part_named_as_a_string_the_entry_does_not_carry_fails_cover(tmp_path) -> None:
    def wrong(document):
        part = next(p for p in document["compiled_in"]["cpython 3.12.16 libpython3.12.dylib"]["parts"] if p["part"] == "CPython incorporated software")
        part["named_as"] = "Python licences"
    assert any("named_as 'Python licences' is not in the name" in p for p in _list(tmp_path, wrong))
    right = next(p for p in spec()["compiled_in"]["cpython 3.12.16 libpython3.12.dylib"]["parts"] if p["part"] == "CPython incorporated software")
    assert right["named_as"] == "CPython incorporated software"


def test_a_file_of_a_folder_binary_that_is_not_listed_fails_cover_and_an_empty_part_needs_its_why(tmp_path) -> None:
    runtime = fake_runtime(tmp_path)
    (runtime / SITE / "torch/lib/libnew.dylib").write_bytes(b"x")
    assert any("libnew.dylib is neither a part nor open" in p for p in problems_of(runtime))

    def no_why(document):
        document["compiled_in"]["torch 2.16.0.dev20261130"]["empty"][0]["why"] = ""
    assert any("an empty part needs a binary of the tree and why" in p for p in _list(tmp_path / "w", no_why))


def test_the_compiled_in_lists_of_the_brief_name_their_parts() -> None:
    lists = spec()["compiled_in"]
    names = {key: {p["part"] for p in item["parts"]} for key, item in lists.items()}
    assert {"OpenSSL", "CPython incorporated software"} == names["cpython 3.12.16 libpython3.12.dylib"]
    assert {"Tcl", "zlib", "libtommath"} == names["cpython 3.12.16 libtcl9.0.dylib"] and {"Tk"} == names["cpython 3.12.16 libtcl9tk9.0.dylib"]
    for key in ("pyexpat", "_ctypes", "_decimal", "_bz2", "_lzma", "_sqlite3", "_sha2", "_md5", "_sha1", "_sha3"):
        assert f"cpython 3.12.16 {key}.cpython-312-darwin.so" in lists
    sqlite = lists["cpython 3.12.16 _sqlite3.cpython-312-darwin.so"]["parts"][0]
    assert sqlite["text"] == "none" and "public domain" in sqlite["why"]
    sf = {p["part"]: p for p in lists["soundfile 0.14.0"]["parts"]}
    assert set(sf) == {"libsndfile", "GSM 06.10", "FLAC", "libvorbis", "Opus", "libogg", "mpg123", "LAME", "ALAC", "G72x"}
    assert sf["G72x"]["text"] == "none" and "no licence notice" in sf["G72x"]["why"]
    assert {p["part"] for p in lists["sounddevice 0.5.6"]["parts"]} == {"PortAudio"}
    assert {p["part"] for p in lists["torchvision 0.30.0.dev20261130"]["parts"]} == {"libjpeg-turbo", "libpng", "libwebp", "libsharpyuv", "zlib", "libc++"}
    assert {p["part"] for p in lists["torchaudio 2.11.0.dev20261130"]["parts"]} == {"libc++"}
    mlx = lists["mlx-metal 0.32.5"]["parts"]
    in_mlx = {p["part"] for p in mlx if p["binary"].endswith("libmlx.dylib")}
    assert in_mlx == {"mlx", "nlohmann/json", "fmt", "gguflib", "FP16", "metal-cpp", "pocketfft", "expm1f", "cexpf"}
    assert {p["part"] for p in mlx if p["binary"].endswith("libjaccl.dylib")} == {"nlohmann/json"}
    assert {p["part"] for p in mlx if p["binary"].endswith("mlx.metallib")} == {"expm1f", "cexpf"}
    torch = lists["torch 2.16.0.dev20261130"]
    assert {e["binary"].rsplit("/", 1)[-1] for e in torch["empty"]} == {"libtorch.dylib", "libtorch_global_deps.dylib", "libshm.dylib"}
    assert "link stub, no symbols" in torch["empty"][0]["why"] and "nothing third-party" in torch["empty"][2]["why"]
    ska = [p for p in torch["parts"] if p["part"] == "ska::flat_hash_map"]
    assert ska and all(p["text"] == "none" and p["why"] == "Boost Software License 1.0: no notice duty for object code" for p in ska)
    header_only = [p for p in torch["parts"] if p["part"] in ("FP16", "FXdiv", "psimd")]
    assert len(header_only) == 3 and all(p["checked_by"] == "header-only; may be compiled in, not provable" for p in header_only)
    upstream_parts = {p["component"] for p in torch["parts"] if p["text"] == "upstream"}
    assert upstream_parts == {"Xbyak_aarch64 (in oneDNN 3.14.1, in libtorch_cpu)", "KleidiAI (in libtorch_cpu)", "Intel ITT API (in libtorch_cpu and libomp)",
                              "DLPack (in libtorch_cpu and libtorch_python)"}
    omp = [p for p in torch["parts"] if p["binary"].endswith("libomp.dylib")]
    assert {p["part"] for p in omp} == {"LLVM OpenMP runtime", "Intel ITT API"} and any(p["text"].endswith("third_party/llvm-openmp/LICENSE.txt") for p in omp)


def test_a_text_from_an_ignored_folder_is_stored_flat() -> None:
    assert tp.stored_name("dist/LICENSE.txt") == "dist-LICENSE.txt"
    assert tp.stored_name("expat/COPYING") == "expat/COPYING" and tp.stored_name("COPYING") == "COPYING"
    hacl = [e for e in committed() if e.get("file") == "dist/LICENSE.txt"]
    assert hacl and all(e["path"].endswith("/dist-LICENSE.txt") or "/dist/" not in e["path"] for e in hacl)


def test_no_path_of_the_committed_index_is_git_ignored_or_untracked() -> None:
    import shutil
    import subprocess
    top = subprocess.run(["git", "-C", str(MAC), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False) if shutil.which("git") else None
    if top is None or top.returncode != 0:
        pytest.skip("no git checkout here: nothing to ask git about")
    root = Path(top.stdout.strip())
    paths = sorted({(COMMITTED / e["path"]).relative_to(root).as_posix() for e in committed() if e.get("path")})
    ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "--stdin"], input="\n".join(paths), capture_output=True, text=True, check=False)
    assert ignored.stdout.split() == [], f"git ignores {ignored.stdout.split()[:5]}"
    tracked = set(subprocess.run(["git", "-C", str(root), "ls-files", "--", COMMITTED.relative_to(root).as_posix()], capture_output=True, text=True, check=True).stdout.split("\n"))
    assert [p for p in paths if p not in tracked][:5] == []
