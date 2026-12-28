# Serve models on a Mac (experimental)

!!! note "Experimental"
    Serving on a Mac is new in this release. It works, but expect changes. Report problems.

A Mac with Apple silicon can serve a model on its own: one Mac, one model at a time, no cluster. This page covers
setting one up from the console, what the Mac's status card tells you, how much memory a model may use and what
a Mac does not do.

## Before you start

- The Mac has the Fadenstack agent installed and shows as a machine under **AI Infrastructure → Machines**
  (see [Connect machines](../operate/machines.md)). The agent must be version 0.3.0 or later.
- It has the memory for the model. A Mac gives the model's engine about four fifths of its memory (the rest stays
  with macOS), less a reserve: 3 GiB on a 36 GiB Mac, 4 GiB on 64 GiB, 6 GiB on 128 GiB.
  A Mac needs at least 24 GB of memory to host a model.
- If the Fadenstack server also runs on this Mac, a break-in on the server reaches the model, and the other way
  round. With the server on a second machine, each side needs its own break-in.

## Set the Mac up

1. Open the Mac under **AI Infrastructure → Machines**.
2. Select **Serve models**. This creates an environment for this Mac alone and opens it. Doing it again
   opens the same environment. You can also pick the Mac in **AI Infrastructure → Clusters → Create a cluster**:
   the wizard creates the same environment under the name you give it (see
   [Clusters](../operate/clusters.md#pick-a-mac)).
3. Deploy a model as usual (see [Deployments](deployments.md)). The first deployment fetches the runtime to the Mac,
   which takes a few minutes.

Loading a model takes longer than starting a container: a small model needs a minute or two, and a large one
several minutes. The deployment shows **Loading the model** until it is ready, and a model that does not become
ready in time is reported as failed.

## The Mac status card

| Line | What it means | What to do |
|---|---|---|
| Native runtime | Installed and ready, or fetched with the first model. | Nothing. |
| Sandbox | On: the engine cannot read the agent's own files. | Keep it on. Turn it off only to test. |
| Application firewall | When on, it can stop the gateway reaching the model's port. | In System Settings, Network, Firewall, allow incoming connections for `faden-agent`. |
| FileVault | When on, the Mac waits for a login after a power cut. | Restart with `sudo fdesetup authrestart` so it comes back unattended, or leave FileVault off. |

## Memory {#memory-share}

When you pick the Mac in the hosting dialog, it shows what the GPU can use, what is kept for the system, the model's
weights, the room for conversations, and the share of memory the model is given. A figure marked *estimated* comes
from the Mac's total memory until the runtime has reported the real one.

A model that needs more than the Mac can give is refused, with the memory it needs and the memory available. A
smaller context or fewer parallel conversations can make it fit; the dialog proposes both.

## A Mac mini as a dedicated node

The Fadenstack server (console, gateway, monitoring) runs on a separate machine. The Mac joins it over the network
as a node, and the gateway reaches the Mac's model by its address. A Mac mini or a Mac Studio is the typical node:
it has no battery and no lid, and it can run without a display once it is set up.

Set the Mac up once with a display and keyboard, join it to the server, turn on Remote Login (see below), and from
then on it can run headless.

### Memory

A Mac needs at least 24 GB of unified memory to host a model. The base Mac mini has 16 GB and cannot; the console
then says it needs at least 24 GB of memory. Choose 24 GB or more when you buy. How much of that memory the model
may use is described under [Memory](#memory-share) above.

### FileVault and unattended restarts {#filevault-and-unattended-restarts}

With FileVault on, a Mac that restarts after a power cut or an automatic macOS update stops at the unlock screen.
The disk is locked, so the agent does not start and the machine stays offline until someone unlocks it. You have
three choices:

| Choice | How | Trade-off |
|---|---|---|
| Unlock over SSH | Turn on **Remote Login** (System Settings, General, Sharing). After a restart you connect over the network and type the password; the Mac then finishes starting. Apple silicon Macs offer this unlock from macOS 26 on. It needs a network connection. | Someone must hold the password and be available. The unlock is by password: keys do not work at that stage. It needs no keyboard or display. |
| `sudo fdesetup authrestart` | For restarts you start yourself. The Mac restarts and skips the unlock once. | Covers planned restarts only, not a power cut or a crash. FileVault protection is reduced for that one restart. It may not work on every Mac. |
| FileVault off | The Mac starts straight into the agent after any restart. | The disk is not encrypted with your password. Anyone who takes the Mac can read it, including the agent's credential and the downloaded models. Choose this only if theft of the Mac is not in your threat model. |

Fadenstack never turns FileVault off for you. `faden-agent status` prints one line when FileVault is on and Remote
Login is off, because then a power cut needs someone at the Mac. A small UPS shortens the exposure to power cuts.

!!! note
    An automatic macOS install may restart the Mac. If FileVault is on and you cannot unlock it, turn off
    **Install macOS updates** under System Settings, General, Software Update, or install updates at a time when
    you can unlock the Mac.

### Power settings

Check these in System Settings before the Mac goes without a display:

- **Energy, Start up when power is connected: Always.** On older macOS the option is called **Start up
  automatically after a power failure**. Without it, a desktop Mac stays off after a power cut.
- **Wake for network access: on.**
- **General, Sharing, Remote Login: on**, while you are still at the Mac.
- **Software Update, Install macOS updates:** decide it on purpose (see the note above).
- Idle sleep: nothing to do. While it runs, the agent keeps the Mac from sleeping when idle, and `faden-agent
  status` shows it. The display may still sleep.
- **High Power Mode** (Energy, Energy Mode, on the power adapter) exists only on some models, such as a Mac mini
  with a Pro chip. It lets the fans run faster for long, heavy work, and they get louder. Fadenstack does not
  change it; the decision is yours.

### The model store

Models are stored on the Mac's internal SSD, in `/var/db/fadenstack/agent/models`. Check the free space first: a
base Mac mini has a 256 GB SSD, and a large model can take tens of GB.

A model stays in the store when its deployment stops or is deleted. To free the space, open the Mac in **AI
Infrastructure → Machines**. **Models on this Mac** lists the models in its store, with their sizes. Select the bin
icon next to a model, then **Delete**. The Mac deletes the model's files, and each shared file that no other model on
it uses. If a deployment needs the model later, it is copied or downloaded again.

A model whose files a deployment on the Mac uses cannot be deleted: stop the deployment first. If the Mac refuses,
the reason shows under the model. Deleting needs the `system.node_commands` permission with `manage`, which the
built-in `admin` role has. A Mac whose agent comes from before Fadenstack 0.7.5 shows no bin icon: update its agent
first.

The agent uses another folder, set with `FADEN_NODE_AGENT_MODEL_STORE` in `/Library/Fadenstack/agent.env`, only
if it is an absolute path to an existing folder that is owned by `_fadenagent` and has mode 0700. Folders in a home
folder, on protected system paths, in the agent's own folders and symlinks are refused. A store that fails the check
is not used: the start prints a warning and the agent uses the internal SSD, and models in the old store are not
found there.

macOS can ignore ownership on an external drive, so every file looks owned by the current user. Then the store is
refused. To use an external SSD, an administrator can do this, with care, because it changes how the whole drive is
treated:

1. Format the drive as APFS if it is not. This erases it.
2. In Finder, select the drive, choose **File, Get Info**, open **Sharing & Permissions**, and make sure **Ignore
   ownership on this volume** is not ticked.
3. In Terminal, make the folder and hand it to the agent:
   `sudo mkdir /Volumes/Models/faden && sudo chown _fadenagent /Volumes/Models/faden && sudo chmod 700 /Volumes/Models/faden`
   (use your own volume name).
4. Put that path in `agent.env` as `FADEN_NODE_AGENT_MODEL_STORE`, then restart the agent with `sudo faden-agent
   start` and read what it prints.

This has not been tested on every setup. In particular, check after a restart that the drive is mounted when the
agent starts; if the folder is missing, the agent uses the internal SSD. If in doubt, use the internal SSD.

### The network

- Prefer **Ethernet**. A Mac on Wi-Fi can start before the network is up.
- The Mac tells the server its address when the agent starts, and a model's address is fixed when it is deployed.
  Give the Mac a **DHCP reservation** on your router so the address does not change, or set the address by hand with
  `FADEN_NODE_AGENT_ADVERTISE_HOST` in `agent.env`. Set it by hand too when the Mac has several networks and the
  server reaches it over a particular one.
- The macOS **firewall** can stop the server reaching the Mac. `faden-agent status` says so when the agent is not
  allowed, and prints the exact command, which an administrator runs once. A new build of the agent has a new path,
  so it may need the command again.
- **Ports:** allow the model ports **8100-8999** from the server, and **9468** for metrics. Metrics are plain HTTP, so
  make 9468 reachable only from the server's network. From agent version 0.3.1, the port asks for the server's token;
  before that it answers without a login, as on Linux.

Example for a Mac that the server reaches at `192.0.2.10`:

```
FADEN_NODE_AGENT_ADVERTISE_HOST=192.0.2.10
```

### Several Macs

One model cannot yet span several Macs. A model runs on one Mac. To use more Macs, host a model on each.

## What a Mac serves

In the [preview](../operate/preview.md), a Mac with Apple silicon answers text and images only.

| Request | Result |
|---|---|
| Text | Answered |
| Images in a format listed below, to a model that reads images | Answered |
| Images to a model that takes images and video as one combined input | HTTP 400: "This model takes images and video as one combined input, which this engine does not accept. Send text only." Text requests still work. |
| JPEG 2000 (also labelled as PNG or JPEG), audio, video, and audio, video or image embeddings | HTTP 400: "This engine accepts text and images only." |
| A speech-to-text model, such as whisper | It does not start: "This engine accepts text and images only; speech-to-text models are not served." |

Image formats: AVIF, BLP, BMP, CUR, DCX, DDS, DIB, FITS, FLI, FTEX, GBR, GIF, ICO, IM, IMT, IPTC, JPEG, MCIDAS, MSP, PCD, PCX, PIXAR, PNG, PPM, PSD, QOI, SGI, SPIDER, SUN, TGA, TIFF, WEBP, XBM, XPM, XVTHUMB.

The preview's Mac engine is built on a workstation, not on CI, and has no build provenance.

On a Mac, a superuser cannot [switch the watermark off](content-marking.md#the-runtime-decides) for
one deployment. An administrator can still
[allow answers without a mark](content-marking.md#models-that-cannot-mark-their-answers) for a
provider.

## What a Mac does not do

- One model at a time, on one Mac. Delete the running deployment before hosting another.
- No scaling, no copies on other machines, no draining, and no network plan: those belong to clusters.
- GPTQ models are refused; AWQ models and MLX models work. A quantized KV cache, a limit on thinking tokens, prefix
  caching and speculative decoding are not offered.
- A Mac does not run a model repository's own code: **Run the model's own code** is off and locked. A model
  whose files bring code is refused at start and not started again.
- Only the tool-call parser `hermes` and the reasoning parser `qwen3` are offered. Others appear once they have been tested.
- A Mac cannot be a member of a cluster while it serves on its own, and the other way round.

??? info "More about models that bring code"
    At start, the agent checks the model folder and all its subfolders. It refuses the model if one of these
    holds:

    - A file or link has a name ending in `.py` or `.pyc`.
    - A `*config.json` has an `auto_map` key anywhere in it.
    - The top-level `config.json` has a `model_file` key at its top level.
    - A `*config.json` has a `model_type`, `speculators_model_type`, `chat_template_type` or `tool_parser_type`
      key anywhere in it whose value is not a plain name: letters, digits, `_` and `-` only.
    - A link leads outside the agent's model store or to a folder, or its target cannot be found.
    - A `*config.json` is larger than 4 MiB, cannot be read, or is not valid JSON.

    The message names one such file. It starts with "model files bring code" or "model files cannot be checked
    for code".

## When the agent stops a deployment

The agent stops the Mac's deployment when its packet-filter rule is not active. It also stops it for a program
under its account that listens on a port, connects off the Mac or has sockets it cannot read. The deployment
then shows **Failed**, with a message that says why. Until you start it again, it is no longer published and its
endpoint gets no traffic. Other machines' deployments are not affected.

| You see | What to do |
|---|---|
| A message that names a process by its PID and says "End that process before you start the deployment again." | End it, for example with `sudo kill <PID>`. Then start the deployment again. |
| The same message right after you ran the install line again, naming `faden-agent` | The agent ended the install's join step, so the install failed too. Stop the Mac's deployments, run the install line again, then start them again. |
| "The packet-filter rule for the Fadenstack service account on `<machine>` is not active: `<reason>`. The deployment stays stopped. Run `sudo faden-agent status` on that Mac. When it shows "Packet filter: active", start the deployment again." | The agent does not try to restart it. See [The packet-filter rule](../operate/machines.md#the-packet-filter-rule). |
