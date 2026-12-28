# Clusters

A cluster groups one or more GPU machines so they can serve models together. You create it in the console, it
starts on its machines, and from then on you can add machines to it, drain one, take one out, switch its runtime,
and stop or start it. Models are deployed onto a cluster by an administrator (see
[Deployments](../administer/deployments.md)).

![AI Infrastructure → Clusters: one running cluster with two machines and two accelerators, and Create a cluster at the top](../images/operate/clusters.png)

## Before you start

- The machines are added and **healthy** (see [GPU machines](machines.md)).
- Machines that should share a cluster can reach each other on one network. See
  [Network and ports](network.md#between-the-machines-of-a-cluster).
- A model runs on one kind of GPU at a time. Machines of different kinds can share a cluster, but no copy of a
  model spans both kinds. If machines cannot reach each other, or should run different models anyway, give them a
  cluster each: the gateway sends requests to whichever cluster serves the model.

## Create a cluster

1. Open **AI Infrastructure → Clusters** and select **Create a cluster**.

    ![The Create a cluster wizard on its first step, Name it, followed by Pick machines and Confirm the network](../images/operate/cluster-create-name.png)

2. **Name it**: enter a **Cluster name**, such as `gpu-room`, and select **Next**.

    ![Create a cluster, step Pick machines: each machine with its address, accelerators and state, here both marked already in another cluster](../images/operate/cluster-create-machines.png)

3. **Pick machines**: tick the machines that will serve models. With more than one machine, choose
   **Which machine leads the cluster** (the head). Select **Next**. Pick a Mac on its own (see
   [Pick a Mac](#pick-a-mac)).
4. **Confirm the network**: check the network the console suggests: a VPN interface can look like a dedicated
   link. Pick another if the suggestion is not the network you want the cluster on.
5. Select **Create cluster**.

??? info "More about picking machines and the network"
    One machine makes a fine cluster; you can add more later. For each machine the wizard names the runtime it will
    run. For the head, the machine with the most accelerators is suggested.

    On **Confirm the network**, the console lists the networks the machines share, tests them, and suggests the
    fastest one that is not shared with management traffic.

The cluster page opens on **Starting**, and shows a bar per machine while the machines get the runtime image. The
cluster reaches **Running**, with every machine up and its accelerators counted, and offers **Deploy a model**. If
the totals are lower than you expect, a machine did not join: open it and read its status.

??? info "What the machines do while the cluster starts"
    1. They get the runtime image and check it. It comes from the server once; the first machine that has it passes
       it on to the others over the cluster's network. A dropped transfer resumes where it stopped, when the
       machine has room on disk for a copy of the image.
    2. They start Ray in it: the head first, then the other machines join.
    3. They report what they found.

| You see | What to do |
|---|---|
| A machine in the list marked as already in another cluster | Take it out of that cluster before you pick it. |
| "No certified runtime image runs on …" | There is no runtime for that kind of machine; remove it from the selection. |
| **"These machines cannot form a cluster yet."** | The network step found no network all of them share. Check their cabling and addresses, then try again. |

## Pick a Mac

A Mac with Apple silicon serves models on its own: one model at a time, with no cluster. The wizard marks it
*a Mac: serves on its own*. A Mac is picked alone. While it is ticked, no other machine can be, and while another
machine is ticked, no Mac can be. Select **Serve models**. The wizard creates the Mac's own environment under the
name you gave, skips the network step, and opens the environment. It is the same environment that **Serve models**
on the Mac's page creates. If the Mac already has one, the wizard opens it under the name it already has. See
[Serve models on a Mac](../administer/serve-on-a-mac.md).

## The cluster's page

Open **Clusters** and select the cluster.

![A running cluster's page: its state and actions at the top, a banner saying one deployment failed to start, the summary, and how its two machines are wired](../images/operate/cluster-page.png)

| Part | What it holds |
|---|---|
| At the top | Its state, **Check now** (look at the cluster at once instead of waiting for the next check), **Stop** or **Start**, **Add machines**, **Deploy a model** and **Delete**. |
| A summary | **Machines** up, **Accelerators**, **Free accelerators**, **Deployments**. |
| **How this cluster is wired** | The machines and how they connect. Select a machine to see what it runs, and to **Drain** it or **Remove from cluster**. If the server collects the cluster's metrics, **Open the metrics dashboard** opens its Grafana dashboard. |
| **Models on this cluster** | Each deployment with its state and copies. |
| Cards | The **Runtime**, **Model traffic**, **Traffic between machines**, **Models on the head machine** (two or more machines), **Memory for models beside the server** (not on a single Mac) and **Where the machines get models**. |
| **Advanced** | The **Health checks** the server ran, **Change the network**, and the raw status. |

When a deployment on the cluster fails to start, a banner at the top says so, with the message the engine gave.
[Failures and logs](failures.md#what-the-deployment-messages-mean) says what such messages mean.

The cluster's Grafana dashboard draws each model as a line of its own. Choose the models under **Model** at the
top. **Replicas** lists every model on the cluster, including one that has not answered a request yet.

![Further down a cluster's page: the Model traffic, Runtime, Traffic between machines and Where the machines get models cards, Models running here without a deployment, and Advanced opened on its health checks](../images/operate/cluster-advanced.png)

| Cluster state | Meaning |
|---|---|
| **Starting** | Getting the runtime onto the machines and starting Ray |
| **Running** | Every machine up; models can be served |
| **Needs attention** | Something is wrong, and the page says what; Fadenstack is checking or repairing it (see [Health checks](#health-checks-and-repairs)) |
| **Failed** | It could not start, or could not be repaired; the page says why |
| **Stopped** | Stopped on purpose; its machines and network are kept |

## Stop, start and delete

| Action | What it does |
|---|---|
| **Stop** | Stops the cluster on its machines and frees their GPUs. Its machines, network and deployments are kept. |
| **Start** | Brings it back and applies its models again. |
| **Delete** | Removes the cluster. A cluster that still has deployments cannot be deleted: delete them first, so no model is left running on the machines. A running cluster is stopped first, then deleted; the machines stay enrolled and can join another cluster. |

??? info "Deleting a cluster whose machines are all offline"
    If the cluster's machines are all offline, it cannot be stopped from here; it is deleted anyway, and what it
    left on a machine is replaced the next time that machine starts a cluster.

## Add machines to a running cluster

![Add machines to gpu-cluster: here there is no machine outside the cluster yet, and each machine is checked first](../images/operate/cluster-add-machines.png)

1. On the cluster's page, select **Add machines**.
2. Tick the machines to add. Machines that cannot join are listed with the reason, and cannot be ticked.
3. Select **Add**.

The copies already running stay where they are. New copies and new models can use the new machine, which
receives the models' files when it needs them. To put a model on the new machine, an administrator scales its
deployment up; changing the number of copies does not restart the copies already running (see
[Deployments](../administer/deployments.md)).

| Reason shown | What to do |
|---|---|
| It is offline. | Start the machine or its agent |
| It is in maintenance. | **Exit Maintenance** on the machine's page |
| It is being drained. | Stop the drain on the machine first |
| It belongs to the cluster … ; remove it there first. | Take it out of the other cluster |
| It has no address on the cluster's network (…). | Connect the machine to that network, or give it an address there |
| The cluster runs Ray with TLS, which needs agent … or later on it. | Update the machine's agent (re-run the install line) |
| *Machine* could not reach the cluster's head on … | The machine has an address on the network but cannot reach the head there: check cabling, routes and firewalls |

??? info "More about adding machines"
    Each machine is checked first: it must reach the cluster's head on the cluster's network. Then it gets the
    runtime image (from a machine of the cluster that has it), starts its container and joins Ray, the way the
    cluster's first machines did.

    A warning that the machine is of another kind than the head (another architecture) is not a refusal: it runs
    another runtime image, and no copy of a model may span both kinds.

## Drain a machine

Draining moves a machine's model copies to the cluster's other machines and keeps new copies off it: before
maintenance, a reboot, or taking it out of the cluster. You see a plan first, and nothing stops unless you agree.

![The cluster's page with gpu-02 selected: its status, the deployments on the cluster, and Drain and Remove from cluster](../images/operate/cluster-machine-selected.png)

![The drain plan for gpu-02: one copy stops because no other machine has enough free GPU, and the button reads Drain and stop 1](../images/operate/cluster-drain-plan.png)

1. On the cluster's page, select the machine, then **Drain**. (Or **Drain** on the machine's own page, or
   **Enable drain** in the **Machines** list.)
2. Read the plan. For every copy on the machine it says either **Moves to** a named machine, or **Stops**, with
   the reason.
3. Select **Drain**. If copies would stop, the button says **Drain and stop** with their number: you are agreeing
   to that.

A copy that cannot move says why:

| Reason in the plan | What it means |
|---|---|
| The cluster has no other machine that can take it. | No other machine is up and in the cluster |
| No other machine holds this model's files yet. | The copy could not load anywhere else |
| It needs … GPU; the most another machine has free is … GPU. | Not enough free accelerators elsewhere |
| It needs about … of GPU memory; the most another machine has free is … | Not enough free GPU memory elsewhere |

**A copy that cannot move does not keep running elsewhere.** When you confirm, the drain lowers the model's copy
count by its copies on this machine, and the deployment's page shows the lower count. The model runs with fewer
copies until you stop the drain. A model with all its copies on this machine stops and reads **Stopped**. It keeps
its count for when it starts again.

Models with automatic scaling keep their count. So does a model with a fixed count that was last applied before the
cluster's agent reached 0.2.10. Their copies on this machine stop, and Ray may start them again on another machine
with a free GPU share. To change that for a model with a fixed count, the cluster's agent must first be 0.2.10 or
later. Then apply the model again: save a change that deploys it, or stop and start the cluster. Its copies restart
once.

??? info "When does a copy move?"
    A copy moves only when another machine of the cluster holds the model's files and has both the accelerator
    share and the GPU memory the copy needs free. Each moving copy keeps serving until its replacement on the other
    machine is up; nothing is stopped early.

While it runs, the cluster's page shows the drain with its state: **Starting the drain**, **Moving copies**,
**Drained**. A drained machine runs nothing and takes nothing new; do your work on it. Ray may let it leave by
itself once it runs nothing. The cluster then still shows it as drained, not as **Dropped out**, and takes it back
only when you stop the drain.

**Stop drain** (on the cluster's page, or **Stop Drain** on the machine's page) ends it: the machine leaves Ray and
joins again, and copies still on it restart. Ray has no other way to undo a drain. Once the machine is back in the
cluster, each model the drain lowered gets its count back, and a stopped model starts again. A count someone
changed in the meantime stays as they set it.

The head cannot be drained while the cluster runs: the cluster cannot run without it. Stop the cluster instead,
or drain the other machines. Draining needs a recent agent on the machine and on the head; the plan names the
machines to update.

If Ray Serve on the cluster started before it could follow drains, the plan refuses to drain a machine that runs
model copies. This happens, for example, on a cluster that an older agent started and that still runs. Stop and
start the cluster at a quiet time first; its models load again. After that, drains move copies. A machine with no
copies can be drained anyway.

**A copy has not moved after 30 minutes.** The drain says so ("… have not moved after 30 minutes: the replacement
did not start"). Read the deployment's errors, or stop the drain.

## Remove a machine from a cluster

1. On the cluster's page, select the machine, then **Remove from cluster**.
2. Read the plan: it is the drain plan, followed by the machine leaving.
3. Select **Remove** (or **Remove and stop** with the number of copies that would stop).

The machine is drained first, then it leaves Ray and the cluster (**Leaving the cluster**). It stays enrolled and
can join another cluster. **Cancel removal** stops it while it is still draining, and gives the models their counts
back as **Stop drain** does.

After a removal, each model the drain lowered keeps its lower count, and a stopped model stays stopped. To raise a
count, select **Scale** on the deployment's page, set **Copies** and select **Apply**. To start a stopped model,
select **Start** on its page.

On a stopped cluster nothing runs, so the machine only leaves the record. To take out the head, stop the cluster
first.

## Health checks and repairs

Every minute, Fadenstack looks at each running cluster and each serving model, and again whenever a machine
reconnects. It restarts nothing unless something is wrong, and it looks twice before it does. What it repairs by
itself, and what you see meanwhile, is in [Failures and logs](failures.md). In short:

| When | What happens |
|---|---|
| A machine dropped out of the cluster | It is taken out of Ray and joined again; copies on the other machines keep serving. |
| The head stopped | It is restarted with the whole cluster, and the models are applied again. |
| Three restarts failed | The cluster reads **Failed** and is tried again every 15 minutes. **Try again** on the cluster's page starts over at once. |

**Advanced → Health checks** lists the checks and what they found.

## Runtime

![The Runtime card: the runtime the cluster runs, whether it is certified, and Switch to with Switch](../images/operate/cluster-runtime-card.png)

The **Runtime** card shows the image the cluster's machines run, Ray and vLLM together, and whether a newer
certified one is available. A cluster keeps its runtime until you switch it, which restarts every model on it.
See [Move a cluster to another runtime](upgrading.md#move-a-cluster-to-another-runtime).

After an upgrade, the card can say that this release starts the runtime with new settings, such as where models
and caches are mounted. The cluster keeps serving as it is; select **Apply and restart** when you want the new
settings, which restarts the cluster and loads every model again.

## Encryption

![The Model traffic card, Encrypted: the gateway reaches the cluster's models over mutual TLS](../images/operate/cluster-model-traffic.png)

**Model traffic**: the gateway reaches the cluster's models over mutual TLS, through the head machine's proxy. A
cluster started before this protection existed shows "not encrypted"; **Encrypt model traffic** moves its models
behind TLS, and they load again.

If the proxy cannot be used, the card names the reason, and new models and changes to them wait. A superuser can
switch on **Allow an open listener**; the card warns and asks first. Models then answer on the network over plain
HTTP, without mutual TLS (see [HTTPS and trust](https.md#model-traffic-the-gateway-and-the-machines)). Anyone who
may change the cluster can switch it off. The clusters list marks a cluster whose models are reached over plain HTTP.

![The Traffic between machines card, Encrypted, with Switch off](../images/operate/cluster-traffic-encrypted.png)

**Traffic between machines**: a new cluster encrypts Ray's traffic between its machines with TLS from the start.
A cluster created before that shows "not encrypted"; **Encrypt** turns it on, and **Switch off** turns it off
again, which sends Ray's traffic across the network unencrypted. Either restarts the cluster and its models.
Every machine needs a recent agent (0.1.18 or later) and has to run Ray in the agent's runtime container. A
machine that runs Ray on the host instead cannot apply TLS, so the cluster refuses it with a message naming the
machine: run the agent's runtime container there, or switch TLS off for the cluster on purpose.

Both are explained in [HTTPS and trust](https.md#model-traffic-the-gateway-and-the-machines).

## Models on the head machine

On a cluster of two or more machines, you can switch off **Run models on the head machine**. The head then offers
Ray no accelerator, so the models run on the other machines. Use this when the head machine also hosts the
Fadenstack server. Switching it either way restarts the cluster and its models.

If the Fadenstack server runs on one of the cluster's machines, every machine in the cluster can run work on it. A
break-in on any of them then reaches the server.

## Memory for models beside the server

When the Fadenstack server and models run on one machine, they share its memory. `faden tune` keeps a share of it
for models. On a machine whose GPU uses the host's memory, a DGX Spark for example, the share starts at
70 %. Elsewhere it is
0: nothing is checked.

1. To change the share, run `faden tune --model-reserve-pct <share>` with a value from `0` to `0.9` (`0.7` is 70 %).
   Then run `faden up` to start the backend with it.
2. On the cluster's page, find the card **Memory for models beside the server**.
3. If the server's machine shows **Found automatically**, you are done. Otherwise, for example after an
   upgrade, tick that machine and select **Save**.

The console then refuses to save, raise or start a model there when the cluster's models together would pass the
share.

??? info "More about the share for models"
    - Only the server's machine is checked. Copies that Ray places freely among several machines are not counted.
    - A new model saved there without a memory share gets the room left, at most 80 %. With less than 10 % left, it
      is refused.
    - A single Mac has no card: see [Serve models on a Mac](../administer/serve-on-a-mac.md).

## Where the machines get models

By default the server downloads a model and each machine copies it from the server, so the machines need no
internet access. The **Where the machines get models** card can switch a cluster to **Machines download models
themselves**: each machine downloads from Hugging Face into its own store, with the server's Hugging Face token
for a gated model. This needs every machine to reach Hugging Face; the card checks them and names any that
cannot. The change applies to the next model placed on the cluster.

With **Machines download models themselves** on, the server copies nothing to the machines. It still keeps its own
copy of a model you host from the marketplace. For that, it needs room in its store and its own access to Hugging
Face. Once no deployment uses the model, you can delete the server's copy under **On this server**. That changes
nothing on the machines.

## Models running without a deployment

A deployment deleted while its cluster's head machine was away can leave its model running: it holds GPUs and
still answers at the gateway. The cluster's health check, every minute, notices such models, and the card
**Models running here without a deployment** then says how many it found. Select **Look for them** to list them,
then for each:

- **Take over** manages it again as an ordinary deployment: keep it, or delete it properly.
- **Remove** deletes it on the cluster and frees its accelerators. Requests to it at the gateway fail from then
  on. A model's copies can take a minute to stop; select **Look for them** again to confirm it is gone.

## When it does not work

| You see | What to do |
|---|---|
| The cluster fails to start with `Address already in use` | Something on a machine holds one of the cluster's ports. Free it (see [Network and ports](network.md#ports-a-gpu-machine-must-have-free)), then select **Try again**. |
| **"This will not change by retrying …"** | The cluster waits instead of retrying, because the cause comes out the same every time; the most common one is that the server holds a different build of the runtime image than the cluster needs. Run `faden runtime-images --check` on the server, fetch what is missing, then **Try again**. |
| Other start failures, shown in the machine's own words | They are retried with growing pauses. Fix the cause and select **Try again** to retry at once. |
| **"The machines did not confirm the cluster stopped."** | Check that they are online, then stop or delete again. |
