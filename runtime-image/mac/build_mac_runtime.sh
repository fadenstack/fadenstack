#!/bin/bash
# Build the Fadenstack Mac runtime (vLLM-Metal) as a relocatable tree and pack it
# into an OCI carrier image. Runs on an Apple Silicon Mac, locally or in CI.
#
#   build_mac_runtime.sh [--out DIR] [--deps DIR] [--tag TAG] [--repo REPO] [--load]
#                        [--release [--inputs-model DIR] --manual-check FILE [--manual-check FILE]...]
#
#   --out     work and output directory (default: ./build)
#   --deps    a directory of the mirrored wheels and archives to use before downloading
#             (e.g. collect_deps.py output); each is still checked by sha256
#   --tag     image tag (default: vllm0.35.0-metal0.35.0-1)
#   --repo    image repository (default: ghcr.io/fadenstack/mac-runtime-arm64)
#   --load    also `docker load` the OCI tar into the local Docker (never pushes)
#   --release a release build on a workstation (built on a workstation, not on CI; no build
#             provenance). Refuses to start unless the source is a git checkout with a clean tree,
#             the output folder does not exist yet, FileVault is on and no system update is pending.
#             Writes the build host and the file list into RUNTIME-MANIFEST.json and
#             $OUT/release-record.json (release_record.py). Also runs engine_check_inputs.py on the built
#             engine and stops when it fails or was not run.
#   --inputs-model  a local model snapshot folder for that engine check (--release needs it; nothing is downloaded)
#   --manual-check  a JSON file with the hand check of the Rust standard library (release_record.py has the form);
#             repeatable. --release needs at least one and refuses to start (exit 2) unless the given checks are
#             valid and together name every version of the rust_toolchains table of native-libraries.json. Without
#             --release the option is refused (exit 2). The release record stores the checks.
#
# Sources: PyPI by exact version, and the wheels and archives in deps.json only from the
# mac-runtime-deps-<n> prerelease on fadenstack/fadenstack, verified by sha256
# (fetch_deps.py). No nightly index, git remote or other release is read.
#
# vllm-metal is the official wheel. The build patches it after install with vLLM's
# text watermark (vllm_metal_patch.py, patches/): only onto the exact official files,
# without fuzz, and the result is checked by sha256. RUNTIME-MANIFEST.json names the
# wheel and patch sha256 under ``patches`` and, only then, the ``text_watermark``
# capability.
#
# The same tool applies the text-and-images-only sets (patches/inputs/) to vllm and
# vllm-metal after the watermark patch; the build first removes torchcodec, orjson,
# Pillow's JPEG 2000 plugin and CPython's _uuid (native_swaps.py remove) and smoke_inputs.py checks the tree.
# Its record is $OUT/inputs-patch.json.
#
# One more set in patches/inputs/ is for the official transformers wheel (apply-code): loading code
# from a model repository or a model folder raises, whatever trust_remote_code says. Its record is
# $OUT/code-patch.json; smoke_inputs.py checks it and RUNTIME-MANIFEST.json names it under ``patches``.
#
# Never pushes. The release workflow pushes the OCI tar it produces.
#
# Layout of the image layer (what the agent extracts):
#   runtime/python/            sha256-pinned CPython 3.12.16 (python-build-standalone)
#   runtime/venv/              relocatable venv, installed from requirements-lock.txt
#   runtime/licenses/          the licence texts that no dist-info carries (third-party/, index.json)
#   runtime/RUNTIME-MANIFEST.json
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$PWD/build"
DEPS=""
TAG="vllm0.35.0-metal0.35.0-1"
REPO="ghcr.io/fadenstack/mac-runtime-arm64"
LOAD=0
RELEASE=0
INPUTS_MODEL=""
CHECK_ARGS=()
PYTHON_VERSION="3.12.16"
# The oldest macOS the runtime supports (RUNTIME-MANIFEST min_os_version). Wheels are
# chosen for it, not for the build host: on a newer host uv would otherwise pick wheels
# (mlx, mlx-metal) that do not load on this macOS. 27.0: the macOS the runtime is tested on.
MIN_MACOS="27.0"

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    --deps) DEPS="$2"; shift 2 ;;
    --tag) TAG="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --load) LOAD=1; shift ;;
    --release) RELEASE=1; shift ;;
    --inputs-model) INPUTS_MODEL="$2"; shift 2 ;;
    --manual-check) CHECK_ARGS+=(--manual-check "$2"); shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

[ "$RELEASE" = 1 ] || [ ${#CHECK_ARGS[@]} -eq 0 ] || { echo "--manual-check needs --release" >&2; exit 2; }

if [ "$RELEASE" = 1 ]; then
  # Before anything is created: a clean git checkout, a fresh output folder, the host record.
  [ -d "$INPUTS_MODEL" ] || { echo "--release needs --inputs-model <local model snapshot folder> for the engine input check" >&2; exit 2; }
  command -v git >/dev/null || { echo "git is required for --release" >&2; exit 2; }
  [ ${#CHECK_ARGS[@]} -gt 0 ] || { echo "--release needs --manual-check <file>: the hand check of the Rust standard library" >&2; exit 2; }
  python3 -I -B "$HERE/release_record.py" check-manual "${CHECK_ARGS[@]}" || exit 2
  python3 -I -B "$HERE/release_record.py" preflight --repo "$HERE/../.." --out "$OUT" \
    --script "$HERE/build_mac_runtime.sh" --mac-dir "$HERE" || exit 2
fi

[ "$(uname -s)/$(uname -m)" = "Darwin/arm64" ] || { echo "needs an Apple Silicon Mac" >&2; exit 2; }
command -v uv >/dev/null || { echo "uv is required" >&2; exit 2; }
command -v patch >/dev/null || { echo "patch is required" >&2; exit 2; }
# The smoke test runs the tree on this Mac, so the host must be at least the target.
HOST_MACOS="$(sw_vers -productVersion)"
[ "${HOST_MACOS%%.*}" -ge "${MIN_MACOS%%.*}" ] || { echo "macOS $HOST_MACOS is below the runtime's minimum $MIN_MACOS" >&2; exit 2; }

STAGE="$OUT/stage"
RT="$STAGE/runtime"
rm -rf "$STAGE"
rm -f "$OUT/vllm-metal-patch.json" "$OUT/inputs-patch.json" "$OUT/code-patch.json" "$OUT/native-swaps.json" "$OUT/import-scan.json" "$OUT/removed-scripts.json"   # records come from this build
mkdir -p "$RT"
# The unpacker resolves the interpreter before the stage guard.
RT="$(cd "$RT" && pwd -P)"

# Keep the build off the user's caches and home: what goes into the image is
# only what the lock names.
export UV_CACHE_DIR="${UV_CACHE_DIR:-$OUT/uv-cache}"   # locally: the cache Gate 0d resolved from
export UV_NO_CONFIG=1

echo "== mirrored wheels and archives (sha256-pinned)"
WHEELS="$OUT/wheels"
python3 -I "$HERE/fetch_deps.py" "$WHEELS" ${DEPS:+--from "$DEPS"}

echo "== python $PYTHON_VERSION"
PY="$(python3 -I "$HERE/native_swaps.py" unpack-python "$WHEELS" "$RT/python/cpython-$PYTHON_VERSION-macos-aarch64-none")"
case "$PY" in "$RT/python/"*) ;; *) echo "python resolved outside the stage: $PY" >&2; exit 1 ;; esac
# Drift check before the long install: the pinned vllm-metal needs its patch set.
"$PY" -I -B "$HERE/vllm_metal_patch.py" check

echo "== venv"
uv venv --relocatable --seed --python "$PY" "$RT/venv"
# The interpreter symlink must be relative, or the tree does not move.
ln -sfn "$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$PY" "$RT/venv/bin")" "$RT/venv/bin/python"

echo "== install from the lock"
LOCK="$OUT/requirements-lock.resolved.txt"
sed "s#@WHEELS@#$(cd "$WHEELS" && pwd)#" "$HERE/requirements-lock.txt" > "$LOCK"
# --no-deps: vllm's +cpu wheel pins a released torch while the lock carries the 2.16
# nightly the vllm-metal release requires (its requirements-torch.txt). PyPI is the only
# index; everything else is a verified local wheel.
# --require-hashes: every line carries its sha256 (hash_lock.py), and a file
# whose hash is not listed, or a line without one, fails the build.
# --no-build: wheels only; nothing is ever built from an sdist at install time.
# --python-platform + MACOSX_DEPLOYMENT_TARGET: wheels for MIN_MACOS, whatever the host runs.
MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS" uv pip install --python "$RT/venv/bin/python" --no-deps --require-hashes --no-build \
  --python-platform aarch64-apple-darwin \
  --index-url https://pypi.org/simple \
  -r "$LOCK"

echo "== lock check"
uv pip freeze --python "$RT/venv/bin/python" | sort > "$OUT/freeze.txt"
"$PY" -I "$HERE/fetch_deps.py" --print-requirements --lock "$LOCK" "$OUT" | sort > "$OUT/lock.sorted"
if ! diff -u <(sed -e 's#file://.*/#file:///#' -e 's/%2B/+/g' "$OUT/lock.sorted") <(sed -e 's#file://.*/#file:///#' -e 's/%2B/+/g' "$OUT/freeze.txt") > "$OUT/lock.diff"; then
  echo "installed set differs from the lock:" >&2; cat "$OUT/lock.diff" >&2; exit 1
fi

SITE="$("$RT/venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
echo "== remove the mlx command-line scripts (the agent runs only venv/bin/vllm and venv/bin/python)"
# Only the script files go: no package folder and no dist-info file. The build stops if vllm or python is missing after.
"$PY" -I -B "$HERE/remove_mlx_scripts.py" "$RT/venv/bin" "$OUT/removed-scripts.json"

echo "== replace native libraries"
"$PY" -I -B "$HERE/native_swaps.py" apply "$SITE" "$WHEELS" "$OUT/native-swaps.json"

echo "== remove vllm-rs, torchcodec, orjson, the Pillow JPEG 2000 plugin and CPython's _uuid"
"$PY" -I -B "$HERE/native_swaps.py" remove "$SITE" "$OUT/native-swaps.json" "$RT/python/cpython-$PYTHON_VERSION-macos-aarch64-none"

echo "== remove library search paths outside the bundle and the system"
"$PY" -I -B "$HERE/native_swaps.py" strip-rpaths "$RT" "$OUT/native-swaps.json" "$SITE"

echo "== Mach-O dependencies"
"$PY" -I -B "$HERE/native_swaps.py" check-tree "$RT"

echo "== licence texts (licenses/: the texts that no dist-info carries, byte for byte, every hash checked)"
# third-party/ is made once, with network, by third_party.py collect, and committed. Any failure stops the build:
# a file that differs from the index or is not in it, a crate of this tree or a swap without a text, a missing GPL
# text, or a libjpeg-turbo copy of native_swaps.py that is not the file of licenses/.
cp -R "$HERE/third-party" "$RT/licenses"
"$PY" -I -B "$HERE/third_party.py" check "$RT/licenses"
"$PY" -I -B "$HERE/third_party.py" cover --runtime "$RT" "$RT/licenses"
"$PY" -I -B "$HERE/third_party.py" copies "$RT/licenses" "$OUT/licences"

echo "== patch mlx_lm (raise-only RLIMIT_NOFILE)"
"$RT/venv/bin/python" -I "$HERE/patch_mlx_lm_rlimit.py" "$SITE"

echo "== patch vllm-metal (text watermark; anchor check, no fuzz, result check)"
"$RT/venv/bin/python" -I -B "$HERE/vllm_metal_patch.py" apply "$SITE" "$OUT/vllm-metal-patch.json"

echo "== patch vllm and vllm-metal (text and images only; anchor check, no fuzz, result check)"
"$RT/venv/bin/python" -I -B "$HERE/vllm_metal_patch.py" apply-inputs "$SITE" "$OUT/inputs-patch.json"

echo "== patch transformers (no code from a model repository or folder; anchor check, no fuzz, result check)"
"$RT/venv/bin/python" -I -B "$HERE/vllm_metal_patch.py" apply-code "$SITE" "$OUT/code-patch.json"

echo "== import scan (what the model packages run when imported; a model file's type name can import one)"
# A model's config names a module in these packages and mlx_lm / mlx_vlm import it (the agent refuses a name that is
# not a plain name). No module there may run a load, open, fetch or exec call when imported, and none may be compiled.
"$RT/venv/bin/python" -I -B "$HERE/import_scan.py" "$SITE" "$OUT/import-scan.json"

echo "== smoke: inputs (text and images only)"
"$RT/venv/bin/python" -I -B "$HERE/smoke_inputs.py" --site "$SITE" --record "$OUT/inputs-patch.json" --code-record "$OUT/code-patch.json"

echo "== smoke"
SMOKE="$("$RT/venv/bin/python" -I - <<'PY'
import json, resource
soft0, hard0 = resource.getrlimit(resource.RLIMIT_NOFILE)
import mlx.core as mx, mlx_lm, vllm, vllm_metal  # noqa: E401
soft1, hard1 = resource.getrlimit(resource.RLIMIT_NOFILE)
assert hard1 == hard0, f"importing mlx_lm changed the hard limit: {hard0} -> {hard1}"
assert soft1 >= soft0, f"importing mlx_lm lowered the soft limit: {soft0} -> {soft1}"
# The modules of the watermark patch import, and its JIT kernel compiles and draws the same
# token twice for the same keyed context (a made-up key; no real one is ever in the build).
from vllm_metal.v1 import watermark, watermark_kernel  # noqa: F401
kernel = "not run: Metal unavailable"
if mx.metal.is_available():
    rows = mx.zeros((2,), dtype=mx.int64)
    draw = lambda: watermark_kernel.gumbel_sample(
        mx.array([[0.0, 1.0, 2.0, 3.0], [3.0, 2.0, 1.0, 0.0]]), rows, rows, mx.ones((2,)),
        contexts=mx.array([[1, 2, 3, 4], [5, 6, 7, 8]], dtype=mx.int32), keyed=mx.array([True, True]), watermark_key=1)
    first, second = draw().tolist(), draw().tolist()
    assert first == second and all(0 <= t < 4 for t in first), (first, second)
    kernel = "ran: keyed draws repeat"
from importlib.metadata import version
print(json.dumps({
    "python": __import__("platform").python_version(),
    "vllm": version("vllm"), "vllm_metal": version("vllm-metal"),
    "mlx": version("mlx"), "mlx_lm": version("mlx-lm"),
    "torch": version("torch"), "transformers": version("transformers"),
    "rlimit_nofile_before": [soft0, hard0], "rlimit_nofile_after": [soft1, hard1],
    "metal_available": bool(mx.metal.is_available()),
    "watermark_kernel": kernel,
}))
PY
)"
echo "$SMOKE"

if [ "$RELEASE" = 1 ]; then
  echo "== engine input check (built engine, every media switch on, refusal probes only)"
  "$PY" -I -B "$HERE/engine_check_inputs.py" --runtime-python "$RT/venv/bin/python" --inputs-model "$INPUTS_MODEL" --out "$OUT/engine-check.json"
fi

echo "== relocation check"
rm -rf "$OUT/reloc" && mkdir -p "$OUT/reloc" && cp -R "$RT" "$OUT/reloc/runtime"
"$OUT/reloc/runtime/venv/bin/python" -I -c 'import vllm_metal, sys; assert sys.prefix.endswith("reloc/runtime/venv"), sys.prefix'
rm -rf "$OUT/reloc"

cp "$HERE/NOTICE" "$RT/"
cp "$HERE/../../LICENSE" "$RT/"

echo "== manifest"
# No __pycache__ from the smoke run, so the layer depends on the lock only. Every Python
# run after this one is -B, so none comes back (the check before the pack enforces it).
find "$RT" -name '__pycache__' -type d -prune -exec rm -rf {} +
echo "$SMOKE" > "$OUT/smoke.json"
if [ "$RELEASE" = 1 ]; then
  # Every file of the tree and its SHA-256, before the manifest (which carries the list's SHA-256).
  FILE_LIST_SHA="$("$PY" -I -B "$HERE/release_record.py" file-list "$RT" "$OUT/runtime-files.sha256")"
fi
PY_REL="$(python3 -c 'import os,sys; print(os.path.relpath(os.path.realpath(sys.argv[1]), os.path.realpath(sys.argv[2])))' "$PY" "$RT")"
# The capabilities only from the patch steps' records (watermark, then inputs), re-checked against the tree.
"$RT/venv/bin/python" -I -B "$HERE/runtime_manifest.py" "$RT/RUNTIME-MANIFEST.json" "$OUT/smoke.json" "$OUT/freeze.txt" \
  "$PY_REL" "$MIN_MACOS" --site "$SITE" --vllm-metal-patch "$OUT/vllm-metal-patch.json" \
  --inputs-patch "$OUT/inputs-patch.json" --code-patch "$OUT/code-patch.json" \
  ${FILE_LIST_SHA:+--build-host "$OUT/build-host.json" --file-list-sha256 "$FILE_LIST_SHA"}

echo "== pack"
# -B: the packer runs the runtime's own Python, which would otherwise write .pyc files into
# the tree it is packing.
PYC="$(find "$RT" -name '*.pyc' -print -quit)"
[ -z "$PYC" ] || { echo "bytecode in the tree before packing: $PYC" >&2; exit 1; }
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-0}"
"$RT/venv/bin/python" -I -B "$HERE/oci_pack.py" "$STAGE" "$OUT/mac-runtime.oci.tar" "$REPO:$TAG" "$OUT/digests.json"
cp "$RT/RUNTIME-MANIFEST.json" "$OUT/RUNTIME-MANIFEST.json"
# The backend catalogue entry, from the artifact (commit it to runtime-image/ once pushed).
"$RT/venv/bin/python" -I -B "$HERE/mint_manifest.py" "$OUT" "$OUT"

if [ "$RELEASE" = 1 ]; then
  echo "== release record"
  python3 -I -B "$HERE/release_record.py" record "$OUT" --runtime "$RT" "${CHECK_ARGS[@]}"
fi

if [ "$LOAD" = 1 ]; then
  echo "== docker load (local only, no push)"
  docker load -i "$OUT/mac-runtime.oci.tar"
fi

echo "done: $OUT/mac-runtime.oci.tar"
du -sh "$RT" "$OUT/mac-runtime.oci.tar"
