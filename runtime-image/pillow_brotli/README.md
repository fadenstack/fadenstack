# Brotli 1.2.1 in Pillow's wheel

Pillow's Linux wheels (12.x and 13.0.0) bundle Brotli 1.2.0 in `pillow.libs`. Only Pillow's FreeType loads it, to
read WOFF2 fonts. Brotli 1.2.1 fixes a flaw in the decoder, and no Pillow wheel carries 1.2.1 yet. So the images
that install Pillow replace the two files with Brotli 1.2.1, built from its upstream source.

`swap_pillow_brotli.py` does the swap:

- It checks the archive against its pinned SHA-256.
- It builds the two libraries with the same names and links, and swaps them in. Where the compiler adds a stack
  guard by default, as Ubuntu's gcc does in the GB10 runtime, the new decoder on arm64 also links the dynamic
  loader, `ld-linux-aarch64.so.1`. On arm64 the C library keeps that guard in the loader.
- It updates Pillow's RECORD and checks that Pillow still reads a WOFF2 font through the new decoder.
- It writes what it replaced to `/usr/share/faden/swaps/pillow-brotli.json`.
- It copies Brotli's licence (MIT) to `/usr/share/licenses/brotli/LICENSE`.
- It writes `/usr/share/faden/swaps/pillow-brotli.cdx.json`, a CycloneDX file that names Brotli 1.2.1 as a
  component of its own. The release SBOM reads it: `.github/workflows/sbom-release.yml` runs syft with
  `+sbom-cataloger`.

Where it runs:

- The base image (`shared/base/Dockerfile`) adds the archive and these files.
- The backend and gateway images run the script after their own install. So does the provenance image, which is
  built on the base.
- The runtime images (`runtime-image/`) have a copy of this folder.
- `cli/tests/test_pillow_brotli.py` keeps the copies equal. It also keeps the pins the same as the Mac runtime's
  (`runtime-image/mac/deps.json`).

Drop the swap when Pillow ships a wheel with Brotli 1.2.1 or later. The script then stops the build.

`faden-test.woff2` is a test font made for this check. It has one glyph, a square, for the letter A. It is part of
Fadenstack, under Apache-2.0.
