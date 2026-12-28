# Network and ports

Which connections an install makes, between which machines, on which ports, and which of them are encrypted. Use
it to set up firewalls and to decide which networks the machines share.

## At a glance

| From | To | Port | What crosses it | Encrypted |
|---|---|---|---|---|
| Browsers, API clients | Server | 443 (HTTPS), 80 (redirects to HTTPS) | The console, the API, the gateway (`/v1`) | Yes, once HTTPS is on |
| GPU machines | Server | 443, or 80 while HTTPS is off | The agent's connection: commands, status, downloads of the agent, runtime images and models, logs | Yes, once HTTPS is on |
| Server | Each cluster's head machine | The cluster's serving port (8010 by default) | Every prompt and answer, from the gateway to the models | Yes (mutual TLS). Not on a cluster that allows an open listener, or that was started before model TLS |
| Server | A machine running a vLLM you routed | That vLLM's port plus 20000 | Prompts and answers | Yes, always (mutual TLS) |
| Server | A GPU machine running a runtime | The runtime's host port | Prompts and answers | Yes (mutual TLS) |
| Server | A machine running a vLLM Fadenstack found | That vLLM's own port | A question for the models it serves, before it is routed and when the console lists it | No |
| Server | Cluster machines | Ray's metrics ports | Metrics: numbers only | No |
| Cluster machines | Each other, on the cluster's network | Ray's head port (6390 by default), and ports Ray picks itself | Cluster control, data, calls into model copies on other machines (prompts included) | Authenticated always; encrypted once the cluster's **Traffic between machines** is on |
| Cluster machines | Each other, on the cluster's network | GPU-to-GPU (RDMA) | A model's data while one copy spans machines | No: cannot be encrypted |
| Cluster machines | Each other, on the cluster's network | 8271, while a copy runs | The runtime image, passed on by a machine that has it | No: checked against its digest |
| Server | The internet | 443 | Image pulls, model downloads, remote providers and MCP servers you connect | Yes |

The machines open no port for the server to control them: their agents connect out to the server and keep that
connection open. To serve models, though, the server must reach the cluster's head machine on its serving port,
and the machines of one cluster must reach each other directly. A machine behind NAT cannot join a cluster with
machines on the other side of it.

How each of these is protected, and what to switch on: [HTTPS and trust](https.md).

## Where to place the server

Put the server in a private network, such as your company's. People who work elsewhere connect through a VPN.
Anyone who can reach the server can try passwords on its sign-in page. They could also use a security flaw before you
have installed the fix.

| Where the server can be reached from | Recommendation |
|---|---|
| Your private network, and from outside through a VPN | Recommended. Use a VPN that asks for a second factor |
| The internet, but only from addresses you allow | Possible, for example for a second office with a fixed address. See [below](#if-the-server-is-reachable-from-the-internet) |
| The whole internet | Not recommended |

A rented server in a data centre usually has a public address. Close its ports 80 and 443 in the provider's firewall,
and reach it through a VPN too.

Keep the GPU machines in a private network as well. The server connects to them
(see [The machines and the server](#the-machines-and-the-server)).

### What needs a way in from the internet

The server opens its connections to the internet itself (see [What reaches the internet](#what-reaches-the-internet)).
Only two features need a connection from outside:

| Feature | Without a way in |
|---|---|
| [The public check page](../administer/content-marking.md#the-public-check-page) | People outside your network cannot use it |
| [Provisioning](../administer/sign-in-provisioning.md) from a cloud service (Enterprise) | Use your identity provider's agent inside your network, if it has one |

### If the server is reachable from the internet

1. Allow port 443 only from the addresses that need it. Do this in your network's firewall or in the provider's. A rule
   in `ufw` on the server does not protect these ports, because
   [Docker's published ports bypass it](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw).
2. Keep HTTPS on, with a certificate that browsers accept without a warning
   (see [Your own certificate](https.md#your-own-certificate)).
3. Install security updates as soon as they are out. The console tells administrators about new releases
   (see [How you hear about a new release](upgrading.md#how-you-hear-about-a-new-release)).
4. Give each superuser a long password that is used nowhere else. Fadenstack's own sign-in has no second factor. With
   Enterprise, people can sign in through [your identity provider](../administer/sign-in.md) and its second factor.
   Superusers keep their password here.
5. [End the access](../administer/users.md#end-someones-access) of people who no longer need it, and revoke API tokens
   nobody uses.

!!! warning "A proxy with its own sign-in page"
    Such a proxy also stops programs that cannot use its sign-in page. These are API clients, the agents in Office, in
    Chrome and on the desktop, and the GPU machines. Let them connect through the private network or a VPN.

    Fadenstack then sees the proxy's address for everyone who comes through it. The limits for sign-in attempts count
    these people together, and the audit log shows the proxy's address. To change that, name the proxy
    (see [A proxy or tunnel in front of the server](#a-proxy-or-tunnel-in-front-of-the-server)).

### A proxy or tunnel in front of the server

A proxy, load balancer or tunnel in front of the server hands Fadenstack its own address for everyone who comes
through it. Fadenstack then cannot tell these people apart by their address:

- the limits for sign-in attempts count them together;
- the audit log shows the proxy's address;
- when someone signs in an app, the page cannot tell which network the app asked from, so it asks them to type the
  code the app shows.

If the proxy passes on the visitor's address in `X-Forwarded-For`, name it. Set its address, or its network, in
`~/fadenstack/.env` and apply it with `faden up nginx`:

```bash
FADEN_TRUSTED_PROXIES=192.0.2.10
```

Separate several entries with commas. Fadenstack takes a visitor's address only from a named proxy, and only from
`X-Forwarded-For`. It ignores the same header from any other address. Name only proxies you run, and only their own
addresses: a named proxy can pass on any address it likes. Any host in a named network can do the same. Fadenstack
leaves out an entry that names too many addresses: an IPv4 network larger than /8, or an IPv6 network larger than
/16. It also leaves out an entry that holds the gateway of its own container network. Docker hands on connections
from anywhere through that address. At start, `faden logs nginx` lists the named proxies, or says why an entry was
left out.

The sign-in page still cannot tell the network in these cases:

- a request carries proxy headers (`X-Forwarded-For`, `Forwarded`, `Via` or `X-Real-IP`) but did not come from a
  named proxy;
- a named proxy passes on no address, more than one, or a value that is not an address;
- the proxy runs on the server itself: it reaches Fadenstack through the container network's gateway, so it cannot be
  named;
- the request reached the server through Docker's own proxy, for example over IPv6 when the server's container
  network has IPv4 only.

A proxy that adds no header at all goes unnoticed.

## Users and the server

Only the server's front door faces the network: port 443 for HTTPS, and port 80, which only redirects to HTTPS
once it is on. The console, the API (`/api`), the OpenAI-compatible gateway (`/v1`) and Grafana (`/grafana/`) are
all served there.

To serve on other ports:

```bash
faden ports                            # show them, and the addresses the console is reached at
faden ports --http 8080 --https 8443   # change them; the proxy moves at once
```

They are `FADEN_HTTP_PORT` and `FADEN_HTTPS_PORT` in `~/fadenstack/.env`. Machines and API clients then need the
new port in the server's address.

Everything else on the server listens on its loopback address only and is not reachable from the network:

| Service | Port on the loopback address |
|---|---|
| Postgres | 5432 |
| Redis | 6379 |
| RabbitMQ | 5672, 15672 |
| ClickHouse | 8123, 9000 |
| MinIO | 9090, 9091 |
| Prometheus | 9099 |
| Loki | 3100 |
| Grafana | 3001 |
| Langfuse | 3002 |
| The gateway's own port | 8001 |
| A few more | `faden doctor` lists them |

These ports must still be free on the server itself; `faden doctor` lists every port the install uses and whether
something else holds it.

!!! warning
    Do not publish those ports on the network. Loki and Prometheus answer only with the token that `faden deploy`
    writes for each (`FADEN_LOKI_TOKEN`, `FADEN_PROMETHEUS_TOKEN` in `.env`). If you set one by hand, use at least 43
    letters, digits, `-` or `_`. Otherwise `faden up` stops and changes nothing. Grafana lets in only people signed in
    to the console who may read observability data, the logs and the audit log. The console reaches Loki and Grafana
    through the front door.

## The machines and the server

![Add a machine: the install line, and the server's addresses to pick from, each with the interface it belongs to](../images/operate/add-machine.png){ width="320" }

Each machine needs to reach the server's front door, at the address you pick in **Machines → Add a machine**.
The panel lists the server's addresses with the interface each belongs to; pick one on the network the machine
shares with the server. The server itself does not open connections to the agent.

The server does open connections to the machines for three things:

| For | The server connects to | What to allow |
|---|---|---|
| **The models** | The head machine of the cluster that serves the model, on the cluster's serving port. Or the machine that runs a runtime, on the runtime's host port. The gateway sends every request there | Allow the server to reach that port on every head machine and every machine that runs a runtime |
| **Metrics** | The cluster's machines: the server's Prometheus collects metrics from them | If a firewall blocks it, the cluster page shows no metrics; serving is not affected |
| **vLLM it found** | Each vLLM it found on a machine, on the vLLM's own port: before it routes one, and when the console lists those, the server asks each one which models it serves | See [Existing vLLM servers](existing-vllm.md) |

## Between the machines of a cluster

A cluster runs on one network that all its machines share: you confirm it when you create the cluster, and can
change it under **Advanced** on the cluster's page. On that network the machines must reach each other freely:

- Ray's head listens on the cluster's head port (6390 for a new cluster);
- Ray picks further ports itself for its node managers, its data transfer and its worker processes;
- a machine that needs the runtime image gets it from a machine of the cluster that has it, over this network;
- GPU-to-GPU traffic (RDMA, for example RoCE between NVIDIA DGX Spark machines) runs here too.

Do not filter ports between the machines on that network. Keep the network itself to the cluster's machines: a
direct cable, a switch of their own or a VLAN. GPU-to-GPU traffic cannot be encrypted, and Ray's own traffic is
only encrypted once the cluster's **Traffic between machines** switch is on.

Ray listens on all of a machine's addresses, not only on the cluster's network, and answers only callers that have
the cluster's token. Still, on every other network a machine is on (the office network, a VPN such as Tailscale),
block Ray's ports with the machine's own firewall: let only the server through there, to the ports the table above
lists for it (the serving port, a routed vLLM's port, Ray's metrics ports), and ssh for whoever manages the machine.

The engine (vLLM) also opens ports for its traffic between the machines. So on a machine's other networks, block every
port except those the paragraph above lets through, not only Ray's.

A machine added to a running cluster is checked first: it must reach the head on the cluster's network (see
[Clusters](clusters.md#add-machines-to-a-running-cluster)).

## Ports a GPU machine must have free

| Port | On | For |
|---|---|---|
| The cluster's head port (6390 by default) | the head machine | Ray's head |
| The cluster's serving port (8010 by default) | the head machine | the models, behind the proxy that only lets the gateway in; with an open listener, the models themselves over plain HTTP |
| The serving port plus 20000 (28010 by default) | the head machine, loopback only, while the proxy is in front | the models themselves |
| 8271 | each machine of the cluster, while it passes the runtime image on | the runtime image for the other machines |

Ray's dashboard listens on the head machine's loopback address only (8265). If something on a machine already
holds one of these ports, the cluster cannot start and the cluster page shows Ray's error, ending in
`Address already in use`. Free the port, then select **Try again**. A model published on a port another program
holds is refused before it starts: "Port … is already in use on this machine by another program".

## What reaches the internet

See [System requirements](requirements.md#what-needs-the-internet). In short: the server pulls images and
downloads models; the machines need nothing from the internet if the server holds the agent builds.
