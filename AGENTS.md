<!-- fadenstack:generated:start -->
# Instructions for coding agents

_Generated on 2026-12-02 from rules fb76dd3d72. Do not edit here; ask the maintainers. Notes for this repository go below the end marker._

## Legal texts and claims

- Describe the software as the code behaves. A statement about what it does (asks, marks, sends, stores, connects to)
  is checked against the code, with the person's own AI and with an organisation's server, before it is published.
  When a statement is corrected, correct every text that repeats it, in English and German.
- State liability, warranty and guarantee rules only in the licence. Elsewhere, link to the licence. Product text
  carries no "as is", "at your own risk" or "no warranty"; licence files of open-source code keep their own wording.
- No absolute or certificate-like claims: no "100 %", "guaranteed", "error-free", "certified", "GDPR-compliant",
  "AI Act compliant" or "free forever". Say what the software does and where it stops.
- Write "always" or "never" only where the code enforces it in every mode. Where an organisation's server, a policy or
  Bypass can change it, say so in the same sentence.
- Licence, privacy and product-information texts are maintained centrally. The copies in this repository are word for
  word: do not edit them here; ask the maintainers.
- English and German change in the same commit. The German legal text is binding; English uses British spelling.
- Every connection the software makes to a third party is named in its privacy policy before the release that adds it.
- Do not remove, weaken or bypass AI marks or their records.
- Release notes keep security fixes apart from other changes. Vulnerabilities go to security@fadenstack.com, never to
  a public issue.
- No secrets, keys or personal data in tracked files, package metadata, image labels or commit messages. The publisher
  is "Emagin8 UG (haftungsbeschränkt)", the contact support@fadenstack.com.
- Third-party code keeps its licence and notices; a changed Apache-2.0 file carries a change note.
- Do not name or compare other vendors' products in marketing text without the maintainers' review.

## Dated legal rules

- **Product liability, from 9 December 2026.**
  - Every release placed on the market after 8 December 2026 falls under the new German Product Liability Act.
  - Software is a product, also when it is given away.
  - Missing security updates are no defence.
  - No text may limit product liability.
  - Never ship a release that knowingly lacks a needed security fix.
- **AI marks, in force now.**
  - The EU AI Act's marking duty (Art. 50(2)) applies to what the software generates.
  - Machine-readable marks and their records stay on, with only the exemptions coded today: translations,
    corrections, formatting and extracts of the person's own words, code, and short labels.
  - Any change to marking is reviewed before release.
- **Support period.**
  - Each agent gets security updates until at least 8 December 2027; the period may be extended, never shortened.
  - A version placed on the market from 11 December 2027 needs its own support period: at least five years, or its
    shorter expected use time, stated with month and year.
  - Archived versions say that they no longer get security updates.

## Texts people read (UI, Help, README, store listings, release notes)

- Every statement about behaviour matches the code: both modes (own AI, organisation's server), both SDKs, every OS
  the app ships. Say where a platform differs. Name the enforcing code in your change description.
- "Always", "never", "every time", "in every mode" only where the code enforces it without exception; otherwise state
  the exception (the organisation's server, Bypass, a setting). Correct every text that repeats a corrected claim.
- Copied texts (licence, privacy policy, the Help's product information) are word for word; change them at the source.
- UI strings in English, German, French, Spanish and Chinese (Simplified), all five at once, in the strings catalogue,
  never literal in a view (tooltips and accessibility names too). .NET cultures: neutral, `de`, `fr`, `es`, `zh-Hans`.
  The Help is English and German; change both in one commit.
- To change an SDK text in one app, override it in every language the app ships (.NET `UiStrings` overrides,
  TypeScript `withStrings`); a missing language brings the SDK's text back.
- Text that must not show is removed (empty, `display: none`, `Collapsed`), never hidden by opacity or colour.
- British English (licence, organisation). In legal and privacy texts German is binding; both change in one commit.
- Dates and numbers: the regional format (.NET `CurrentCulture`), in a browser `navigator.language`; never the text
  language.
- Markdown placeholders like `<number>` go in a code span or are escaped: the Help and GitHub drop tag-like text.
- fadenstack.com links: English at the root, `/de/`, `/es/`, `/fr/`, `/zh/`; never `/en/`.

## Security

- Measure security decisions against OWASP ASVS 5.0 and cite the requirement ("ASVS 5.0 V6.5.5") in the code, test
  or change description. Where a plan or default is weaker, follow ASVS; where standards disagree, ask the maintainers.
- Changes to sign-in and sessions, approvals and permissions, network (endpoints, outbound connections, TLS, CORS),
  storage (databases, device files, logs, backups) or signing (release signatures, signed feeds, AI marks) get a
  security review before merge: what can an attacker reach, what do they need, what does the change trust. Fix a
  concrete finding, or record the maintainers' decision, before the release.
- Deny by default: a new permission, tool, endpoint or connection starts closed. The server checks access on every
  request.
- Validate input at trust boundaries, use parameterised queries, encode output for its target, limit request sizes.
- Never disable certificate verification or a security check, except in a test that says why.
- No secrets in tracked files, logs, fixtures, screenshots, errors, URLs or requests to outside services; never print
  one. Keep personal data out of logs, telemetry, test evidence and commits, and send none to an outside service
  unless the feature needs it and the privacy policy names it.
- Device data stays per user: sessions, history, approvals, preferences, tokens, logs, caches and temporary files go
  under the operating-system user's own data folder (`%LOCALAPPDATA%`; `~/Library/Application Support` and
  `~/Library/Logs`; the XDG data and state folders; never `/tmp`), separated per signed-in user, with tokens and keys
  in the system key store. Use `src/Fadenstack.Client/Storage/FadenstackPaths.cs` (.NET SDK) or the same layout.
- A new dependency needs an allowed licence, no known high or critical advisory, and a pinned version.
- Report a vulnerability to security@fadenstack.com, never in a public issue.

## Working with git

- Stage the files you changed by name. Do not stage everything at once: other people and other agents may have
  uncommitted work in the same checkout.
- Never stash, reset, clean or check out over changes you did not make.
- Keep each file's line endings as they are. Some files use CRLF and others LF. Check them by counting bytes, not with
  grep, and never let an editor convert a whole file.
- After resolving a merge conflict in a `.resx`, JSON or YAML file, parse the file before you commit it. Keeping both
  sides can leave duplicate keys that only fail at build or run time.
- Look for invisible characters (zero-width spaces, a byte-order mark, non-breaking spaces) in code and texts you
  touch, and remove them unless they are intended.
- Never commit secrets, tokens, private keys, `.env` files, personal data or test evidence that holds any of them.
- Run the secret scan (gitleaks) before every push. Read its exit code directly, never through a pipe. Push only on a
  clean result, and push exactly the commit that was scanned. Never force-push a shared branch.
- Do not push to a main branch, tag, publish a package or deploy without the maintainers' explicit go for that step.
- Write commit messages that say what changed and why, in this repository's own terms. Leave out plans and reasons
  that belong to other products or editions.

## Releases

- Release notes have four sections, in this order: **Security fixes**, **New**, **Fixed**, **Known limitations**.
  End with where to report a vulnerability (security@fadenstack.com) and where to get help
  (https://fadenstack.com/support/, German https://fadenstack.com/de/support/).
- A security fix is never listed under Known limitations. Disclose a fixed vulnerability once its update is out.
- Security and end-of-support notices carry no news and no promotion. Release news goes in its own notice, and an
  administrator who switches news off keeps it off.
- Do not publish a release that knowingly lacks a needed security fix.
- Describe only signing that exists for this release, and say how to verify it. Files signed with a key: the verify
  command and the public key's address from the security page (https://fadenstack.com/security/#signing-key). Public
  repositories: keyless signatures and GitHub attestations. No Windows Authenticode or Apple Developer ID claim until
  that signature is applied.
- The legal texts a release carries (bundled licence, LICENSE, `licenses/`, the Help's product information) are copies
  of their source, word for word, with the release's date stamped. A build meant for release refuses an unstamped
  text (`[[`). Byte-check each copy before the release.
- When a release is superseded, its notes say so: "Superseded by vX.Y.Z. Install the latest version for security
  updates."
- No delivery dates and no "free forever" for planned work.
- Run the text check (`textcheck`) before tagging. A hard hit blocks the release; a review prompt needs a check
  against the code, recorded in this repository's allow-list.

## Product rules

- Vendor-neutral: hardware, runtime and model code uses vendor-neutral fields (vendor, architecture, memory, unified
  memory) behind one interface, with one collector per vendor; no CUDA-only query, `nvidia-smi` check, compute
  capability as the only architecture key or NVIDIA-only list in shared code. Model providers are OpenAI-compatible
  at the edges.
- Server data lives in PostgreSQL (`backend/faden_backend/settings.py`, `postgresql+asyncpg`). Never rewrite a
  PostgreSQL query to suit SQLite; a SQLite test suite skips the PostgreSQL-only case and says why.
- Names: "Fadenstack" and the command `faden`; environment variables `FADEN_<SERVICE>_` (each service's
  `settings.py`); packages, modules, databases, containers and files `faden_` or `faden-`; no old names (llm-port,
  llmport, LLM.Port) in new work.
- An MCP tool is off in a chat until it is switched on there
  (`gateway/faden_gateway/services/gateway/system_tools.py`); new tool sources follow suit, and an administrator's
  switch-off wins. An app's agent definition lists its `server_tools` (`[]` for none); `null` offers every gateway
  tool.
- AI marking blocks a release: content people read ships only when it is marked, machine-readably, as AI-generated
  and the mark can be checked (EU AI Act Art. 50(2)). Generation goes through the provenance module. Switching
  marking off is a recorded operator setting, and options that weaken the watermark, such as speculative decoding,
  stay off while it is on (`backend/faden_backend/services/provenance/watermark.py`).
- A feature that sends data out, stores personal data or acts for a person ships off or asking, and the Help
  describes it first.
- The code is the truth: a rule, Help page or release note about behaviour names its enforcing code; fix the text or
  the code in the same change.

## User interface

- MVVM: state and texts in view models; views only bind.
- Corners from the theme tokens (CSS `--fdn-radius*`, WPF/Avalonia `Fadenstack.Radius*`), never literal: 12 px
  surfaces, concentric nested controls (6 in 12), chips 8, icon buttons and avatars round.
- Light and dark follow the host or system; theme-following line icons, no emojis; logical directions (start/end).
- Own navigation sits on the hand side the person chose; where a host places the panel (Office, Chrome), the host
  decides.
- Customisation persists per user; a value IT locked shows as locked.
- Every control has an accessible name and works by keyboard; views work in light and dark, at the least width, and in
  German without cut text.
- Device data belongs to the OS user: their own app-data folder (Windows `%LOCALAPPDATA%`, not Roaming), never
  machine-wide, secrets encrypted; in a browser the profile's extension storage, never `storage.sync`. Tests never
  write below real data folders.
- Pictures: from the app's picture tests, else a standard 1920x1080 window; UI in the page's language; no internal
  names, addresses or personal data. Other vendors' products (Microsoft Office, Chrome, Nextcloud) appear only as the
  whole, unaltered window with the credit line the vendor requires; a crop of our own pane only with none of their
  pixels in it. No vendor screenshot inside our UI.

## Licence: Apache-2.0 (core, SDKs, app list, forks)

- **Notices.** Keep `LICENSE` and `NOTICE`. A modified file from another Apache-2.0 project carries a change note, and
  third-party notices stay current. A fork keeps its upstream notices.
- **No publisher text in shared SDK UI.** It carries no publisher-specific legal text, such as a liability or warranty
  sentence. Apps add their own texts.
- **Package metadata** names "Emagin8 UG (haftungsbeschränkt)" and support@fadenstack.com, never a person.
- **The update check** sends nothing about the server, and administrators can switch it off. Any change to what it
  sends goes into the privacy texts first.
- **Notices to administrators:**
  - Security and end-of-support items carry no news or promotion.
  - News can be switched off, and stays off.
  - Nothing promotional goes into a chat or message list.
  - Nothing reaches all users without the administrator's choice.
- **Modules.** The proprietary modules keep their own licence. Do not copy their code into Apache-licensed code.

<!-- fadenstack:generated:end -->

## This repository

Fadenstack's server and its tools: the console and its API, the gateway, the modules, the `faden` command, the
machine agent and the model runtimes. Apache-2.0. `CONTRIBUTING.md` is the guide for people; this is the short
version for agents.

| Folder | What | Tests (in that folder) |
| --- | --- | --- |
| `backend/` | The console's API (FastAPI), PostgreSQL, Alembic migrations, console texts in `i18n/` | `uv sync --locked`, `uv run pytest` (needs PostgreSQL) |
| `gateway/` | The OpenAI-compatible gateway: routing, tools, approvals | `uv sync --locked`, `uv run ruff check .`, `uv run pytest` |
| `frontend/` | The console (React Router, TypeScript) | `npm ci`, `npm run typecheck`, `npm test` |
| `cli/` | The `faden` command: install, upgrade, backup, modules | `uv sync`, `uv run pytest` |
| `agent/` | The machine agent (`faden-agent`) that joins GPU machines | `uv sync`, `uv run pytest` |
| `mcp/`, `pii/`, `skills/` | The modules for tools, personal-data masking and skills | `uv sync --locked`, `uv run pytest` |
| `runtime-image/` | The model runtime images (Ray Serve with vLLM) | see its README |
| `shared/` | The base image, Compose files, Grafana dashboards, database setup | |
| `docs/help/` | The Help site's sources: `pages/` English, `pages-de/` German | `python docs/help/scripts/check.py` |
| `release/`, `.github/workflows/` | Release tooling and workflows | |

**Everywhere**

- Run the tests of every part you change. Python 3.12 or newer with uv; Node.js 24 or newer.
- `faden dev up` signs anyone in as the administrator; its services listen on 127.0.0.1 only. Never bind them wider.
- A database change comes with a new Alembic migration in that service's `db/migrations/`; never edit a released one.
- Console text goes into `backend/i18n/<language>/` in all five languages, never into code.
- A change to what someone sees or does updates `docs/help/pages/` and `pages-de/` in the same pull request.
- An upgrade from the previous release keeps working: `faden upgrade`, the migrations, `faden.yaml`, the machine agent.
- `.github/workflows/release-supply-chain.yml` is called by other repositories, pinned by commit: change it on a
  branch, and never rewrite or delete a commit or branch a caller pins.
- `runtime-image/` still has the package name `llm_port_ray_runtime`. Running clusters import it, so renaming it is a
  change of its own.
- Files under `*/static/docs/` are vendored byte for byte (`.gitattributes`); do not reformat them.

**Per folder**

- `backend/`: every route declares its permission (`require_permission`), with a test that a user without it gets
  403. Tests run on PostgreSQL. Monitoring and cluster endpoints read stored status; a request never waits on a machine.
- `gateway/`: tests run on in-memory SQLite; a PostgreSQL-only query keeps its form and its test skips there. Changes
  to tool classes, grants, approval levels, Bypass or the host-command checks get a security review (ASVS 5.0 V8).
  `/v1` stays OpenAI-compatible.
- `frontend/`: typecheck and test before a commit; texts only through i18n keys; 12 px corner radius, navigation on
  the hand side, a person's customisation persists.
- `cli/`: test `faden upgrade` from the previous release. `faden.yaml` fields are added, never renamed. Notices come
  before anything changes on the server; `-y` accepts and says so; a dry run records nothing.
- `agent/`: one agent per machine (it takes a lock); commands from the server are signed and checked; the previous
  server release must still drive it; no personal data in its logs. One binary each for x86_64 and aarch64
  (`build-binary.sh`).
- `docs/help/`: English and German change together; `check.py` passes; placeholders go in a code span; pictures at
  1920x1080 in a standard window; a page describes this release, never a planned feature.
