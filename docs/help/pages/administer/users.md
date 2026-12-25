# Users, groups and roles

Everyone who uses Fadenstack signs in with an account. Create accounts, give people roles and groups, and end
someone's access.

![Access Control → Users: each person's flags, roles, usage group and number of permissions, with Create User at the top](../images/administer/users.png)

## Before you start

- You are signed in to the console as a **Superuser**. The pages are under **Access Control**: **Users**,
  **Roles** and **Groups**.

## What the console and the roles are for

- **The console is for superusers.** A superuser can do nearly everything (see
  [Administrators and auditors](#administrators-and-auditors)). Make someone one only if they set Fadenstack up with you.
- Everyone else lands in the chat when they sign in. A role with `usage:read` or `audit:read` also opens the
  console's **Usage** or **Logs** page.
- **Roles decide what everyone else may do**: in the chat, on their own **Skills** and **Agents** pages, and
  through the API. A role is a set of permissions; the built-in roles cannot be changed or deleted.

![Access Control → Roles: the built-in roles, each with its number of permissions and people, marked Read-only, and Create Role at the top](../images/administer/roles.png)

??? info "What each built-in role gives"
    | Role | Gives |
    |---|---|
    | `default_user` | The chat: chats, projects and attachments, in the chat and through the API, their own skills (create and share), and reading the knowledge base's collections that are open to them. Every new account gets it unless you pick other roles. |
    | `viewer` | Reading the state of models, clusters, machines, containers and logs, through the API. |
    | `operator` | What `viewer` gives, and running models through the API: creating, changing, scaling, stopping and starting clusters and deployments. Not deleting. |
    | `admin` | Every permission but one, including deleting, making a skill visible to the whole organisation (`skills:publish`), administering every skill (`skills:manage`), creating and deleting agents (`agents:create`, `agents:delete`), and the usage figures for groups (`usage:read`). Not the one that `usage_auditor` gives. |
    | `usage_auditor` | Looking at one person's usage figures while person-level reporting is on, and downloading one person's usage data for an access request, with a reason each time (`usage.people:audit`); and the usage figures for groups (`usage:read`), so the role alone opens **Observability → Usage**. Nobody holds it at installation, and being a superuser does not give it. See [Usage and privacy](usage-privacy.md#looking-at-one-persons-figures). |
    | `rag_manager`, `rag_editor`, `rag_viewer` | Managing or editing the knowledge base (`rag_manager`, `rag_editor`: they see every collection and set who reads each), or reading it (`rag_viewer`). |

!!! note
    Roles you tick replace `default_user`. For someone who should also chat, tick `default_user` as well:
    without it, or a role of your own with the `chat.*` permissions, nobody chats, in the chat or through the
    API. Superusers need no role.

## Who reads which collection

Each collection of the knowledge base is open to **everyone who uses the chat**, or **only to the people and
groups** you choose.

1. Open **RAG → Knowledge Base** and point at the collection.
2. Select **Who can read it** (the lock icon).
3. Choose **Only these people and groups**, add people or groups, and **Save**.

A restricted collection shows a lock beside its name.

??? info "More about who reads a collection"
    A collection that is not open to someone hides everything inside it from them too, even a sub-collection that
    is open to everyone: their searches do not find its documents. Superusers and the knowledge base's managers
    (`admin`, `rag_manager`, `rag_editor`) see every collection. An agent searches only the collections chosen
    under **Knowledge** in its definition, and only those its user may read.

## Add a person

![Create New User: Email and Password, the Superuser switch, and Assign Roles with the built-in roles to tick](../images/administer/users-create.png)

1. Open **Access Control → Users** and select **Create User**.
2. Under **Account**, enter their e-mail address and a first password of at least 8 characters.
3. Under **Access**, leave **Superuser** off, unless they administer Fadenstack with you.
4. Leave **Roles** empty for people who only chat: they get `default_user`. To give a role, type part of its name
   and pick it from the list.
5. Under **Groups**, pick the groups they join, and their **Usage group** if you count usage per group.
6. Select **Create User**.

The account is active at once. Pass the first password on in person or by phone; they sign in at
`https://ai.example.internal`, land in the chat, and can change it under **Manage Profile**.

??? info "Invitations and single sign-on"
    There are no invitations: you create each account, or people get one the first time they sign in with
    your organisation's account (see [Sign-in providers](sign-in.md)). See also [Your account](../use/account.md).

## Change what someone may do

![Edit Roles for one person: the roles to tick and their usage group](../images/administer/users-edit-roles.png)

1. Open **Access Control → Users** and select **Edit roles and groups** (the pencil icon) in the person's row.
2. Under **Roles**, type part of a role's name and pick it; the cross on a role's chip removes it. **What these
   roles allow** lists the permissions of each role picked.
3. Under **Groups**, add or remove groups the same way, and pick their **Usage group**: the group their usage
   counts towards (see [Groups](#groups)).
4. Select **Save**.

The search box above the table finds people by e-mail, role or permission. The **Groups** column shows the groups
a person belongs to; the **Usage group** column is separate. A row shows **Edit roles and groups** and **Rights**.
Its other actions are under **More actions** (the three dots).

## Roles of your own

When no built-in role fits, make one:

1. Open **Access Control → Roles** and select **Create Role**.
2. Give it a name and a description, and tick its **Permissions**, for example `agents:create` for people who
   may set up a browser agent for their team, or `skills:publish` for people who may share skills with the
   whole organisation.
3. Save it, and give it to people or to a group.

To see what a role allows, unfold its row on **Roles** with the arrow at its start.

Deleting a role takes it from everyone who has it; the dialog says how many people that is.

### Logs, Grafana and the API docs

What a role lets someone read:

| To read | The role needs |
|---|---|
| Log lines on the **Logs** page and through the logs API | `logs:read`. Audit lines among them also need `audit:read`. |
| Grafana's dashboards, at `/grafana/` | All three: `observability:read`, `logs:read` and `audit:read` |
| The API docs: `/api/docs`, `/api/redoc`, `/api/openapi.json` and `/gateway-docs/` | `observability:read` |

Grafana needs all three because it reads the stored data directly. It shows every log line and metric, including the
audit lines with people's e-mail and IP addresses. The **Logs** page limits what can be queried, and Grafana does not.
The API docs list the routes, not the data behind them.

Grafana and the API docs open only for someone signed in to the console. Superusers need no role for any of them. Of
the built-in roles, only `admin` opens Grafana and the API docs.

## Groups

![Create Group: a name, a description, and the roles the group gives its members](../images/administer/groups.png)

A group gathers people, for three things:

- **Roles.** A group's roles apply to all its members, on top of their own.
- **Sharing.** Skills and agents can be shared with a group (see [Skills](skills.md) and [Agents](agents.md)).
- **Usage.** A person's **Usage group** is the group their requests are counted towards (see
  [Usage and limits](usage.md)). It is set per person, on **Users**. It gives no rights, and it need not be one
  of the person's groups.

To make one: open **Access Control → Groups**, select **Create Group**, name it and pick its roles under
**Roles**, and save it. Then select **Members** (the people icon) in its row. Under **Add Members**, type part of
an e-mail address, pick the people and select **Add**.

The **Members** column counts the members. Below the number it says how many people have the group as their
usage group, if any. The **Members** dialog lists those who are not members under **Usage counted here, not
members**. **Add as member** gives one of them the group's roles.

Removing someone from a group takes away the group's roles, and the skills shared with the group stop
reaching their chats at once. Joining or leaving a group signs the person out, as any change of their
rights does (see [Sign-ins and API tokens](#sign-ins-and-api-tokens)).

### Teams in a tree

Groups can form a tree, as your organisation does: departments, their teams, and teams within those. The tree
decides where usage is counted (see [Usage and limits](usage.md#teams-on-the-usage-page)); it gives nobody any
rights.

1. Open **Access Control → Groups** and edit the group.
2. Pick its **Parent**. The list offers only groups that keep the tree a tree, and shows each one's level.
3. Enter its **Cost centre**, if your finance department uses one (free text).
4. Save. The list on **Groups** shows the tree.

- **One parent per group**, and at most six levels from the top group down. A group cannot be placed under one
  of its own sub-groups.
- **A person's usage group is their home team**, at any level, set here in Fadenstack on **Users**. Their usage
  counts toward it and toward every group above it.
- **Roles do not flow down the tree.** A group's roles reach its own members, not the members of its sub-groups.
- **Deleting a group** moves its sub-groups up to its parent.
- **Archive** a group that has ended: it keeps its history in the usage figures, but cannot be anyone's usage
  group or get new members, and is no longer offered where people pick a group. The list hides archived groups
  until you switch **Show 2 archived groups** (with their number) on; **Bring back** makes one active again.
- **A group a sign-in provider keeps** (see [Provisioning](sign-in-provisioning.md)) can still get a parent and a
  cost centre: the tree is your organisation's, the provider names the group and its members.

## Developer mode

![Developer mode for one person: the switch, and Ends to set when it stops](../images/administer/users-developer-mode.png)

**Developer mode** (under **More actions** in a person's row) lets agents attach any MCP server running on that
person's own computer. It is for people who build or test tools, and it can end at a time you set under
**Ends**. Leave it off for everyone else.

??? info "What developer mode does not do"
    It never widens what the server allows. It reaches the person's agents the next time their sign-in is
    refreshed.

## Sign-ins and API tokens

| | |
|---|---|
| **A sign-in** | lasts 7 days; then people sign in again. **Logout** ends it at once. A password change or reset, a suspension, and any change of a person's rights end all of their sign-ins, the agents' on their devices too, at once: a role given or taken, joining or leaving a group, a change to the roles of their groups or to the permissions of their roles, the administrator right given or taken. They sign in again. Each is recorded in the audit log (`user.sign_ins.ended`, with the cause). |
| **API tokens** | let scripts and applications use the models through the API. Each person makes their own under **Manage Profile** (or **My Profile** in the console), and can revoke it there. |
| **Every API token expires** | after 90 days unless its maker picks another lifetime, and after a year at most. |
| **Agents** (the browser agent, the Office add-ins) | have their own sign-ins on each device, shown on an agent's **Activity** tab (see [Agents and add-ins](agents.md)). |

![API tokens of one person: each token with its name, when it was made and when it expires, and its last use](../images/administer/user-api-tokens.png)

To revoke someone else's token: in **Access Control → Users**, select **More actions** and then **API tokens** in
their row, then **Revoke**. Applications using a revoked token stop working at once.

Every request made with an API token is recorded: when, from which address, with which application, and on
which route; never what was sent. **Access Control → API tokens** lists everyone's tokens with their owner and
last use; **Uses** shows a token's latest 100 uses. A person sees the same for their own tokens under **Manage
Profile**. A token's use also counts as activity, so a provider's "suspend after days without use" does not
suspend people who work only through tokens. The uses are kept for 90 days, then deleted
(`FADEN_BACKEND_API_TOKEN_USE_RETENTION_DAYS` on the server; 0 keeps them).

![Access Control → API tokens: each active token with its owner, when it was made and expires, its last use (time, address, application, uses in 30 days), Uses and Revoke](../images/administer/api-tokens.png)

![The uses of one token: when, from which address, with which application, on which route](../images/administer/api-token-uses.png)

![Settings → General: Sign-in lifetime (s), API token lifetime (s) and Longest API token lifetime (s)](../images/administer/settings-sign-in.png)

To change the lifetimes: **Settings → General**, **Sign-in lifetime (s)**, **API token lifetime (s)** and
**Longest API token lifetime (s)**.

### Linked sign-ins

![Linked sign-ins of one person: Example Corp, when they last signed in with it, and that their password does not sign them in](../images/administer/user-sign-ins.png)

In **Access Control → Users**, **Linked sign-ins** (under **More actions** in someone's row) shows the sign-in providers
their account is linked to, and whether their password also signs them in. **Unlink** ends one: they can no
longer sign in with it until they link it again from **My Profile**. It is recorded in the audit log with your
name.

A person's last way to sign in cannot be unlinked, so nobody is locked out by mistake. To move someone from a
provider to a password, give them a [password reset link](#a-forgotten-password) first. To end their access,
suspend the account instead (see [End someone's access](#end-someones-access)).

## A forgotten password

When your server sends no e-mail, or the person cannot get it, give them a **password reset link**:

1. Start **Root Mode**.
2. In **Access Control → Users**, select **More actions** and then **Password reset link** in their row.
3. Choose how long it **Works for** (**1 hour**, or **24 hours** for someone you reach later) and give a
   **Reason** (at least 10 characters).
4. Select **Create link**, then **Copy link**, and give it to the person yourself, through a channel only they
   read: in person, by phone, a chat you trust.

The person opens it, sees their address, and chooses a new password; then they sign in with it. All their other
sign-ins end.

- Whoever has the link can take over the account, which is why it needs Root Mode and its reason is recorded in
  the audit log with your name, as is its use.
- It works once. A newer link replaces it, and so does a password change or a suspension.
- It is shown only when you create it; if it gets lost, create a new one.
- Not for your own account (change it under **Manage Profile**), nor for a suspended one.
- It also gives a password to an account made by a sign-in provider, which has none anyone knows.

From the server, `faden admin reset-password --email alex@example.com` sets a new password directly (for
example when no administrator can sign in).

## End someone's access

![Suspend account: the person can no longer sign in, nothing of theirs is deleted, and you can let them back in](../images/administer/user-suspend.png)

1. Open **Access Control → Users** and select **More actions** and then **Suspend** in their row.
2. Confirm.

Their sign-ins, API tokens and agents stop working at once. Nothing of theirs is deleted: **Let back
in** in the same place gives them their access back, but the sign-ins they had stay over: they sign in again.
You cannot suspend yourself, nor the last superuser.

**Delete** (under **More actions**) removes the account and cannot be undone: its chats, projects, attached files and
what the assistant remembered for it are erased with it. You cannot delete yourself, nor the last active
superuser.

How long chats people delete themselves are kept before they are erased is under **Settings → Chat** (30 days
unless `faden deploy` was told otherwise). Chat data of accounts deleted before this release stayed on the
server; `faden chats orphans` lists it and `faden chats orphans --erase` erases it.

!!! note "Summaries of long chats"
    **Summaries of long chats** (**Settings → Chat**, a switch per chat model, all off by default; a summary is
    written only in chats whose model is switched on): in a long chat, the model writes a summary of the messages
    that no longer fit, and the summary goes to the model in their place. A summary can drop constraints, names and
    numbers, so switch it on for a model only after trying it on your own chats. Summaries are stored encrypted with
    the chat, checked for personal data like other text, recorded in the request log (that one was written, for
    which chat and model, and its token counts, never its text), and deleted with the chat. Approvals and tool
    permissions never come from a summary. Like the chats, summaries are content: list them where your works
    agreement lists what the chat keeps.

    ![Settings, Summaries of long chats: one switch per chat model, here on for one model and off for the other](../images/administer/settings-summaries.png)

## Administrators and auditors

Two rights are about trust rather than work, and each can be given, taken back and handed over:

- An **administrator** (superuser) may do everything in the console without a role. Two roles give what an
  administrator does not have: `usage_auditor` ([one person's usage figures](usage-privacy.md#looking-at-one-persons-figures)) and
  `approvals_auditor` ([agent actions](policies.md#agent-actions)).
- An **auditor** (role `auditor`) reads the audit log and the usage figures for groups, and changes nothing. Viewers
  and operators do not, on the **Logs** page either: the audit log holds e-mail and IP addresses.

To change them, start **Root Mode** first, then open **Access Control → Users** and select **Rights** (the
shield icon) in the person's row:

- **Make administrator** or **Remove administrator right** for that person.
- **Hand over**: the right (administrator or auditor) moves from this person to the one you choose, in one
  step. The person who had it loses it and is signed out.
- **Remove administrator right** and **Hand over** of the administrator right also take a directly held role `admin`
  from the person losing the right. To keep it, tick **Keep the admin role**.

Each change needs a reason of at least 10 characters. The audit log records it and whether the role `admin` was taken
or kept. The last administrator keeps the right.

Without the right, the role `admin` still opens the console's **Usage** and **Logs** pages, with the audit log.
Through the API, it gives every permission but one. A role `admin` held through a group stays when the right goes. A
notice in the console lists accounts with the role, directly or through a group, but without the right. Where the role
is not needed, take it under **Access Control → Users**. For a group, **Edit Group** under **Access Control → Groups**
takes it from all its members. Then select **Reviewed** in the notice. The accounts leave it until the role is given
again, and the audit log records who reviewed them.

If nobody can sign in as an administrator any more, someone with access to the server makes an account
administrator again (recorded too):

```bash
faden admin grant-admin --email person@example.com --reason "The only administrator left the company"
```

## The audit log

**Logs → Audit** (or **Audit** alone, for an auditor) lists who did what: every change in the
administration areas, refused attempts included, sign-ins and failed sign-ins, password changes and resets,
rights given and handed over, and reads of other people's things or of secrets: the chat overview, the
observability pages, the log viewer and the audit log itself. Each entry has the person's e-mail as it was
then, where the request came from (the address, and whether the console, the API, the CLI or the system), and
the time.

- **Filters**: person, action (a name, or a prefix ending in a dot, such as `user.`), result, severity, source
  and a time range.
- **Export CSV** downloads what the filters show (at most 100,000 entries); the export is recorded.
- The line above the table says whether the log is **intact**: every entry carries the hash of the one before
  it, so an entry changed, inserted or deleted afterwards breaks the chain where it happened. A copy of each
  entry is also kept in a file of its own, which every backup takes, and in the server's logs.

From the server, the same check:

```bash
faden audit verify
```

The CLI's own changes are recorded as well: backups, restores, key rotations, upgrades and password resets with
`faden admin reset-password`. The audit log is never deleted by Fadenstack; it survives upgrades, backups and
restores.

## When it does not work

| You see | What to do |
|---|---|
| **"User with email '…' already exists"** | There is already an account for that address. Find it in the list instead. |
| Someone lands in the chat when they open the console | They are not a superuser. Roles do not open the console. |
| Someone cannot chat after you gave them a role | The roles you ticked replaced `default_user`. Edit their roles and tick `default_user` as well. |
| Someone forgot their password | Without reset e-mails, give them a password reset link: see [A forgotten password](#a-forgotten-password). |
| **"Start Root Mode first: a password reset link is recorded with its reason."** | Start **Root Mode**, then create the link again. |
| Grafana, or the dashboard's **Grafana** widget, shows an error page | Grafana opens only for a superuser or a role with `observability:read`, `logs:read` and `audit:read`. See [Logs, Grafana and the API docs](#logs-grafana-and-the-api-docs). |
