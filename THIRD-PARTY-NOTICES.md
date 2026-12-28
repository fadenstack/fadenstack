# Third-party notices

Fadenstack's own code is under the [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE)). Some files in this
repository started from other projects, and the images and binaries built from it contain third-party software.
This file gives the notices for the first, and says where the licence texts of the second are.

## Code that started from other projects

### FastAPI-template

The console API (`backend`), the gateway (`gateway`) and the PII service (`pii`) were generated with
[FastAPI-template](https://github.com/s3rius/FastAPI-template) and have changed a great deal since. What is left
of the template is in their application and lifespan modules, `__main__.py`, the monitoring routes
(`web/api/monitoring/`) and `db/utils.py`.

```text
MIT License

Copyright (c) 2022 Pavel Kirilin

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### loguru

`InterceptHandler` in `backend/faden_backend/log.py` and `gateway/faden_gateway/log.py` follows the example in
[loguru](https://github.com/Delgan/loguru)'s documentation.

```text
MIT License

Copyright (c) 2017

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### Zensical

`docs/theme/overrides/partials/header.html` and `alternate.html` are adapted from
[Zensical](https://github.com/zensical/zensical)'s templates. Copyright (c) 2025-2026 Zensical and
contributors, MIT License; the full text is `docs/theme/assets/licenses/zensical-LICENSE.md`, and ships with Help.

## Files kept as they are, with their licences beside them

| What | Where | Licence |
| --- | --- | --- |
| Swagger UI and ReDoc, for the API documentation pages | `backend`, `gateway`, `pii`: `.../static/docs/` | Swagger UI: Apache-2.0 (its `LICENSE` and `NOTICE` beside it). ReDoc: MIT |
| IBM Plex Sans and IBM Plex Mono, IBM's own web subsets | `docs/theme/assets/fonts/` | SIL Open Font License 1.1, with Reserved Font Name "Plex": `OFL-IBM-Plex.txt` |
| Sora | `docs/theme/assets/fonts/` | SIL Open Font License 1.1: `OFL-Sora.txt` |
| Help's icons: Lucide, Material Design Icons | through Zensical | ISC and the Pictogrammers Free License: `docs/theme/assets/licenses/` |

## What the images and binaries contain

- **Every image** keeps the licence files of what it contains: Python packages (`*.dist-info`), npm packages
  (`node_modules`) and operating-system packages (`/usr/share/doc/*/copyright`). Each release publishes CycloneDX 1.6
  software bills of materials (SBOMs) for its artifacts; they list the packages found in them. The server images'
  SBOMs leave out native libraries that some Python packages bundle, for example Pillow and cryptography. The SBOMs of
  the `faden` programs, the wheel and the source archive are incomplete (see SECURITY.md). The GPU runtime images have
  none yet. Some Python packages bring native libraries without a licence file of their own. For the runtime images,
  their texts are in [runtime-image/THIRD-PARTY-LIBRARIES.txt](runtime-image/THIRD-PARTY-LIBRARIES.txt). For the
  server images, they are in [THIRD-PARTY-LIBRARIES-SERVER-IMAGES.txt](THIRD-PARTY-LIBRARIES-SERVER-IMAGES.txt). The
  source of Debian packages under the GNU GPL or LGPL is on [snapshot.debian.org](https://snapshot.debian.org). For
  the Ubuntu packages of the DGX Spark images, it is on [Launchpad](https://launchpad.net/ubuntu). Both have the
  source for the versions installed in the images. We also provide the source of every part of our images under the
  GNU GPL or LGPL on request. This offer lasts three years after each release:
  <https://emagin8.de/contact?subject=Fadenstack%20source%20request>.
- **The console** bundles npm packages and the Inter and Sora fonts (SIL OFL 1.1) into minified files. Their
  licence texts are served by the console at `/third-party-licenses.md` (written by the build) and
  `/licenses/supplement.md` (what the build tools add).
- **The console API and gateway images** contain lxml 6.2.1, which links GNU libiconv 1.18 (LGPL-2.1-or-later)
  statically. The sources are [libiconv 1.18](https://ftp.gnu.org/pub/gnu/libiconv/libiconv-1.18.tar.gz) and
  [the source archive of lxml 6.2.1](https://files.pythonhosted.org/packages/7c/b6/bf9f4746ced527642368ca56a9afe7f8c640fbf672c0f3d64d90f3d4a11f/lxml-6.2.1.tar.gz).
- **The provenance image and the `-cpu` and `-gpu` PII images** contain libgomp, which torch brings. It is under
  GPL-3.0-or-later with the GCC Runtime Library Exception; source: [GCC](https://gcc.gnu.org/). The linux/amd64
  images have libgomp from GCC 8.5.0. The linux/arm64 images (provenance and `-cpu` PII) have libgomp from GCC 13.3.0.
  Their torch also brings libgfortran from GCC 8.5.0 (AlmaLinux 8.10 package build 8.5.0-28.el8_10.alma.1), under the
  same licence and with the same source.
- **The provenance image for linux/arm64** contains the dynamic loader of the GNU C Library 2.28 (AlmaLinux 8 package
  build 2.28-251.el8_10.40), which torchvision brings. It is under LGPL-2.1-or-later. The sources are
  [glibc 2.28](https://ftp.gnu.org/gnu/glibc/glibc-2.28.tar.xz) and
  [the AlmaLinux source package](https://vault.almalinux.org/8.10/BaseOS/Source/Packages/glibc-2.28-251.el8_10.40.src.rpm).
- **The PII images** (`ghcr.io/fadenstack/pii`) contain spaCy's language packages, unchanged, with their licence
  files and the licences of the data they were trained on (`*.dist-info/LICENSE`, `LICENSES_SOURCES`). The standard
  image has `en_core_web_lg` 3.8.0. The images with tags ending in `-cpu` and `-gpu` have `en_core_web_sm`,
  `de_core_news_sm`, `fr_core_news_sm` and `es_core_news_sm` 3.8.0. The English and German packages are under the
  MIT licence. The French one is under the LGPL-LR (Lesser General Public License for Linguistic Resources), and the
  Spanish one is under the GNU GPL 3.0. The `-gpu` image also contains NVIDIA software under NVIDIA's terms: CUDA
  libraries and developer tools, which PyTorch and Triton bring. So the `-cpu` and `-gpu` images are not Apache-2.0
  as a whole. From 0.7.3 on, the French and the Spanish package files are attached to each release on GitHub. We also
  provide them on request, as above. The detection models of the `-cpu` and `-gpu` images (GLiNER and GLiNER2,
  Apache-2.0, built on DeBERTa V3 models under the MIT licence) are not in the images: `faden deploy` downloads
  them from Hugging Face.
- **The standalone `faden` and `faden-agent` binaries** bundle their Python dependencies, the Python they were
  built with, PyInstaller's bootloader and native libraries: OpenSSL, libffi, xz, zlib, bzip2, libmpdec, expat,
  libuuid and others, depending on the platform (the Windows binary also the Microsoft C runtime). Each release
  attaches their licence texts next to the binary. For the libraries, the Linux builds take the copyright files
  of the Debian packages they come from; the macOS and Windows builds take the texts in
  [`release/licenses/`](release/licenses), and the build fails if a bundled library has none.
- **The GPU runtime images** contain NVIDIA software under NVIDIA's terms: CUDA libraries and developer tools
  (the CUDA EULA) and the CUTLASS DSL (its own EULA), so they are not Apache-2.0 as a whole. Whether NVIDIA's terms
  allow redistributing some of these is under review: see [Help, Third-party components](docs/help/pages/operate/third-party.md#nvidia-components)
  and [runtime-image/NOTICE](runtime-image/NOTICE).
  The runtime images also contain libraries under the GNU GPL and LGPL. Python packages bring most of them along.
  In the x86_64 images, PyAV's FFmpeg is linked with x264 and x265, which are under the GNU GPL 2.0 or later. The
  DGX Spark images contain Ubuntu's FFmpeg packages with x264 and x265. All runtime images contain HAProxy, which
  Ray brings along. This also applies to the runtime images of earlier releases. [Help, Third-party
  components](docs/help/pages/operate/third-party.md#gpl-and-lgpl-parts) lists these libraries with their licences
  and sources. The texts of the GNU licences are in each image under `/usr/share/common-licenses/`. The licence
  texts of the libraries without a licence file in the images are in
  [runtime-image/THIRD-PARTY-LIBRARIES.txt](runtime-image/THIRD-PARTY-LIBRARIES.txt).
- **The Mac runtime image** for the vLLM 0.35 preview includes FFmpeg libraries, libsndfile, LAME, mpg123,
  libsoxr, soxr, libquadmath, pycountry and autocommand (LGPL), libgfortran and libgcc_s (GPL with the GCC Runtime
  Library Exception), and certifi, tqdm, parts of orjson and libzmq (MPL). Their licence files stay in their
  `*.dist-info` directories or beside their libraries. For the full list and the source of the LGPL components, see
  [runtime-image/mac/NOTICE](runtime-image/mac/NOTICE), which ships with the image. We also provide that source on
  request, for three years after each release: <https://emagin8.de/contact?subject=Fadenstack%20source%20request>.

Help's [Third-party components](docs/help/pages/operate/third-party.md) page describes all of this for people
running Fadenstack.
