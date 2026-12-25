# Deployments

A deployment is one model running on one of your clusters, in one or more copies. This page covers hosting a
model, reading its page, changing how many copies run and how the engine runs them, and what its states and
messages mean.

![AI Infrastructure → Deployments: each deployment with its model, cluster, state, copies and address, Deploy a model at the top, and Stop or Start and Delete in each row](../images/administer/deployments.png)

## Before you start

- A cluster that is running (see [Clusters](../operate/clusters.md)).
- A model: from the [model marketplace](models.md), or one this server already keeps.

## Host a model

Start from any of these; they open the same dialog:

- **Host** on a model's card in **AI Infrastructure → Model marketplace**;
- **Deploy a model** on a cluster's page;
- **Deploy a model** under **AI Infrastructure → Deployments** (the dialog then starts with a **Model** step:
  pick one of the models this server keeps).

Then:

![The Where step of the hosting dialog: the cluster with its fit and how many copies it has room for, the Size of each copy (a share of one accelerator, 1 GPU or 2 GPUs), and Copies](../images/administer/host-where.png)

1. **Where.** Pick the **Cluster**, the **Size of each copy** and how many **Copies** run. Select **Next**.

    ??? info "More about the size of a copy"
        The size is a share of one accelerator, one accelerator, or several (the copy is then split across
        them). The fit check picks a size and says how many copies the cluster has room for.

2. **Engine settings.** The suggested settings suit most uses (see [Engine settings](#engine-settings)).
   Change the longest conversation here if people need longer ones. Select **Next**.

    ![The Review step of the hosting dialog: Deployment name, Offer in chat as, a summary of model, cluster, size and engine settings, Revision (optional), and Host](../images/administer/host-review.png)

3. **Review.** Check the **Deployment name** and **Offer in chat as**. Select **Host**.

    ??? info "More about the names and the revision"
        The **Deployment name** takes lowercase letters, digits and dashes, and is shown in lists and logs.
        **Offer in chat as** is the name people pick in the chat and use at the API. **Revision (optional)**
        pins a branch, tag or commit on Hugging Face.

The server downloads the model if it does not have it yet, copies it to the machines and starts the copies.
Nothing waits in the dialog: **Deployments** and the deployment's page show how far it got. If not every copy
fits in the memory free right now, the dialog says so; the rest start when other models make room.

## The deployment's page

![A deployment's page: Health Serving with 2 of 2 copies, Last message, In chat and the reply wait with Change, Engine settings, Machines and Model files, and Scale, Check now and Stop at the top](../images/administer/deployment.png)

Open **AI Infrastructure → Deployments** and select a deployment. The page shows:

| Part | What it shows |
|---|---|
| **Health** | The deployment's state (see [States](#states)), and **Copies (ready / wanted)**. |
| **Cluster**, **Model** | The cluster it runs on, and the model. |
| **Last checked**, **Last message** | What the deployment last reported, in words. **Check now** looks at it at once instead of at the next regular check. On a **Failed** deployment, it first asks the cluster whether Ray runs or is starting the model with exactly these settings. If so, it takes the model over without starting it again. Otherwise, and for a picture model, it starts over. |
| **In chat** | The name it is offered under, or "not offered: endpoint only". |
| **A reply must start within** | The reply wait (see [Reply wait](#reply-wait)). |
| **Engine settings** | What was changed from the engine's defaults. |
| **Machines** | The cluster's machines and their state. Which machine runs which copy is not reported. |
| **Model files** | Whether the model is on every machine, or on how many, and a **Sync** button. |
| **Endpoints** | The address the model answers on, once the first copy serves. |
| **Requests**, **Generation speed**, **Time to first token**, **Request latency**, **Failed** | Figures measured at the gateway over the last minutes; further down, the figures **Reported by the engine**. |
| **Logs** | One log from every machine of the cluster, with two streams: **Model serving** (copies starting, getting ready, stopping) and **Engine (vLLM)** (what the engine printed, including why a start failed). Filter by level, stream and machine, or search; copy or download the lines the filters show. |

## Offer it in the chat

A deployment is offered in the chat only under a name someone chose. The hosting dialog proposes one. To set
or change it:

1. On the deployment's page, select **Offer in chat** (or **Change** beside **In chat**).
2. Enter the name under **Offer in chat as**, or clear it to serve the model only at its endpoint.
3. Select **Save**.

The model keeps running; only its name changes. It appears in the chat within a minute or two. Deployments
that share a name share the traffic: each request goes to one of them that is healthy.

## Reply wait

The reply wait is how long a request waits for its reply to start. After it, the request fails and the person
can try it again. It is 180 seconds unless you change it:

1. Select **Change** beside **A reply must start within**.
2. Enter 10 to 1800 seconds, or leave it empty for the gateway's default.
3. Select **Save**.

The model keeps running while this changes.

??? info "Why replies time out"
    A busy model keeps new requests in its queue until it has room, and sends nothing meanwhile. If replies
    time out often, the model needs more room rather than more patience: more copies, or more memory per copy.

## Scale it

![The Scale dialog: Copies, Accelerators per copy, how much of each accelerator's memory the engine takes, and how many copies fit on the cluster](../images/administer/deployment-scale.png)

1. Select **Scale** on the deployment's page.
2. Set **Copies**: how many copies run. More copies serve more requests at once.
3. Set **Accelerators per copy**: a share of one accelerator, 1, or 2 or more to split each copy across that
   many.
4. Select **Apply**.

??? info "More about accelerators per copy"
    1 is a whole accelerator. Less lets copies share one; more than 0.5 keeps each copy on an accelerator of
    its own. The engine takes the same share of the accelerator's memory (a whole one: 80 %), and the dialog
    shows how much that is.

    2, 4, 8 or 16 split each copy across that many accelerators (tensor parallel), up to the number the
    cluster has. A model too large for one accelerator needs this. On machines with one accelerator each, a
    copy then spans that many machines. Going from one whole number to another keeps the engine's memory
    setting. A picture model always runs on one accelerator. While image generation is off, it answers no
    requests (see [Image generation is off](models.md#image-generation-is-off)).

| You change | What happens |
|---|---|
| The number of copies | The copies that run keep serving. New copies start beside them; surplus copies finish their requests and stop. The deployment stays **Serving**, and **Last message** says what is left, for example "Serving on 1 of 2 copies; 1 more starting." |
| **Accelerators per copy** | Every copy restarts with its new size. The model is unavailable until they are back. |

??? info "When you ask for more copies than fit"
    The dialog counts the cluster's accelerators: "Each copy uses 1 accelerator. This cluster has 2, so up to
    2 copies fit when nothing else is running on it." Asked for more, the copies that fit start and serve, and
    the page says why the rest cannot ("… 1 cannot start: each copy needs 1 accelerator, and this cluster has
    2, so 2 fit. Scale to 2, or add a machine to the cluster.").

??? info "A copy also needs memory"
    A copy needs both its share of an accelerator and the accelerator memory its engine asks for. When a
    machine has the share free but another model or program holds the memory, the new copy keeps trying to
    start: **Last message** stays at "Serving on 1 of 2 copies; 1 more starting.", and the **Engine (vLLM)**
    log shows the engine's error about memory. The copies already running keep serving. Scale back down,
    lower the accelerator share or the engine's memory share (both restart every copy), stop another
    deployment on that machine, or add a machine to the cluster.

??? info "When changing the number of copies restarts every copy"
    A deployment set up through the API to scale itself between a lowest and a highest number of copies
    restarts every copy when those bounds change. **Scale** in the console always sets a fixed number.

    A deployment that was started by an earlier Fadenstack release restarts every copy once, the first time
    its number of copies changes after the upgrade. From then on, changing the number keeps the running copies
    serving. This needs recent agents on the cluster's machines and a recent runtime; without them, every
    change restarts every copy.

## Engine settings

![The Engine settings step of the hosting dialog: Tuned for with its four presets, Context and memory, Throughput, What it can do and Compatibility, with suggested values marked](../images/administer/host-engine.png)

The engine (vLLM) runs the model. **Engine settings → Change** on the deployment's page opens the same editor
as the hosting dialog. Values marked *suggested* come from the vLLM project's recipe for the model when there
is one, otherwise from rules for the model's family. Each says why it was suggested.

| Part | Settings |
|---|---|
| **Tuned for** | **Balanced**, **Long documents**, **Many users** or **Low memory**. A preset changes only the settings it is about. |
| **Context and memory** | **Longest conversation** (prompt and answer together), **Share of the accelerator's memory**, **8-bit context cache**. |
| **Throughput** | **Requests at once**, **Reuse shared prompt starts**, **Split long prompts**. |
| **What it can do** | **Tool calling** and its **Format**, **Show its thinking separately**, **Serve embeddings**. Without tool calling the model answers in text only, and the tools offered in the chat (MCP tools, the knowledge base) are not used. |
| **Compatibility** | **Skip graph capture**, **Run the model's own code**. Turn the latter on only for publishers you trust: it runs Python from the model's repository on your machines. On a Mac, this switch is off and locked: no setting runs a repository's own code there. A model whose files bring code is refused at start. The deployment's status says why, usually with the file. Code means any `.py` or `.pyc` file, also in subfolders, or an `auto_map` key in any `*config.json` file. A `model_file` key in the top-level `config.json` counts too. |
| **All vLLM settings** | Every setting of the engine version the cluster runs, searchable, and **Other flags, as text** for anything else. Anything that could escape the command is refused. `--prefix-caching-hash-algo` offers only SHA-256 hashes. The load formats `ipc_cache` and `modelexpress` are refused. So is `shm` (shared memory) for `--mm-processor-cache-type`. |
| A preview | The settings, shown as vLLM flags. |

Anyone who may edit a deployment can set the settings that tune the engine, such as memory, batching, parallel sizes
and quantization. The same holds for settings whose value the server checks. Every other setting needs an
administrator (superuser), and the console locks it for everyone else. This includes settings that a later vLLM
version adds, until they are reviewed. It also includes the settings that write each prompt to the engine's log, such
as request logging or the log level DEBUG. That log then holds personal data. Neither [the request log's
retention](usage-privacy.md#retention-and-erasure) nor a person's data export covers it.

When an administrator saves a deployment, the server records an approval of each setting only an administrator may
set. It is tied to each value and records who saved it and when. Others can then save the deployment and remove such a
setting, but not add or change one. After the upgrade to 0.7.4, a deployment saved earlier with such settings has no
approval. If it is serving, it keeps serving as **Degraded**. It does not start or apply again, also after a stop or a
cluster restart, until an administrator saves it or the settings are removed. If anyone else saves it with those
settings, the save is refused and names them. A notice in the console lists each such deployment with its settings. A
model that Fadenstack took over from a running cluster is treated the same way.

Before a save in the console records new approvals, the console names the settings and saves only after
**Approve and save**.

??? info "Warnings and the memory share"
    Warnings appear before a setting that will not start: a conversation longer than the model supports or
    than fits in memory, a memory share above 95 %, a tool format with tool calling off, or the model's own
    code.

    The memory share can be lowered below the share of the accelerator set under **Scale**, never raised
    above it; a higher value is capped, and the dialog says so.

!!! warning
    **Save and restart** restarts every copy with the new settings. Earlier copies answer requests until they
    are replaced. Meanwhile **Last message** reads, for example, "Serving on 1 copy while the copies restart
    with the new settings." Once no copy answers, the deployment reads **Starting** and shows 0 copies. The
    gateway then sends it no requests until a copy is back up. A deployment set up through the API to scale
    itself down to 0 copies keeps showing its number of copies and still gets requests. A request then starts a
    copy. If a copy does not start, the page says why, and you can change the settings back.

## Stop, start and delete

- **Stop** on the deployment's page takes the copies off the machines and frees their accelerators; a large
  model can take a few minutes. The deployment keeps its settings. **Start** loads it again.
- **Delete** in the row's actions under **Deployments** stops it and removes it from its cluster. It leaves the
  list at once; its name is free again once its model is off the cluster, usually within a minute, and so is
  its cluster for deleting. The model stays on this server under **Model marketplace → On this server**, so it
  can be hosted again without a download.

## States

| State | Meaning |
|---|---|
| **Queued** | Waiting to be applied, for example until its cluster is running. |
| **Copying the model** | The server downloads the model if needed, then copies it to the machines. |
| **Starting** | The copies are starting and loading the model. |
| **Serving** | At least one copy serves requests. |
| **Degraded** | Some copies serve, others failed to start or are unhealthy. The model is still in use. |
| **Stopping**, **Stopped** | Being stopped, or stopped. |
| **Failed** | It did not start, or it served and then failed: Ray gave up on its copies, or a change could not be applied. It gets no requests. **Last message** and the log say why. |
| **Removed** | Deleted. |

!!! note
    A failed deployment can still hold accelerator memory. After a failed change, the version before it may
    still run, although it gets no requests. **Stop** frees the memory.

## When it does not work

| You see | What to do |
|---|---|
| **"Start failed: … Not tried again: this error comes back on every attempt."** | The engine's own start stopped with an error that would return on every try, such as weights it cannot load or a setting it rejects. It appears only until a copy of this version has served. Select **Show the errors** to see the lines in the log. Most often the model does not fit in the accelerator's memory, or it needs a number format the card does not support. Fix the cause (for memory: a shorter **Longest conversation**, or the **8-bit context cache**), then save the change or select **Check now**: it starts over. |
| **"A start failed: … Ray is trying again."** | An error that can pass, such as memory that is not free yet, or a timeout. Once a copy of this version has served, it can also be an error that would return on every try. The cluster keeps trying by itself; **Show the errors** shows the lines in the log. |
| **"A start failed. Ray is trying again."** (no reason) | The error found is not from the engine's start, for example a chat request's error. The cluster keeps trying. Select **Show the errors** to read it. |
| **"The model was sent to the cluster and its answer did not come back. Checking whether it runs before sending it again."** (**Starting**) | Wait up to 20 minutes. At each regular check, the server asks the cluster whether Ray runs this model with exactly these settings. If it does, the server takes it over without starting it again. If the model is missing or runs with other settings, it sends the model again. Without an answer for 20 minutes, it reads **Failed**. |
| **"serve.run(faden-…) failed: its answer did not come back, and the cluster could not say within 20 minutes whether the model runs."** | The model may serve all the same, so the server does not send it again by itself. Select **Check now**. It asks the cluster first. If Ray runs or is starting the model with these settings, it is taken over without starting it again. Otherwise it starts over. |
| **"1 of 2 copies serve; the others failed to start: …"** (**Degraded**) | The model serves on fewer copies than asked for. Read the reason, then scale down, free memory, or fix the setting it names. |
| **"… Ray has not found room for it yet -- another deployment may be using the accelerators it needs."** | Stop or scale down another deployment on the cluster, or add a machine. |
| The deployment waits while the server downloads the model, then shows a download error | For example a gated model without a Hugging Face token, or a misspelt repository. Fix it (see [Models](models.md#gated-models-and-the-hugging-face-token)) and select **Try again** under **Model marketplace → On this server**. The deployment picks the model up once it is there. |
| It serves, but it is not in the chat | It has no chat name: **In chat** says "not offered: endpoint only". Select **Offer in chat**. |
| Replies fail with **"The model did not start its reply within … s; it may be busy."** | The model was busy for longer than the reply wait. Add copies, give each copy more memory, or raise the wait. |
| **"… is not a cryptographic hash, so requests could share cached text …"** when you save | The settings hold an xxHash value, which the server no longer accepts. A value saved earlier shows greyed out. Choose **Default (sha256)** or `sha256_cbor` under `--prefix-caching-hash-algo`, then **Save and restart**. |

More on failures and logs: [Failures and logs](../operate/failures.md).
