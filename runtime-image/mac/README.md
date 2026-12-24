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
| `import_scan.py` | The build step that reads, without importing, every module a model file can name (`mlx_lm.models`, `mlx_vlm.models` and others) and fails on an import-time load, open, fetch or exec call. Record: `import-scan.json`. |
| `remove_mlx_scripts.py` | Removes the mlx console scripts (`mlx_lm.*`, `mlx_vlm.*`, `mlx_audio.*`, `mlx.*`) from `venv/bin`; only `vllm` and `python` are run. Record: `removed-scripts.json`. |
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
| Pillow | libjpeg-turbo 3.2.1, under the same file name `libjpeg.62.4.0.dylib`. Built with the pinned CMake 4.5.1 wheel, which is unpacked outside the runtime and then deleted. Pillow still reports libjpeg-turbo 3.2.0; the release record keeps that as `pillow_reports_version` | Pillow ships a wheel with libjpeg-turbo 3.2.1 or later |
| OpenCV | OpenSSL 4.1.1, keeping `libssl.4.dylib` and `libcrypto.4.dylib` | OpenCV ships a wheel with OpenSSL >= 4.1.1 |

The swaps run during the build, before SBOM generation. The build writes
`native-swaps.json` in the output directory with each swap's source, file hashes,
Mach-O shape, updated RECORDs and `"release_signature": "none"`. The OpenSSL
entry also records its checked `OPENSSLDIR` and `MODULESDIR` under `/var/empty`.

## Inputs

This engine accepts text and images only. Anything else is refused with the same text,
`This engine accepts text and images only.` (a 400), and a speech-to-text model does not
start: `This engine accepts text and images only; speech-to-text models are not served.`
The audio and video limits are 0 for every model (one line is logged at start), and no
refusal reads an environment variable, a flag or a request field. The patch sets are in
`patches/inputs/` (`vllm-0.35.0-text-and-images-only` and, after the watermark set,
`vllm-metal-0.35.0-text-and-images-only`); `vllm_metal_patch.py apply-inputs` applies them
the way the watermark patch is applied and `smoke_inputs.py` checks the built tree.
Models that take images and video as one combined input (`use_unified_vision_chunk`, for
example Kimi-K2.5) serve text only in this preview: an image part for such a model is refused
before anything is fetched with `This model takes images and video as one combined input, which
this engine does not accept. Send text only.` (`vllm/multimodal/text_and_images_only.py`,
`VISION_CHUNK_REFUSAL_TEXT`). `RUNTIME-MANIFEST.json` names the input limit
(`input_modalities: "text-and-images-only"`, from the inputs records) and the manifest step
checks the tree against the watermark and both inputs records before it writes it.

A Mac runs no model repository's own code, whatever the setting. At start, the agent refuses a model whose files bring
code. That is any `*.py` or `*.pyc` file at any depth, an `auto_map` key in any `*config.json`, or a `model_file` key
in the top-level `config.json`. The refusal reads
`model files bring code (<file>): running a repository's own code is not offered on a Mac` (error code `model_code`,
`agent/faden_agent/native/worker.py`). For a key, the parentheses hold
`<file>: <key>`, for example `config.json: auto_map`. The check reads a `*config.json` of up to 4,194,304 bytes
(4 MiB). A larger top-level `config.json` is refused at start, since it cannot be checked. A larger one elsewhere is left
to the engine.

The engine refuses too. mlx-lm's own route for a `model_file` stays closed, and no setting opens it. For transformers,
the patch set `patches/code/transformers-5.25.1-no-repository-code` refuses a repository's code even when a caller
asks for it. It is applied with `vllm_metal_patch.py apply-code` and recorded in `code-patch.json`. In
`RUNTIME-MANIFEST.json` it is named `transformers_no_repository_code` under `patches`, and `smoke_inputs.py` checks
it. Its refusal reads `Running a model repository's own code is not offered on a Mac.`

Images: PNG and the other 34 formats of vLLM's allowlist (AVIF, BLP, BMP, CUR, DCX, DDS,
DIB, FITS, FLI, FTEX, GBR, GIF, ICO, IM, IMT, IPTC, JPEG, MCIDAS, MSP, PCD, PCX, PIXAR,
PPM, PSD, QOI, SGI, SPIDER, SUN, TGA, TIFF, WEBP, XBM, XPM, XVTHUMB). JPEG 2000 is not
accepted: it is off the allowlist, Pillow's plugin is removed, and the image loader refuses
its signatures with the fixed text. The image backend is Pillow only.

| Refused | Where (file: function) |
|---|---|
| audio, video and `*_embeds` parts of a chat or render request | `vllm/renderers/chat_utils/item_tracker.py`: `_validate_add`; `content_parser.py`: the six `parse_*_embeds` |
| `features` on `/inference/v1/generate` | `vllm/entrypoints/scale_out/token_in_token_out/serving.py`: `build_engine_input` |
| audio and video bytes, files and base64 | `vllm/multimodal/media/audio.py`, `video.py`, `image.py` (embeddings): `load_*`; `video_decoders/`: `decode_video`, `decode_opencv`, `decode_torchcodec`, `decode_pynvvideocodec`, `decode_deepstream`, and the two OpenCV capture helpers |
| any other modality at the engine | `vllm/v1/engine/input_processor.py`: `_validate_model_input` |

The build removes torchcodec, orjson and `PIL/Jpeg2KImagePlugin.py` (`native_swaps.py remove`,
recorded with file hashes in `native-swaps.json`); four vLLM files that imported orjson use
the standard `json` module. A later release that enables audio, video or JPEG 2000 must
first take the upstream fixes for those paths.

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

### Image digest, statements and known issues

The image is one platform with one manifest. Its digest is `manifest_digest` in
`digests.json`. The same digest goes into three places: the CycloneDX SBOM's
`metadata.component` (purl and bom-ref), through `supply_chain.py sbom-native`;
the product id `pkg:oci/mac-runtime-arm64@<digest>?repository_url=ghcr.io/fadenstack/mac-runtime-arm64`;
and the OpenVEX document that `vex-stamp` writes. `sbom-native` also adds one
component per entry of `native-libraries.json`, with the purl that `native-scan`
reports, so the SBOM names every library a statement can name.

**Stamping VEX for one build.** Each statement in `.vex/openvex.json` names two things: the Mac product, with no digest,
and a subcomponent. `vex-stamp` turns them into one document for one build. It needs `--commit`: 40 lowercase
hexadecimal characters. The workflow reads it from the build's `release-record.json`, key `commit`.

`vex-stamp` refuses a Mac statement that names no subcomponent. Each subcomponent purl needs its version and must match
exactly one component in this build's SBOM.

**The source-commit check.** Every `source commit` in a statement's `impact_statement`, `status_notes` or
`action_statement` must name this commit. The phrase is found in any case, with spaces, a line break or one hyphen
between the words. Before the check, `vex-stamp` reads these characters as spaces: `*`, `_`, `` ` ``, `(`, `)`, `[`,
`]`, `"`, `'`, `@` and `:`. So markup does not hide a commit. The word `sha` or `id` may stand between the phrase and
the commit. A hex token of 7 or more characters must then equal the full build commit.

Three cases are not caught. One is any other word or character between the phrase and the token, such as `#`, `<`, `=`,
`is` or `hash`. The second is a hex token shorter than 7 characters. The third is a hex token that runs straight on into
another letter or digit, as in `source commit 1a2b3c4dz`. Other commits in these texts, such as an upstream fix commit,
are not checked.

**Citations of core code.** `vex-stamp` also checks the core code that statement texts cite. It needs `--repo <path>`: a
git work tree or repository that holds the build commit (`--commit`) and every cited commit. When a commit is missing,
the stamp fails and names it. A citation binds one path to one commit, written exactly as
`<path>[:<N>[-<M>]] at core <40 hex>` or `<path>::<name> at core <40 hex>`. In a citation, only the characters `` ` ``
and `*` are ignored.

**What a citation must meet.** In every statement for the Mac product, `vex-stamp` refuses four things. The first is
`at core` followed by anything but 40 lowercase hex characters. The second is a commit with no path directly before it.
The third is a core path without a commit, and the fourth a core path that contains `..`. A path counts as a core path
when it starts with a top-level folder of the build commit's tree, case ignored. So does a path whose part after any `/`
starts with one. A path that is exactly a top-level file name counts too. Paths of upstream sources are not checked.

Each citation is checked at its own commit only. That commit must be the build commit or an ancestor of it. The path
must exist at both, and the file must be the same at both. When the citation gives lines, only those lines are compared.
For `::<name>`, the file must also define that `def`, `async def` or `class` at both, and the stamp prints each checked
test on stderr. Every failure is printed, and no output file is written. A person fixes it with a new citation at the
build commit.

**What `vex-stamp` writes.** It first removes its output file. On any problem it exits with 1 and writes no file. A purl
that this build does not have, or a wrong source commit, fails with the vulnerability id and the purl or commit.
Otherwise `vex-stamp` writes one document for the digest, with its own id, `version` 1 and a timestamp, and prints its
SHA-256.

**Other digests and rebuilds.** Statements for other digests stay in the repository file and are not carried over. A
rebuild has a new digest and goes through stamp and gate again.

A build without `release-record.json` fails before `vex-stamp`. That is the workflow's build path, which does not use
`--release`. Build the image on a workstation with `--release` and use the prebuilt path.

**The release gate.** `supply_chain.py gate` needs `--digests`. It covers a finding only by a statement for exactly
that digest's product id. It also reads `--known` (`known-issues.json`) for issues the scan does not report, and treats
each as one more finding.

An entry has `id`, `aliases`, `library`, `version`, `purl`, `severity`, `source`, `reason` and a required `fixed`. That
is the fixed version or commit as a string, or `null`. A `null` needs `fixed_checked` with a `date` (YYYY-MM-DD) and a
`source`. For each of these, the gate prints `<id> no fix known as of <date> (<source>): re-check at the release build`.

**When the gate blocks.** An uncovered finding blocks when a fix is known for it, at any severity. Without a known fix,
it blocks when its severity is above medium or unknown.

One exception: a RUSTSEC "unmaintained" notice does not block. Four conditions must hold. All of the finding's ids start
with `RUSTSEC-`. The package's `affected` entry marks it as informational `unmaintained`. It has no score, and no fix is
known. The gate lists it with `RUSTSEC unmaintained notice: no statement needed, list it in the release record`.
`--unmaintained-list <file>` writes these notices as a JSON list. It refuses an existing file.

A fix is known in two cases. In the first, a record with the finding's id or an alias has a `fixed` event in any range
of its `affected` list. The gate looks in every report it is given. The event can name a version or a commit, in any
range type; `last_affected` and `limit` are not a fix. In the second, a known issue has a string in `fixed`.

Each finding's line, except the unmaintained one, ends with its source: `osv-scanner`, `native-scan` or `known`. A
finding with a known fix reads `not covered, fix known (<source>)`.

The stamped document is uploaded only after the gate passed on it, and the
push is a separate job that runs only after that. The Mac line has no
artifact signature or provenance attestation; the SHA-256 in the workflow
summary identifies the file only. After a push, `supply_chain.py vex-record
--shipped <stamped.json> --vex .vex/openvex.json` appends the shipped
statements unchanged to the repository file (it refuses different content for a
digest that is already recorded); `--check` proves that the file holds exactly
the shipped statements for that digest.

### Static copies

An entry in `native-libraries.json` may carry `static_in` (files or globs,
relative to the runtime root) for a library compiled into an extension module
or a bigger library, and `version_check` (`file` and a `pattern` with one
group). `native-cover` checks that the pattern is found in the file's strings
and that the group equals the entry's `version`. It also scans every Mach-O
file over 5 MB for the version strings of libpng, libjpeg-turbo, LIBTIFF,
OpenJPEG, zlib, OpenSSL, BoringSSL, protobuf, libwebp, HarfBuzz, Brotli, zstd,
lz4 and snappy. A hit in a file that no entry's `static_in` names fails the
check. An entry with `"osv": {"none": "<why>"}` clears a reviewed hit. Files up
to 5 MB, and libraries that leave no version string, are not scanned.

Not scanned as static copies: Rust crates built into wheels (for example
`tokenizers`, `safetensors`, `pydantic-core`, `cryptography`, `tiktoken`,
`hf-xet`, `jiter`, `rpds-py`, `outlines-core`, `llguidance`, `watchfiles`).
This check does not scan their crates; the wheels are listed by name only.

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

## A release built on a workstation
The release image is built on a Mac with the reviewed script, not by a hosted runner: GitHub's hosted macOS runners
stop at macOS 26, the runtime needs 27, and there is no self-hosted runner. This image is **built on a workstation, not on CI**,
and there is **no build provenance**. A GitHub-hosted job then checks the exact bytes, scans them,
gates them and pushes them. If a later change signs the checked artifact, the wording becomes "checked and published
by our workflow"; "built by CI" is not used for an image built on a workstation.

**Build** (`build_mac_runtime.sh --release --inputs-model <local model snapshot folder> --manual-check <file> [--manual-check <file>]... --out <new folder>`).
`--inputs-model` is the local model snapshot for the engine input check. Each `--manual-check` file is a hand check of
the Rust standard library (see **Hand check**).

The script stops before it creates anything unless:
- `--release` comes with `--inputs-model` and at least one `--manual-check`, and `--manual-check` comes only with
  `--release` (otherwise exit 2);
- the hand checks are valid (`release_record.py check-manual`);
- the source is a git checkout and `git status --porcelain` is empty (the commit id is recorded);
- the output folder does not exist yet;
- FileVault is on (`fdesetup status`) and `softwareupdate --list` reports no pending update.

It then builds as usual. It also runs the engine input check on the built engine with the `--inputs-model` snapshot.
Nothing is downloaded. The build stops when the check fails or did not run.

**Hand check.** A `--manual-check` file is a JSON object with these fields:
- `subject`, `versions` and `result`;
- `date`: YYYY-MM-DD, not in the future;
- `by`: a role (a team or a job), not a name or an e-mail address;
- `sources`: https URLs.

Together, the checks with subject `rust-std` must name every rust-std version found in the tree. Otherwise there is no
record.

**What a release build writes**, in the output folder:
- `runtime-files.sha256`: every file of the runtime tree with its SHA-256, sorted, one line each. Symbolic links
  appear as `link  <path> -> <target>`. The list leaves out `RUNTIME-MANIFEST.json`, because that file carries:
  - the list's SHA-256 (`file_list_sha256`);
  - the `build_host` record: macOS version and build (`sw_vers`), the first line of `xcrun clang --version`, the
    FileVault line and the update line. No user name, host name or path.
- `release-record.json`, with these fields:
  - `schema_version`, `commit`, `clean`, `build_script_sha256`, `build_host`, `tar_sha256`;
  - `pin_files`: SHA-256 of `deps.json`, `requirements-lock.txt` and `native-libraries.json`, the files that pin
    every download;
  - `digests`: the content of `digests.json`;
  - `file_list_sha256`, `runtime_manifest_sha256`, `native_swaps_sha256`, `inventory_scope`;
  - `engine_check`: `ran`, `ok`, `started`, `switches`, `probes`, `log_limits_line`;
  - `unscanned_native`: one line per module file and toolchain;
  - `manual_checks`: the hand checks as given;
  - `reproduced`: `not done`. A second build at the same commit may later set `same` or `different`.

**Check and push** (`mac-runtime-release.yml`, inputs `prebuilt_tag` and `prebuilt_sha256`). With the owner's own go, upload
`mac-runtime.oci.tar`, `digests.json`, `release-record.json` and `native-swaps.json` to a **draft** release of this
repository whose tag looks like `mac-runtime-v<digit>...`, then start the workflow with that tag and the tar's SHA-256
(64 lowercase hex characters). Draft releases and their assets are visible only to a token with push access, so a
separate `fetch` job (the protected environment `mac-runtime-release`, `contents: write`, no checkout, nothing
executed or unpacked) first checks both inputs, checks that the release is a draft holding exactly those four files,
downloads them by name and checks the typed SHA-256 of the tar. The `build` job on a GitHub-hosted runner gets them as
an artifact and stops before any scan unless
- the tar's SHA-256 equals the typed value and the record's value, and `native-swaps.json` (the record of what the build
  removed: orjson and torchcodec) is the file whose SHA-256 the release record names;
- the record is that of a release build: `clean` is true, the engine input check ran and passed, and `build_host` passes
  the release checks;
- `digests.json` is the content the record holds, and the manifest digest recomputed from the unpacked OCI layout equals it;
- the unpacked files hash to the record's file list and `RUNTIME-MANIFEST.json` is the file the record names.

The draft release is only a staging place for the four files; it is not published, and the owner deletes it after the push.

Nothing from the image is run. The job then runs the SBOM, the SBOM check (every lock pin must be in the SBOM except the packages `native-swaps.json` removed. Only libraries on the fixed removal list of `native_swaps.py` count, their name and version must equal the lock pin, and their dist-info and top-level folder must be absent from the unpacked tree), the OSV scan, `native-scan`, `native-cover`,
`sbom-native`, `vex-stamp` and the gate, with no build and no smoke test. The push is its own job with the same environment
(the owner sets the required reviewer in the repository settings); only that job has
`packages: write`, and nothing needed for the push is on the Mac.

**Package visibility.** The push job runs on a GitHub-hosted Linux runner (`ubuntu-latest`). It needs no Mac and does
not wait for a macOS runner. Just before the push, it checks that the package `ghcr.io/fadenstack/mac-runtime-arm64`
exists and is private. It stops when the package is missing, is not private, or cannot be read with the job's token. It
also refuses to move a tag that already names another image. After the push, it checks the package's visibility again
and reports a change made in between. A package comes into being with its first push and then takes this repository's
visibility, which is public. GitHub cannot make a public package private again, so the job does not push into a package
that is missing at its check. For a new package, the owner makes the first push with a token of their own and checks in
the package's settings that it is private. The owner then gives this repository write access to it (Manage Actions
access).

**Engine input check in a release build.** `--release` also needs `--inputs-model <folder>`, a local model snapshot
(nothing is downloaded). After the smoke tests, `engine_check_inputs.py` starts the built engine with
`--enable-scale-out`, `--limit-mm-per-prompt` video, audio and image 1 and `VLLM_METAL_MULTIMODAL_MODE=multimodal-native`
(this variable selects how a model is loaded; the audio and video limits stay 0). It sends refusal probes only: chat
`video_url` and `audio_url`, the same two in the chat batch route, and token-in `features` declaring video, audio and
image. Each must answer 400 with exactly "This engine accepts text and images only.", and the start log must hold the
"audio and video limits are 0" line. The result goes into `release-record.json` as `engine_check`; the build stops when
the check fails or did not run, and no record is written then.
