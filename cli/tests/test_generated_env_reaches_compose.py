"""Every setting ``faden deploy`` writes into ``.env`` reaches a container.

The gateway's chat encryption key was generated into every install's ``.env``
and passed to no service: the gateway started without it, and every install
stored its chats in plain text (2026-10-02).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from faden_cli.core import secret_files
from faden_cli.core.env_gen import default_env_vars, fill_required_env, read_env_file, write_env_file

COMPOSE = Path(__file__).resolve().parents[2] / "shared" / "docker-compose.yaml"
#: Read by the RAG module's own compose file, in its own repository.
ELSEWHERE = {"FADEN_RAG_SERVICE_TOKEN", "FADEN_BACKEND_RAG_SERVICE_TOKEN"}


def _secret_files(compose: str) -> set[str]:
    """The .env keys compose mounts as files (core/secret_files.py writes them from .env)."""
    return set(re.findall(r"file: \./secrets/([A-Z0-9_]+)", compose))


def _mounted(service: str) -> dict[str, str]:
    """What *service* reads under /run/secrets: the name it reads, and the .env key the file is written from."""
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    files = {name: Path(spec["file"]).name for name, spec in doc["secrets"].items()}
    return {entry["target"]: files[entry["source"]] for entry in doc["services"][service].get("secrets", [])}


def test_every_generated_setting_reaches_a_container() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    as_files = _secret_files(compose)
    unused = sorted(
        key
        for key in default_env_vars()
        if key not in ELSEWHERE and key not in as_files
        and not re.search(r"\$\{" + re.escape(key) + r"[:}-]", compose)
    )
    assert unused == []


def test_the_chat_encryption_key_reaches_the_gateway() -> None:
    # Required: `faden` refuses to start the services without it, as the gateway does (faden deploy writes one).
    assert _mounted("faden-gateway")["FADEN_GATEWAY_ENCRYPTION_KEY"] == "FADEN_GATEWAY_ENCRYPTION_KEY"
    assert "FADEN_GATEWAY_ENCRYPTION_KEY" in secret_files.REQUIRED


def test_the_previous_keys_and_the_pepper_reach_the_services_that_read_them() -> None:
    """`faden secrets rotate` hands a service the old key through .env; the pepper keeps the machines connected."""
    for service in ("faden-backend", "faden-backend-worker"):
        mounted = _mounted(service)
        assert mounted["FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS"] == "FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS"
        assert mounted["FADEN_BACKEND_CREDENTIAL_PEPPER"] == "FADEN_BACKEND_CREDENTIAL_PEPPER"
    gateway = _mounted("faden-gateway")
    assert gateway["FADEN_GATEWAY_SETTINGS_MASTER_KEY_PREVIOUS"] == "FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS"
    assert gateway["FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS"] == "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS"
    assert _mounted("faden-mcp")["FADEN_MCP_ENCRYPTION_KEY_PREVIOUS"] == "FADEN_MCP_ENCRYPTION_KEY_PREVIOUS"


def test_the_provenance_keys_reach_the_engine() -> None:
    """Its signer and hash keys, written into .env by deploy, upgrade and up (core/provenance_keys.py)."""
    mounted = _mounted("faden-provenance")
    keys = ("FADEN_PROVENANCE_SIGNING_KEY", "FADEN_PROVENANCE_SIGNING_CERTS", "FADEN_PROVENANCE_HASH_KEYS")
    for key in keys:
        assert mounted[key] == key
        assert key not in secret_files.REQUIRED, "an install without the module starts without them"


def test_the_migrators_seal_provider_keys_with_the_installs_master_key() -> None:
    """Without it the migration (pr0vk3ys / pr0vk3yg) sealed them with the published development default."""
    assert _mounted("faden-backend-migrator")["FADEN_BACKEND_SETTINGS_MASTER_KEY"] == "FADEN_BACKEND_SETTINGS_MASTER_KEY"
    assert _mounted("faden-gateway-migrator")["FADEN_GATEWAY_SETTINGS_MASTER_KEY"] == "FADEN_BACKEND_SETTINGS_MASTER_KEY"


def test_the_token_for_a_macs_metrics_goes_to_the_macs_alone() -> None:
    """ASVS 5.0 V13.2.1: Prometheus presents it to the targets the backend marks native, and to no other."""
    path = Path(__file__).parents[2] / "shared" / "prometheus" / "prometheus.yml"
    jobs = {job["job_name"]: job for job in yaml.safe_load(path.read_text(encoding="utf-8"))["scrape_configs"]}
    native, others = jobs.pop("native-macs"), jobs
    # Prometheus fills in a missing job label with the job's name: it must not be the value that is kept.
    assert "native" not in jobs
    assert native["authorization"] == {"type": "Bearer", "credentials_file": "/run/secrets/native_metrics_token"}
    assert native["relabel_configs"] == [{"source_labels": ["job"], "regex": "native", "action": "keep"}]
    for job in others.values():
        assert "authorization" not in job
        assert job["relabel_configs"] == [{"source_labels": ["job"], "regex": "native", "action": "drop"}]
        assert job["file_sd_configs"] == native["file_sd_configs"]


def test_an_older_install_gets_a_token_of_its_own_and_keeps_it(tmp_path: Path) -> None:
    values = default_env_vars(profiles=[])
    first = values.pop("FADEN_BACKEND_NATIVE_METRICS_TOKEN")
    env = tmp_path / ".env"
    write_env_file(env, values)
    fill_required_env(env)
    added = read_env_file(env)["FADEN_BACKEND_NATIVE_METRICS_TOKEN"]
    assert len(added) >= 32 and added != first
    fill_required_env(env)
    assert read_env_file(env)["FADEN_BACKEND_NATIVE_METRICS_TOKEN"] == added
