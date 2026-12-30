# System requirements

What the server and the GPU machines need before you install anything. The server is sized by the services it
runs and the people using them; a GPU machine is sized by the models it runs.

## The server

| | Minimum | Recommended |
|---|---|---|
| Operating system | Linux, x86_64 | |
| CPU cores | 4 | 8 |
| CPU instructions | | AVX2, for the PII check on the CPU ([below](#the-cpu-and-the-pii-check)) |
| Memory, core services | 8 GB | 12 GB |
| Memory, with the multilingual PII, MCP and skills modules | 12 GB | 16 GB |
| Disk, with the runtime images for both kinds of machine (the default) | 180 GB | 250 GB, plus the size of the models you intend to host |
| Disk, with the runtime images for x86_64 machines only | 70 GB | 120 GB, plus the size of the models you intend to host |
| GPU | none | none |

`faden doctor` fails a server with less than 7 GB of memory, which is what a server with 8 GB reports once the
kernel has its share, and one with less than 20 GB of free disk. Those are its floor for the services alone; the
disk figures above add the runtime images that `faden deploy` pulls (see [Disk](#disk)).

| The server also needs | |
|---|---|
| **Docker Engine 24 or later with Compose v2** | The user who runs `faden` must be able to use Docker (be in the `docker` group). |
| **Python 3.12 or later** | With `pipx` or `uv`, to install the `faden` command-line tool. |
| **For the single-file `faden` on Linux** | An x86-64 processor with AVX2 and glibc 2.38 or later. It starts on Ubuntu 24.04 and Debian 13; on Debian 12 and Ubuntu 22.04 it stops with `GLIBC_2.38 not found`. Virtual machines: see [below](#the-cpu-and-the-pii-check). Otherwise use `pipx` or `uv`. |
| **Ports 80 and 443 free** | On the server. Other ports can be chosen; see [Network and ports](network.md). |
| **Internet access while installing and upgrading** | To pull the service images and the runtime images. See [What needs the internet](#what-needs-the-internet). |

Add memory for anything else you run on the server. The server needs no GPU: the models run on the machines you
add. A server that has an NVIDIA GPU can also be added as a machine.

`faden doctor` checks a host before you install: memory, free disk, Docker, Compose, and whether the ports the
install publishes are free.

### What grows with what

| When you add | What grows on the server |
|---|---|
| People chatting at the same time | CPU of the gateway and the console API first, then database connections |
| The PII module | Additional memory for its selected model and more CPU per chat turn; allow at least 4 GB for the multilingual PII container, plus the other services |
| MCP tools, skills | A few hundred MB of memory |
| Models | Disk: every model is downloaded to the server and copied to the machines from there |
| GPU machines | The runtime images for each kind of machine on disk; nothing measurable in CPU or memory |
| Tracing | Disk for the trace store |

To size the services again after changing the hardware, run `faden tune` and then `faden up`. `faden module enable`
and `faden module disable` size them again too, and say so when the memory does not hold what is switched on;
`faden up` then applies it.

PII can use a compatible local NVIDIA GPU, or run on CPU without one. CPU handling is slower for concurrent
requests and long documents. `faden doctor` reports compatibility and CPU availability. See
[Local PII on CPU or GPU](installing.md#local-pii-on-cpu-or-gpu) for selection and fallback behavior.

### The CPU and the PII check

On a server without a GPU, the PII check runs on the CPU and needs its AVX2 instructions to be fast: without them
it runs about three times slower, and a long text runs out of its time sooner (see
[Local PII on CPU or GPU](installing.md#local-pii-on-cpu-or-gpu)). Most x86_64 processors of the last ten years
have AVX2; on the server, `grep -c avx2 /proc/cpuinfo` shows a number above 0 when they are there.

A virtual machine often hides them: a generic CPU type, such as QEMU's default (`qemu64`, shown as "QEMU Virtual
CPU") or Proxmox's `kvm64` and `x86-64-v2-AES`, has no AVX2. Give the server's virtual machine the host's CPU type
and restart it: on Proxmox the CPU type `host`, or `x86-64-v3` where virtual machines move between hosts with
different processors; on other hypervisors, the setting that passes the host's processor features through.

??? info "More about sizing the services"
    `faden deploy` and `faden upgrade` size the services for the host they run on: how many worker processes each
    service gets, and how many database connections Postgres accepts.

### Disk

| What | Size | Needed when |
|---|---|---|
| Service images | about 17 GB | always |
| Runtime images, x86_64 machines | about 44 GB (three images of about 14.5 GB) | you add x86_64 GPU machines |
| Runtime images, NVIDIA DGX Spark machines | about 104 GB (three images of 33 to 35 GB) | you add DGX Spark machines |
| Model store | the models you host | always |
| Database | grows with chat history | always |
| Trace store | grows with traces | tracing is on |

The server keeps the runtime images for each kind of machine, because the machines download them from the server,
not from the internet. A release pins three per kind of machine: the default and two older ones. By default,
`faden deploy` pulls them for both kinds, about 148 GB on top of the service images. With one kind of
machine only, install with `faden deploy --runtime-images x86_64` or `--runtime-images aarch64`. The runtime images
then take about 44 GB for x86_64 or about 104 GB for DGX Spark. `faden runtime-images --check` shows what the server
holds.

!!! warning "Ubuntu Server's default disk layout"
    On a large disk, Ubuntu Server's installer gives the root file system a logical volume of about 100 GB and
    leaves the rest of the disk unused. That fills up while the runtime images are pulled. Grow it before you
    install, for example with `sudo lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv`, or install with
    `--runtime-images` for the machines you have.

Backups land on the same disk by default; leave room for them, or send them elsewhere (see [Backups](backups.md)).

## GPU machines

| | |
|---|---|
| Operating system | Linux: x86_64, or aarch64 on NVIDIA DGX Spark only |
| GPU | NVIDIA only, with a working driver: `nvidia-smi` must print your card |
| Containers | Docker or Podman, running, and usable by the user the agent runs as, with access to the GPU (for Docker, the NVIDIA Container Toolkit) |
| Service manager | systemd: the agent runs as a system service, or as a user service when installed without `sudo` |
| Disk | about 15 GB for the runtime image on x86_64 or 35 GB on a DGX Spark, plus room for the models it runs. A runtime switch needs room for a second image while it runs |
| Network | Reach the server's HTTPS port. The server must reach the machine's model port. Machines in one cluster must reach each other. See [Network and ports](network.md) |

Two kinds of machine are supported, each with its own runtime image:

- **x86_64 machines with NVIDIA GPUs**, from the Turing generation to Blackwell. The cluster's **Runtime** card shows
  **Certified** for the two images with vLLM 0.31.0, and **Not certified** for the older one with vLLM 0.26.0.
- **NVIDIA DGX Spark** (GB10, aarch64).

For the x86_64 images, **Certified** means that the image passed Fadenstack's own runtime test, 12 checks, on one
TITAN RTX (a Turing GPU). It is not a certificate from anyone else.

Other machines are not supported.

??? info "What happens with other machines"
    One without an NVIDIA GPU, or with another processor architecture, joins but cannot be put in a cluster: the
    cluster wizard says that no certified runtime image runs on it. Another aarch64 machine with an NVIDIA GPU is
    offered the DGX Spark image, which is not made for it.

!!! note
    A model runs on one kind of GPU at a time. Mixed machines can share a cluster, but each copy of a model
    lands on machines of one kind. Machines that should run one model together need the same GPUs.

GPU memory decides which models fit. The model marketplace shows, for each model and cluster, whether it fits on
a share of one accelerator, on one, across several, or not at all (see [Models](../administer/models.md)).

## What needs the internet

| Who | Reaches | When |
|---|---|---|
| Server | Container registries: `ghcr.io`, Docker Hub, `nvcr.io` (NVIDIA's NGC) and the others the images come from | installing and upgrading, and when an administrator pulls an image: **Pull Image** when setting up a runtime, the **Images** page, or `faden runtime-images` |
| Server | `fadenstack.com`: the signed lists of releases and apps | once a day, and `faden` when it runs, at most once a day, to tell administrators about new releases; nothing about the installation is sent (see [How you hear about a new release](upgrading.md#how-you-hear-about-a-new-release)) |
| Server | Hugging Face | downloading models |
| Server | `recipes.vllm.ai`: vLLM's recommended settings for a model | when the model marketplace suggests a model's settings |
| Server | Remote model providers, remote MCP servers | if the administrator connects any |
| Server | Error reporting, tracing, or a document converter on another machine | if the administrator sets one up |
| Server | GitHub | to check its own copy of the agent builds, if it holds one |
| GPU machines | GitHub (the project's releases) | installing or updating the agent, unless the server holds the agent builds |
| GPU machines | Hugging Face | only on a cluster set to let its machines download models themselves |
| GPU machines | The container registry of a runtime's image | only for a runtime that fetches its image itself. In the console, that is one with the model source **Download from Hugging Face**. Through the API, also one with no image source set |
| GPU machines | `usage-stats.ray.io`: Ray's usage statistics | once an hour, only from a cluster that was started before release 0.7.3 (below) |

Apart from these rows, a machine gets the runtime image and the models from the server. A machine without internet
access works if the server holds the agent builds and nothing on the machine fetches from the internet. See
[Machines without internet access](machines.md#machines-without-internet-access).

Ray, the component that runs the models on the GPU machines, can send usage statistics to `usage-stats.ray.io`.
From release 0.7.3, Fadenstack switches them off when it starts a cluster.

A cluster that was started with an older release keeps sending them once an hour, also after the server's upgrade.
To end that, [stop the cluster and start it again](clusters.md#stop-start-and-delete). Its models do not answer until
it runs again. If you cannot stop it yet, block `usage-stats.ray.io` for the GPU machines.

Each of these reports holds versions, a session id, the number of machines, CPUs and GPUs, the memory size and the
hardware type. It also names the architecture of each running model and how it is deployed. Like any request, it
carries the machine's IP address. It holds no prompts, documents, answers, model names or user names.
