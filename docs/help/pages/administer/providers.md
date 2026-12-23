# Remote providers

A remote provider is a model that runs elsewhere: at a cloud provider such as OpenAI, Azure OpenAI,
Anthropic, Google, Mistral or OpenRouter, or on any server that speaks the OpenAI API. Once connected, it is
offered in the chat and at the API next to your own models, under the same rules.

![LLM → Providers: each entry with its target (Remote Endpoint or Cluster), model, price, status and endpoint, the search and Add Provider at the top, and the actions at the end of each remote provider's row](../images/administer/providers.png)

## Before you start

- An account at the provider and an API key from its console.
- A decision about what may leave the organisation: read
  [What leaves the organisation](#what-leaves-the-organisation) first.

## Connect a provider

1. Open **LLM → Providers** and select **Add Provider**.

    ![The New Provider dialog with Target set to Remote Endpoint: Provider, Endpoint URL, API Key, Model and Test Connection, and Pricing (Optional) as the next step](../images/administer/provider-add.png)

2. Enter a **Name** people will recognise, such as `OpenRouter`.
3. Under **Target**, choose **Remote Endpoint**.
4. Under **Provider**, pick the provider. The **Endpoint URL** depends on it:

    | Provider | **Endpoint URL** |
    |---|---|
    | OpenAI, Mistral, Groq, DeepSeek and OpenRouter | Filled in; change it only for a proxy. |
    | Hosted providers such as Anthropic or Google Gemini | Leave it empty. |
    | Any other OpenAI-compatible service | Choose **Other (OpenAI-compatible)** and enter its address, for example `https://api.example.com/v1`. |

5. Paste the **API Key**.
6. Select **Test Connection**. It sends a small request to check the address and the key, and lists the
   provider's models: "Connection successful — 214 model(s) available."
7. Under **Model**, pick the model to offer, or type its name as the provider spells it.
8. Select **Next**.
9. Under **Pricing (Optional)**, enter what a million input and output tokens cost, so that the console can
   estimate what usage costs (see [Usage and limits](usage.md)). Leave both empty to skip.
10. Select **Create**.

The model is available in the chat and through the API at once, under the model's name as you entered it.

One provider entry offers one model. To offer several models of the same provider, add one entry for each,
with the same key.

## The provider's key

- The key stays on the server. People using the chat or the API never see it, and the console does not show
  it again.
- To change it, select **Edit** in the provider's row and enter the new one under **API Key**. Left empty,
  the key stays as it is.
- Everyone who uses the model uses this key: the provider bills the organisation's account, not the person.

## Change or remove a provider

| In the provider's row | What it does |
|---|---|
| **Edit** | Changes the **Name**, the **Endpoint URL**, the **API Key**, the **Model** and the **Context length (tokens)**, and the switches **Offer the gateway's tools** and **Send the chat's pictures to this model**. |
| **Stop** | Stops sending requests to it without removing it; **Start** sends them again. |
| **Delete** | Removes a stopped provider. It cannot be undone. |

??? info "More about Offer the gateway's tools"
    That switch decides whether the model is offered the time, the tool search and the chat's MCP tools.
    Switch it off for a model or a router that does not call tools; with OpenRouter's free router, for
    example, requests are then shorter and the router can choose among all free models.

    **Send the chat's pictures to this model** works the same way for pictures attached in the chat. Switch
    it off for a model that cannot read pictures: the chat then leaves them out and says so under the reply,
    instead of the reply failing.

??? info "More about Context length"
    **Context length (tokens)** sets how much of a chat goes to the model: the chat fits the older messages into
    it. Left empty, it is what the model's server reports. Fill it in for a model at an outside provider, whose
    server says nothing.

    ![Edit Provider: Name, Endpoint URL, API Key, Model, the two switches and, last, Context length (tokens)](../images/administer/provider-edit.png)

![The price dialog of a provider's model: Input price and Output price in USD per 1M tokens, with Save](../images/administer/provider-set-price.png)

**Set price** (in the **Price $/1M** column) sets or changes the price later.

The **Providers** list also shows the models your clusters serve (**Target**: **Cluster**). Those are
managed on their deployment's page, not here (see [Deployments](deployments.md)).

## Runtimes on Local Docker or a machine {#runtimes-on-local-docker-or-a-machine}

Fadenstack can also run a model in a container, on **Local Docker** or on a joined machine.

A runtime on **Local Docker** opens the engine's port only on the server's loopback address (127.0.0.1). In a standard
install, the gateway, the backend and its worker run in containers of their own and cannot reach that address. From
0.7.5, Fadenstack also puts the runtime's container on a Docker network of its own, `faden-runtimes`. Runtimes made
before 0.7.5 join it when the backend starts. If a runtime still does not answer chats, save it once. Fadenstack then
makes its container again, on that network.

A runtime runs the engine (vLLM) with the model. With the runtime's option `trust-remote-code` on, the engine also
runs code that comes with the model. On `faden-runtimes`, a runtime can reach the gateway, the backend and its worker,
the only other services there. Over that network, the backend answers only the gateway's searches in knowledge bases,
and each needs a person's token. Runtimes there can also reach each other's engines. Where Docker's `icc` setting is
off, this is new in 0.7.5, since `icc` covers only Docker's default network. The network has no route out of the
server.

### Who may save a runtime's settings {#who-may-save-a-runtimes-settings}

From 0.7.4, only an administrator (superuser) may save these settings:

- an image outside the console's image list (**Custom image…**);
- a command of its own, on a machine;
- a model path outside the model store;
- any engine setting that does not tune the engine, unless the server checks its value, as for
  [deployments](deployments.md#engine-settings).

Flags in **Other flags, as text** count as vLLM reads them. A shortened flag or an unclear word counts as
administrator-only. Nobody may set `--config`, a non-cryptographic prefix-cache hash, or the load formats `ipc_cache`
and `modelexpress`.

After an administrator's save, others can change the rest, and start, restart or update the runtime, as their
permissions allow. Through the API, they get error 403 if they add or change an administrator-only setting.

After the upgrade to 0.7.4, a runtime saved earlier with such settings keeps running. It does not start, restart or
update (error 409) until an administrator saves it again. A runtime with a setting nobody may set starts or
restarts only once it is saved without that setting.

At the top of every console page, a banner for administrators names these runtimes. A runtime drops off the list once
it can start again.

## What leaves the organisation

A request answered by a remote provider is sent to that provider, over the internet unless the provider is
on your own network. It carries what the model needs to answer:

- the person's new message and the chat's earlier messages;
- the instructions that go with it: the chat project's instructions and the [skills](skills.md) in use;
- the text of files attached to the chat, and what tools returned, such as passages from the knowledge base
  or an MCP tool's answer;
- when **Offer the gateway's tools** is on, the names and descriptions of the tools offered;
- for an [agent](agents.md), the page or document the agent reads to answer.

The answer comes back the same way. What the provider keeps, and for how long, is set by its own terms.

**Personal data.** With the **Privacy (PII)** module on, the policy decides whether personal data is
replaced before a request leaves. The policy Fadenstack starts with protects requests to cloud providers:
names, e-mail addresses, phone numbers, card and account numbers and similar data are removed from them. The
filter reads English: names and places in German or other languages are often missed.
Check and adjust it under [Policies and personal data](policies.md).

**Choose with care which model an agent uses.** Everything an agent reads for a person goes to the agent's
model.

## Data residency

![Observability → Data Residency: the Hybrid badge, the number of local and external providers, the data volume, and one provider on your machines and one external, each with Where prompts go](../images/administer/data-residency.png)

**Observability → Data Residency** shows where prompts are processed, for every provider:

| Class | Meaning |
|---|---|
| **On your machines** | Served by Fadenstack on your GPU machines, or on this server. |
| **Your network** | An address in a private range, or in a network you declared internal. |
| **External** | A known cloud API, or a public address: data leaves your network. |
| **Unknown** | The address does not resolve from this server, or none is set. |

Each provider says why it was placed where it is, for example "Cloud API: openrouter" or "Enrolled machine:
gpu-01". The page also shows how much data went each way, estimated from the tokens, and a badge for the
whole setup: **Air-Gapped ✓**, **Hybrid** or **Cloud Only**. Until every unknown provider is placed, the
setup is not counted as air-gapped.

When Fadenstack cannot tell, or tells wrongly, set **Where prompts go** on the provider: **On your
machines**, **Your network** or **External**. **Detect automatically** goes back to detection.

![Settings → General: Hugging Face access, then Internal networks under LLM / Data residency, with Save](../images/operate/settings.png)

Networks of your own outside the private ranges, such as your data centre's public range, are declared under
**Settings → General**: **Internal networks**.

The [dashboard](dashboard.md) shows the same classes as **Kept in-house** and in **AI traffic**.

## When it does not work

| You see | What to do |
|---|---|
| **"Not OpenAI API compatible"** | The address or the key is wrong, or the service does not speak the OpenAI API at that address. Check the address ends where the provider's documentation says, usually `/v1`. |
| The model is not in the chat | Check that the provider is not stopped, and its name under **Model** in the provider's **Edit** dialog. |
| **"… is not answering"** on the dashboard | The provider did not answer its last checks, and requests are not sent to it until it answers again. Check the provider's status page and your server's internet access. |
| **"… is a link-local address"** or **"… a cloud metadata address"**, or a chat ends with **"The model's provider is at an address the gateway does not call"** | The address is, or its name resolves to, one in `169.254.0.0/16` or `fe80::/10`, a cloud's metadata service, or `0.0.0.0`. Fadenstack does not call those. The gateway checks again before it sends a request, because a name can point somewhere else after the provider was saved. Enter the model server's own address; addresses on your network and on this server are fine. |
