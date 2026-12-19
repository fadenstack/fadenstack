"""Generate ``vllm_metal/v1/watermark_kernel.py`` for the vllm-metal text-watermark patch.

The post-install patch cannot change the official wheel's compiled kernels, so the keyed
``gumbel_sample`` draw runs as an MLX JIT Metal kernel instead. Its helpers and body are
cut from the *patched* ``vllm_metal/metal/kernels_v2/sampling.metal`` of the watermark
series ("[Watermark][1/3] Add vLLM's keyed Philox draw to gumbel_sample") and adapted to
MLX's kernel arguments:

- the context reader is templated on its pointer type (MLX passes ``const device`` inputs);
- the compiled kernel's ``mapping``, ``logits_layout`` and ``watermark_key`` buffers become
  one ``params`` array, and every row reads its own seed, position and temperature;
- logits arrive row-contiguous float32 (``ensure_row_contiguous``), so a row is
  ``logits + row * vocab``.

Every cut and replacement must find its anchor, or the script stops: a moved kernel
fails here, before a patch is built from it. On a vllm-metal bump, rebase the series,
run this on its ``sampling.metal``, diff the output against the patch's
``watermark_kernel.py`` and re-run the drift and anchor checks (``vllm_metal_patch.py``).

Usage: python gen_watermark_kernel.py <patched sampling.metal> <watermark_kernel.py.in> <out.py>
"""

from __future__ import annotations

import sys
from pathlib import Path

#: The context reader takes MLX's input pointer, whatever its address space.
CONTEXT_READER = (
    "inline uint4 philox_context_state(const device int* context, long width, uint2 key) {",
    "template <typename P>\ninline uint4 philox_context_state(P context, long width, uint2 key) {",
)

#: (compiled kernel, JIT kernel) pairs, applied to the body in order.
BODY_REPLACEMENTS = [
    (
        (
            "    long slot = mapping[group.y];\n"
            "    float temp = slot < 0 ? 0.0f : temperatures[slot];\n"
            "    long seed = slot < 0 ? 0 : seeds[slot];\n"
            "    long position = positions[group.y];\n"
        ),
        (
            "    uint2 group = uint2(threadgroup_position_in_grid.xy);\n"
            "    uint tid = thread_index_in_threadgroup;\n"
            "    uint lane = thread_index_in_simdgroup;\n"
            "    uint simd_group = simdgroup_index_in_threadgroup;\n"
            "    const long block_size = params[1], blocks = params[2], apply_temperature = params[3];\n"
            "    const long indexed = params[4], context_width = params[5];\n"
            "    float temp = temperatures[group.y];\n"
            "    long seed = seeds[group.y];\n"
            "    long position = positions[group.y];\n"
        ),
    ),
    (
        (
            "    // Read padded or broadcast logits directly, without packing the rows.\n"
            "    const long vocab = logits_layout[0];\n"
            "    const device T* row = logits + long(group.y) * logits_layout[1];\n"
        ),
        (
            "    const long vocab = params[0];\n"
            "    auto row = logits + long(group.y) * vocab;  // row-contiguous float32 (ensure_row_contiguous)\n"
        ),
    ),
    (
        "        uint2 key = uint2(watermark_key[0], watermark_key[1]);\n",
        "        uint2 key = uint2(uint(params[6]), uint(params[7]));\n",
    ),
    ("row[col * logits_layout[2]]", "row[col]"),
]


def _between(text: str, start: str, end: str) -> str:
    try:
        i = text.index(start)
        return text[i : text.index(end, i)]
    except ValueError:
        raise SystemExit(f"sampling.metal: cannot find {start!r} ... {end!r}; has the kernel moved?") from None


def generate(metal: str, template: str) -> str:
    """The JIT kernel module for *metal* (the patched ``sampling.metal``), from *template*."""
    helpers = _between(metal, "inline uint rotate32", "#define GUMBEL_SAMPLE_ARGS")
    if helpers.count(CONTEXT_READER[0]) != 1:
        raise SystemExit("sampling.metal: the context reader is not there exactly once")
    helpers = helpers.replace(*CONTEXT_READER)
    body = _between(metal, "    long slot = mapping[group.y];", 'template [[host_name("gumbel_sample_half")]]').rstrip()
    if not body.endswith("}"):
        raise SystemExit("sampling.metal: the gumbel_sample body does not end in '}'")
    body = body[:-1].rstrip()
    for old, new in BODY_REPLACEMENTS:
        if old not in body:
            raise SystemExit(f"sampling.metal: the kernel body lacks {old!r}")
        body = body.replace(old, new)
    for name in ("logits_layout", "mapping", "watermark_key"):
        if name in body:
            raise SystemExit(f"sampling.metal: the kernel body still reads {name}; extend BODY_REPLACEMENTS")
    for slot in ("@@HELPERS@@", "@@BODY@@"):
        if template.count(slot) != 1:
            raise SystemExit(f"template: {slot} must occur once")
    return template.replace("@@HELPERS@@", helpers.rstrip()).replace("@@BODY@@", body)


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        raise SystemExit(__doc__)
    metal, template, out = (Path(a) for a in argv)
    out.write_text(generate(metal.read_text(encoding="utf-8"), template.read_text(encoding="utf-8")), encoding="utf-8")
    print(out)


if __name__ == "__main__":
    main(sys.argv[1:])
