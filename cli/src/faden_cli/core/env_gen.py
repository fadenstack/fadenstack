""".env file generation from Jinja2 templates.

Generates a production ``.env`` file with cryptographically random
secrets replacing every ``CHANGEME_*`` placeholder in the template.
The user can then override individual values via ``faden config set``.
"""

from __future__ import annotations

import re
import secrets
import string
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from faden_cli.core import provenance_keys
from faden_cli.core.private_files import write_durable
from faden_cli.core.registry import BUILTIN_MODULES, MODULES, module_env_vars
from faden_cli.core.sysinfo import calculate_tune_profile

#: The modules whose secrets every ``.env`` holds, from their registry entries (``secret_groups``,
#: ``dev_service_token``, ``dev_settings``): a module adds its tokens and keys there, nowhere here.
_MODULES = tuple(MODULES[name] for name in BUILTIN_MODULES)
#: One value per group, shared by every key in it: a service token the callers and the module hold, or a
#: key of the module's own (MCP's encryption key).
_MODULE_SECRET_GROUPS: tuple[tuple[str, ...], ...] = tuple(g for m in _MODULES for g in m.secret_groups)
_MODULE_SECRET_KEYS: tuple[str, ...] = tuple(key for group in _MODULE_SECRET_GROUPS for key in group)

#: What Loki's gate asks every request for (shared/gate/bearer.conf): the backend, Grafana and Alloy send it.
#: Loki has no sign-in of its own (ASVS 5.0 V13.2.1).
#: Not a key that seals data. Compose mounts it as a file (core/secret_files.py). A new value reaches the gate
#: and the services that send it when faden up recreates them (secret_files.TOKEN_USERS): compose does not.
LOKI_TOKEN_KEY = "FADEN_LOKI_TOKEN"  # noqa: S105 - the variable's name
#: The same for Prometheus (its gate, shared/gate/bearer.conf): the backend and Grafana send it.
PROMETHEUS_TOKEN_KEY = "FADEN_PROMETHEUS_TOKEN"  # noqa: S105 - the variable's name
#: The shortest token a gate starts with (gate/run.sh): secrets.token_urlsafe(32). Deploy writes 64.
GATE_TOKEN_MIN = 43
_GATE_TOKEN = re.compile(rf"[A-Za-z0-9_-]{{{GATE_TOKEN_MIN},}}")


def usable_gate_token(value: str) -> bool:
    """Whether a gate starts with *value* (gate/run.sh): GATE_TOKEN_MIN or more of deploy's characters."""
    return bool(_GATE_TOKEN.fullmatch(value))


def renew_gate_tokens(data: bytes) -> tuple[bytes, list[str]]:
    """An ``.env``'s *data* with a new random value for each gate token a gate would not start with.

    Read as :func:`read_env_file` reads it: lines as ``str.splitlines`` splits them, and of a key set twice
    the last line, the only one changed. Every other byte stays as it is, each line's own ending too. A gate
    token seals nothing: the services that use it get the new one when faden up recreates them. Returns the
    keys renewed, never values; *data* that is not UTF-8 as it is (read_env_file cannot read it either).
    """
    try:
        lines = data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return data, []
    seen: set[str] = set()
    renewed: list[str] = []
    for number in reversed(range(len(lines))):
        line = lines[number]
        body = (line.splitlines() or [""])[0]  # without its ending, whichever splitlines found
        key, found, value = body.strip().partition("=")
        key, value = key.strip(), value.strip()
        if key not in (LOKI_TOKEN_KEY, PROMETHEUS_TOKEN_KEY) or key in seen:
            continue
        seen.add(key)  # with "=" or without: read_env_file takes the key from this line (bare: no value)
        if found and value and not usable_gate_token(value):
            lines[number] = f"{key}={_random_secret()}{line[len(body):]}"
            renewed.insert(0, key)
    return "".join(lines).encode("utf-8"), renewed


# Keys that contain cryptographic secrets. These must never be replaced
# when regenerating an .env file because changing them would make
# previously encrypted data (chat content, DB settings, etc.) unreadable.
SECRET_KEYS: frozenset[str] = frozenset({
    "POSTGRES_PASSWORD",
    "REDIS_AUTH",
    "MINIO_ROOT_PASSWORD",
    "CLICKHOUSE_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD",
    "RABBITMQ_ADMIN_PASS",
    "RABBITMQ_BACKEND_PASS",
    "RABBITMQ_API_PASS",
    "RABBITMQ_PII_PASS",
    "LANGFUSE_NEXTAUTH_SECRET",
    "LANGFUSE_SALT",
    "LANGFUSE_ENCRYPTION_KEY",
    "FADEN_BACKEND_SETTINGS_MASTER_KEY",
    "FADEN_GATEWAY_ENCRYPTION_KEY",
    # What the machines' credential hashes are keyed with: a new value would disconnect every machine.
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
    "FADEN_BACKEND_NATIVE_METRICS_TOKEN",
    "USERS_SECRET",
    # Inter-service auth tokens — each downstream service has one shared
    # value across (api → service), (backend → service), (service receiver).
    # All keys of a service MUST stay in lock-step, so they're kept
    # together as a group on .env regeneration.
    "FADEN_BACKEND_RAG_SERVICE_TOKEN",
    "FADEN_RAG_SERVICE_TOKEN",
    # The modules' tokens, and the keys of their own (MCP's encryption key).
    *_MODULE_SECRET_KEYS,
    # The PII service reports its scan events to the backend with this.
    "FADEN_BACKEND_INTERNAL_TOKEN",
    "FADEN_PII_BACKEND_TOKEN",
    "FADEN_BACKEND_BOOTSTRAP_TOKEN",
    LOKI_TOKEN_KEY,
    PROMETHEUS_TOKEN_KEY,
})

#: What the backend asks for before it creates the first administrator (``POST /api/bootstrap``), sent by
#: ``faden deploy``. Without it bootstrap is refused: the first admin went to whoever asked first.
#: Settings deploy writes with their defaults and upgrade adds to an older .env (the compose file has the same
#: fallbacks). Rotation of every container's Docker log: the largest file and how many are kept per container,
#: so 50m x 5 is at most 250 MB each. FADEN_LOG_RETENTION_DAYS: how many days Loki keeps the logs Grafana shows
#: before it deletes them for good (shared/loki/local-config.yaml reads it; whole days, at least 1).
#: FADEN_REDIS_MAXMEMORY: the most memory Redis uses; at it Redis refuses
#: writes (noeviction) rather than the host running out (see the redis service in the compose file).
#: FADEN_DATA_DIR: empty keeps the company data (chat attachments and knowledge files, nothing else: see
#: ``DATA_DIR_VOLUMES``) in Docker named volumes; a directory puts it there instead (Help: Installing, Where the
#: data is kept).
DEPLOY_SETTINGS: dict[str, str] = {
    "FADEN_LOG_MAX_SIZE": "50m",
    "FADEN_LOG_MAX_FILE": "5",
    "FADEN_LOG_RETENTION_DAYS": "7",
    "FADEN_REDIS_MAXMEMORY": "1gb",
    "FADEN_DATA_DIR": "",
}

BOOTSTRAP_TOKEN_KEY = "FADEN_BACKEND_BOOTSTRAP_TOKEN"  # noqa: S105 - the variable's name

#: What the compose file has no fallback for (``${NAME:?...}``): compose stops on any of them missing, for
#: every command, whichever services it starts. It fell back to development values published with the
#: source code; ``faden deploy`` writes them all, ``faden upgrade`` adds the passwords and tokens an older
#: ``.env`` lacks (:func:`fill_required_env`; not a key that seals stored data, :func:`lost_data_keys`), and
#: ``faden dev up`` gives a development ``.env`` the development ones.
REQUIRED_KEYS: tuple[str, ...] = (
    "POSTGRES_PASSWORD",
    "REDIS_AUTH",
    "MINIO_ROOT_PASSWORD",
    "CLICKHOUSE_PASSWORD",
    "LANGFUSE_NEXTAUTH_SECRET",
    "LANGFUSE_SALT",
    "LANGFUSE_ENCRYPTION_KEY",
    "RABBITMQ_ADMIN_PASS",
    "RABBITMQ_API_PASS",
    "RABBITMQ_BACKEND_PASS",
    "RABBITMQ_PII_PASS",
    "GRAFANA_ADMIN_PASSWORD",
    "FADEN_BACKEND_SETTINGS_MASTER_KEY",
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
    # Prometheus presents it to a Mac's metrics port; the agent there gets its digest with a model's start.
    "FADEN_BACKEND_NATIVE_METRICS_TOKEN",
    # Every module's tokens and keys (registry.MODULES): required whether the module is switched on or not.
    *_MODULE_SECRET_KEYS,
    # Chats are sealed with it. An install from before it reached the gateway (2 October 2026) sets one by
    # hand, and `faden secrets seal` seals what was written in plain text (features/admin-guardrails.md, phase 3).
    "FADEN_GATEWAY_ENCRYPTION_KEY",
    # What Loki's and Prometheus's gates ask every request for (shared/gate/bearer.conf). Compose mounts
    # them as files (core/secret_files.py); `faden up` stops without them.
    LOKI_TOKEN_KEY,
    PROMETHEUS_TOKEN_KEY,
)

#: What the hashes of the machines' credentials are keyed with. It used to be the settings master key itself,
#: so a rotation of that key would have disconnected every machine (a hash cannot be re-keyed). Its own
#: setting lets the master key change: an upgrade copies the master key's value in, and `faden secrets
#: rotate` never touches it.
CREDENTIAL_PEPPER = "FADEN_BACKEND_CREDENTIAL_PEPPER"
SETTINGS_MASTER_KEY = "FADEN_BACKEND_SETTINGS_MASTER_KEY"

#: Keys that seal stored data, with the value the compose file used before release 0.4.2 when ``.env`` had
#: none. They are published with the source code, and an install that ran on one reads its data only with it.
#: Every ``.env`` the CLI wrote since has keys of its own, so a missing one is a lost one: the CLI stops
#: (:func:`lost_data_keys`), unless :data:`ALLOW_PUBLISHED_KEYS` says the install runs on these.
PUBLISHED_DATA_KEYS: dict[str, str] = {
    "FADEN_BACKEND_SETTINGS_MASTER_KEY": "dev-settings-master-key-change-me",
    "FADEN_MCP_ENCRYPTION_KEY": "dev-mcp-encryption-key-change-me-32b",
    "LANGFUSE_SALT": "mysalt",
    "LANGFUSE_ENCRYPTION_KEY": "0" * 64,
}

#: Lets the backend, the gateway and MCP start with a published key from :data:`PUBLISHED_DATA_KEYS`
#: (which they refuse otherwise), for an install that stored its data under it.
ALLOW_PUBLISHED_KEYS = "FADEN_ALLOW_PUBLISHED_KEYS"

#: Seals the chats. The CLI never writes the published development value for it, so it is not in
#: :data:`PUBLISHED_DATA_KEYS`: a missing one stops the command, whatever the permission above says.
CHAT_KEY = "FADEN_GATEWAY_ENCRYPTION_KEY"
#: Not needed while MCP is off: it stored nothing.
MCP_KEY = "FADEN_MCP_ENCRYPTION_KEY"

#: Keys that must hold one value: what the gateway and the backend present, and what the module expects.
_TOKEN_GROUPS: tuple[tuple[str, ...], ...] = tuple(
    module.service_token_keys for module in _MODULES if module.service_token_keys
)


def write_env_bytes(env_path: Path, data: bytes, *, keys_changed: bool = False) -> Path:
    """Write *data* as the install's ``.env``: every write of ``.env`` by this CLI goes through here.

    Atomic: the new content is written owner-only next to ``.env`` and moved over it (``Path.replace``), so a
    crash or a full disk leaves the old file or the new one, never half of either: a truncated ``.env`` lost
    every key of the install. ``secrets/`` is not written this way: compose bind-mounts those files, and a
    mounted file keeps showing the one it was mounted from.

    The key record (:mod:`faden_cli.core.key_record`) guards it: a write that would create a key the record
    lists but ``.env`` lacks, replace one, or remove one is refused with ``KeyRecordError`` before anything is
    written. *keys_changed* is for the three writers allowed to change a recorded key (``faden secrets
    rotate``, ``provenance_keys.ensure``, ``provenance_keys.keep_after_restore``): their write is not refused,
    and the record takes the new fingerprints.
    """
    from faden_cli.core import key_record  # noqa: PLC0415 -- it reads the provenance keys, which import this

    env_path = Path(env_path)
    before = env_path.read_bytes() if env_path.is_file() else None
    if not keys_changed:
        key_record.guard(env_path, data)
    replace_file(env_path, data)
    key_record.carry(env_path, before, data, keys_changed=keys_changed)
    return env_path


def replace_file(path: Path, data: bytes) -> None:
    """Write *data* to *path* owner-only and durably: the old file or the new, never half (``write_durable``)."""
    write_durable(path, data)


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a ``.env`` file into a dict, ignoring comments and blanks."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        if key:
            result[key.strip()] = value.strip()
    return result


def _random_password(length: int = 32) -> str:
    """Generate a URL-safe random password."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _random_hex(length: int = 64) -> str:
    """Generate a hex string of the given length."""
    return secrets.token_hex(length // 2)


def _random_secret(length: int = 48) -> str:
    """Generate a URL-safe base64 secret."""
    return secrets.token_urlsafe(length)


# ── Dev-mode defaults (matching existing shared .env) ─────────────


def dev_env_vars(
    *,
    profiles: list[str] | None = None,
) -> dict[str, str]:
    """Build env vars with standard dev credentials.

    Uses ``devpassword`` everywhere — matches the existing
    ``shared/.env`` used during development.
    """
    pw = "devpassword"

    env = {
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": pw,
        "POSTGRES_DB": "postgres",
        "GRAFANA_ADMIN_USER": "admin",
        "GRAFANA_ADMIN_PASSWORD": pw,
        "LANGFUSE_NEXTAUTH_SECRET": "dev-langfuse-nextauth-secret",
        "LANGFUSE_SALT": "dev-langfuse-salt",
        "LANGFUSE_ENCRYPTION_KEY": "0" * 64,
        "LANGFUSE_DATABASE_URL": f"postgresql://postgres:{pw}@postgres:5432/langfuse",
        "CLICKHOUSE_USER": "clickhouse",
        "CLICKHOUSE_PASSWORD": pw,
        "CLICKHOUSE_MIGRATION_URL": "clickhouse://clickhouse:9000",
        "CLICKHOUSE_URL": "http://clickhouse:8123",
        "REDIS_AUTH": pw,
        # Random here too: a gate starts with no token shorter than 43 characters (gate/run.sh).
        LOKI_TOKEN_KEY: _random_secret(),
        PROMETHEUS_TOKEN_KEY: _random_secret(),
        "MINIO_ROOT_USER": "minio",
        "MINIO_ROOT_PASSWORD": pw,
        "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT": "http://minio:9000",
        "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT": "http://minio:9000",
        # RabbitMQ — admin for management console, per-service for AMQP
        "RABBITMQ_ADMIN_USER": "admin",
        "RABBITMQ_ADMIN_PASS": pw,
        "RABBITMQ_BACKEND_PASS": pw,
        "RABBITMQ_API_PASS": pw,
        "RABBITMQ_PII_PASS": pw,
        # Settings master key — used to encrypt/decrypt secrets stored in the DB.
        # Must match FADEN_BACKEND_SETTINGS_MASTER_KEY in the backend .env.
        # JWT secrets are seeded automatically in the DB on first startup.
        "FADEN_BACKEND_SETTINGS_MASTER_KEY": "dev-settings-master-key-change-me",
        # The machines' credential hashes were keyed with the master key; a development stack keeps that.
        "FADEN_BACKEND_CREDENTIAL_PEPPER": "dev-settings-master-key-change-me",
        "FADEN_BACKEND_NATIVE_METRICS_TOKEN": "dev-native-metrics-token",
        "FADEN_GATEWAY_ENCRYPTION_KEY": "dev-encryption-key-change-me",
        # The modules' development tokens and key, the ones `faden dev up` runs them with
        # (registry.MODULES); the compose file requires them although dev mode runs the
        # modules on the host.
        **_dev_module_secrets(),
        "FADEN_GATEWAY_LANGFUSE_ENABLED": "false",
        "FADEN_BACKEND_GATEWAY_URL": "http://faden-gateway:8000",
        # Dev stacks opt IN to dev mode (seeded admin, /auth/dev-login); the
        # services and compose default to production.
        "FADEN_BACKEND_ENVIRONMENT": "dev",
        "FADEN_GATEWAY_ENVIRONMENT": "dev",
        **_module_environments("dev"),
        # Langfuse initial admin seeding
        "LANGFUSE_INIT_USER_EMAIL": "",
        "LANGFUSE_INIT_USER_PASSWORD": "",
        "LANGFUSE_INIT_USER_NAME": "Admin",
        "LANGFUSE_INIT_ORG_ID": "faden-org",
        "LANGFUSE_INIT_ORG_NAME": "fadenstack",
        "LANGFUSE_INIT_PROJECT_ID": "faden-project",
        "LANGFUSE_INIT_PROJECT_NAME": "fadenstack",
        "LANGFUSE_INIT_PROJECT_PUBLIC_KEY": "",
        "LANGFUSE_INIT_PROJECT_SECRET_KEY": "",
    }

    # Scalability tuning (conservative dev defaults)
    env.update(calculate_tune_profile("dev").to_env_dict())

    profs = profiles or []
    for prof in profs:
        env.update(module_env_vars(prof))

    return env


def _dev_module_secrets() -> dict[str, str]:
    """Every module's tokens and keys with the development values ``faden dev up`` runs it with.

    A token group holds the module's ``dev_service_token``; a key of its own (``FADEN_MCP_ENCRYPTION_KEY``)
    the module's development setting of that name (``ENCRYPTION_KEY`` in its ``dev_settings``).
    """
    values: dict[str, str] = {}
    for module in _MODULES:
        prefix = f"FADEN_{module.name.upper()}_"
        settings = dict(module.dev_settings)
        for group in module.secret_groups:
            if group == module.service_token_keys:
                value = module.dev_service_token
            else:
                value = settings[next(key for key in group if key.startswith(prefix)).removeprefix(prefix)]
            values.update(dict.fromkeys(group, value))
    return values


def _module_secrets() -> dict[str, str]:
    """A random value for each module secret group, the same for every key in it."""
    values: dict[str, str] = {}
    for group in _MODULE_SECRET_GROUPS:
        values.update(dict.fromkeys(group, _random_secret()))
    return values


def _module_environments(environment: str) -> dict[str, str]:
    """What each module runs as (``FADEN_<NAME>_ENVIRONMENT``): ``dev`` or ``production``."""
    return {f"FADEN_{module.name.upper()}_ENVIRONMENT": environment for module in _MODULES}


# ── Production defaults (random secrets) ──────────────────────────


def default_env_vars(
    *,
    profiles: list[str] | None = None,
) -> dict[str, str]:
    """Build a dict of env vars with generated secrets.

    These correspond to the placeholders in the ``.env.j2`` template.
    """
    postgres_password = _random_password(24)
    redis_password = _random_password(24)
    minio_password = _random_password(24)

    # Inter-service auth tokens. One random value per downstream service,
    # written to every env var of its group (api → service, backend → service,
    # service receiver) so they stay in lock-step. The receiver-side
    # ``verify_service_token`` fails open when its env var is empty, so it
    # is critical that these are generated and propagated for production
    # deployments. The modules' groups come from the registry (_module_secrets).
    rag_service_token = _random_secret()
    internal_token = _random_secret()

    env = {
        # Postgres
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": postgres_password,
        "POSTGRES_DB": "postgres",
        # Grafana
        "GRAFANA_ADMIN_USER": "admin",
        "GRAFANA_ADMIN_PASSWORD": _random_password(16),
        # Loki's and Prometheus's gates (shared/gate/bearer.conf)
        LOKI_TOKEN_KEY: _random_secret(),
        PROMETHEUS_TOKEN_KEY: _random_secret(),
        # Langfuse
        "LANGFUSE_NEXTAUTH_SECRET": _random_secret(),
        "LANGFUSE_SALT": _random_secret(32),
        "LANGFUSE_ENCRYPTION_KEY": _random_hex(64),
        "LANGFUSE_DATABASE_URL": f"postgresql://postgres:{postgres_password}@postgres:5432/langfuse",
        # ClickHouse
        "CLICKHOUSE_USER": "clickhouse",
        "CLICKHOUSE_PASSWORD": _random_password(24),
        # Redis
        "REDIS_AUTH": redis_password,
        # MinIO
        "MINIO_ROOT_USER": "minio",
        "MINIO_ROOT_PASSWORD": minio_password,
        # RabbitMQ — admin for management console, per-service for AMQP
        "RABBITMQ_ADMIN_USER": "admin",
        "RABBITMQ_ADMIN_PASS": _random_password(24),
        "RABBITMQ_BACKEND_PASS": _random_password(24),
        "RABBITMQ_API_PASS": _random_password(24),
        "RABBITMQ_PII_PASS": _random_password(24),
        # Settings master key — used to encrypt/decrypt secrets stored in the DB.
        # JWT secrets are seeded automatically in the DB on first startup.
        "FADEN_BACKEND_SETTINGS_MASTER_KEY": _random_secret(),
        # Keys the machines' credential hashes. Its own value, so rotating the master key leaves the
        # machines connected (`faden secrets rotate`).
        "FADEN_BACKEND_CREDENTIAL_PEPPER": _random_secret(),
        "FADEN_BACKEND_NATIVE_METRICS_TOKEN": _random_secret(),
        "FADEN_GATEWAY_ENCRYPTION_KEY": _random_secret(),
        "FADEN_GATEWAY_LANGFUSE_ENABLED": "false",
        "FADEN_BACKEND_GATEWAY_URL": "http://faden-gateway:8000",
        "FADEN_BACKEND_ENVIRONMENT": "production",
        "FADEN_GATEWAY_ENVIRONMENT": "production",
        **_module_environments("production"),
        "USERS_SECRET": _random_secret(),
        **DEPLOY_SETTINGS,
        # Inter-service auth tokens (see comment above). Every caller's env var
        # must equal the receiver's. Each module's tokens, and the keys of its
        # own: MCP's encrypts the credentials it stores, and an install without
        # one would run on the development key, the same for every install.
        **_module_secrets(),
        "FADEN_BACKEND_RAG_SERVICE_TOKEN": rag_service_token,
        "FADEN_RAG_SERVICE_TOKEN": rag_service_token,
        # What the PII service presents to the backend, apart from the token it expects on its own routes.
        "FADEN_BACKEND_INTERNAL_TOKEN": internal_token,
        "FADEN_PII_BACKEND_TOKEN": internal_token,
        # Asked for by the backend before it creates the first administrator;
        # deploy sends it. Without it bootstrap is refused.
        BOOTSTRAP_TOKEN_KEY: _random_secret(),
        # Langfuse initial admin seeding (populated during bootstrap)
        "LANGFUSE_INIT_USER_EMAIL": "",
        "LANGFUSE_INIT_USER_PASSWORD": "",
        "LANGFUSE_INIT_USER_NAME": "Admin",
        "LANGFUSE_INIT_ORG_ID": "faden-org",
        "LANGFUSE_INIT_ORG_NAME": "fadenstack",
        "LANGFUSE_INIT_PROJECT_ID": "faden-project",
        "LANGFUSE_INIT_PROJECT_NAME": "fadenstack",
        "LANGFUSE_INIT_PROJECT_PUBLIC_KEY": "",
        "LANGFUSE_INIT_PROJECT_SECRET_KEY": "",
    }

    # Worker counts and pools are not set here: deploy, upgrade and
    # ``up --gen-env`` size them with ``faden tune`` (core/tune.py).

    # Module activation
    profs = profiles or []
    for prof in profs:
        env.update(module_env_vars(prof))

    return env


# ── Template rendering ────────────────────────────────────────────


def render_env_file(
    template_dir: Path,
    *,
    template_name: str = ".env.j2",
    variables: dict[str, str] | None = None,
) -> str:
    """Render the ``.env.j2`` template with the given variables."""
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=select_autoescape(),
        keep_trailing_newline=True,
    )
    tmpl = env.get_template(template_name)
    return tmpl.render(**(variables or {}))


def write_env_file(
    output_path: Path,
    variables: dict[str, str],
    *,
    preserve_secrets: bool = False,
) -> Path:
    """Write a ``.env`` file from a variable dict (no template needed).

    This is the simpler path: just write ``KEY=VALUE`` lines directly.
    Suitable when we don't need Jinja2 logic in the env file.

    If *preserve_secrets* is True and *output_path* already exists,
    any keys listed in :data:`SECRET_KEYS` that are present in the
    existing file will be kept instead of being replaced, and so is the
    provenance signer, which is issued from the install's authority rather
    than with the other defaults.

    Whatever else is replaced, every provenance hash-key version of the
    existing file stays: what was hashed with one is checked with it
    (core/provenance_keys.py).
    """
    existing = read_env_file(output_path)
    if preserve_secrets:
        for key in SECRET_KEYS:
            if key in existing and key in variables:
                variables[key] = existing[key]
        # Also fix derived values that embed a secret. Langfuse's URL keeps the database it names: built from
        # POSTGRES_DB (`postgres`), it put every install's Langfuse on the server's own database, which
        # backups leave out (core/langfuse_db.py moves it).
        if "POSTGRES_PASSWORD" in existing and "LANGFUSE_DATABASE_URL" in variables:
            from faden_cli.core.langfuse_db import database_of  # noqa: PLC0415

            pw = existing["POSTGRES_PASSWORD"]
            user = variables.get("POSTGRES_USER", "postgres")
            url = existing.get("LANGFUSE_DATABASE_URL") or variables["LANGFUSE_DATABASE_URL"]
            db = database_of(url)
            variables["LANGFUSE_DATABASE_URL"] = (
                f"postgresql://{user}:{pw}@postgres:5432/{db}"
            )
    _keep_provenance_keys(existing, variables, signer=preserve_secrets)
    lines: list[str] = []
    lines.append("# Generated by faden init — do not edit manually unless you know what you're doing.")
    lines.append(f"# Generated at: {_timestamp()}")
    lines.append("")

    # Group by prefix for readability
    groups: dict[str, list[tuple[str, str]]] = {"core": []}
    for key, value in variables.items():
        if key.startswith("FADEN_"):
            group = "faden"
        elif key.startswith("LANGFUSE_"):
            group = "langfuse"
        elif key.startswith("CLICKHOUSE_"):
            group = "clickhouse"
        else:
            group = "core"
        groups.setdefault(group, []).append((key, value))

    group_labels = {
        "core": "Core Infrastructure",
        "langfuse": "Langfuse",
        "clickhouse": "ClickHouse",
        "faden": "Fadenstack Services",
    }

    for group_key in ["core", "langfuse", "clickhouse", "faden"]:
        items = groups.get(group_key, [])
        if not items:
            continue
        lines.append(f"# ── {group_labels.get(group_key, group_key)} ──")
        for k, v in items:
            lines.append(f"{k}={v}")
        lines.append("")

    # Always write LF line endings — .env is consumed by Linux containers.
    # Readable by its owner only: it holds every password and key of the install.
    return write_env_bytes(output_path, "\n".join(lines).encode("utf-8"))


def _keep_provenance_keys(existing: dict[str, str], variables: dict[str, str], *, signer: bool) -> None:
    """Into *variables*: every provenance key version of *existing*, and with *signer* its signer.

    The versions are those of the hash keys and the watermark keys.

    The signer is issued from the install's authority, not with the other defaults, so *variables* lacks it.
    """
    if signer:
        for key in provenance_keys.SIGNER_KEYS:
            if existing.get(key) and not variables.get(key):
                variables[key] = existing[key]
    for name in provenance_keys.VERSIONED_KEYS:
        kept = provenance_keys.keep_versions(existing.get(name, ""), variables.get(name, ""), name)
        if kept:
            variables[name] = kept


def ensure_bootstrap_token(env_path: Path) -> bool:
    """Give an install's ``.env`` the bootstrap token when it has none; whether it was added.

    An ``.env`` written before the token existed keeps its other values. Deploy
    never rewrites an existing ``.env``, and the backend refuses bootstrap without
    the token, so an install whose first deploy stopped before the administrator
    was made would otherwise never get one.
    """
    env = read_env_file(env_path)
    if env.get(BOOTSTRAP_TOKEN_KEY):
        return False
    env[BOOTSTRAP_TOKEN_KEY] = _random_secret()
    write_env_file(env_path, env)
    return True


class DataKeysLost(RuntimeError):  # noqa: N818 -- named like restore_swap's RestoreFailed
    """``.env`` lacks a key that seals stored data. The text says what to do; nothing was written."""

    def __init__(self, env_path: Path, keys: list[str]) -> None:
        self.keys = keys
        exported = [key for key in keys if _is_exported(read_env_file(env_path), key)]
        folder = env_path.parent / "secrets"
        # The key's own file (core/secret_files.py) outlives its line: it holds the value the services last started
        # with, which a backup from before a key rotation does not.
        held = [key for key in keys if key not in exported and _file_value(folder / key)]
        rest = [key for key in keys if key not in exported and key not in held]
        lines = [f"{env_path} has no value for {', '.join(keys)}."]
        lines.append("  Data on this server is sealed with it and opens with no other value. Nothing was changed.")
        if exported:
            lines.append(f"  Written as `export NAME=value`: {', '.join(exported)}. Remove the word export.")
        if held:
            lines.append(
                f"  {folder} still holds a value for {', '.join(held)}: the one the services last started with. It is "
                "newer than a backup taken before a key rotation. Copy the file's content into .env as the key's value."
            )
        if rest:
            lines.append(f"  Put the line of {', '.join(rest)} back from a backup (its .env.bak).")
        if held or rest:
            lines.append("  Then run the command again.")
        lines.append("  Installed by hand before release 0.4.2? See Help: Installing, Secrets in .env.")
        super().__init__("\n".join(lines))


def _is_exported(env: dict[str, str], key: str) -> bool:
    """Whether *key* stands in the file as ``export KEY=value``, which compose reads and the CLI does not."""
    return any(name.split() == ["export", key] and value for name, value in env.items())


def _file_value(path: Path) -> str:
    """What a key's own file holds (core/secret_files.py); empty when it cannot be read."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def lost_data_keys(env: dict[str, str], *, profiles: list[str] | tuple[str, ...] = ()) -> list[str]:
    """The keys that seal stored data and have no value in *env*.

    A value of the CLI's own would let the services start, seal new data with it and leave the old data
    closed; the published one can be read by anyone (ASVS 5.0 V13.3.1, V16.5.3). The pepper is not one of
    them: a ``.env`` from before it lacks it rightly, and gets the master key's value.
    """
    lost = [] if env.get(CHAT_KEY) else [CHAT_KEY]
    if env.get(ALLOW_PUBLISHED_KEYS, "").lower() != "true":
        lost += [key for key in PUBLISHED_DATA_KEYS if not env.get(key) and (key != MCP_KEY or "mcp" in profiles)]
    return lost


def fill_required_env(env_path: Path, *, profiles: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Give an install's ``.env`` every key the compose file requires that it lacks; notes for the operator.

    Everything else in the file stays as it is. A missing token gets the value the rest of its group holds,
    or a new random one; a missing password a random one (deploy and upgrade then set Postgres to it, see
    ``_sync_postgres_password``). A missing key that seals stored data is never made up:
    :class:`DataKeysLost`, and the file stays as it is. Only an ``.env`` with :data:`ALLOW_PUBLISHED_KEYS`
    gets the published value, with a note to change it. Not for MCP's key when MCP is not switched on here:
    it stored nothing.
    """
    current = read_env_file(env_path)
    lost = lost_data_keys(current, profiles=profiles)
    if lost:
        raise DataKeysLost(env_path, lost)
    defaults = default_env_vars(profiles=list(profiles))
    added: dict[str, str] = {}
    for group in _TOKEN_GROUPS:
        value = next((current[key] for key in group if current.get(key)), None) or defaults[group[0]]
        added.update({key: value for key in group if not current.get(key)})
    kept: list[str] = []
    for key in REQUIRED_KEYS:
        if current.get(key) or key in added:
            continue
        if key == CREDENTIAL_PEPPER:
            # An install from before the pepper had its own setting hashed its machines' credentials with
            # the master key: that exact value, so they stay valid. Never a random one, and never the value
            # the master key has after a rotation.
            master = current.get(SETTINGS_MASTER_KEY) or added.get(SETTINGS_MASTER_KEY)
            added[key] = master or PUBLISHED_DATA_KEYS[SETTINGS_MASTER_KEY]
        elif key in PUBLISHED_DATA_KEYS and (key != MCP_KEY or "mcp" in profiles):
            added[key] = PUBLISHED_DATA_KEYS[key]
            kept.append(key)
        else:
            added[key] = defaults[key]
    # Not secrets: the settings a release introduced, written with their defaults. A key the operator
    # set, even to nothing, stays as it is.
    added.update({key: value for key, value in DEPLOY_SETTINGS.items() if key not in current})
    if "POSTGRES_PASSWORD" in added and current.get("LANGFUSE_DATABASE_URL"):
        from faden_cli.core.langfuse_db import database_of  # noqa: PLC0415

        user = current.get("POSTGRES_USER") or "postgres"
        db = database_of(current["LANGFUSE_DATABASE_URL"])
        added["LANGFUSE_DATABASE_URL"] = f"postgresql://{user}:{added['POSTGRES_PASSWORD']}@postgres:5432/{db}"
    if added:
        _put_env(env_path, added, header="Required by the compose file (faden upgrade)")
    return [
        f"{key} was not in .env. {ALLOW_PUBLISHED_KEYS}=true says this install runs on the published "
        "development value, so that is now written there. Change it with `faden secrets rotate` (Help: Rotating the keys)."
        for key in kept
    ]


def set_env_values(env_path: Path, values: dict[str, str]) -> None:
    """Set *values* in the install's ``.env``, the rest of the file as it is."""
    _put_env(env_path, values, header="Set by faden deploy")


def fill_dev_env(env_path: Path) -> list[str]:
    """Give a development ``.env`` the keys the compose file requires that it lacks, with development values.

    A development stack's own ``.env`` predates them: the compose file supplied fixed values. A gate token
    shorter than a gate starts with (the fixed ones development had) gets a new one. Returns the keys it added
    or replaced, never their values.
    """
    current = read_env_file(env_path)
    dev = dev_env_vars()
    added = {key: dev[key] for key in REQUIRED_KEYS if not current.get(key)}
    for key in (LOKI_TOKEN_KEY, PROMETHEUS_TOKEN_KEY):
        if len(current.get(key, "")) < GATE_TOKEN_MIN:
            added[key] = dev[key]
    if CREDENTIAL_PEPPER in added and current.get(SETTINGS_MASTER_KEY):
        added[CREDENTIAL_PEPPER] = current[SETTINGS_MASTER_KEY]  # what keyed the hashes before the setting
    if added:
        _put_env(env_path, added, header="Required by the compose file (faden dev up)")
    return list(added)


def _put_env(env_path: Path, values: dict[str, str], *, header: str) -> None:
    """Set *values* in the ``.env`` at *env_path*: a key it has is rewritten in place, the rest appended."""
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    where = _key_lines(lines)
    for key, value in values.items():
        if key in where:
            lines[where[key]] = f"{key}={value}"
    appended = [f"{key}={value}" for key, value in values.items() if key not in where]
    if appended:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"# ── {header} ──", *appended]
    # LF and owner-only, like write_env_file.
    write_env_bytes(env_path, ("\n".join(lines) + "\n").encode("utf-8"))


def rewrite_env(
    env_path: Path,
    *,
    set_values: dict[str, str],
    remove: tuple[str, ...] = (),
    header: str = "Key rotation (faden secrets rotate)",
    keys_changed: bool = False,
) -> None:
    """Set and remove keys in an install's ``.env`` in one atomic step, the rest of the file as it is.

    For ``faden secrets rotate``, whose steps each rest on what ``.env`` says, and for the provenance keys
    (core/provenance_keys.py), through :func:`write_env_bytes`. A key it removes loses its line; a key it sets
    keeps its place, and one it adds goes under *header*. *keys_changed*: the caller is one of the writers
    allowed to change a key the key record lists, and the record follows (see :func:`write_env_bytes`).
    """
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    where = _key_lines(lines)
    dropped = {where[key] for key in remove if key in where}
    for key, value in set_values.items():
        if key in where:
            lines[where[key]] = f"{key}={value}"
    appended = [f"{key}={value}" for key, value in set_values.items() if key not in where]
    lines = [line for number, line in enumerate(lines) if number not in dropped]
    if appended:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"# ── {header} ──", *appended]
    # LF and owner-only from the first byte, like write_env_file.
    write_env_bytes(env_path, ("\n".join(lines) + "\n").encode("utf-8"), keys_changed=keys_changed)


def set_module_env(
    env_path: Path,
    *,
    enable: list[str] | tuple[str, ...] = (),
    disable: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Switch modules on or off in an install's ``.env``, changing nothing else.

    Enabling writes the module's settings (its ``*_ENABLED`` switches and its
    URLs) and gives every secret it needs a random value when the file has
    none; a token group missing only some of its keys takes the value the
    others hold. Disabling sets its switches to false and keeps its secrets:
    data may already be encrypted with them. Returns the keys it set, never
    their values.

    ``faden module enable`` used to record the module in faden.yaml
    only. Its containers started, but the gateway and the backend kept the
    compose file's ``*_ENABLED=false`` and answered "MCP module is not
    enabled.", and MCP encrypted with the compose file's fixed dev key.
    """
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    where = _key_lines(lines)
    current = {key: lines[number].partition("=")[2].strip() for key, number in where.items()}
    changes = {**_enabling(current, enable), **_disabling(current, disable)}
    if not changes:
        return []
    appended = [f"{key}={value}" for key, value in changes.items() if key not in where]
    for key, value in changes.items():
        if key in where:
            lines[where[key]] = f"{key}={value}"
    if appended:
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["# ── Modules (faden module enable) ──", *appended]
    # LF, like write_env_file: the file is read by Linux containers. Owner-only, like write_env_file.
    write_env_bytes(env_path, ("\n".join(lines) + "\n").encode("utf-8"))
    return list(changes)


def _key_lines(lines: list[str]) -> dict[str, int]:
    """Which line of an ``.env`` sets each key."""
    where: dict[str, int] = {}
    for number, line in enumerate(lines):
        text = line.strip()
        if text and not text.startswith("#") and "=" in text:
            where[text.partition("=")[0].strip()] = number
    return where


def _enabling(current: dict[str, str], names: list[str] | tuple[str, ...]) -> dict[str, str]:
    """The settings and missing secrets that switch *names* on."""
    changes: dict[str, str] = {}
    for name in names:
        module = MODULES[name]
        changes.update({key: value for key, value in module.env_vars if current.get(key) != value})
        for group in module.secret_groups:
            value = next((current[key] for key in group if current.get(key)), None) or _random_secret()
            changes.update({key: value for key in group if not current.get(key)})
    return changes


def _disabling(current: dict[str, str], names: list[str] | tuple[str, ...]) -> dict[str, str]:
    """The switches that turn *names* off; their secrets stay."""
    return {
        key: "false"
        for name in names
        for key, _value in MODULES[name].env_vars
        if key.endswith("_ENABLED") and current.get(key) != "false"
    }


def _timestamp() -> str:
    """Return an ISO timestamp string."""
    from datetime import datetime, timezone

    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
