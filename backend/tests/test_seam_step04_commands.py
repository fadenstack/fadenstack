from faden_backend.services.inference.drivers.vllm_metal.commands import payload_hash

DEPLOYMENT_ID = "00000000-0000-0000-0000-000000000001"


def start_payload(**watermark_fields):
    return {
        "deployment_id": DEPLOYMENT_ID,
        "generation": 3,
        "watermark_config": {
            "algorithm": "gumbel", "context_width": 4, "enforce": True, "key_version": 2, **watermark_fields,
        },
    }


def test_command_digest_uses_the_key_version_and_omits_plain_and_sealed_keys():
    # These digests were recorded from the base with the secret field absent.
    original = start_payload(key=4242)
    assert payload_hash(original) == "d1bc20f1f952718f"
    assert original == start_payload(key=4242)
    assert payload_hash(start_payload(key=9999)) == "d1bc20f1f952718f"
    assert payload_hash(start_payload(key_sealed="example-sealed-value")) == "d1bc20f1f952718f"
    assert payload_hash(start_payload(key=4242, key_version=3)) == "c57b58ebe8fa61d4"
    assert payload_hash({"deployment_id": DEPLOYMENT_ID, "generation": 3}) == "23ffc2552bdea0d6"

    nested = {"workers": [{"engine": start_payload()}]}
    for key in ({"key": 4242}, {"key_sealed": "example-sealed-value"}):
        assert payload_hash({"workers": [{"engine": start_payload(**key)}]}) == payload_hash(nested)
