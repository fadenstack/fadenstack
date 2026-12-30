# Models

The **Model marketplace** is where you choose the models your organisation runs on its own machines. It shows
models from Hugging Face, says whether each one fits your cluster, keeps the models this server has
downloaded, and hosts a model on a cluster in one dialog. Models that run at a cloud provider are connected
under [Remote providers](providers.md) instead.

![The Model marketplace on Recommended: Fit for cluster with a cluster of two GPUs, the Hugging Face chip, Only show models that fit, and model cards with their badges and Host](../images/administer/marketplace.png)

## Before you start

- At least one cluster, for the fit check and for hosting (see [Clusters](../operate/clusters.md)). Without
  one you can still browse.
- For gated models, a Hugging Face token (see [Gated models](#gated-models-and-the-hugging-face-token)).

## Find a model

Open **AI Infrastructure → Model marketplace**. It has three tabs:

| Tab | Shows |
|---|---|
| **Recommended** | Models known to work well, grouped by what they are for: **To try things out**, **General chat**, **Coding**, **Reasoning**, **Vision** and **Embeddings**. |
| **Search Hugging Face** | Any model on the Hugging Face Hub. |
| **On this server** | The models this server already keeps, and their downloads (see [On this server](#on-this-server)). |

Each card says what the model is for (**Tools**, **Reasoning**, **Vision**, **Code**, **Embeddings**) and how
it fits. Select a card for the details: parameters, context length, precision, licence, its files, and how it
fits each of your clusters. **Open on Hugging Face** shows the full model card.

??? info "More about searching and the cards"
    - A model marked **Tested here** has been served on the hardware its tooltip names.
    - On **Search Hugging Face**, filter by task (**Chat**, **Embeddings**, **Vision**) and **Author** (an
      organisation or user, such as `Qwen`), and sort by **Trending**, **Most downloaded**, **Most liked** or
      **Newest**. In the search box, `*` matches any text and `?` one character: `qwen3.8*fp8` finds every FP8
      build of Qwen3.8.
    - Models the engine cannot serve are hidden, with a button to show them and the reason: GGUF files (for
      llama.cpp and Ollama), MLX weights (Apple silicon only), repositories with no weights, and models that
      are neither chat, vision nor embedding models.

## Which models fit

Pick a cluster under **Fit for cluster**. Each card then says how the model fits it:

| Badge | Meaning |
|---|---|
| **Shares a GPU** | Small enough that several copies, or other models, share one accelerator. Each copy takes only its share of the memory. |
| **Fits on N GPUs** | One copy needs N accelerators, split between them. |
| **Fits, but not right now** | It fits the cluster, but other models are using the memory it needs. |
| **Too large** | Even every accelerator in the cluster together cannot hold it. |
| **Size unknown** | Hugging Face does not say how large it is. |

**Only show models that fit** hides the rest.

??? info "How fit is estimated"
    Fit is an estimate from the model's size, the memory its conversations need and each accelerator's
    memory. The hosting dialog shows the figures before anything starts.

Before anything is downloaded, the hosting dialog also checks that the cluster's runtime can load the model:

| The dialog says | Meaning |
|---|---|
| **Cannot run here** | The runtime does not know this kind of model. The cluster cannot be chosen, and nothing is downloaded. The model needs a newer runtime on the cluster (see [Move a cluster to another runtime](../operate/upgrading.md#move-a-cluster-to-another-runtime)). |
| **May not run** | The runtime can read the model but has no implementation of its architecture. It may still work through a generic fallback, which not every model supports. |

## Host a model

![The first step of the hosting dialog, Where: the cluster with its fit and how many copies it has room for, the Size of each copy, and Copies](../images/administer/host-where.png)

Select **Host** on the card. The dialog has three steps:

| Step | What you set |
|---|---|
| **Where** | The cluster, the size of each copy and how many copies. |
| **Engine settings** | How the engine (vLLM) runs the model, starting from suggested settings (see [Recipes and suggested settings](#recipes-and-suggested-settings)). |
| **Review** | The deployment's name and the name people pick in the chat. |

[Deployments](deployments.md) describes each step and the deployment's page.

The server downloads the model, copies it to the cluster's machines and starts it. Nothing waits in the
dialog: the deployment page shows each step.

## Image generation is off

!!! note "Image generation is off in this version"
    Image generation is turned off in this version. From 2 December 2026 the EU AI Act (Article 5) requires
    safeguards against generating harmful images, and this version does not have them yet. Image generation will
    return in a later version, with those safeguards.

While it is off:

- The **Pictures** group on **Recommended**, and **Pictures** in the search, show this note, and no picture
  model can be hosted.
- A picture model this server already hosts is left as it is: it keeps its accelerators, but no request
  reaches it. Its deployment page shows the note; stop or delete it there to free its accelerators (see
  [Stop, start and delete](deployments.md#stop-start-and-delete)).
- Apps and agents that ask for a picture get this note as an error (403, `images_disabled`), and agents offer
  no picture tools.
- A chat model that answers with a picture is refused in its place: the person sees the note instead of the
  reply.

No setting turns image generation on again.

## What a request may carry

The server limits the pictures and files in one request. The limits for pictures bound the memory that one request can
take on the machine a model runs on. All limits apply to the chat, to agents and to applications that use the API:

- at most 20 pictures;
- at most 178,956,970 pixels (width times height) for all pictures together, which is about 179 megapixels, or 14
  photos of 12 megapixels;
- PNG, JPEG, WebP and GIF pictures only;
- at most 20 different addresses (URLs) of pictures and files, which the server fetches;
- at most 20 MB for everything fetched from these addresses. A file counts each time the request names it;
- no sound, no video, and no embeddings in place of content.

A request to `/v1/embeddings` takes text only, or the token numbers of a text.

In the chat, attached pictures over a limit stay behind, and the reply names them. The chat's newest pictures go
first. When an app or an agent sends more than a limit allows, its request is refused with an error (400) before a
model is asked.

Whoever runs the server can change the numbers. Set them in `.env`, then run `faden up`:

```bash
FADEN_GATEWAY_MEDIA_MAX_PICTURES=20
FADEN_GATEWAY_MEDIA_MAX_PICTURE_PIXELS=178956970
FADEN_GATEWAY_MEDIA_URL_MAX_COUNT=20
FADEN_GATEWAY_MEDIA_URL_MAX_BYTES=20971520
```

A higher limit for pictures lets one request use more memory on a model's machine. If you allow more than 20 pictures,
a request may name as many addresses too.

With `FADEN_GATEWAY_MEDIA_URL_CHECK=false`, model servers fetch pictures from their URLs themselves. Such a picture
counts towards the 20, but its pixels are not counted and its format is not checked. The two limits for addresses do
not apply then.

The server also holds a request's output schemas to a size budget. Before it answers, a model builds a grammar
from the schema of a `response_format`, or of a tool that a request forces with `tool_choice`. A very large schema
makes that step slow. A request whose schemas go over the budget is refused with an error (400) before a model is
asked. The error names the field. Raise the budget with `FADEN_GATEWAY_SCHEMA_MAX_COST` (default `1000000`).

The budget applies to models on your own machines. Its error is `schema_too_large`. A request can reach it when it
forces many tools at once with `tool_choice` set to `required`: in our tests from about 35 tools with nested
parameters, or from about 100 tools with one parameter each.

For models on your own machines, `logit_bias` may name at most 1,024 tokens. The server also limits what the fields
of a chat request may hold outside the text of the chat. If a field goes over a limit, the server answers with error
400 (`field_not_accepted`), names the field and says what to shorten. The requests of our apps and SDKs stay below
these limits in our tests.

## Who shares a model's cache {#who-shares-a-models-cache}

A model on your own machines keeps the start of recent requests in a cache. A later request that starts the same way
is answered sooner. The server keeps a separate cache for each person: a request reuses only what the same person sent
before.

This applies to chat, embedding and reranking models that run on vLLM, on a cluster of your machines or in Local
Docker. On a Mac the cache is off. Other engines (Ollama, llama.cpp, TGI) and remote providers get no separate cache
from the server.

Older vLLM versions cannot keep the caches apart. For chat models, that holds for versions before 0.9. It also holds
for 0.9 and 0.10 when they run their older engine, as they do on a GPU below compute capability 8.0. Embedding and
reranking models need vLLM 0.16 or newer. If an older engine has its cache switched on, everyone shares it. With
**Legacy GPU support** ticked, for GPUs below compute capability 8.0, Local Docker runs vLLM 0.6.6. Its cache stays off
unless you add `--enable-prefix-caching` to its engine settings.

The knowledge base (RAG Lite) sends its own requests straight to the models, for searches and when it reads in
documents. These requests share one cache. Each person's own cache stays apart from it.

To let the people of one usage group share a cache, set this in `.env`, then run `faden up`:

```bash
FADEN_GATEWAY_PROMPT_CACHE_SCOPE=team
```

A team then shares a long start, such as an agent's instructions, and gets its answers sooner. Its people could tell
from the answer time whether a colleague sent the same start before. A person without a usage group keeps a cache of
their own. So does a person whose usage group the server cannot read at that moment. The default is `person`.

## Gated models and the Hugging Face token

Public models need no token. Gated models (Llama, Gemma and some Mistral models among them) need a token from
a Hugging Face account that has accepted the model's licence. A token also raises download limits.

![Hugging Face access: signed in as alex-example with a stored token, a field to replace it, Check and save, and Remove token](../images/administer/marketplace-hf-token.png)

1. Select the **Hugging Face** chip at the top of the marketplace (or open **Settings → General**).
2. Create a read token on Hugging Face.
3. Paste it under **Access token**.
4. Select **Check and save**.

The chip then shows the account, for example **Hugging Face: alex-example**. **Remove token** takes it away;
gated models can then no longer be downloaded.

??? info "More about the token"
    - The server checks the token with Hugging Face before saving it, and refuses one Hugging Face rejects. If
      Hugging Face cannot be reached, the token is saved and marked as unchecked.
    - The token is stored encrypted on the server and never shown again, not even to administrators. If it
      can also write to Hugging Face, the dialog suggests replacing it with a read-only one.
    - Only the server uses it, to search and to download. Cluster machines get their models from the server
      and never see the token, unless their cluster lets them download models themselves (below).

## Where the machines get models

![A cluster's page scrolled down to its cards, among them Where the machines get models, with Machines download models themselves switched on and each machine marked as reaching Hugging Face](../images/operate/cluster-advanced.png)

| | How | Internet access on the machines |
|---|---|---|
| **By default** | The server downloads a model once, and each machine of the cluster copies it from the server. Over a slow link between server and machines, a large model then takes that long twice. | Not needed. |
| **Machines download models themselves** (a switch on the cluster's page) | Each machine downloads models from Hugging Face itself, with the server's token for a gated model. It applies to the next model placed on the cluster. The server copies nothing to the machines, but keeps its own copy of a model you host from the marketplace. | Every machine must reach Hugging Face. |

See [Clusters](../operate/clusters.md#where-the-machines-get-models).

## Recipes and suggested settings

When the vLLM project publishes a recipe for a model, its recommended settings are part of the suggestions
in the **Engine settings** step, and the model's details say so (**Open the recipe**). For other models, the
settings are suggested for the model's family. Each suggestion says why it was made.

??? info "More about recipes"
    Settings from the recipe that cannot be used here are listed; optional features from the recipe appear
    as choices. A server without internet access has no recipes and suggests settings by model family.

The engine settings themselves are described under [Deployments](deployments.md#engine-settings).

## On this server

The **On this server** tab lists the models this server keeps.

![On this server: how many models the server keeps and their size, Look for models already on this server and Add from a path, and two models marked Ready with Used by, Details, Delete and Host](../images/administer/marketplace-on-server-top.png)

| On the tab | What it does |
|---|---|
| **Downloads** | Run on the server, not in the page: leave the page or close the browser and they carry on. Each shows its progress and can be cancelled (**Cancel**) or tried again (**Try again**). While anything downloads, a chip in the header says so on every tab. |
| **Download to this server** (in a model's details) | Downloads it without hosting it, so it is ready when someone deploys it. |
| **Add from a path** | Registers a folder on the Fadenstack server that already holds a model's files (its `config.json` and weights). Fadenstack never deletes those files. |
| **Look for models already on this server** | Picks up models copied into the server's model store by other means. |
| **Used by** | Lists the deployments that use each model. |
| **Delete** | Removes a model from the list. A model a deployment still uses cannot be deleted: the dialog names the deployments to remove first. **Also delete its files from this server** frees the disk space; a model added from a path keeps its files. |

## Without internet access

A server that cannot reach Hugging Face still shows the recommended list and the models it keeps, with sizes
estimated. Search is not available. You can host models already on the server, including models added from
a path.

## When it does not work

| You see | What to do |
|---|---|
| **"Hugging Face: token rejected"** | Hugging Face no longer accepts the stored token: it may have expired or been revoked. Save a new one. |
| A gated model does not download | The token is missing, or its account has not accepted the model's licence on Hugging Face. Accept it there, then try the download again under **On this server**. |
| **"This server still uses the default settings master key"** | The server will not store a token until it has a key of its own. Whoever runs the server sets one (see [Installing](../operate/installing.md)). |
| **Model downloads failed** | The [dashboard](dashboard.md) lists failed downloads of the last day. Open **On this server**, read the reason, and select **Try again**. A deployment waiting for the model picks it up once the download finishes. |
