from faden_backend.services.provenance import watermark


def test_split_returns_setting_and_record_without_modifying_input():
    kwargs = {}

    assert watermark.split(kwargs, (2, 4242)) == (
        {"algorithm": "gumbel", "context_width": 4},
        {"algorithm": "gumbel", "key_version": 2, "context_width": 4},
    )
    assert kwargs == {}

    kwargs = {"watermark_config": False}
    assert watermark.split(kwargs, (2, 4242)) == (None, None)
    assert kwargs == {"watermark_config": False}
