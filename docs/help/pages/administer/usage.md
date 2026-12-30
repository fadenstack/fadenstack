# Usage and limits

Fadenstack counts every request that goes through its gateway: how many tokens it took, which model answered,
and what it would cost at the prices you set. This page shows what is counted, where each person and the
administrators see it, and how to limit what the whole instance uses. What the figures mean for people's data,
and who may see whose, is on [Usage and privacy](usage-privacy.md).

## Where to see it

| Where | Who | What it shows |
|---|---|---|
| **My usage**, in the menu behind the account button | Everyone, for themselves | Their own tokens and estimated cost, the limits that apply, and a download of their data (see [Your own usage](#your-own-usage)). |
| **Observability → Usage** | Administrators, auditors and usage auditors | Totals and a series over time, by team, agent, model or provider, only for groups of at least five people (see [The Usage page](#the-usage-page)). |
| [Dashboard](dashboard.md) | Administrators | Today at a glance: **Requests today**, **Active users today**, **Kept in-house**, **Spend this month**, **Error rate (1 h)**; **AI traffic** (where requests were served) and **Usage** (requests per day, by where they were served). |
| **Observability → Budgets** <span class="fs-enterprise" title="Needs Fadenstack Enterprise">Enterprise</span> | Administrators, with Fadenstack Enterprise | What each budget has used this period, its alerts, and the chargeback per team or cost centre (see [Budgets](budgets.md)). |
| **Observability → Cost Dashboard** | Administrators | Spend, requests, tokens, speed and errors of the whole instance, and the prices (see [The cost and usage pages](#the-cost-and-usage-pages)). |
| **Observability → LLM Calls** | Administrators | Each request and call: why one failed, what an agent did for one question, where calls went (see [LLM calls](llm-calls.md)). |
| An agent's **Activity** tab | Three groups: people with `agents:read`, those who manage the agent (a personal agent's owner too), and members whose role lets them see its details | Requests, errors, tokens, users and conversations of that agent by day, counts only, on the days **Usage** shows the agent. Everyone's events as counts per kind and day (see [Agents and add-ins](agents.md)). |
| A deployment's page | Administrators | Requests, speed and failures of that model over the last minutes (see [Deployments](deployments.md)). |
| **Observability → Data Residency** | Administrators | How much data went to your machines, your network and outside (see [Data residency](providers.md#data-residency)). |

## What is counted

Everything that goes through the gateway is counted: the chat, the agents, and applications using API tokens.
For each request, the request log keeps:

- the person, their **Usage group** (their team), and the chat project or the agent it came from;
- the model, and where it ran: on your machines, in your network or at an external provider;
- the tokens, and the time to the first token and the whole time;
- the outcome: success, the error, or the limit that refused it;
- the estimated cost, when the model has a price.

The text of the request and its answer is not part of it. Every few minutes, Fadenstack adds the request log up
into hourly and daily figures; the usage pages read those. The full list of what is stored, and for how long, is
on [Usage and privacy](usage-privacy.md#the-data-fields).

Each figure on the usage pages counts:

| Figure | What it counts |
|---|---|
| **Requests** | Every request that reached the gateway, failed and refused ones included. Below it, how many of them: |
| … failed | Ended in an error (HTTP status 400 or higher). Refusals by a limit are not counted here. A request whose client left before its answer was done counts here too, with status 499. |
| … refused by a limit | Refused before they ran (see [Limits for the whole instance](#limits-for-the-whole-instance)). They used no tokens. |
| **Input tokens** | What was sent to the model, cached tokens included. Below it, how many *of them cached*: the part the model or its provider took from a cache. |
| **Output tokens** | What the model wrote, its reasoning included. Below it, how many *of them reasoning*: the part a reasoning model spent thinking before it answered. |
| **Estimated cost** | The tokens at the model's price (see [Where the numbers come from](#where-the-numbers-come-from)), per currency. |
| **People** | How many different people the figure covers on one day. Over a period on **Usage**, outside **Show anyway**, the most people on one day: a lower bound, not the number of different people. |

??? info "Days, months and the time zone"
    Days and months begin at midnight in the usage time zone: **Settings → Usage and privacy**, **Time zone**
    (`usage.time_zone`). Unless you change it, it is the server's time zone, or UTC when that is not known. The
    daily limit starts again at the same midnight.

## Your own usage

![My usage: totals, tokens over the last seven days, the limits, and the use by model, agent and project](../images/administer/usage-mine.png)

Everyone who signs in sees their own usage under **My usage**, in the menu behind their account button:

- their tokens and estimated cost by day or month, by model, by agent and by chat project;
- the limits that apply to the instance. For the daily token limit it also shows how much is used today, but
  only when at least five other people used the instance today (the
  [minimum group size](#the-minimum-group-size)): with fewer, the figure would show what they used. The
  per-minute limits show the limit only, never how much is used;
- <span class="fs-enterprise" title="Needs Fadenstack Enterprise">Enterprise</span> with Fadenstack Enterprise, the budgets that apply to them (see [Budgets](budgets.md#your-own-budgets));
- whether person-level reporting is on, how finely and for how long their figures are kept, and how often a
  usage auditor looked at them, with a link to your privacy notice when you have set one (see
  [Usage and privacy](usage-privacy.md#the-settings));
- under **Your data**, **Download as JSON** and **Download as CSV**.

The download holds their daily figures, their request records still in the request log (time, model, agent,
tokens, cost and outcome; never what was written, never the device), and the date and the stated reason of
each time a usage auditor looked at their figures, without the name of who looked. It answers what a person
may ask under Art. 15 GDPR about their usage (see [Usage and privacy](usage-privacy.md#your-own-view-and-the-download)).

## The Usage page

![The Usage page: totals, tokens over the last seven days, and the use of Example Corp and its teams Engineering, Sales and Support](../images/administer/usage.png)

The **Usage** page shows how much the instance uses, and where, without showing anyone's own figures.
Administrators can open it, and so can people with the role `auditor` or `usage_auditor`, who need no
administrator rights for it (see [Administrators and auditors](users.md#administrators-and-auditors)).

1. Open **Observability → Usage**.
2. Pick the **Period** (**7 days** to **12 months**), and **Figures per** **Hour**, **Day** or **Month**.
3. Under **Group by**, choose **Usage group** (the team), **Agent**, **Model** or **Provider**.

The page shows the **Totals**, **Tokens over time**, and one row per team, agent, model or provider, with the
figures of [What is counted](#what-is-counted). It never shows a person, a name or a ranking of people. Who may
look at one person's figures, and how, is on
[Usage and privacy](usage-privacy.md#looking-at-one-persons-figures).

### Teams on the Usage page

With **Group by** **Usage group**, the teams appear as a tree, as set on **Access Control → Groups** (see
[Teams in a tree](users.md#teams-in-a-tree)). Open a team to see its sub-teams.

- **A team's figures include its sub-teams'.** A person's usage counts toward their usage group and every team
  above it.
- **A team is shown on a day when at least five people were active in it and its sub-teams together that day.**
  Over a period, its row adds up the days it was shown on.
- **Smaller sub-teams share one row** with the people directly in their team: **Smaller teams and others**. Like
  every row, it covers at least five people.
- **At the top, teams of fewer than five people share such a row too.**
- **People without a usage group** are counted under **Unassigned**.
- **As recorded** or **Today's structure** decides which tree the figures follow. **As recorded**, the default,
  counts usage toward the teams as they stood when it happened, so a reorganisation does not rewrite the past.
  **Today's structure** counts all of it toward today's tree, for example to compare last year with the new
  departments.

### The minimum group size

Every figure on the page covers at least five different people: the **minimum group size**, which you can raise
under **Settings → Usage and privacy** but not set below five. A change applies at once, the same way to every
period. The page also counts finished days only (see [Which days count](#which-days-count)). So its totals are a
lower bound and can be below the bill, and the page says how many days it left out.

- On each day, an agent, model or provider used by fewer people gets no row of its own. It is counted in the
  row **Fewer than 5 people**, which holds all of them.
- That row covers at least five people as well. Where the small groups together are fewer, the smallest groups
  shown are moved into it until it does, so no group's figures follow from the total minus the other rows.
- A day on which fewer people used the instance shows no figures and counts in no total, month or row.
- A month shows the sum of its days shown. It shows no figures only when none of its days is shown.
- Hours show only on days shown, and only hours of at least five people. Where hours are left out, the smallest
  hours shown that day are hidden too, until the hidden ones cover five people.
- Hours show only where they add up to their day. In time zones with a half-hour offset, that leaves out the hours of
  most days.
- **People** over a period is the most people on one day, a lower bound, not the number of different people.
- **Totals** and **Tokens over time** show figures only when at least five people used the instance on the
  period's finished days.
- On such a small instance, a usage auditor may show them anyway while person-level reporting is on: **Show
  anyway**, with a reason that is recorded, by day or month but never by hour.
- **Show anyway** shows the live daily figures, unfinished days included, and counts different people. Its reason
  covers that one view: changing the **Period**, **Figures per** or **Group by** hides the figures again.

A team of three, or an agent one person uses, is therefore never shown on its own: its figures would be one
person's under another name.

!!! note "Small instances"
    When fewer than five people used the instance on the period's finished days, the page says so (**A small
    instance**) and the totals show no figures: they would be close to one person's own. A usage auditor who shows
    them anyway while person-level reporting is on handles them as person-level data (see
    [Usage and privacy](usage-privacy.md)).

### Which days count

The **Usage** page counts finished days only. A day is finished about two days after it ends, so today and
yesterday are not on the page yet. **Show anyway** is the exception: it shows the live daily figures, unfinished days
included. A finished day keeps its figures, also when a late record comes in. Rows, months and hours are worked out per
day, then added up.

The page says how many days of the period it left out, for each reason:

- fewer than five people;
- not finished yet;
- around a change of the time zone;
- older than the daily figures are kept.

If you change the time zone under **Settings → Usage and privacy**, the days already finished are counted in the old
zone first. The days after them, up to today, count nowhere: they could be cut in either zone. A change in the system
settings or the setup wizard is found within about 10 minutes. Then no day that was not finished yet counts.

## The cost and usage pages

![Cost Observability on the Overview tab: Estimated Spend, Total Requests, Total Tokens, Avg Latency and Error Rate, with Cost Over Time, Request Throughput, Latency Percentiles and Spend by Model below](../images/administer/observability.png)

Open **Observability → Cost Dashboard** (the page is titled **Cost Observability**) and pick a time range.

![Cost Observability, opened from Observability → Cost Dashboard: the tabs Overview, Requests and Pricing, and the time ranges 7d to 90d with refresh and download at the top right](../images/administer/cost-dashboard-top.png)

| Tab | What it shows |
|---|---|
| **Overview** | **Estimated Spend**, **Total Requests**, **Total Tokens**, **Avg Latency** and **Error Rate**, with **Cost Over Time**, **Request Throughput**, **Latency Percentiles** and **Spend by Model**. |
| **Requests** | Every request, newest first. Filter by **Model**, and open one for its details: tokens, cost, timing, the tools and skills it used, and the steps it went through. The **Pipeline** tab lists the request's steps in the order they ran. Where the gateway recorded how long a step took, a bar shows it. The gateway records each step as it runs. These include the usage limit, the input check, the PII check, each model and tool call, and the answer check. For each step it keeps the time, the result and counts, such as how many tools were available. Some steps also keep names: the model asked for, the skills used and the last eight characters of the provider's ID. Tool calls keep the tool's name and its MCP server. Fadenstack already stores these names with the request and its tool calls. The gateway does not keep the prompt, the answer, a tool's arguments or what a tool returned. Requests from before this release show the steps their stored details prove, mostly without times. A request with more than 200 steps shows how many it left out. **Show skipped steps** adds the steps that did not run, such as skills when none was used. The console remembers this choice for you. |
| **Pricing** | The prices the estimates use (see [Set prices](#set-prices)). |

**Export CSV** downloads the requests of the range (up to 5,000 rows) for a spreadsheet.

The requests never show who sent them: not in the list, the details or the export, and not on **LLM Calls**
either. One person's usage is shown only in the person-level view on **Usage** (see
[Usage and privacy](usage-privacy.md#looking-at-one-persons-figures)).

### Watch a request while it runs

While a reply streams in the chat, you can watch its steps. This needs the permission `chat.debug:read`, which the
built-in `admin` role has. The button under the streaming reply opens **Request Debug** with the request's steps. Each
step shows when the gateway records it, and the bar of a running step grows. When the request ends, the panel shows
what the gateway stored.

You see your own requests this way, and anyone's with `observability:read`. The console checks your sign-in and the
permission again every minute. The view stops within about a minute when your sign-in ends or you lose the permission.
It also stops when the check fails for another reason, or cannot reach the database twice in a row. While the database
is down, someone who lost access can keep watching for up to about two minutes. A stopped view does not reconnect by
itself. You can open it again with the button under the reply, as long as the reply still streams. The view pauses while
its browser tab is hidden.

Each person can have up to 3 live views open at once, and each process of the console's API up to 50. Beyond that, the
panel says that too many live views are open. Close one, then try again.

The gateway sends a request's steps only while someone watches them. They pass through Redis with the tenant and user
IDs, which the console checks and does not show. Redis does not keep them. Without Redis, the panel says the live view
is not available.

## Limits for the whole instance

Three limits keep the instance from being used up, by a runaway script or an agent going in circles. Each counts
everyone's requests together, through the chat, the agents and the API, and keeps nothing about any person.

| Limit | What it caps | Starts again |
|---|---|---|
| **Requests per minute** | The requests of everyone together | Every minute |
| **Tokens per minute** | Input and output tokens of everyone together | Every minute |
| **Tokens per day** | Input and output tokens of everyone together | At midnight in the usage time zone |

1. Open **Settings** and select the **Usage and privacy** tab.
2. Under **Limits of the instance**, enter a number for each limit you want. Leave a field empty for no limit.
3. Select **Save**.

The change is recorded in the audit log with your name (`usage.limits.update`). **My usage** shows everyone the
limits, and how much of the daily token limit is used today where that points to nobody (see
[Your own usage](#your-own-usage)).

??? info "How a limit counts a request"
    - A request counts when it starts: its prompt and the most it may write (its `max_tokens`, or a default when
      it sets none). When the answer is done, its real tokens replace that.
    - A request a limit refuses does not count towards it.
    - An answer that is already being written is never cut off: its tokens count once it is done, so the
      instance can end up a little over a limit.

Budgets per team, per agent, per person or for the whole organisation, per day, week or month, come with
Fadenstack Enterprise: see [Budgets](budgets.md).

### What people see when a limit refuses

In the chat and in the agents, people get a message that names the limit, for example "this instance's daily
token limit", and asks them to turn to an administrator. It says nothing about anyone's usage, and nobody else is
told.

Applications get the answer OpenAI's API gives, so their client libraries handle it as they would there: HTTP
status `429` with an OpenAI error body (`error.message`, `error.type`, `error.code`).

| Limit | `error.type` | `error.code` | `Retry-After` |
|---|---|---|---|
| Requests per minute | `rate_limit_error` | `rate_limit_rpm` | Seconds to the end of the minute |
| Tokens per minute | `rate_limit_error` | `rate_limit_tpm` | Seconds to the end of the minute |
| Tokens per day | `insufficient_quota` | `quota_tokens_per_day` | Seconds to the next day, with `x-should-retry: false` |

OpenAI's client libraries wait and try again after a per-minute refusal by themselves; after a per-day refusal
(`x-should-retry: false`) they do not. While a limit is set, every answer carries how much is left:
`x-ratelimit-limit-requests`, `x-ratelimit-remaining-requests` and `x-ratelimit-reset-requests`, and the same
three for `-tokens` (the reset as OpenAI writes it, for example `12s`).

## Where the numbers come from

- **Tokens** are what the model's provider reported for the request. Where it reports none, Fadenstack counts
  them itself or estimates them; the request log says which (`provider`, `counted` or `estimated`). When a
  client leaves before its answer is done, Fadenstack estimates the tokens of the request sent to the model. For a
  streamed answer, it also estimates the text the client got by then. If the stream had tool rounds, their tool
  calls and the requests after them are not counted. For an answer that is not streamed, each round the model
  finished between tool calls counts too. Fadenstack uses the model's own figures for it, or an estimate where
  the model gave none.
- **Costs** are estimates: the tokens at the price set for the model when the request ran. They do not change
  what a provider bills you. A model without a price adds no cost; figures in more than one currency are shown
  per currency, never converted.
- **My usage** adds the request log up every few minutes, so a request shows there a few minutes after it ended.
  **Usage** counts a day about two days after it ends (see [Which days count](#which-days-count)).

### Set prices

![LLM Providers: a provider's row with its model, Set price in the Price $/1M column, its status and endpoint](../images/administer/providers-list-top.png)

1. Open **LLM → Providers** and select **Set price** in the model's row (in the **Price $/1M** column).

    ![The price dialog for a model: Input price and Output price in USD per million tokens, and Save](../images/administer/provider-set-price.png)

2. Enter what a million input tokens and a million output tokens cost.
3. Save. Requests are priced with it within a minute.

![The Pricing tab of the cost pages: each model's input and output price per million tokens, whether it is a default or set by an administrator, since when it applies, and Add Price](../images/administer/cost-pricing-list.png)

You can also set prices when you connect a provider, or under **Pricing** on the cost pages, where each
model's price history is kept.

??? info "Which price to set"
    Use the provider's list prices for a cloud model. For your own models, a price of your own (for example
    what the hardware costs you per million tokens) lets you compare and charge back internal use; leave it
    empty if you do not need that.

Requests to an external model without a price are still counted. **Spend this month** on the dashboard says
how many there were ("Requests without a price"), so you know the estimate is short.

## When it does not work

| You see | What to do |
|---|---|
| The figures are empty | No requests in the range, or the gateway cannot write its log. Send a message in the chat, wait a few minutes, then refresh. |
| A request from a moment ago is missing on **Usage** or **My usage** | **My usage** adds up the request log every few minutes: refresh a little later. **Usage** counts a day about two days after it ends, so today and yesterday are not on it yet, except under **Show anyway**. |
| On **Usage**, a row says **Fewer than 5 people**, or a day shows no figures | Fewer than five people used that agent, model, provider or day: their figures are kept together on purpose (see [The minimum group size](#the-minimum-group-size)). A day can also be not finished yet, around a change of the time zone, or older than the daily figures are kept. The page says how many days each reason left out. |
| Spend shows "None" or looks too low | The models used have no price. Set them as above. |
| People get a message about the instance's limit | A limit for the whole instance was reached. Raise it under **Settings → Usage and privacy**, or wait until it starts again: the next minute, or midnight for the daily limit. |
| An application stops with `429` and `quota_tokens_per_day` | The daily token limit was reached; the client does not retry by itself. It works again after midnight in the usage time zone, or as soon as you raise the limit. |
| A request is missing from the cost pages | Only requests that reach the gateway are counted: a model someone calls directly at its endpoint, bypassing Fadenstack, is not. |
