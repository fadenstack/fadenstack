# Backups

`faden backup` saves everything the server needs to come back: every database, the `.env` with its keys, and the
certificate material the machines trust. `faden restore` puts it back; restoring is still being tested (see [Restore](#restore)). A nightly backup is set up
when you install.

## What a backup holds

| Part | In the backup | Why it matters |
|---|---|---|
| Every database on the server's Postgres | Yes | Users, settings, providers, machines, clusters, deployments, chats, the request log |
| Langfuse's users, projects, API keys and prompts | Yes, from release 0.7.1 on | Before, Langfuse kept them in the server's own database `postgres`, which a backup leaves out. `faden upgrade` to 0.7.1 moves them into their own database; until then, `faden backup` says that it leaves them out. Langfuse's traces are in ClickHouse (see **Logs, metrics, traces** below) |
| `.env` | Yes, unless `--db-only` | It holds the key the chats are encrypted with and the keys that seal stored secrets (the Hugging Face token, secret settings, the MCP servers' credentials). A database restored without its `.env` has chats and secrets nobody can read |
| The key record (`.faden-keys.json`) | Yes, unless `--db-only` | The names and fingerprints of the keys that seal stored data, never the keys. A restore puts it back with the `.env` (see [The key record](#the-key-record)) |
| Certificate material (`tls/`, `tls-ca/`) | Yes, unless `--db-only` | The served certificate and the server's own certificate authority with its private key. With them, a rebuilt server is one the machines still trust |
| The release, migration versions and checksums | Yes | The release the install ran and the `faden` version that took the backup, which `faden restore` shows. It checks the database dumps, the volume archives, the certificate files, `.env.bak` (from release 0.5.0 on) and the key record (from 0.7.5 on) before it changes anything |
| Files uploaded to the knowledge base | With `--include-volumes` | Without it, only the text read from them is in the backup, not the files themselves. With `FADEN_DATA_DIR` set, the backup reads (and a restore writes) its `knowledge` folder |
| Files attached to chats | With `--include-volumes` | Without it, only the text read from them is in the database, not the files themselves. With `FADEN_DATA_DIR` set, the backup reads (and a restore writes) its `chat-files` folder |
| Models | No | They can be downloaded again. Keep a copy of models you imported rather than downloaded |
| Logs, metrics, traces | With `--include-volumes`, except metrics | They are kept on the server for viewing (the logs for `FADEN_LOG_RETENTION_DAYS` days, 7 by default, then deleted for good); a backup without them loses nothing the server needs |
| Runtime images | No | `faden runtime-images` fetches them again |
| The GPU machines | Nothing to back up | They hold no state the server needs; their clusters keep running if the server is lost |

!!! warning
    A backup holds private keys and every secret of the install. Encrypt them (see
    [Encrypted backups](#encrypted-backups)), keep them as private as `.env`, and keep copies off the server: a
    backup on the same disk does not survive losing the disk.

On the server, a backup is readable by the user who runs `faden` only, like `.env`; `faden deploy` and
`faden upgrade` do the same for backups made before.

## Back up now

```bash
faden backup
```

It asks for confirmation (`-y` skips it), then writes `~/fadenstack/backups/<time>/` and lists what it saved.

A backup is made only when every database could be saved. If one fails, nothing of that run is kept, and no older
backup is deleted:

| You see | What to do |
|---|---|
| **`pg_dump failed for <database>: ...`**, then **`Not every database could be dumped, so no backup was made.`** | The first line gives the reason, for example a full disk. Fix it and run the backup again. The backups from before are still there. |
| **`The databases could not be listed: ...`**, then the same second line | Postgres did not answer when it was asked which databases it has. Check `faden status` and run the backup again. |

| Option | What it does |
|---|---|
| `--output-dir PATH` | Write the backup elsewhere, such as a mounted backup disk. A relative path is taken inside the install directory |
| `--retain N` | Keep only the N most recent backups of this kind in that directory (default 5). Older ones of the same kind are deleted |
| `--db-only` | Databases only, without `.env` and certificate material. Keep a copy of `.env` apart, as private as the backups |
| `--include-volumes` | Also the files uploaded to the knowledge base, the files attached to chats, the logs, the traces and Grafana's own data. Not the models |
| `-y` | Do not ask |

A backup is made only when every database could be dumped. If one cannot, the backup fails and nothing of it is kept:

| You see | What to do |
|---|---|
| **`pg_dump failed for <database>: <reason>`**, then **`The backup failed: not every database could be dumped. The incomplete backup was removed (<time>).`** | The reason says why: usually a full disk, or Postgres not reachable. Fix it and run the backup again. The backups made before are untouched. In `faden upgrade` the same failure stops the upgrade before anything is changed. |

??? info "How `--retain` counts"
    Each backup records what made it: the nightly timer, you with `faden backup`, or `faden upgrade`. `--retain`
    counts and deletes only backups of its own kind, so a manual `faden backup --retain 3` leaves the nightly
    backups alone, and an upgrade does not push them out. A manual backup keeps 5 unless you pass another number,
    the nightly one keeps 7 (see below), and every `faden upgrade` keeps 5 of its own. Backups made before this
    release have no kind and count as manual; a nightly timer set up before it keeps counting as manual until you
    run `faden backup schedule` again.

## The nightly backup

`faden deploy` offers a nightly backup at 03:00 that keeps the last 7, and turns it on with `-y`. To change or
stop it:

```bash
faden backup schedule --at 01:30 --retain 14
faden backup schedule --off
```

Its output goes to `~/fadenstack/backups/backup.log`. While the install has no backup key, the log says
**`This nightly backup is NOT encrypted`** for each run.

Each run is recorded in the audit trail. Administrators see a notice at the top of every admin page in the console
while:

- the latest nightly backup failed. This notice shows as an error and stays until a nightly backup is made and
  recorded;
- the latest one is not encrypted, because the install has no backup key;
- the latest one was made but removed no older backup, because `.env` disagrees with the key record (see
  [The key record](#the-key-record));
- no nightly backup was recorded for two days. The schedule may have stopped, or the server was off. Or the backend
  was not running at the time, so the backup could not be recorded.

The log and the audit trail say why a backup failed. After `faden backup schedule --off`, the console expects no
nightly backup. If you switched it off with a release before 0.7.5, run `faden backup schedule --off` once more.

??? info "How the nightly backup is started"
    It runs as a systemd user timer (`systemctl --user list-timers`), or from your crontab where there is no
    systemd.

The nightly backup writes into `~/fadenstack/backups/`, on the same disk as the data. Copy the backups elsewhere
with your own tooling, or schedule `faden backup -y --output-dir <your backup disk>` with your own scheduler
instead.

Every `faden upgrade` also takes a backup before it changes anything.

## Encrypted backups

Once the install has a backup key, every backup is encrypted. Each file in it is encrypted to the key's public
half, which stays on the server, so the nightly backup runs on its own. Only the **recovery key** opens a backup:
without it nobody reads one, whether they hold the backup disk or administer this server. Fadenstack keeps no copy
of it.

`faden deploy` makes the key. `faden upgrade` makes it too when the install has none, before its backup, so the
backup an upgrade takes is encrypted. With `--no-backup`, the key is still made. There is one exception, only on a
damaged install. If the backup key is missing but the recovery key is still on the server, `faden upgrade` makes no
key. Its backup is then not encrypted. Someone at the terminal is asked **Show the recovery key now, to keep it off this
server?**

- **Yes** shows the recovery key once and checks two groups of it, as `faden backup key create` does (below).
- **No**, or `-y`, leaves the recovery key on the server, in `~/fadenstack/backup-recovery-key.txt`, readable by the
  user who runs `faden` only. The upgrade warns and goes on.

To make the key yourself:

```bash
faden backup key create
```

1. The recovery key is shown once: `FADEN-BACKUP-KEY1` and twelve groups of characters.
2. Keep a copy off the server, in a password manager or on paper kept somewhere safe, and confirm that you did.
3. The screen is cleared, and you are asked for two groups of the key, at random positions, from your copy. Three
   wrong answers show the key again from the start.

With `--write-to PATH` the key goes into a file instead, such as one on a USB stick (never inside the install
folder), and is read back to check it.

??? info "After an unattended install (`faden deploy -y`), or an upgrade that left the key"
    Nobody is there to see the key, so it is left in `~/fadenstack/backup-recovery-key.txt`, readable by the user
    who runs `faden` only. While it is there, the key is on the same server as the backups: `faden backup`,
    `faden upgrade` and `faden backup key status` remind you until you copy it off the server and run
    `faden backup key confirm`. That asks for two groups from your copy, then deletes the file. `faden restore` uses a recovery key that is
    still on the server by itself; otherwise it asks for it.

| Command | What it does |
|---|---|
| `faden backup key status` | Whether backups are encrypted, to which key, and what is still to do |
| `faden backup key check` | Checks that your copy of the recovery key is still this install's; nothing is stored. Do it once a year and with every restore test |
| `faden backup key create --replace` | A new key. The backups made so far still need the old recovery key |

Only a small `backup.json` stays readable in an encrypted backup: when it was made, what made it, the release it
holds, and which key opens it. Backups made before the install had a key stay as they are and are restored as before; delete them once
encrypted ones exist.

!!! warning
    Without the recovery key, the backups made with it cannot be restored, by anyone.

### Reading .env from an encrypted backup {#env-from-an-encrypted-backup}

`faden backup env` shows the `.env` of a backup and restores nothing. For an encrypted backup it asks for the
recovery key. It also takes the key that is still on the server, or the file that `--key-file` names. It decrypts
only the `.env`, in memory, and writes nothing to disk unless `--output` names a file.

```bash
faden backup env <backup folder> --only FADEN_BACKEND_SETTINGS_MASTER_KEY
```

| Option | What it does |
|---|---|
| `--only NAME` | Shows only the line of `NAME`. Repeat it for more lines |
| `--output FILE` | Saves to a new file that only you can read, instead of showing it. It never replaces an existing file |
| `--key-file FILE` | Reads the recovery key from this file |

`.env` holds keys, and what the command shows stays in the terminal's scrollback. So prefer `--only`, and delete a
saved file once you are done. The audit trail records who read which backup's `.env` and whether it was saved, never
a value. When the backend is not running, the command says that it could not record this.

Without the recovery key, the backup cannot be opened. For Langfuse, [Langfuse keys](rotating-keys.md#langfuse-keys) says what to do then.

## The key record

Some keys in `.env` seal data that is stored in the databases: `FADEN_BACKEND_SETTINGS_MASTER_KEY`,
`FADEN_GATEWAY_ENCRYPTION_KEY`, `FADEN_MCP_ENCRYPTION_KEY`, the pepper `FADEN_BACKEND_CREDENTIAL_PEPPER`, and each
version of the provenance hash and watermark keys (`FADEN_PROVENANCE_HASH_KEYS`, `FADEN_PROVENANCE_WATERMARK_KEYS`).
A key that is lost or replaced by a new one cannot open what it sealed. To make that impossible by accident,
`faden` keeps a **key record**, `.faden-keys.json`, beside `.env` in the install folder, readable by you only.

It lists each of these keys by name and fingerprint (the first 16 hex digits of its SHA-256), never the key itself,
and the SHA-256 of the `.env` it was written for. `faden` writes it only once it has checked that the keys in `.env`
open the stored data: at the end of `faden upgrade` and `faden deploy`, by `faden up` when there is none yet or `.env`
was changed outside `faden` (by hand, or by an older `faden`'s restore), and by `faden restore` before it drops the
old databases. An install upgraded from an old release gets the keys it lacks as before, and then its record.

From then on no `faden` command creates, replaces or removes one of these keys. Only `faden secrets rotate` (see
[Rotating the keys](rotating-keys.md)) and the handling of the provenance keys by `faden` itself change them, and the
record follows.

The services read the keys that have a single value from their own files in `secrets/`, in the install folder.
Before it starts the services, `faden` writes these files from `.env`. A file holds the key the services last started
with. So `faden` writes no other value over it, unless `.env` keeps the file's value too (as `..._PREVIOUS` during a
rotation). This holds with and without a key record. A restore may put the backup's keys into the files. If it goes
back, it puts the server's own keys back.

| You see | What to do |
|---|---|
| **`Stopped before writing .env: it would create <KEY>, which the key record lists but .env lacks`** (or **`replace <KEY>`**, **`remove <KEY>`**, **`remove version N of <KEY>`**) | Nothing was changed. If the message names a file in `secrets/`, that file holds the recorded value: copy its content into `.env` as the key's value. Otherwise the message names the newest backup: its `.env.bak` holds the key. Put the value back into `.env` and run the command again. |
| **`secrets/<KEY> holds another value than .env has for <KEY>, and .env keeps that value nowhere else`**, from a command that starts the services | Nothing was written. The file holds the key the services last started with, and data stored since then is sealed with it. The line in `.env` was put back from a backup older than a key rotation, or was given a new value. Copy the file's content into `.env` as the key's value. Move the file out of `secrets/` only if `.env` holds the right value and no stored data needs the file's value. Then run the command again. |
| **`--force-env writes .env anew, with new keys ...`**, from `faden deploy --force-env` or `faden up --env-gen` | Refused on an install with a key record. Only when the data is gone for good and you want new keys, remove `.faden-keys.json` first, then run the command again. |
| **`The keys in .env do not open the data they sealed ...`**, from `faden up` (exit code 1) | The `.env` is not the one the data was sealed with. Put back the `.env` it was sealed with, such as the `.env.bak` of a backup, then run `faden up` again: the data is as it was. If no backup holds that `.env`, see [When no backup holds the right .env](#when-no-backup-holds-the-right-env). |

`faden doctor` shows the state of the record (written for the `.env` there is, none yet, written for another `.env`,
or does not read), whether the keys open the stored data, and the state of the backup key.

Every backup carries the record beside `.env.bak` (as `.faden-keys.json`, with its checksum in the manifest), and a
restore puts it back with the `.env`. A backup from before release 0.7.5 has none: the restore then writes the record
from the restored `.env`, once the keys open the restored data.

While `.env` lacks a key the record lists, or holds another value of one, a backup (`faden backup`, the nightly
backup, the upgrade's) is still made and kept, but removes no older backup: they may be the only ones whose `.env.bak`
still holds the recorded value. It says so, names the keys and the newest backup that holds them, and `faden backup`
ends with exit code 1, so the nightly backup shows as failed. Put the recorded value back into `.env` from that
backup; then backups rotate again. An encrypted backup says which keys it holds by their fingerprints, in the clear.

### When no backup holds the right .env

Older releases could replace a key (`faden deploy --force-env`, `faden up --env-gen`, an older `.env` put back), and
what was sealed with the key before stayed in the database, readable by nobody. The key check then stops
`faden upgrade` before it starts, and `faden up` and `faden deploy` after they start the services. First look for the
`.env` those values were sealed with: every backup holds one (`.env.bak`), older backups too. If none holds it,
those values cannot be opened by anyone any more, and you can clear them for good:

```bash
faden secrets clear-unreadable
```

1. It lists, per service, key and column, how many stored values open with no key in `.env`, and what clearing
   does to them. Values that open are not listed and stay as they are.
2. You type **`clear <count>`**, the number it shows, at a terminal. There is no `-y`, and it does not read the
   answer from a pipe or a script: without a terminal it stops before anything. Anything else changes nothing.
3. It takes an encrypted backup that no rotation removes (its kind is `kept`), so the values can still come back
   from it if the right `.env` turns up later. It needs the backup key (`faden backup key create`); a backup that
   came out unencrypted is removed again, and nothing is cleared.
4. Each service clears exactly the values it listed, row by row, behind the maintenance page; if the numbers
   changed since the list, it clears nothing. The services restart.
5. It records the clearing in the audit trail with severity high: who, how many values of which columns, and the
   backup. The same line goes into the backend's log, which Grafana's logs keep. When it stops part way (a service
   fails, or it is interrupted), the event names what was cleared until then, and why it stopped.
6. It checks the keys again, with the same images, and every service must pass: then it writes the key record.
   Anything less ends with exit code 1, and the key record is not written.

It uses the images of the `faden` running it (pulled when they are not on the server), so it works on an install
that still runs an earlier release, and while the backend will not start.

What clearing does, and what to enter again:

| Stored where | What happens to a value no key opens | What you do |
|---|---|---|
| Providers' API keys (the backend's providers and the gateway's copy of them), and a provider's TLS settings (CA bundle, client certificate and key) | Removed | Enter them again on the provider in the console |
| The console's stored secrets | The setting goes back to unset. The sign-in secrets are made again when the backend next starts: everyone is signed out, and API tokens signed with the old secret end. A password or token of a service stored in the console falls back to its `.env` value or its default | Enter the Hugging Face token again and upload an uploaded TLS certificate and key again; enter again the service passwords and tokens you had set in the console. A Ray cluster's token is made again by the next reconcile: restart the cluster to take it |
| The machines' certificate authority and the gateway's client certificate | Deleted; the backend makes a new authority at its next start and issues the gateway's certificate again | Nothing: the machines fetch new certificates within a minute. Model traffic over TLS is interrupted until they have |
| A cluster's Ray certificate authority | Deleted; a new one is made when a node of the cluster next asks for a certificate | Restart a running Ray cluster so it joins on the new one |
| Chats: messages, chat summaries, memory, attachment file names, project names | Replaced by an empty value sealed with the current key: the message reads as empty, the chat stays | Nothing can bring the text back but the kept backup with the right `.env` |
| The other sealed fields: chat titles, tool calls and their results, attachment text, projects' descriptions and instructions, the evidence of approval grants, error texts of tool calls | Removed | As above |
| The keys of the content hashes of blocked messages | Deleted; made again the next time one is needed. Hashes made with the old key no longer match | Nothing |
| MCP servers' headers and environment | Removed: the server is called without them | Enter them again on the server in the console |
| An add-on's values (sign-in providers' secrets) | Counted, and left as they are | Ask the add-on's support |

Files attached to chats are not checked or cleared here; they are kept on disk as they are.

| You see | What to do |
|---|---|
| **`Not confirmed: nothing was changed.`** | Type exactly `clear <count>` with the number it showed, or leave it. |
| **`... the install has no backup key ...`** | Make it first: `faden backup key create`. |
| **`These values open with no key in .env, and clearing them would break the install`** | Nothing was changed. Look again for the `.env` they were sealed with: no tool clears these columns. |
| **`... needs a terminal, to type the confirmation: nothing was changed.`** | Run it in a terminal (over SSH too), not from a script or with its input piped in. |
| **`The backup was not encrypted, so it was removed ...`** | Check the backup key: `faden backup key status`. Nothing was cleared. |
| **`... value(s) were cleared, the clearing is in the audit trail ... but the services did not all come back after clearing`** (exit code 1) | The clearing is done and recorded, and the key record is written; the services that restarted after it do not run. Look at `faden status` and `faden logs <service>`, fix what they show, then `faden up`. |
| **`The keys do not pass the check after clearing, so the key record was not written`** | The lines below it name the service and why: a key that still does not open something written while it ran, or a check that could not run. Run it again; what was cleared is in the audit trail and the kept backup. |

## Restore

!!! warning "Under testing"
    Restoring is being tested. Try a restore on a copy of the server before you rely on one.

```bash
faden restore ~/fadenstack/backups/<time>
```

It asks for confirmation (`-y` skips it). An encrypted backup asks for the recovery key first, unless the recovery
key is still on the server (see [Encrypted backups](#encrypted-backups)): then the restore uses it.

The restore decrypts an encrypted backup into `.restore-opened`, a folder in the install folder on the server's own
disk. Nothing decrypted goes into the backup's folder, so a backup on a NAS or USB disk stays encrypted. On Linux and
macOS, only the user who runs `faden` can read the folder. On Windows, it gets an access list for its owner with
Python 3.12.4 or later. With an older Python, it has the rights of the install folder, as `.env` has. Before it asks
for the recovery key, the restore checks that this disk has room for the backup's encrypted files. If not, it names
both sizes and changes nothing.

The restore deletes the decrypted copy before it ends, also after Ctrl+C. On Linux and macOS, `kill` and a closed
terminal delete it too. A `kill -9`, a crash or a power cut leave the folder, and on Windows also a closed console
window or Stop-Process. The next `faden` command deletes it first and says so. If it cannot, it names the folder for
you to remove. For copies an earlier release left in a backup's `.opened` folder, `faden backup` and
`faden secrets status` give the command that deletes them.

A backup of a newer release than the `faden` that restores it is refused before anything is changed. It goes by the
release the backup holds (shown as **Backup of release …**), not by the `faden` that took it. A backup that does not
record its release (from before 0.7.0) is not refused.

**Each database the backup holds becomes exactly the backup's.** What came after the backup goes, including tables
a newer release added. The databases are restored beside the live ones first, while the install keeps running;
only when every copy is complete are the services stopped and the copies put in their place. If anything fails
before that, nothing has changed. If the services do not become healthy afterwards, everything goes back as it was
before the restore.

??? info "What the restore does, in order"
    1. reads the release the backup holds, and stops if it is newer than this `faden`. For an encrypted backup it
       reads it from the readable `backup.json`, so this comes before the recovery key is asked for;
    2. for an encrypted backup, checks the free space in the install folder, then opens the backup there with the
       recovery key (see above);
    3. shows the backup's date, the release it holds and the `faden` version that took it, and what it holds;
    4. checks the database dumps, the volume archives, the certificate files, `.env.bak` (from release 0.5.0 on) and the
       key record (from 0.7.5 on) against the backup's checksums. It stops if one does not match;
    5. asks for confirmation (`-y` skips it);
    6. checks there is room for a copy of the databases and of the volumes it replaces (see below), and stops if
       there is not;
    7. restores every database of the backup into a new one beside the live one (`<name>__restore`), while the
       install keeps running. pg_restore's whole output goes to `~/fadenstack/logs/restore-<time>.log`. An error
       stops the restore here: the copies are dropped, the live databases and the services were not touched;
    8. puts up the maintenance page, stops every service except the front door (nginx) and Postgres, and swaps the
       names in one step: each live database becomes `<name>__old`, each copy takes its name;
    9. keeps a copy of the `.env`, the volumes the backup holds and the certificate files, then puts in the
       backup's (unless told otherwise), with its key record;
    10. starts everything and waits up to ten minutes for every service to be healthy. Then it checks that the keys
        of the restored `.env` open the restored data. It reads one stored value of each column they seal, and
        shows none. A backup without a key record gets one now, written from the restored `.env`;
    11. only then drops the `__old` databases and the kept copies, takes the maintenance page down and says
        **Restore complete**. After this a restore cannot go back;
    12. from the swap in step 8 until step 11, an error in any step makes it go back. On Linux and macOS, so do Ctrl+C,
        `kill`, Ctrl+\ and a closed terminal (not under `nohup`). On Windows, so do Ctrl+C and Ctrl+Break. A closed
        console window or Stop-Process on Windows, `kill -9` and a power cut stop it without going back. Going back
        stops the services and puts back what the restore replaced, the databases last. The install starts again only
        once all of that is back. The restore then ends with an error that names why it went back. If a part could not
        go back, the error names it and the folder with the kept copies. The services then stay stopped: put back what
        it names, then run `faden up`.

| A restore replaces | A restore keeps |
|---|---|
| Every database the backup holds, exactly as it was backed up | Databases the backup does not hold, such as one of a module switched on after the backup |
| The `.env` (not with `--db-only` or `--skip-env`) | The release the install runs: its programs and deployment files |
| The certificate material (not with `--db-only`) | Models, runtime images and the machines |
| The volumes the backup holds (a backup with `--include-volumes`) | The volumes the backup does not hold |

A model downloaded after the backup keeps its files but loses its entry on the Models page.
[Going back](upgrading.md#going-back) says how to remove such files.

**Room it needs.** Where Postgres keeps its data, room for a copy of each database: as much as the database takes
now, or ten times its dump where that is more, plus 1 GB or a tenth, whichever is more, kept free. For a backup
with volumes, room for a copy of those volumes beside the install as well. Otherwise the restore says how much it
needs and changes nothing.

| Option | What it does |
|---|---|
| `--verify-only` | Check the backup's checksums, restore nothing |
| `--db-only` | Restore the databases only |
| `--skip-env` | Keep the current `.env` |
| `--key-file PATH` | Read the recovery key from this file instead of asking for it |
| `-y` | Do not ask |

!!! warning
    A restore replaces the current databases. Everything done since the backup is lost: chats, users, settings,
    machines approved since.

A restore can record the backup's release as the release the install runs. It does so for an install made from the
published images, when it puts back the backup's `.env` and the services come back healthy. It then prints
`.env: restored (release X)` or `.env: restored, with its key record (release X)`, where X is that release.
With a newer `faden`, `faden upgrade` then upgrades it again.

| You see | What it means |
|---|---|
| **`Not enough room for the restore ...`** | Nothing changed. Free the space it names, or restore on a server with more room. |
| **`The restore failed: pg_restore failed for <database>`** | Nothing changed; the install runs as before. The log it names holds pg_restore's whole output. |
| **`The restored install did not become healthy ...`** | Everything went back as it was before the restore and is running again. Read `faden logs <service>` for the services it names. |
| **`This backup is of release <X>, newer than this faden (<Y>): nothing was changed. Restore it with the faden of that release (or newer): <install command>`** | Install the `faden` the message names, then restore with it. |
| **`The keys in the restored .env do not open the restored data: ...`**, naming the key and the columns it does not open | The keys of the backup's `.env` do not open the data restored with it. Everything went back as it was before the restore and is running again. Check that the `.env` in the backup is the one the data was sealed with (see [The key record](#the-key-record)). |
| **`An earlier restore left <name>__old ...`** | A restore stopped after the swap and before it could drop the databases from before it. Check them; the message gives the command to drop them, then run the restore again. |

### Check a backup

Run `faden restore --verify-only` on a copy of a backup now and then. It tells you whether the database dumps, the
volume archives, the certificate files, `.env.bak` (from release 0.5.0 on) and the key record (from 0.7.5 on) are
complete and unchanged. It does not touch the install.

## Rebuild a lost server

Restoring is still being tested: try it on a copy of the server first (see [Restore](#restore)).

1. Install a new server with the release the backup holds, using `faden deploy`. `faden restore --verify-only`
   shows it as **Backup of release …** (`release` in the backup's `manifest.json`). A backup taken before
   0.7.0 records only the `faden` version that took it, and says so; for an upgrade's backup that is the release
   being installed, while the data are those of the release before it.
2. Copy the backup onto it and run `faden restore` with its path, and the recovery key if the backup is
   encrypted. The new server encrypts its own backups to the key its `faden deploy` made.
3. If the new server has another address, run the install line from its console on each machine again, so the
   agents connect to it (see [GPU machines](machines.md)).
4. Run `faden runtime-images` if the machines will need runtime images the server does not hold yet.
5. Clusters created after the backup are not in it, but their machines still run them. Take them over instead of
   creating them again: see [Taking over clusters](taking-over.md).

Because the backup carries the certificate authority, machines that trusted the old server trust the new one.
