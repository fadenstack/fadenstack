# Third-party components

What the server and the GPU machines run besides Fadenstack's own code, and whose terms apply. This page is a
reference for licence and compliance reviews.

Fadenstack's own code, configuration and deployment files are under the Apache License 2.0: the server's
services, the `faden` command-line tool, the node agent and the runtime helper. That licence does not change the
terms of the components below. Each release publishes CycloneDX 1.6 software bills of materials (SBOMs) for its
artifacts; they list the packages found in them. The server images' SBOMs leave out native libraries that some Python
packages bundle, for example Pillow and cryptography. The SBOMs of the `faden` programs, the wheel and the source
archive are incomplete (see SECURITY.md). The GPU runtime images of tag `ray2.58-vllm0.31.0-2` have SPDX 2.3 SBOMs on
[their own GitHub release](https://github.com/fadenstack/fadenstack/releases/tag/runtime-ray2.58-vllm0.31.0-2). They
list the packages found in the images. Older runtime tags have no SBOM. An SBOM is an inventory, not a grant of rights:
the licence files and notices inside each image are what count.

The server images' SBOMs also leave out the Rust crates compiled into Python packages, for example pydantic-core,
cryptography, tokenizers and hf-xet. Some of these packages carry their own SBOMs in `.dist-info/sboms/`, which the
scanner does not read.

## On the server

`faden deploy` pulls Fadenstack's own images and these third-party images, each under its own terms:

| Component | What it does here |
|---|---|
| nginx | The front door: HTTPS, the console, `/api`, `/v1` |
| PostgreSQL with pgvector | All relational data, and vectors for document search |
| Redis | Leases, rate limits, cache |
| RabbitMQ | Messages between the services |
| ClickHouse | The trace store behind Langfuse |
| MinIO | File storage behind Langfuse |
| Langfuse (web and worker) | Request traces, when tracing is switched on (it is off by default) |
| Prometheus | Metrics |
| Loki | Logs |
| Grafana | Dashboards |
| Grafana Alloy | Collects the server's container logs |

Inside Fadenstack's own images:

| Image | Third-party content | Terms |
|---|---|---|
| All service images | Python packages from the services' lock files, the Python base image, operating-system packages | Each keeps its own licence, and its licence files stay in the image; the image's SBOM lists them, with the limits named above. The console API and gateway images contain lxml 6.2.1, which links GNU libiconv 1.18 (LGPL-2.1-or-later) statically. The sources are [libiconv 1.18](https://ftp.gnu.org/pub/gnu/libiconv/libiconv-1.18.tar.gz) and [the source archive of lxml 6.2.1](https://files.pythonhosted.org/packages/7c/b6/bf9f4746ced527642368ca56a9afe7f8c640fbf672c0f3d64d90f3d4a11f/lxml-6.2.1.tar.gz). The provenance image and the PII images with tags ending in `-cpu` and `-gpu` also contain libgomp from GCC 8.5.0. It comes with torch (2.14.1+cpu in provenance, 2.10.0+cpu and 2.10.0+cu128 in PII) and is under GPL-3.0-or-later with the GCC Runtime Library Exception. Its source is at [GCC](https://gcc.gnu.org/). In the console API, gateway, base, MCP, skills, PII and provenance images, some libraries inside Python packages have no licence files of their own. Their texts are in [THIRD-PARTY-LIBRARIES-SERVER-IMAGES.txt](https://github.com/fadenstack/fadenstack/blob/f44952272f092f8ef1aa01fee38ac5efc60b8a42/THIRD-PARTY-LIBRARIES-SERVER-IMAGES.txt). The source of the operating-system packages under the GPL or LGPL is on [snapshot.debian.org](https://snapshot.debian.org) for the versions the SBOM names |
| Console (frontend) | npm packages (React, React Router, MUI and others); the Inter and Sora fonts, served by the console itself | Each npm package keeps its own licence; Inter and Sora are under the SIL Open Font License 1.1. The console serves the licence texts of everything bundled into it at `/third-party-licenses.md`, and of what the build tools add at `/licenses/supplement.md` |
| Help (served by the console at `/help`) | Zensical, its icons (Lucide, Material Design Icons), the IBM Plex Sans, IBM Plex Mono and Sora fonts | Zensical: MIT. Lucide: ISC. Material Design Icons: Pictogrammers Free License. The fonts: SIL Open Font License 1.1; "Plex" is a Reserved Font Name, so the IBM Plex files are IBM's own, unmodified. The texts are at `/help/assets/licenses/` and `/help/assets/fonts/` |
| Console API, gateway, PII | Swagger UI and ReDoc, for the API documentation pages | Swagger UI: Apache License 2.0. ReDoc: MIT. Their licence and notice files ship next to them |
| PII | spaCy's language packages, unchanged: English in the standard image; English, German, French and Spanish in the images with tags ending in `-cpu` and `-gpu`. The `-gpu` image also contains NVIDIA software, which PyTorch and Triton bring | English and German: MIT. French: LGPL-LR (Lesser General Public License for Linguistic Resources). Spanish: GNU GPL 3.0. Their licence files, and the licences of the data they were trained on, stay in the image. From 0.7.3 on, the French and the Spanish package files are attached to each release on GitHub. NVIDIA's software is under NVIDIA's terms: see [NVIDIA components](#nvidia-components) |

`faden deploy` downloads the detection model of the `-cpu` and `-gpu` images from Hugging Face: GLiNER
(`patronus-studio/gliner_small-v2.5-edge`) or GLiNER2 (`fastino/gliner2-privacy-filter-PII-multi`). It downloads a
fixed revision and checks it against its checksum. Both models are under the Apache License 2.0. Both are built on
DeBERTa V3 models from Microsoft, which are under the MIT licence.

The `faden` tool carries the deployment files; pip installs its Python dependencies, which keep their own
licences.
The standalone `faden` and `faden-agent` binaries bundle their Python dependencies, the Python itself and the native
libraries it uses (OpenSSL, zlib, libffi, xz and others). From `faden-agent` 0.2.9 and `faden` 0.4.4, each release
attaches their notices next to the binary. From `faden` 0.7.4 and `faden-agent` 0.3.0 on, these hold the
full text of every licence they refer to. For earlier releases, see
[GNU GPL and LGPL parts in the binaries](#gpl-and-lgpl-binaries).
The images the deployment files name are downloaded separately
and keep their own terms.

## On the GPU machines

| Artifact | Built on | Terms |
|---|---|---|
| Runtime image for NVIDIA DGX Spark | vLLM's own image (`vllm/vllm-openai`, its CUDA 13 build for arm64), with NVIDIA's CUDA and related packages, plus Ray and added Python packages | vLLM and Ray are Apache-2.0. NVIDIA's software in it (CUDA libraries, developer tools, the CUTLASS DSL) is under NVIDIA's terms, which are not open source: see [NVIDIA components](#nvidia-components). Their licence files stay in the image. Ubuntu's FFmpeg packages and some Python packages in it bring libraries under the GNU GPL or LGPL: see [GNU GPL and LGPL parts](#gpl-and-lgpl-parts). |
| Runtime image for x86_64 machines | A slim Python base image, operating-system packages, Ray and vLLM from PyPI, and the Python and CUDA packages they pull in | Each component keeps its own licence. NVIDIA's software in it (CUDA, cuDNN and related packages, developer tools, the CUTLASS DSL) is under NVIDIA's terms, which are not open source: see [NVIDIA components](#nvidia-components). Their licence files stay in the image. Some Python packages in it bring libraries under the GNU GPL or LGPL: see [GNU GPL and LGPL parts](#gpl-and-lgpl-parts). |
| Model-TLS proxy | nginx | nginx's licence |
| The models | Whatever you deploy from Hugging Face or import | Each model's own licence, which the administrator accepts on Hugging Face for gated models |

The machines get these images from the server.

!!! note
    If you redistribute a runtime image outside your organisation, check the exact terms of its base image first.

## NVIDIA components in the runtime images {#nvidia-components}

Both runtime images contain NVIDIA software as their upstream projects (vLLM, PyTorch, Triton) and NVIDIA's own
Python packages distribute it:

| Component | Where it comes from | Terms |
|---|---|---|
| CUDA libraries (runtime, cuBLAS, cuDNN, NCCL and others) | NVIDIA's Python packages (`nvidia-*`); in the DGX Spark image also vLLM's base image | [CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html) and each package's own licence |
| Developer tools: `ptxas`, `nvcc`, `nvdisasm`, `cuobjdump` | vLLM's base image, PyTorch, Triton and NVIDIA's Python packages, which use them to compile GPU code while models run | [CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html) |
| CUTLASS DSL (`nvidia-cutlass-dsl`) | A dependency of vLLM | [NVIDIA CUTLASS DSL EULA](https://docs.nvidia.com/cutlass/4.6.0/media/docs/pythonDSL/license.html) |

The PII image with the tag ending in `-gpu` contains NVIDIA's CUDA libraries and the tools `ptxas`, `nvdisasm` and
`cuobjdump` too. It does not contain the CUTLASS DSL.

### Under review

NVIDIA's terms do not expressly grant redistribution of some of these components: the CUDA EULA's list of
distributable files (Attachment A) does not name the developer tools, and the CUTLASS DSL's licence grants
distribution of its Python source files only. Large open-source inference projects distribute these components in
the same way, and the question has been raised publicly, for example in
[triton-lang/triton#1618](https://github.com/triton-lang/triton/issues/1618), without an answer from NVIDIA so far.

Based on the information available, we are reviewing this and will seek clarification from NVIDIA. If the review
confirms that a component may not be redistributed in our images, we will remove it from future images and change
how it reaches your GPU machines, for example by having the machines download it from NVIDIA directly, with a
download step for installations without internet access. Until then, the images contain these components as their
upstream projects distribute them.

Fadenstack is pre-1.0 software in active testing. Rights holders who have concerns about a component in our images
can contact us through [emagin8.de/contact](https://emagin8.de/contact?subject=Fadenstack); we will respond promptly.

Your use of NVIDIA software is subject to NVIDIA's terms. This page is provided for transparency; it is not legal
advice and does not change the terms of any component.

## GNU GPL and LGPL parts in the runtime images {#gpl-and-lgpl-parts}

Some packages in the runtime images bring native libraries under the GNU GPL or LGPL. This also applies to the runtime
images of earlier releases. The texts of these licences are in each image under `/usr/share/common-licenses/`.

| Library | Brought by | Images | Licence | Source |
|---|---|---|---|---|
| FFmpeg 9.0.2, with LAME built in | PyAV 19.0.1 and 19.0.2 | x86_64 | FFmpeg: LGPL-3.0-or-later as built, and it links x264 and x265; LAME: LGPL-2.0-or-later | [PyAV's FFmpeg build 9.0.2-1](https://github.com/PyAV-Org/pyav-ffmpeg/tree/9.0.2-1) names the source of each library and holds the patches |
| x264 (core 165) and x265 4.3 | PyAV | x86_64 | GPL-2.0-or-later | As above |
| GnuTLS 3.8.13 with its own copy of libtasn1, alsa-lib 1.2.14 | PyAV | x86_64 | LGPL-2.1-or-later | As above |
| Nettle 4.0, GMP 6.3.0, libunistring 1.4.2 | PyAV | x86_64 | LGPL-3.0-or-later or GPL-2.0-or-later | As above |
| libsndfile 1.2.2, with LAME 3.100 and mpg123 1.32.3 built in | soundfile 0.14.0 | x86_64 | LGPL-2.1-or-later; LAME: LGPL-2.0-or-later; mpg123: LGPL-2.1 | [libsndfile-binaries](https://github.com/bastibe/libsndfile-binaries/tree/a3e6f9769d0c7e91d2d036cf0fdbe5b4bbf18b87) |
| libsoxr 0.1.3, a changed copy | soxr 1.1.0 | x86_64 | LGPL-2.1-or-later | The source archive of [soxr 1.1.0](https://pypi.org/project/soxr/1.1.0/#files) |
| FFmpeg 8.1.1 | opencv-python-headless 5.0.0.93, PyNvVideoCodec 2.0.4 | All | LGPL-2.1-or-later | [ffmpeg.org](https://ffmpeg.org/releases/) |
| libgfortran; libquadmath | numpy, scipy, opencv-python-headless 5.0.0.93 | All; libquadmath only x86_64 | GPL-3.0-or-later with the GCC Runtime Library Exception; LGPL-2.1-or-later | [GCC](https://gcc.gnu.org/) |
| libgomp (GCC 8.5.0) | torch 2.11.0 and 2.13.0 | All | GPL-3.0-or-later with the GCC Runtime Library Exception | [GCC](https://gcc.gnu.org/) |
| HAProxy 2.8.25, with libxcrypt 4.5.2 | ray-haproxy 2.8.25, which Ray brings | All | HAProxy: GPL-2.0, with an exception for OpenSSL; libxcrypt: LGPL-2.1-or-later | [ray-haproxy](https://github.com/ray-project/ray-haproxy/tree/v2.8.25) |
| libnuma 2.0.16, libnl3 3.7.0, libaio 0.3.112 | NIXL 1.3.1, 1.3.2 and 1.4.1 (nixl-cu12, nixl-cu13) | x86_64 (tag `2.58.0` only), DGX Spark | libnuma, libnl3: LGPL-2.1-only; libaio: LGPL-2.0-or-later | AlmaLinux 8.10 source packages: [numactl](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/numactl-2.0.16-4.el8.src.rpm), [libnl3](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/libnl3-3.7.0-1.el8.src.rpm), [libaio](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/libaio-0.3.112-1.el8.src.rpm) |
| FFmpeg 6.1.1, x264, x265 (Ubuntu packages) | vLLM's base image | DGX Spark | GPL-2.0-or-later as Ubuntu builds them | [Launchpad](https://launchpad.net/ubuntu/+source/ffmpeg) |
| glibc's loader (`ld-linux-aarch64`) 2.28 | torchvision 0.28.0 | DGX Spark | LGPL-2.1-or-later | [glibc 2.28-251.el8_10.38 (AlmaLinux 8.10)](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/glibc-2.28-251.el8_10.38.src.rpm) |

PyAV and ray-haproxy also bring libraries under BSD, MIT and other permissive licences. These have no licence files of
their own in the image. In both runtime images, other packages also bring libraries without their licence texts or
notices, for example torchvision, cryptography, hf_transfer and Pillow. The missing texts are in
[runtime-image/THIRD-PARTY-LIBRARIES.txt](https://github.com/fadenstack/fadenstack/blob/f44952272f092f8ef1aa01fee38ac5efc60b8a42/runtime-image/THIRD-PARTY-LIBRARIES.txt).
The package pyzmq brings libzmq, which is under MPL-2.0. The file also says where to get its source.

We also provide the source of every part of our images under the GNU GPL or LGPL on request. This offer lasts three
years after each release: [emagin8.de/contact](https://emagin8.de/contact?subject=Fadenstack%20source%20request).

## GNU GPL and LGPL parts in the faden and faden-agent binaries {#gpl-and-lgpl-binaries}

The Linux binaries of `faden` and `faden-agent` bundle libraries from the system they were built on. Earlier
releases may include these:

| Library | Binaries and releases | Licence |
|---|---|---|
| libuuid (`libuuid.so.1`, from util-linux), for Python's `_uuid` module | `faden-agent` 0.2.7 to 0.2.12, `faden` 0.4.2 to 0.7.3 | Partly the GNU LGPL with no version named, so any version may be chosen: LGPL-2.1 and LGPL-3.0 |
| GNU readline | `faden-agent` 0.2.7 and 0.2.8, `faden` 0.4.2 and 0.4.3 | GPL-3.0 |
| libgcc_s | `faden-agent` 0.2.7 to 0.2.12, `faden` 0.4.2 to 0.7.3 | GPL-3.0 with the GCC Runtime Library Exception 3.1 |

From `faden-agent` 0.2.9 and `faden` 0.4.4, the notices next to these binaries hold the packages' copyright files.
Some point to `/usr/share/common-licenses` instead of holding the licence text. Here are those texts:
[common-licenses at v0.7.4](https://github.com/fadenstack/fadenstack/tree/af855de89aeed8bb40fa7102a3fbd54e719dec96/release/licenses/common-licenses).

`faden-agent` 0.2.7 and 0.2.8 and `faden` 0.4.2 and 0.4.3 had no third-party notices next to them. Their notices,
with every licence text in full, are here: [THIRD-PARTY-NOTICES.txt](https://github.com/fadenstack/fadenstack/blob/af855de89aeed8bb40fa7102a3fbd54e719dec96/release/licenses/earlier-binaries/THIRD-PARTY-NOTICES.txt).

Anyone who has one of these binaries can get from us, at no charge, the complete corresponding source of libuuid and,
where it is included, readline. This holds for at least three years after each release named here. For libuuid, that is the
util-linux source as built. Where readline is included, it also covers our program's source at the release tag, the
build script, and the sources of Python and readline. Ask through
[emagin8.de/contact](https://emagin8.de/contact?subject=Fadenstack%20source%20request).

From `faden` 0.7.4 and `faden-agent` 0.3.0 on, the binaries leave out libuuid. They keep
libgcc_s, and each release attaches the full text of every licence its notices refer to.

## Sources

- [Ray](https://github.com/ray-project/ray)
- [vLLM](https://github.com/vllm-project/vllm)
- [Swagger UI](https://github.com/swagger-api/swagger-ui)
- [ReDoc](https://github.com/Redocly/redoc)
- [Sora](https://github.com/sora-xor/sora-font)
- [Inter](https://github.com/rsms/inter)
- [IBM Plex](https://github.com/IBM/plex)
- [Zensical](https://github.com/zensical/zensical)
- [Lucide](https://github.com/lucide-icons/lucide)
- [Material Design Icons](https://github.com/Templarian/MaterialDesign)
- [CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html)
- [NVIDIA CUTLASS DSL EULA](https://docs.nvidia.com/cutlass/4.6.0/media/docs/pythonDSL/license.html)
