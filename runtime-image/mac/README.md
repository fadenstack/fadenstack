# Mac runtime (vLLM-Metal)

A relocatable Python 3.12 + vLLM 0.35 + vLLM-Metal 0.35 + MLX tree, packed in an
OCI image used only as a carrier. Apple Silicon Macs fetch it through the backend
and run it natively under the `standalone` driver. Nothing runs it as a container.
It runs on macOS 27 or later (`MIN_MACOS` in `build_mac_runtime.sh`, the manifest's
`min_os_version`), and the build host must run at least that macOS.

| File | What it does |
|---|---|
| `build_mac_runtime.sh` | Builds, patches, smoke-tests, packs and mints. Never pushes. |
| `requirements-lock.txt` | Every package by exact version and sha256, installed with `--require-hashes`. |
| `deps.json` | The off-PyPI wheels, pinned by sha256, and where each came from. |
| `fetch_deps.py` | Fetches those wheels from the mirror release only, verifies them, and lints the lock. |
| `collect_deps.py` | Gathers the off-PyPI wheels from their origins (release time only). |
| `publish_deps.sh` | Uploads them as prerelease assets (release time only). |
| `hash_lock.py` | Writes the `--hash` lines of the lock. |
| `patch_mlx_lm_rlimit.py` | The raise-only RLIMIT_NOFILE patch (ml-explore/mlx-lm#1589). |
| `vllm_metal_patch.py` | The text-watermark patch on the official vllm-metal wheel: drift check, anchor check, `patch -p1 -F0`, result check. |
| `patches/` | The patch, its set (wheel, patch and per-file sha256, capability) and the kernel generator. |
| `runtime_manifest.py` | Writes `RUNTIME-MANIFEST.json`; a capability only from a checked patch. |
| `oci_pack.py` | The carrier image: FROM scratch, one layer, no entrypoint. |
| `mint_manifest.py` | The backend catalogue entry for a build. |

## Where the dependencies come from
A cold build in a year must install exactly what was certified. So the build
reads from exactly two places:

1. **PyPI, by exact version and sha256.** A PyPI release's files can't be replaced.
2. **The `mac-runtime-deps-<n>` prerelease on fadenstack/fadenstack, by sha256.** It holds every wheel that isn't on PyPI:

| Wheel | Origin | Why it is mirrored |
|---|---|---|
| torch, torchaudio, torchvision `*.dev20261130` | PyTorch nightly index | Nightlies are pruned after a few months. |
| vllm `0.35.0+cpu` | vLLM GitHub release | Another project's release, not PyPI. |
| vllm-metal `0.35.0` | vllm-metal GitHub release v0.35.0, the official wheel | Another project's release, not PyPI. |
| mlx-lm `0.32.3.dev12+g4cfc647` | git commit 4cfc647 | A git commit can be rewritten. |

No nightly index, git remote or other project's release is read at build time.
`fetch_deps.py` refuses a lock that would read one. It also refuses a lock line
without a hash, and a mirrored wheel whose hash isn't its `deps.json` pin.
`uv pip install --require-hashes` refuses any file whose hash isn't listed.

## Replaced libraries

`build_mac_runtime.sh` calls `native_swaps.py` after the installed lock check and
before the Mach-O tree check. It builds the replacements from the pinned source
archives in `deps.json`, checks each original file's sha256, compares the Mach-O
shape, verifies the copied files with `codesign` and updates their wheel RECORDs.

| Wheel | Replacement | Undo when |
|---|---|---|
| Pillow | Brotli 1.2.1, keeping `libbrotlidec.1.2.0.dylib` and `libbrotlicommon.1.2.0.dylib` | Pillow ships a wheel with Brotli >= 1.2.1 |
| OpenCV | OpenSSL 4.1.1, keeping `libssl.4.dylib` and `libcrypto.4.dylib` | OpenCV ships a wheel with OpenSSL >= 4.1.1 |

The swaps run during the build, before SBOM generation. The build writes
`native-swaps.json` in the output directory with each swap's source, file hashes,
Mach-O shape, updated RECORDs and `"release_signature": "none"`. The OpenSSL
entry also records its checked `OPENSSLDIR` and `MODULESDIR` under `/var/empty`.

## Release check

`mac-runtime-release.yml` generates CycloneDX 1.6 and SPDX SBOMs with Syft.
`supply_chain.py check-sbom` checks the CycloneDX packages against the runtime
lock. `tools/release/osv_scan.py` prepares that SBOM for osv-scanner, checks that
OSV answered for the included ecosystems and reports components it could not
scan. `supply_chain.py native-scan` checks the upstream tags in
`native-libraries.json` against OSV and checks the recorded marker IDs. Its
report lists assumed versions and entries without a usable OSV marker.
`native-cover` checks bundled dylibs and native executables against the
inventory. Python extension modules outside `.dylibs` and executables in
CPython's and the venv's `bin/` directories are handled through their packages.

When adding a library, record its shipped version and how it was found, the
wheel or CPython build that carries it, and its paths relative to the runtime
root. For a static library, name the file that contains it. Record the upstream
repository, release tag and an old tag with a verified OSV ID, or record the
repositories and tags tried if none give a marker. Confirm entries marked
`unconfirmed` before the release.

Before a push, `supply_chain.py gate` checks both reports against the Mac
product's OpenVEX statements. Findings above medium and findings of unknown
severity block a push unless covered. The Mac line currently has no release
artifact signature or provenance attestation.

## The text-watermark patch on vllm-metal
The runtime ships the official vllm-metal wheel and no native code of its own. vLLM's
`gumbel` text watermark (Philox PRF) for the MLX backend is a patch to that wheel's
Python files (`patches/vllm-metal-<version>-text-watermark.patch`). Its keyed draw runs
as an MLX JIT kernel (`vllm_metal/v1/watermark_kernel.py`), so no compiled file changes.
Every file the patch changes or adds carries a change note (Apache-2.0).

The build applies it right after the install, in `vllm_metal_patch.py`:

1. **Drift check** (also before the install): the patch set must match `deps.json`'s
   vllm-metal version *and* wheel sha256, and be complete (patch sha256, an anchor for
   every file the patch touches).
2. **Anchor check:** every installed file the patch changes has the official wheel's
   sha256, and no file it adds exists yet. Otherwise the build stops before any change.
3. `patch -p1 -F0`: no fuzz, after a dry run, no backup files.
4. **Result check:** every touched file has its recorded patched sha256.

`RUNTIME-MANIFEST.json` then records the wheel and patch sha256 under
`patches.vllm_metal_text_watermark` and the capability `text_watermark:
gumbel/philox4x32-10-v1`. `runtime_manifest.py` takes both only from the record of a
checked patch and hashes the files once more; a runtime without it names no capability.

`mint_manifest.py` copies checked patch records to `native.patches.records` and the build's dotted macOS floor to
`target_hardware.min_os_version`, and sets `runtime_capabilities.text_watermark` to the smoke check result when the
build declares the capability and carries the watermark patch record.

**On a vllm-metal bump** (the drift check fails until this is done):
1. Rebase the watermark series onto the new release (one branch of the vllm-metal fork).
2. Regenerate the kernel module from the series' patched `sampling.metal`:
   `python patches/gen_watermark_kernel.py <sampling.metal> patches/watermark_kernel.py.in <out>`.
3. Write the Python-only diff against the release tag as the new patch, with a change
   note in every file. Record a new set: the official files' sha256 (`before`), the
   patched files' sha256 (`after`), and the wheel and patch sha256.
4. `python vllm_metal_patch.py check --wheel <official wheel>` checks the anchors against
   the wheel itself and patches its files in a temporary folder.
5. Run the tests below, then re-run the watermark re-certification on a Mac.

## Publishing the mirror (once per set of wheels, at release time)
On an Apple Silicon Mac:

```sh
python collect_deps.py /tmp/mac-deps          # fetch, build from git, verify against deps.json
./publish_deps.sh /tmp/mac-deps               # needs gh with contents: write on fadenstack/fadenstack
```

- `collect_deps.py` verifies every file against its pin. The git-built wheels are reproducible (`SOURCE_DATE_EPOCH` from the commit), so a re-collection gives the same bytes. This was verified on 27 Nov 2026.
- `publish_deps.sh` refuses to touch a tag that already has assets. It downloads everything back and checks `SHA256SUMS`.

## Changing a dependency
1. Edit `requirements-lock.txt`. For an off-PyPI wheel, also edit `deps.json` (name, file, asset, source).
2. Set `release_tag` in `deps.json` to the next `mac-runtime-deps-<n>`. A published set is never changed.
3. Run `python collect_deps.py /tmp/mac-deps --pin`, which writes the new sha256s.
4. Run `python hash_lock.py`, which rewrites the `--hash` lines from PyPI and `deps.json`.
5. Run `python -m pytest runtime-image/tests/test_mac_runtime.py runtime-image/tests/test_mac_vllm_metal_patch.py`.
   A new vllm-metal pin also needs its patch set (see the watermark patch above).
6. After review, run `./publish_deps.sh /tmp/mac-deps`. Then the CI build (`mac-runtime-release.yml`) can run.

## Building
There are two paths, and both install exactly the pinned files.

1. **With the mirror published** (CI, a cold machine, the release): the
   off-PyPI wheels are downloaded from `mac-runtime-deps-2`.
   ```sh
   runtime-image/mac/build_mac_runtime.sh --out /tmp/macbuild
   ```
2. **Before the mirror is published** (e.g. the lab merge): the same wheels from
   a local collection. Each file is still checked against its `deps.json`
   sha256, so it is the same build.
   ```sh
   python runtime-image/mac/collect_deps.py /tmp/mac-deps   # once; verifies every pin
   runtime-image/mac/build_mac_runtime.sh --out /tmp/macbuild --deps /tmp/mac-deps
   ```

Either way the install is `--require-hashes --no-build`: wheels only, never an
sdist built at install time.
