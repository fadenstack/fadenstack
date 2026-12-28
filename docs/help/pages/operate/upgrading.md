# Upgrading

How to move the server to a new release, then the agents on the GPU machines, and how to move a cluster to a
newer runtime. Each is a separate step that you start; nothing upgrades itself.

| What | How | What it interrupts |
|---|---|---|
| The server | `faden upgrade` | The console and the gateway, for the minutes the services restart. Models keep running |
| A machine's agent | Run the install line again on the machine | Nothing: the agent restarts, the models keep running |
| A cluster's runtime | **Runtime** on the cluster's page | Every model on that cluster, while it loads again |

## How you hear about a new release

Once a day the server reads the public list of Fadenstack releases, `https://fadenstack.com/updates/v1/index.json`.
Nothing about your server is sent: the list is fetched like any file and compared on the server. When a newer
release is out, the administrators see it:

| Where | What |
|---|---|
| **Updates** in the console | The release this server runs, the newest one and what it fixes, the commands to run for this install, and what each part runs: the services, every machine's agent, every cluster's runtime |
| **Needs attention** on the dashboard | An item for each newer release; a release that fixes security problems as a warning |
| A banner on the console's pages | For a release that fixes security problems, and when the release this server runs no longer gets fixes |
| E-mail | One message to the administrators for a release that fixes security problems, when e-mail is set up |
| The `faden` command | One line after a command, at most once a day: `Fadenstack <new> is available` |

Nothing is installed by itself: you run the commands, as described below.

The same daily check also reads the list of Fadenstack apps (the desktop agent, the Office add-ins, the Nextcloud
app and the Chrome extension) in the same way: see [Fadenstack apps](apps.md).

![The banner on the console's pages: a newer release fixes security problems, with See updates](../images/operate/update-banner.png)

### When a release is out

1. A banner on the console's pages, or an item under **Needs attention** on the dashboard, says that a release is
   out. Select **See updates**, or the item.

    ![Needs attention on the dashboard with the item Security update: Fadenstack 0.4.2](../images/operate/update-attention.png)

2. **Updates** shows the release this server runs, the newest one, how urgent it is (**Update available**,
   **Security update**, **Critical update**) and what it fixes. **Release notes** opens the release on
   [fadenstack.com/releases](https://fadenstack.com/releases/).

    ![The Updates page: this server runs 0.4.1, 0.4.2 is a security update, the commands to upgrade, and the newer releases](../images/operate/updates.png)

3. Under **How to upgrade**, copy the commands and run them on the server, as in
   [Upgrade the server](#upgrade-the-server). They match how `faden` was installed on this server, and name the exact
   release when one cannot be skipped.

    ![How to upgrade: pipx upgrade fadenstack, faden upgrade --dry-run, faden upgrade -y](../images/operate/updates-commands.png)

4. When the upgrade is done, **Updates** says **Up to date**. When the release brings a newer agent for the GPU
   machines, **Updates** says so, and the machines show **Agent *version* available**: see
   [Update the machines' agents](#update-the-machines-agents).

A banner for a security update can be hidden until the next release (**Hide until the next release**, in this
browser). A banner for a critical update, or for a release that no longer gets fixes, cannot be hidden.

On the command line, `faden` says the same after a command, at most once a day:

```text
$ faden status
...
Fadenstack 0.4.2 is available (you have 0.4.1) -- it fixes security problems.
Upgrade: pipx upgrade fadenstack, then faden upgrade
```

??? info "Parts of this install"
    Below the releases, **Updates** lists what each part runs against what this release expects: every service,
    every machine's agent, every cluster's runtime, and the release the command-line tool last installed.

    | Status | Meaning |
    |---|---|
    | **Current** | It runs what this release expects |
    | **Update available** | A newer one is here to take: a machine's agent, or a cluster's runtime (see below) |
    | **Other release** | A service runs another release than the rest. Run `faden upgrade` again |
    | **Unknown** | It does not say which release it runs: a service built on this server from source code, or a machine that never reported |
    | **Stopped** | The service is not running |

??? info "More about the update check"
    - **Check now** on **Updates** reads the list at once; the daily check needs no one.
    - `faden deploy` asks whether to check; `--update-check` or `--no-update-check` answers without asking.
      Change it later in the console under **Settings**, **Updates** (**Check for new releases**), and for the
      command line with `update_check: false` in `faden.yaml` or `FADEN_NO_UPDATE_CHECK=1`.
    - **Release channel** `preview` also announces release candidates, to try a release before it is out.
    - The list is signed. The server and `faden` accept only a list signed by the Fadenstack project, and never
      an older list than the one they have, so a changed list can neither hide a release nor invent one.
    - `faden version` and `faden doctor` check at once and say how to upgrade.
    - Some releases cannot be skipped. **Updates** and `faden version` then name the releases to install one after
      the other, and `faden upgrade` refuses to skip one.
    - On a command line that is not a terminal (scripts, the backup timer) `faden` says nothing.

### A server without internet access

- **Behind a proxy:** set **Proxy for the release list** under **Settings**, **Updates**.
- **With a web server of your own:** copy `index.json` and `index.json.sig` from `https://fadenstack.com/updates/v1/`
  to it, unchanged, and set **Release list address** to the copy's address.
- **With neither:** download the two files on another computer and upload them on **Updates**, under **No internet
  on this server?**

Or switch the check off: **Updates** still shows what each part of the install runs.

## Before you start

- **Free disk space.** The new images need a few GB, a new runtime image up to about 15 GB per kind of machine,
  and the backup the upgrade takes needs room for the databases. Check with `df -h`.
- **Know which install the tool is set up for:** `faden config show` names it (`install_dir`).
- **Pick a time.** People see a maintenance page while the services restart.

## Upgrade the server

1. Upgrade the command-line tool. It carries the release:

    ```bash
    pipx upgrade fadenstack        # or: uv tool upgrade fadenstack
    ```

    **Updates** in the console shows this command for the way the tool was installed on this server, and the
    exact version when a release cannot be skipped.

2. See what the upgrade would do:

    ```bash
    faden upgrade --dry-run
    ```

    It names the release it moves to (`Release: <current> -> <new> (pull published images)`), and runs the key
    check the upgrade starts with (below): it pulls the new release's backend, gateway and MCP images for it, and
    changes nothing else. It ends with exit code 1 when a key does not open what it sealed.

3. Run it:

    ```bash
    faden upgrade -y
    ```

4. Check it (below).

??? info "What the upgrade does, in order"
    1. checks Docker, and that no container it is about to replace was created by something else;
    2. checks the keys, before anything changes (`--skip-doctor` does not skip it): the new release's backend,
       gateway and MCP images (pulled when they are not on the server; a failed pull stops the upgrade) each open
       the stored data with the keys in `.env`, in a container of their own that only reads: no migration runs and
       no service starts. A table the database does not have yet is said to be not checked. A key that does not
       open what it sealed stops the upgrade here, with the service, key, column and how many values, and
       nothing has changed (see the table at the end). A check that cannot run stops it too: PostgreSQL does not
       start, a service gives no answer or takes too long, or its settings cannot be read. There is no flag to
       skip it. An install from a source checkout uses the images built last, which may not carry the check yet;
    3. makes the backup key when the install has none, so that the backup is encrypted (see
       [Encrypted backups](backups.md#encrypted-backups));
    4. backs up every database, the `.env` and the certificate material into `~/fadenstack/backups/<time>/`, and
       stops, before it changes anything, if nothing could be backed up or a database could not be dumped;
    5. replaces the deployment files with the new release's. It adds to `.env` only the settings the release
       introduces. Every value you set is kept, except the sizing of the services: that is worked out again for
       the host, as `faden tune` does. When a key that seals stored data is missing, the upgrade stops before
       step 1 and changes nothing (see [When it does not work](#when-it-does-not-work)). There are two exceptions,
       both only while the [key record](backups.md#the-key-record) does not list the key. With
       `FADEN_ALLOW_PUBLISHED_KEYS=true`, it writes the published value, except for the chat key. With MCP switched
       off, a missing `FADEN_MCP_ENCRYPTION_KEY` gets a new random value. If you used MCP before, put the old value
       back first. When the key record lists the key, the upgrade stops after step 2 instead, and nothing has
       changed;
    6. pulls the new release's images;
    7. behind the maintenance page, first copies the chat attachments that an install from before release 0.4.4 holds
       inside the gateway container into their volume, and compares every file by its SHA-256 hash. If a file
       cannot be copied or does not match, the upgrade stops here, before anything is replaced: the old services
       keep running and the files are untouched (see the table at the end). With `FADEN_DATA_DIR` set, it
       likewise copies the files of the chat and knowledge volumes into the data folders and verifies them
       (see [Where the company data is kept](installing.md#where-the-company-data-is-kept));
    8. restarts the services; the database migrations run here, and the two Postgres
       logins with fixed passwords that earlier releases made (`llm_user`, `faden_backend`, used by nothing) are
       switched off. Before release 0.7.1, Langfuse kept its users, projects, API keys and prompts in the server's
       own database `postgres`, which a backup leaves out: the upgrade moves them into their own database
       `langfuse`, once, with Langfuse stopped and every table's rows compared, so backups hold them from then on.
       Their old copy stays in `postgres` for going back. If the move cannot be made, Langfuse stays where it was
       and the upgrade says so;
    9. waits for the console API to answer (up to 120 s) and runs the key check again: each of the backend, the gateway and
       the MCP service (when on) reads one stored value of each column sealed with its keys, and shows none. Then it
       writes the key record (see [The key record](backups.md#the-key-record)) and lifts the maintenance page. If a
       service does not start, the backend is not healthy within 120 s, or a key does not open what it sealed, the
       upgrade fails with exit code 1 and prints the steps to go back (see [Going back](#going-back)). The
       maintenance page is lifted anyway;
    10. fetches the runtime images the new release names. Only what changed is downloaded. A failed pull stops
       nothing: retry it with `faden runtime-images`.

| Option | What it does |
|---|---|
| `--dry-run` | Show what would happen and run the key check, which pulls the new release's images; change nothing else |
| `-y` | Do not ask before starting |
| `--backup-dir PATH` | Put the pre-upgrade backup elsewhere |
| `--no-backup` | Skip the backup. Only when you have a current one. The backup key is still made |
| `--runtime-images ARCHS` | Which runtime images to fetch: `all`, `none`, `x86_64`, `aarch64`. Remembered |

`all` selects the Linux images, so add `darwin-arm64` to the server's selection for a Mac cluster, for example
`--runtime-images all,darwin-arm64`.

!!! note "The chat checks roles since release 0.4.2"
    Before, every active account could chat. Now people chat with `default_user` or a role that has the
    `chat.*` permissions. After the upgrade, an account you gave only other roles, such as `operator` or
    `viewer`, no longer chats: tick `default_user` for it as well (see [Users](../administer/users.md)).

!!! note "Logs are kept 7 days from 0.7.5"
    Loki, which keeps the logs you read in Grafana, deletes log lines older than 7 days. Before 0.7.5 it deleted
    nothing. After you upgrade to 0.7.5, it removes the older logs within a few hours. They are gone for good, as
    neither a default backup nor the upgrade's own backup holds logs. To keep them longer, add
    `FADEN_LOG_RETENTION_DAYS=90` (or the days you need) to `.env` before you upgrade; `faden upgrade` keeps it.
    Export what you need first. See [Log retention](installing.md#log-retention).

!!! warning
    An upgrade only moves forward: the databases are migrated to the new release. The tool refuses to move an
    install to an older release, and going back to the release before is not possible yet (see
    [Going back](#going-back)).

Changes you made to the deployment files themselves, such as `nginx/nginx.conf`, are replaced. Keep your changes
in `.env`.

### What people see meanwhile

![The maintenance page: Fadenstack is being updated, and it reloads by itself when it is back](../images/operate/maintenance-page.png)

| Who | What they see while the services restart |
|---|---|
| People in the console | Every page of the console shows "Fadenstack is being updated" and reloads itself into the console once it is back. |
| Scripts and SDKs | The API (`/api`) and the gateway (`/v1`) answer `503` with `Retry-After: 30`, so scripts and SDKs can wait and retry. |
| A console page left open | It notices the new version and offers **Reload**; a page with text typed and not sent is never reloaded by itself. |

The models on the clusters keep running throughout: a cluster runs on its machines, not on the server.

### Maintenance by hand

The same maintenance page can be switched on for your own work. The services keep running; only the front door
changes.

```bash
faden maintenance on -m "Back at 15:00"   # the note is shown on the page
faden maintenance status
faden maintenance off
```

An upgrade leaves maintenance you switched on by hand switched on.

### Check it

```bash
faden status                                           # every service up; healthy where it has a check
curl --cacert ~/fadenstack/tls/ca.crt https://ai.example.internal/api/health   # 200
```

Then sign in to the console. The machines and clusters are as they were.

### Database image downloaded since 8 December 2026 {#servers-installed-since-8-december-2026}

This step is for a server that downloaded the database image on or after 8 December 2026, 10:10 UTC, with release 0.7.2
or older. That build is newer than the one in 0.7.3. In 0.7.2, `faden deploy`, `faden upgrade` and `faden up --pull`
download it.

- If the server was first installed in that time, your data opens, but PostgreSQL writes `collation version mismatch` to
  its log at every connection. It also refuses to create further databases.
- If it was installed earlier, text indexes may hold entries in the newer build's sort order. No warning appears.

Run this once after the upgrade in both cases, when few people work:

```bash
docker exec faden-postgres sh -c '
for db in $(psql -U postgres -Atc "SELECT datname FROM pg_database WHERE datallowconn"); do
  psql -q -U postgres -d "$db" -c "REINDEX DATABASE \"$db\"" -c "ALTER DATABASE \"$db\" REFRESH COLLATION VERSION"
done'
```

It rebuilds the indexes of every database and records the library version they are now sorted with. In the first case,
the same warning appears once more for each database while it runs. Saving to a table waits while its indexes are
rebuilt. On any other server the command does no harm.

Do not run `ALTER EXTENSION vector UPDATE` after the upgrade. It fails with `no update path from version 1.0.0 to 0.8.7`.
Data and vector search work without it.

### Passwords of their own

Installs first set up with release 0.4.2 or 0.4.3 gave three more logins the console administrator's password:
Grafana, RabbitMQ's management and Langfuse's first user (`LANGFUSE_INIT_USER_EMAIL`). Where two or more of them
share a password, `faden upgrade` gives each of those a new random one. It does this only where `.env` has
`FADEN_BACKEND_ENVIRONMENT=production`.

The new passwords are only in `.env`, in `GRAFANA_ADMIN_PASSWORD`, `RABBITMQ_ADMIN_PASS` and
`LANGFUSE_INIT_USER_PASSWORD`.

Grafana's new password also replaces one that someone changed in Grafana itself. Langfuse's first user gets the new
one only if the shared password still opened it. If not, or if there is no such user yet, the upgrade says so, and
the new value is only for a user Langfuse creates.

If one of these changes fails, the upgrade warns, names the service and still completes. That service keeps the
shared password, in `.env` too, and `FADEN_LOGINS_TO_SEPARATE` lists it. Run `faden upgrade` again to try once more.

If the shared password is still the console administrator's, change that one too (see
[Change your password](../use/account.md#change-your-password)). Older unencrypted backups still hold it, and so may
`.bootstrap-credentials` in the install folder. Delete that file, as [Installing](installing.md#without-questions)
says.

## Upgrade the PII module

The resolved detector, pinned revision and locale pack are retained during upgrades, including `-y`.
A new recommendation does not replace the installed model. Use `--pii-model auto` to select the current
recommendation explicitly, or `--pii-locale german-v1` to restrict content languages. Changing execution
with `--pii-profile cpu` preserves a catalog-configured detector. For older installations without a saved
detector ID, that explicit CPU option retains its previous meaning: migrate to Patronus ONNX.

An enabled PII module is included in `faden upgrade`. A disabled module stays disabled. Its existing secrets,
model directory and policies are kept.

1. Run `faden upgrade --dry-run` to inspect the planned upgrade. This makes no PII changes or model downloads.
2. Run `faden upgrade`. The PII step checks GPU compatibility and offers a mode choice. The current mode is the
   default. On a CPU-only server with an older installation, choose `legacy` to retain English-only detection or
   `cpu` to adopt the multilingual CPU detector.
3. Run `faden doctor` and review the installed profile in [the personal data settings](../administer/policies.md#personal-data).

`faden upgrade -y` asks no questions and retains a compatible installed mode. If an installed GLiNER2 detector
cannot use its GPU, it runs on CPU with its existing profile; CPU processing is slower. It does not silently
switch an existing detector to another model. To change explicitly:

```bash
faden upgrade --pii-model patronus-onnx-v1 --pii-profile cpu
faden upgrade --pii-model gliner2-multi-v1 --pii-profile gpu-shared
```

A detector change keeps saved policies and requires explicit adoption of the installed profile in the console.
Without the matching profile, protected requests follow their configured failure policy. A required model
download or verification failure stops the upgrade before service replacement. For offline setup, supply a
verified `--pii-model-dir`.

## Update the machines' agents

A new release may expect a newer node agent than the machines run. The **Machines** list and each machine's page
then show **Agent *version* available** on that machine, with the version the server expects. Agents never update themselves, and the server never
updates them: you pick the window.

![The Add a machine panel with the install line to copy](../images/operate/add-machine-panel.png){ width="360" }

1. In the console, open **Machines** and select **Add a machine**, and copy the install line.
2. On each machine, run the line again, the same way you ran it the first time: with `sudo` for an agent that runs
   as a system service, without it for one that runs as a user service.

The installer downloads the agent the server now expects, sees that the machine is already a member, and
restarts the agent on the new build. There is nothing to approve. The models on the machine keep running.

??? info "Why the models keep running"
    The agent is the machine's link to the server, and the cluster's containers do not depend on it running.

Update the agents soon after an upgrade. Some features need a recent agent on every machine of a cluster, and
the console names the machines to update when one is missing (for example on the cluster's **Traffic between
machines** card, or in a drain plan).

### Machines without internet access

Machines without internet access install the agent from the server's own copy in `~/fadenstack/agent-binaries/`.
Replace those files after every server upgrade with the new release's builds (`faden-agent-linux-x86_64`,
`faden-agent-linux-aarch64`, with their `.sha256` files), from the project's releases page. Nothing replaces them
for you, and an old copy holds back the machines that rely on it.

## Move a cluster to another runtime

A runtime is the image a cluster's machines run: Ray and vLLM together, built for that kind of machine. When a
newer certified runtime is out, the cluster's **Runtime** card says so. Nothing changes until you switch.

![The Runtime card on a cluster's page: the runtime it runs, and Switch to with Switch](../images/operate/cluster-runtime-card.png)

1. Open **Clusters**, then the cluster.
2. On the **Runtime** card, choose the runtime under **Switch to** and select **Switch**.
3. Read the warning and select **Restart on this runtime**.

Each machine's container is made again from the new image (a machine that does not hold it yet fetches it first),
and every model on the cluster loads again. Plan a window for it.

??? info "More about runtimes"
    The cluster's **Runtime** card says whether it is certified: **Certified**, **Partly certified** or **Not
    certified**. A release ships a **Recommended** runtime for each kind of machine, can ship a newer **Preview**,
    and keeps an older one to go back to. A new cluster gets the recommended one.

    A cluster keeps the runtime it was started with: through restarts, through recovery after a fault, and through
    server upgrades that ship a newer one. It also keeps the settings it was started with, such as where models and
    caches are mounted. When a release changes them, the **Runtime** card says so and the models keep serving;
    **Apply and restart** takes the new settings, and nothing restarts by itself.

    A **Preview** runs models the recommended runtime cannot; choose it for a cluster that needs those models. The
    model marketplace says **Cannot run here** for a model that needs a newer runtime than the cluster runs (see
    [Models](../administer/models.md)).

## Going back

!!! warning "Under testing"
    Going back to the release before an upgrade is being tested. The sure way back is still a snapshot of the
    whole server taken before the upgrade: a virtual machine snapshot or a disk image.

Every upgrade leaves a backup in `~/fadenstack/backups/<time>/` and names it. To go back to the release before
this one (0.7.4.1), restore that backup with the `faden` you have now. Then install that release's `faden` and run
`faden deploy` with it: three steps in all. Everything done after the backup is lost: chats, usage, approvals
given since.

The upgrade's backup is encrypted: the upgrade makes the backup key first when the install has none.
`faden restore` opens it with the recovery key if it is still on the server (in
`~/fadenstack/backup-recovery-key.txt`), and asks for it otherwise. `--key-file PATH` reads it from a file (see
[Encrypted backups](backups.md#encrypted-backups)). A failed upgrade prints the steps to go back.

!!! warning "Earlier releases do not have the security fixes of 0.7.5"
    Upgrade again as soon as you can. Keys and passwords that you replaced after the backup are the old ones
    again. Replace them once more (see [Rotating the keys](rotating-keys.md)).

!!! warning "Releases before 0.7.1 are withdrawn"
    Releases before 0.7.1 make pictures without the safeguards the EU AI Act (Article 5) requires from
    2 December 2026 (see [Image generation is off](../administer/models.md#image-generation-is-off)), and are
    withdrawn: their gateway and backend images are no longer published. A backup that an upgrade took from one
    of them can be restored only while that release's images are still on the server. The restore brings back the picture models
    as they ran: stop each one on its deployment page at once, and upgrade again as soon as you can.

1. **Restore the upgrade's backup** with the `faden` you have now:

    ```bash
    faden restore ~/fadenstack/backups/<time>
    ```

    It starts the earlier release, which the backup's `.env` names (`VERSION`). Its images must be on the server
    or in the registry the `.env` names. The restore also records that release as the one the install runs. The
    earlier release's `faden` then accepts the install as its own. The summary at the end names the release
    (**.env: restored (release 0.7.4.1)**) and what is still to do.
    The earlier release's services cannot check their keys yet, and the restore says so.

    A `faden` refuses a backup of a release newer than itself (see [Restore](backups.md#restore)). Going back
    restores the backup the upgrade took, which holds the earlier release.

2. **Install the earlier release's `faden`**, the way `faden` is installed on the server (`FADEN_CLI_INSTALLER` in
   `.env` says which). If the summary names another release, use that one in the command:

    ```bash
    pipx install --force fadenstack==0.7.4.1    # installed with pipx
    uv tool install --force fadenstack==0.7.4.1 # installed with uv
    faden --version
    ```

3. **Run `faden deploy` with it.** This brings back the earlier release's deployment files:

    ```bash
    faden deploy
    ```

    From then on the earlier `faden` looks after the install. To move forward again, install the newer `faden` and
    run `faden upgrade`.

| The restore replaces | It keeps |
|---|---|
| Each database the backup holds, made exactly the backup's: the tables this release added go | The deployment files as the upgrade wrote them; the earlier release starts with them until `faden deploy` (step 3) writes its own |
| `.env` and the certificate material | Databases and volumes the backup does not hold |
| The volumes the backup holds (a backup with `--include-volumes`) | Models, runtime images, the machines |

A cluster created after the backup keeps running on its machines; take it over instead of creating it again (see
[Taking over clusters](taking-over.md)).

**Models downloaded after the backup** keep their files in the model store, but the Models page no longer lists them.
They still use disk space. To remove them, select **Look for models already on this server** on the
[**On this server**](../administer/models.md#on-this-server) tab. It adds an entry for each downloaded model whose
files have none. Then **Delete** the ones you do not need, with **Also delete its files from this server**. Do this
while that model is not downloading, syncing to machines or being deployed. Do not delete model folders by hand: the
folders hold only links, and the files stay behind. A model deleted after the backup can come back as an entry whose
files are gone. Delete that entry and download the model again before you deploy it.

## When it does not work

| You see | What to do |
|---|---|
| **`These containers have names this installation uses, but it did not create them`** | A container with one of Fadenstack's names was made some other way, by hand or by another compose project. The message lists them and the command to remove them (`docker rm -f <name>`). Removing a container keeps its data volumes. Then run the upgrade again. |
| **`This CLI (<version>) is older than the install (<version>).`** | The tool is older than the release the install runs. Upgrade the tool first. |
| **`<version> cannot upgrade straight to <version>: <version> has to come first.`** | A release in between cannot be skipped. Install the tool of the release named, run `faden upgrade`, then install the newer tool and run `faden upgrade` again. The message gives the commands. |
| **Updates** says the release list could not be read | The server has no internet, or needs a proxy. See [A server without internet access](#a-server-without-internet-access). |
| **`Backup failed — aborting upgrade.`** | The lines above it name each database that could not be saved, with the reason. Usually it is a full disk, or Postgres not running. Free space, check `faden status`, and run it again. Use `--no-backup` only if you have a current backup. |
| **`... has no value for FADEN_...`** or **`... for LANGFUSE_...`** | The `.env` lacks a key that seals stored data, or its line starts with `export`. Nothing was changed. With a new key the stored data would not open. Where the line starts with `export`, remove that word. Otherwise put the line back with the right value. Look first in `secrets/<KEY>` in the install folder: it holds the value the services last started with. If that file is empty or missing, take the line from the newest backup's `.env.bak`. A backup from before the last rotation holds an older key: the next command then stops and names the file in `secrets/`, which keeps the current key. For an encrypted backup, see [Reading .env from an encrypted backup](backups.md#env-from-an-encrypted-backup). The two `LANGFUSE_` keys have no file in `secrets/`, so take them from a backup. Then run the command again. For an install started by hand before release 0.4.2, see [Secrets in .env](installing.md#an-install-started-by-hand-before-release-042). |
| **`Chat attachments could not be copied ...`** or **`... exist in the data volume with other content ...`** | An install from before release 0.4.4 keeps chat attachments inside the gateway container, and the upgrade must copy them into the volume before it replaces the container. It could not, or the volume already holds a file of the same name with other content. Nothing was replaced and no file was overwritten; the old services still run. Free disk space or fix the cause the message names (for a file that differs, move the one you do not want out of the volume), then run `faden upgrade` again. |
| **`The backend did not become healthy within 120 s.`** | The upgrade did not finish: the services were restarted, but the console API does not answer. Check `faden logs backend`. The upgrade ends with exit code 1 and prints the steps to go back (`faden restore ~/fadenstack/backups/<time>`, then `pipx install --force fadenstack==<release>`). Fix the cause and run `faden upgrade` again, or go back (see [Going back](#going-back)). The maintenance page is lifted anyway, so whatever runs can be reached. |
| **`The keys in .env do not open data this install has stored. That was so already before this upgrade, which has changed nothing`** | The key check before the upgrade found stored values no key in `.env` opens, and names the service, key, column and how many. Nothing was changed. Look for the `.env` they were sealed with in an older backup's `.env.bak`, put it back, and run `faden upgrade` again. If no backup holds it, nobody can open those values any more: `faden secrets clear-unreadable` clears them for good, after a backup (see [When no backup holds the right .env](backups.md#when-no-backup-holds-the-right-env)), and then the upgrade goes on. |
| **`The keys could not be checked, so the upgrade does not start. Nothing was changed`**, or **`PostgreSQL did not start, so the keys could not be checked.`** | The check ran into something other than a key: PostgreSQL is not running or not healthy, a service's check gave no answer or took too long, or a setting in `.env` spans more than one line (the message names it). Nothing was changed. Check `faden status` and `faden logs postgres`, fix what the message names, then run `faden upgrade --dry-run` again, and upgrade. |
| **`<image> could not be pulled: ...`**, then **`Nothing was changed: the images are needed for the key check and the upgrade.`** | The key check needs the new release's images, and could not get them: no internet, a proxy, or a registry login. Fix that and run it again. On a server without internet, load the images first (`docker load`); images already on the server are not pulled again. |
| **`The keys in .env do not open the data they sealed ...`**, at the end of the upgrade | The upgrade did not finish. When the message says **The same keys opened this data before the upgrade**, its first check passed: going back restores the data as it was (see [Going back](#going-back)), or put back the `.env` the data was sealed with and run `faden upgrade` again. When it says the keys could not be checked before the upgrade (a source checkout, or an image without the check), going back helps only if they opened the data before it: see [The key record](backups.md#the-key-record). |
| **`Stopped before writing .env: it would create <KEY> ...`** (or **`replace`**, **`remove`**) | The key record lists a key that `.env` lacks or has changed, and `faden` does not write over it. Nothing was changed. The message names the newest backup: put the value from its `.env.bak` back into `.env`, then run `faden upgrade` again. See [The key record](backups.md#the-key-record). |
| **`... this release names a build that is on no registry.`** | A runtime image for one kind of machine is not published. The upgrade is not affected and running clusters keep their images. A machine of that kind can still get the image from another machine of its cluster that holds it. |
| The disk is full: Postgres, the log store and the other stores restart over and over | Nothing works until there is space: remove images no container uses (`docker image prune`), move old backups off the server, then run the upgrade again. The dashboard warns earlier: **Disk space low**. |
| **Langfuse restarts again and again, and `faden logs langfuse-web` shows `Error: P3009`** | An earlier start of Langfuse stopped in the middle of a database migration. Langfuse applies no further migration until that one is marked. See [Langfuse stops with P3009](#langfuse-stops-with-p3009). |

### Langfuse stops with P3009

Langfuse's web service restarts again and again. `faden logs langfuse-web` shows lines like these, with the
migration's name and time:

```text
Error: P3009

migrate found failed migrations in the target database, new migrations will not be applied. [...]
The `20260707170000_add_project_home_dashboard` migration started at 2026-12-22 23:41:27.066499 UTC failed
```

An earlier start of Langfuse stopped during a database migration. This has been seen on a first deploy, when
Langfuse's worker and web service blocked each other (a deadlock). A deadlock undoes the whole migration, so it can
run again.

1. Check why the migration failed. This command only reads:

   ```bash
   docker exec -i faden-postgres psql -U postgres -d langfuse -c "SELECT migration_name, logs FROM _prisma_migrations WHERE finished_at IS NULL AND rolled_back_at IS NULL;"
   ```

   It shows one row: the migration's name and its log. Go on only if the log says `deadlock detected`. For any other
   reason, stop and contact [support](https://fadenstack.com/support/).

2. Make a backup: `faden backup`.
3. Stop both Langfuse containers so that they stop restarting:

   ```bash
   docker stop faden-web faden-worker
   ```

4. Mark the failed migration as undone:

   ```bash
   docker exec -i faden-postgres psql -U postgres -d langfuse -c "UPDATE _prisma_migrations SET rolled_back_at = now() WHERE finished_at IS NULL AND rolled_back_at IS NULL;"
   ```

   It answers `UPDATE 1`.

5. Start Langfuse web alone, so that it runs the migration before the worker starts:

   ```bash
   docker start faden-web
   ```

6. Wait until `faden logs langfuse-web` shows `All migrations have been successfully applied` below the P3009 lines.
7. Run `faden up`. It starts Langfuse's worker and the rest.

The commands assume the database `langfuse` and the user `postgres`, as `faden deploy` sets them up. If
`LANGFUSE_DATABASE_URL` in `.env` ends in another database name, or `POSTGRES_USER` names another user, contact support.
