# Origin of `dynamic_module_utils.py`

- Source: the official wheel `transformers-5.25.1-py3-none-any.whl`, sha256
  `9fa2d4745d7adc0162afcd0a9b520dd8eed3b1e354c44e820c637abc1c0d821c`, as installed in the Mac runtime tree (its
  `RECORD` lists the file's hash).
- Path in the wheel: `transformers/dynamic_module_utils.py`. In the repository
  <https://github.com/huggingface/transformers> at tag `v5.25.1` the source path is
  `src/transformers/dynamic_module_utils.py`. The two files have not been compared offline; this file does not claim
  they are identical.
- sha256 of the fixture: `71f7ed72966363ed147d27211743f853a3c11df16da8e6039bba68ee2eb3e4a8`.
- Licence: Apache-2.0 (the file's own header), copied unchanged; used as test data only. The test
  `test_mac_repository_code_e5i.py` applies the shipped patch set to it.
