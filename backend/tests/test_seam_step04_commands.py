import traceback
import uuid

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.node_control import InfraNode, InfraNodeCommand, NodeCommandType
from faden_backend.services.inference.drivers.vllm_metal.commands import NativeCommands, payload_hash
from faden_backend.services.nodes import payload_secrets

DEPLOYMENT_ID = "00000000-0000-0000-0000-000000000001"
WATERMARK_KEY = 7_123_456_789_012_345_678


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

    for key in ({"key": 4242}, {"key_sealed": "example-sealed-value"}):
        assert payload_hash({"workers": [{"engine": start_payload(**key)}]}) == "369e3125c1c2073f"


def test_command_digest_keeps_key_fields_outside_watermark_config():
    assert payload_hash({
        "deployment_id": DEPLOYMENT_ID,
        "generation": 3,
        "env": {"key": "example", "key_sealed": "example"},
    }) == "369f08d947e1954f"


@pytest.mark.anyio
async def test_native_start_stores_only_the_sealed_key_and_uses_the_version_digest(dbsession: AsyncSession):
    node = InfraNode(agent_id="test-watermark-node", host="192.0.2.1", status="healthy")
    dbsession.add(node)
    await dbsession.flush()
    record = {}
    command_type = NodeCommandType.START_NATIVE_WORKER.value
    await NativeCommands(dbsession, record, owner=DEPLOYMENT_ID).step(
        "start", node_id=node.id, command_type=command_type, payload=start_payload(key=4242),
        timeout_sec=60, wait_sec=0,
    )

    command_id = record["start"]["id"]
    command = await dbsession.get(InfraNodeCommand, uuid.UUID(command_id), populate_existing=True)
    assert command is not None
    stored = command.payload_json
    config = stored["watermark_config"]
    assert "key" not in config
    assert config["key_sealed"]
    assert command.idempotency_key == f"standalone:{DEPLOYMENT_ID}:start:d1bc20f1f952718f"
    assert record == {"start": {"id": command_id, "payload": "d1bc20f1f952718f", "type": command_type}}

    machine = payload_secrets.for_machine(stored)
    assert machine == start_payload(key=4242)
    assert type(machine["watermark_config"]["key"]) is int
    assert payload_secrets.for_people(stored) == start_payload(key_sealed="sealed")


@pytest.mark.anyio
async def test_native_start_missing_node_error_omits_the_key(dbsession: AsyncSession):
    with pytest.raises(ValueError, match="Node not found") as error:
        await NativeCommands(dbsession, {}, owner=DEPLOYMENT_ID).step(
            "start", node_id=uuid.uuid4(), command_type=NodeCommandType.START_NATIVE_WORKER.value,
            payload=start_payload(key=WATERMARK_KEY), timeout_sec=60, wait_sec=0,
        )

    formatted = "".join(traceback.format_exception(error.value))
    assert str(WATERMARK_KEY) not in formatted


@pytest.mark.anyio
async def test_native_start_database_error_contains_only_the_sealed_setting(dbsession: AsyncSession):
    node = InfraNode(agent_id="test-watermark-db-error", host="192.0.2.1", status="healthy")
    dbsession.add(node)
    await dbsession.flush()
    with pytest.raises(DBAPIError, match="value too long") as error:
        async with dbsession.begin_nested():
            await NativeCommands(dbsession, {}, owner="x" * 400).step(
                "start", node_id=node.id, command_type=NodeCommandType.START_NATIVE_WORKER.value,
                payload=start_payload(key=WATERMARK_KEY), timeout_sec=60, wait_sec=0,
            )

    formatted = "".join(traceback.format_exception(error.value))
    assert str(WATERMARK_KEY) not in formatted
    assert "key_sealed" in formatted
