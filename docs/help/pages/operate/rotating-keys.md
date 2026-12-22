# Rotating the keys

`faden secrets rotate` replaces the keys that protect the data your server stores, with new random ones, and
re-encrypts everything stored under the old ones. Nothing has to be entered again: the saved tokens, the
providers' API keys, the MCP servers' credentials and the chats stay as they are, and **the GPU machines stay
connected**.

## When to rotate

- **The install runs on a published key.** The installer writes random keys. An install that was started by hand
  before release 0.4.2 may still run on the development keys that are published with the source code, with
  `FADEN_ALLOW_PUBLISHED_KEYS=true` in `.env`, and a warning every time a service starts. Anyone who reads the
  source code knows those keys.
- **`.env` may have leaked**: a copy in a ticket, a backup that left the building.
- **An administrator who could read `.env` has left.**

`faden secrets status` shows which of the keys are published values, and whether a rotation was left unfinished:

```bash
faden secrets status
```

It lists the variables and their state, never the keys themselves.

## What is rotated

| Key in `.env` | What it protects |
|---|---|
| `FADEN_BACKEND_SETTINGS_MASTER_KEY` | The secrets the console stores (the Hugging Face token, the TLS key, secrets of the knowledge base, the tokens of Ray clusters), the API keys of remote providers, and the private keys of the machine certificate authority |
| `FADEN_MCP_ENCRYPTION_KEY` | The headers and environment of MCP servers: bearer tokens and API keys. Only where the MCP module is on |
| `FADEN_PROVENANCE_SIGNING_KEY`, `FADEN_PROVENANCE_HASH_KEYS`, `FADEN_PROVENANCE_WATERMARK_KEYS` | What marks generated content as AI-generated: the key that signs the marks gets a new key and certificate from the install's authority; the hash keys and the text watermark keys get a new version, and every older version stays, so marks made before can still be checked. A model running now keeps its watermark key until it next starts. Only where the provenance module is on (see [Content marking](../administer/content-marking.md#keys)) |
| `FADEN_GATEWAY_ENCRYPTION_KEY` | The chats: messages, titles, memory and attachment notes. After a rotation of this key, chats stored in plain text are sealed with the new one (see below) |

These are not rotated:

| Not rotated | Why |
|---|---|
| `FADEN_BACKEND_CREDENTIAL_PEPPER` | It keeps the machines' credentials valid. A credential is stored as a hash, and a hash cannot be re-made without the machine's secret, so changing it would disconnect every machine. `faden upgrade` adds it to `.env`, with the value the master key had until then |
| `LANGFUSE_SALT`, `LANGFUSE_ENCRYPTION_KEY` | Langfuse seals its own data with them and cannot re-encrypt it. `faden secrets status` still says when they are published values |
| Passwords and tokens that seal nothing (`POSTGRES_PASSWORD`, the service tokens) | Nothing stored depends on them. Change them in `.env` and restart; `faden deploy` shows which belong together |

## Chats stored in plain text

Installs from before 2 October 2026 stored their chats unencrypted, and an install without a chat key did too.
`faden upgrade` seals those chats with the install's chat key, while the platform is in use. It adds no chat key:
where `.env` has none, see [Secrets in .env](installing.md#an-install-started-by-hand-before-release-042).

You can also start the sealing yourself at any time; it finishes what a run that stopped left:

```bash
faden secrets seal
```

It reports how many values it sealed. A value that looks sealed but opens with no key the install has is
counted and left as it is.

## Rotate

```bash
faden secrets rotate
```

It lists the keys it will rotate and asks for confirmation (`-y` skips it).

| Option | What it does |
|---|---|
| `--only settings`, `--only mcp`, `--only chat`, `--only provenance` | Rotate just that key. Repeat the option for two. Default: every key the install uses |
| `--resume` | Finish a rotation that stopped. Running the command again does the same |
| `--skip-unreadable` | Leave stored values that neither the new nor the old key opens as they are, instead of stopping |
| `-y` | Do not ask |

What happens, in this order:

1. **A backup**, with the current `.env` in it. Without a backup nothing is changed. The services must be healthy
   first; if one is not, the command says which and stops.
2. **The new keys go into `.env`**, each next to the old one, which stays as `..._PREVIOUS`. From here on the
   services open data stored under either key.
3. **The services that use the keys restart** behind the maintenance page.
4. **Every stored value is encrypted again with the new key**, in one step per database, and checked: a value
   that the new key does not open alone is never saved. The command prints how many values it converted per
   database, never a value.
5. **Only then the old keys are removed from `.env`**, and `FADEN_ALLOW_PUBLISHED_KEYS` with them when no published
   key is left. The services restart once more and the maintenance page goes away.
6. **A backup with the new keys.** The backup from step 1 and every older one hold the old keys. `--resume` ends
   with this backup too.

Expect a few minutes for the restarts. Chats are the large part: the more chats, the longer step 4 takes.

!!! note
    While the command runs, people see the maintenance page. A chat reply that is being written when the services
    restart is lost; the user asks again.

## If it stops

A rotation can stop: the server loses power, a service does not come back, or a value cannot be read. The new keys are
already in `.env` next to the old ones, so the services open everything they did before. Look at the message,
fix what it names, and run the command again:

```bash
faden secrets rotate --resume
```

It continues where it stopped, with the same new keys, and skips values that are already done. `faden secrets
status` shows `rotation unfinished` until it has.

| You see | What to do |
|---|---|
| `These services are not healthy` | Nothing was changed. Fix them (`faden status`, `faden logs`) and run the command again |
| `the backup after the rotation failed` | The keys are rotated, and every value is encrypted with the new key. No backup holds the new keys yet. Fix the error it names, then run `faden backup` |
| `The backup failed` and `Nothing was changed` | Nothing was changed. Free disk space or fix the error it names, then run the command again |
| `open with neither the new nor the previous key` | Some stored value was already unreadable before the rotation, for example one that was saved under a key that is lost. The command stops so that you notice. Delete or re-enter that value, or run `faden secrets rotate --resume --skip-unreadable` to leave it as it is |
| `The services did not restart` or `The backend did not become healthy` | Look at `faden logs backend`, fix the cause, run `faden secrets rotate --resume` |

To go back to before the rotation, restore the backup it took in step 1 ([Backups](backups.md)): its `.env` holds the
old keys.

## After a leak

Rotating replaces the keys, but a key that leaked also opened the data that was stored while it was valid.
Anything that was secret in that data is worth changing at its source: provider API keys, tokens saved in MCP
servers, the Hugging Face token. The old backups still need their old `.env`; keep them as private as before, or delete them.

### Replacing the sign-in secret

Do this when both of these are true:

- The master key leaked, or the install ran on the published one.
- Somebody else could read the database or a backup from that time. A full backup is enough on its own, because it
  holds the `.env`.

Your server makes some secrets for itself. `faden secrets rotate` seals them with the new key, but their values stay.
So run `faden secrets rotate` first, and then replace the secrets. The first is the sign-in secret, which signs the
console's sign-ins and the API tokens:

1. Delete the old one. The answer is `DELETE 2`.

    ```bash
    docker exec faden-postgres psql -U postgres -d faden_backend -c "DELETE FROM system_setting_secret WHERE key IN ('faden_backend.users_secret', 'faden_gateway.jwt_secret')"
    ```

2. Restart the backend. It makes a new secret when it starts.

    ```bash
    docker restart faden-backend
    ```

3. Wait until `faden status` shows the backend as healthy. Then restart the two services that read the secret.

    ```bash
    docker restart faden-backend-worker faden-gateway
    ```

Everybody then signs in to the console again. All [API tokens](../use/account.md#api-tokens) stop working: make new
ones and put them into the programs that use them. Paired agents stay paired.

Somebody who signed in as an administrator may have left something behind. Look for it, and remove what nobody knows:

- Accounts and superusers are under **Access Control → Users**.
- Paired agents are under [**Signed-in apps**](../use/account.md#signed-in-apps) in each person's **My Profile**. Ask
  everybody to look there, superusers first. A person who changes their password signs out all of their apps at once.

Replace these as well:

| What | How |
|---|---|
| The server's certificate, made on the server, if somebody could read a full backup or the folder `tls-ca/` | Withdraw the certificate authority that signed it: see **No revocation** in [Limits](https.md#limits). Remove the old `ca.crt` from the browsers and import the new one |
| The server's certificate, made on the server, in other cases | `faden tls renew --force` makes a new one with a new key |
| Your own certificate | Get a new one with a new key from its issuer and have the old one revoked. Then run `faden tls use` (see [Your own certificate](https.md#your-own-certificate)) |
| The encryption between the gateway and the machines | `faden tls machine-ca --replace` (see [Model traffic](https.md#model-traffic-the-gateway-and-the-machines)) |
| A cluster's certificate authority | [Delete the cluster](clusters.md#stop-start-and-delete) and create it again, then deploy its models again |
| The token the clusters use | All clusters on a control plane share one token, and no command replaces it. [Delete every cluster](clusters.md#stop-start-and-delete). Then, in **AI Infrastructure → Clusters**, select **Advanced: schedulers** and delete each control plane whose driver is `ray` (bin icon, **Delete**). Leave the others. Create the clusters again, which makes a new control plane with a new token, and deploy the models again |

## Langfuse keys {#langfuse-keys}

These steps apply only if `faden secrets status` warns about `LANGFUSE_SALT` and `LANGFUSE_ENCRYPTION_KEY` below its table. `faden secrets rotate` does not change these keys. Put their old values back from a backup:

1. Find an older backup whose `.env.bak` has other values in these two lines than your `.env` has now. If it is encrypted, see [Reading .env from an encrypted backup](backups.md#env-from-an-encrypted-backup).
2. Copy both lines into your `.env`, in place of the current ones.
3. Run `faden up`. Langfuse restarts, and `faden secrets status` no longer names the keys.
4. In Langfuse, enter again the model provider connections and other integrations that you saved while the replaced values were in use.

**If you have no such backup, or no recovery key for it,** make two new values. Run `openssl rand -hex 32` once for each line, put the results into `.env`, and run `faden up`. Then enter all model provider connections and other integrations in Langfuse again, older ones too.

Whichever way you took, run `faden backup` after `faden up`: until then, the newest backup can still hold the replaced values.

In both cases, the traces stay readable. If neither way helps, contact [support](https://fadenstack.com/support/).

If somebody else could read the database or a backup from the time of the replaced values, also [replace the secrets stored there](#after-a-leak).
