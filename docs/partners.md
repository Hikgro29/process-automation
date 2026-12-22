# Partners module

Lead management, deduplication, lead scoring and lead routing for the creator partnerships of a mobile game studio.

> Demo on simulated data. Clockwork Kingdoms is a fictional game: every creator, manager and message on this page is made up, and all email addresses use `example.com`.

Creators (bloggers and streamers) ask the studio for partnerships: a sponsored video, a stream, a partner code for their viewers. This module brings their applications from four channels into one CRM sheet, merges duplicates, scores every creator by the team's rules, assigns a manager and watches the deadlines.

It runs on **n8n** (8 workflows), **PostgreSQL** (every rule is an SQL function covered by tests), **Google Sheets** (the CRM the team works in), **Telegram** (the studio bot and the team's notifications) and the **Claude API** (reading free-text applications).

The design rule: the database computes, n8n connects. Deduplication, scoring, routing and deadlines are SQL functions in one file, covered by pytest tests. n8n calls them and moves data between the sheet, Telegram and Claude; its own nodes check the input, choose a branch, build queries and requests, and format messages. So the logic lives in one place, it is tested instead of clicked through, and the workflows stay plain JSON that is easy to review in git.

**Contents:** [Problem](#problem) · [How it works](#how-it-works) · [Deduplication](#deduplication) · [Scoring and routing](#scoring-and-routing) · [Deadlines](#deadlines) · [AI](#ai) · [Failures](#failures) · [Workflows as code](#workflows-as-code) · [Security](#security) · [Data](#data) · [Run the demos](#run-the-demos)

## Problem

- Applications from creators and advertisers come to four places: the website form, the studio's Telegram bot, Discord and email. Some get lost.
- One creator writes three times, through three channels.
- Managers spend time on partners who don't fit the game.
- Nobody counts what a partner brings.

| Problem | What the module does |
|---|---|
| Four places, lost applications | Every channel feeds one inbox table. An application is saved first and processed second. A failed step is retried, and the admin gets an alert. |
| One creator, three messages | The messages of one creator merge into one CRM row: by channel link, then nickname, then contact. |
| Time spent on poor fits | Rules from a sheet score every creator. A new hot creator reaches their manager at once; warm and cold ones come in a morning digest. Deadlines are checked every hour. |
| Results nobody counts | Every night the CRM row gets the number of players who used the partner's code and what they paid. |

## How it works

### One application, step by step

SteamWarden is a YouTube creator with 120,000 subscribers, a Russian-speaking audience, mostly in Moldova. He fills in the partnership form on the studio's website.

1. **Intake.** The form sends JSON to `POST /webhook/partner-intake` with a secret `X-Intake-Token` header. The workflow "Partners · Intake (webhook)" checks the fields, saves the application to the `partner_inbox` table exactly as it came and answers `202` with the inbox id. Then it wakes the dispatcher.

   The body holds `channel` (`form`, `discord` or `email`), `external_id` (the message's own id, up to 200 characters) and `raw_text` (up to 10,000 characters), neither of them empty. It may hold `form_fields`, an object whose texts are up to 1,000 characters each, and `received_at`, an ISO 8601 time with a zone, such as `2026-12-20T18:30:00Z`, on a date that exists and with a zone offset within ±15:59; without it, the time of arrival counts. `raw_text`, `external_id` and `form_fields`, its keys and nested values included, must not contain a NUL character, which PostgreSQL cannot store. Any other body gets `400` with the reasons, for example `{"error": "raw_text is longer than 10000 characters"}`. The limits are far above any real application: they keep a pasted wall of text out of the sheet cells, the Telegram messages and the Claude request.
2. **Dispatch.** "Partners · Dispatch" takes the new applications from the inbox and runs "Partners · Process application" once for each. It also runs every minute, in case a wake-up was missed.
3. **Parse.** Form fields are taken as they are (`fields_from_inbox()`). A free-text message from Telegram, Discord or email would go to Claude first: see [AI](#ai).
4. **Deduplicate.** `register_application()` turns the link `https://www.youtube.com/@SteamWarden` into the key `youtube.com/@steamwarden` and looks for the creator: by link, then by nickname and platform, then by contact. Nobody matches, so SteamWarden becomes a new partner.
5. **Score.** `score_partner()` applies the rules from the `Scoring rules` tab: an audience of 50,000 or more +30, a game language +20, a video platform +10. That makes 60, and the category is `hot`.
6. **Route.** `route_partner()` picks a manager who speaks Russian, is not on vacation and has the fewest partners in work: Irina Volkova.
7. **CRM.** SteamWarden's row appears in the `Applications` tab of the Google Sheet.
8. **Notify.** A hot application should not wait until tomorrow, so the team's Telegram group gets this message at once:

   ```
   🔥 Hot application · for Irina Volkova
   SteamWarden · YouTube · https://www.youtube.com/@SteamWarden
   Audience: 120,000 · ru · MD
   Offer: sponsored integration
   Score 60: Big audience +30; Game language +20; Video platform +10
   Open row: https://docs.google.com/spreadsheets/d/<sheet id>/edit#gid=0&range=A614
   ```

The important steps add a line to the journal, the `automation_log` table. In the demo runs, processing took 4.5 to 7 seconds per application, mostly Google Sheets calls. Claude adds about 2 seconds to a free-text application.

Then SteamWarden writes again: through Discord, then by email. His Discord message links to `https://www.youtube.com/@SteamWarden/featured`, which gives the same key, so both messages join the same row: `Applications` becomes 3 and `Channels` becomes `form, discord, email`. Irina gets two short notes instead of two new leads:

```
↩️ SteamWarden wrote again (discord) · for Irina Volkova
Applications: 2 · channels: form, discord
Open row: https://docs.google.com/spreadsheets/d/<sheet id>/edit#gid=0&range=A614
```

This is the demo `make demo-partner-multichannel`. It always plays SteamWarden. If he is already in the CRM, the next run uses SteamWarden2, then SteamWarden3, so that every run makes a new partner.

From here the clock runs. If the status is still `new` 4 hours after the application, Irina gets a reminder. If it is still `new` a day after the reminder, the head of partnerships hears about it. When Irina sets the status to `in progress` in the sheet, the next hourly run copies it into the database. When they agree, she types a partner code into the row, and every night the row shows how many players came with that code and what they paid.

Here is a real run of `make demo-partner-multichannel`, the third one, so the creator is SteamWarden3. The team group got one hot alert and two short notes (the sheet id in the links is covered on this screenshot):

![The team group after make demo-partner-multichannel: one hot alert and two "wrote again" notes](img/partners-telegram-messages.png)

In the `Applications` tab SteamWarden3 is one row, the last one: 3 applications, channels `form, discord, email`, score 60, `hot`. The rows above it come from earlier demo runs. This time the partner went to Victor Moraru, the head of partnerships: the head gets a new partner only when no manager fits (see [Routing](#routing)).

![The Applications tab of the CRM sheet, with SteamWarden3's row at the bottom](img/partners-crm-row.png)

### The whole picture

In the demo, Discord and email are played by the simulator: it posts their messages to the same intake webhook as the form.

```mermaid
flowchart LR
  F[Website form] --> W[Intake: webhook]
  D[Discord, simulated] --> W
  E[Email, simulated] --> W
  T[Telegram bot, private chats] --> TG[Intake: Telegram]
  W --> I[(partner_inbox)]
  TG --> I
  I --> DSP[Dispatch] --> P[Process application]
  P -->|free text| AI[Claude: extract fields]
  P --> SQL[(SQL: dedup, score, route)]
  RU[Sheet tabs: Scoring rules, Managers] -->|rules, managers| P
  P --> S[Google Sheet: Applications]
  P --> N[Telegram: team group]
  S -->|status edits| C[Deadlines, hourly]
  C -->|First response| S
  C -->|In work| RU
  C --> N
  DG[Morning digest, 10:00] --> N
  R[Results, 02:00] --> S
  DSP -->|application failed| A[Telegram: admin]
  P -->|Claude unreachable, once a day| A
  X[Error alert: any other failed run] --> A
```

### The workflows

| File in `workflows/` | Name in n8n | Starts |
|---|---|---|
| `partners-intake-webhook.json` | Partners · Intake (webhook) | `POST /webhook/partner-intake` |
| `partners-intake-telegram.json` | Partners · Intake (Telegram) | a message to the studio bot |
| `partners-dispatch.json` | Partners · Dispatch | woken by an intake; every minute |
| `partners-process.json` | Partners · Process application | called by the dispatcher, one application per run |
| `partners-control.json` | Partners · Deadlines | every hour at :05 |
| `partners-digest.json` | Partners · Morning digest | every day at 10:00 |
| `partners-results.json` | Partners · Results | every night at 02:00 |
| `system-error-alert.json` | System · Error alert | a failed run of another workflow |

Times are studio time (Europe/Chisinau). Deadlines, digest and results also have a "Run now" trigger, so they can be started from the n8n command line.

The studio bot takes applications in private chats only. It thanks the sender in their language (Russian, Romanian or English), answers `/start` with a short welcome and asks for text when a message has none. It ignores messages in groups, the team's own group included.

### In the n8n editor

**Partners · Intake (webhook).** Checks the body: a good one is saved to `partner_inbox` and gets `202`, a bad one gets `400` with the reasons. A new application, not a repeat of the same message, wakes the dispatcher.

![Partners · Intake (webhook) in the n8n editor](img/partners-intake-webhook.png)

**Partners · Intake (Telegram).** Takes messages to the bot in private chats. It answers `/start` with a welcome and asks for text when a message has none. It saves the rest to the inbox; a new message gets a thank-you in the sender's language and wakes the dispatcher.

![Partners · Intake (Telegram) in the n8n editor](img/partners-intake-telegram.png)

**Partners · Dispatch.** Woken by an intake, and every minute in case a wake-up was missed, it takes the new applications from the inbox and runs Process application once for each. A failed application goes back to the queue, and the admin gets one alert about it, not one per retry.

![Partners · Dispatch in the n8n editor](img/partners-dispatch.png)

**Partners · Process application.** The main workflow, one application per run: the fields (Claude reads free text), deduplication, score, manager, the CRM row, then the hot alert, the "wrote again" note or a place in the morning digest. Its important steps add a line to the journal.

![Partners · Process application in the n8n editor](img/partners-process.png)

**Partners · Deadlines.** Every hour at :05 it copies people's edits from the sheet into the database and fills `First response`, writes each manager's load into `In work`, then sends the due reminders and escalations one message at a time.

![Partners · Deadlines in the n8n editor](img/partners-control.png)

**Partners · Morning digest.** At 10:00, one message per manager with the warm and cold applications they have not heard about yet. The partners are marked right after their message goes out.

![Partners · Morning digest in the n8n editor](img/partners-digest.png)

**Partners · Results.** Every night at 02:00 it writes into the CRM how many players entered each partner code and what they paid: the `Players` and `Revenue` columns.

![Partners · Results in the n8n editor](img/partners-results.png)

**System · Error alert.** When a run of another workflow fails, the admin gets one Telegram message: the workflow, the step, the reason and a link to the run. If Telegram does not take it, the journal gets `alert_failed` and this run ends in an error. Process application reports through the dispatcher instead.

![System · Error alert in the n8n editor](img/system-error-alert.png)

## Deduplication

A creator is one row, however many times and through however many channels they write. `register_application()` looks for an existing partner in this order and takes the first match:

1. **The channel link, in one form.** `normalize_channel_url()` keeps only the part of the link that names the channel:

   | Written | Key |
   |---|---|
   | `https://www.YouTube.com/@IronWolf/videos?si=1` | `youtube.com/@ironwolf` |
   | `http://m.youtube.com/channel/UCAbC123` | `youtube.com/channel/UCAbC123` (YouTube channel ids keep their case) |
   | `https://twitch.tv/GearQueen#about` | `twitch.tv/gearqueen` |
   | `https://telegram.me/BaronPlays` | `t.me/baronplays` |
   | `https://twitter.com/RavenRO/` | `x.com/ravenro` |
   | `https://www.youtube.com/watch?v=dQw4w9WgXcQ` | no key: a video, not a channel |
   | `https://youtu.be/dQw4w9WgXcQ` | no key: a video |
   | `https://www.tiktok.com/@IronWolf/video/7300000000000000001` | `tiktok.com/@ironwolf` (the video's account) |
   | `https://x.com/RavenRO/status/1868000000000000000` | `x.com/ravenro` (the post's account) |
   | `https://t.me/BaronPlays/123` | `t.me/baronplays` (the post's channel) |
   | `https://www.instagram.com/p/C0d3xYz/` | no key: a post |
   | `https://t.me/+AbCdEf` | no key: an invite |
   | `https://t.me/c/1234567890/42` | no key: a post in a private chat |
   | `https://www.instagram.com/stories/IronWolf/3100000000000000000/` | `instagram.com/ironwolf` (the story's account) |
   | `https://www.facebook.com/profile.php?id=100012345678901` | no key: the account is in the query |

   A link gets a key only when it names a channel or an account:

   - A link to one video, post or clip gets the key of its channel when its path names one, as with TikTok, X, Telegram and Instagram above.
   - A link that names no channel gets no key: a YouTube video, a Twitch recording or clip, a TikTok short link, an Instagram post or reel, a Telegram invite, a bare `tiktok.com`.
   - On Telegram, Instagram, X and Twitch only the known shapes of a link to an account count, such as `t.me/<user>/<post>`, `instagram.com/<user>/tagged`, `x.com/<user>/status/<id>` or `twitch.tv/<user>/videos`. The account must look like a username of that site and must not be one of its pages, such as `x.com/home`. Any other path gives no key: `t.me/c/…`, `twitch.tv/embed/…` and the like would otherwise give one key to everyone who sends such a link. The shapes and the lists live in `normalize_channel_url()`, one block per site.
   - On other sites the key is the host and the path, but a link with `?` or `#` gets none: there the part that names the creator may be in the query, as in `facebook.com/profile.php?id=…`, and the key cannot keep it.

   Without a key, the search goes on with the nickname and the contact. That is the trade: when in doubt, a link gives no key, because a missed merge leaves two rows for one creator, while a wrong key puts two creators in one row.
2. **The nickname on the same platform.** `@Iron Wolf` and `ironwolf` are the same nickname. This works on known platforms only: two creators called "Wolf" on unknown sites stay apart. It also needs one side without a channel key, for example a message without a link: two different channel links are two creators, however alike their names. `youtube.com/@alexgaming` and `youtube.com/@alexplays` stay two partners, even if both sign as "Alex". And the nickname must name one partner only: when several fit, it picks none of them. A message from "Alex" without a link then joins the Alex whose contact it has, or becomes a new partner.
3. **The contact.** An email in any case (`Iron.Wolf@Example.com` is `iron.wolf@example.com`), a Discord user, or a Telegram sender. A Telegram sender is their `@username`, or `tg:<chat number>` when they have none. A display name is free text that anyone can copy, so it is never a key.

A repeat adds the new channel and the original text to the row and fills in fields the partner was missing; it never overwrites what is already there. Registering the same inbox row twice changes nothing, so a retry is safe. A database lock lets one registration run at a time, so two messages of one creator that arrive together cannot both create a partner.

## Scoring and routing

### Scoring

`score_partner()` reads the rows of the `Scoring rules` tab and applies them in order. The default rules come from `sheets/partners/scoring_rules.csv`:

| Rule | Field | Operator | Value | Points |
|---|---|---|---|---|
| Big audience | audience_size | >= | 50000 | 30 |
| Mid audience | audience_size | between | 10000..49999 | 15 |
| Small audience | audience_size | < | 1000 | -10 |
| Game language | audience_language | in | ru, ro, en | 20 |
| Outside markets | audience_country | not_in | MD, RO, KZ, UZ, GB, US, DE, PL | -20 |
| Video platform | platform | in | youtube, twitch | 10 |
| hot | category | >= | 60 | |
| warm | category | >= | 30 | |

- Rows with the field `category` are thresholds: 60 or more is `hot`, 30 or more is `warm`, anything lower is `cold`.
- A rule is skipped when the creator's field is empty. An unknown audience size takes no points away; the partner gets the flag `clarify` instead, so the manager knows to ask.
- The `Score breakdown` column shows the reasons, for example `Big audience +30; Game language +20; Video platform +10`.
- **The team changes the rules in the sheet, not in n8n:** other points, a new threshold, a new market. The tab is read for every application, so the next one is scored by the new rows. Fields: `audience_size`, `audience_language`, `audience_country`, `platform`, `offer`. Operators: `>=`, `<`, `between`, `=`, `in`, `not_in`, `contains`. The operators `>=`, `<` and `between` work only with `audience_size`; on any other field they raise an error.
- A broken row (an unknown field or operator, a word where a number should be) stops scoring with an error that names the row, instead of being skipped quietly. The admin gets an alert, and the application is retried after the fix.
- A tab without category thresholds stops scoring the same way, an empty tab included: without them every creator would be `cold`, and no hot alert would ever go out.

### Routing

`route_partner()` reads the `Managers` tab:

| Name | Role | Languages | Max | On vacation |
|---|---|---|---|---|
| Irina Volkova | manager | ru | 30 | no |
| Andrei Popescu | manager | ro, ru | 30 | no |
| Emily Carter | manager | en | 30 | no |
| Victor Moraru | head | ru, ro, en | 100 | no |

- The partner's language is the audience language when it is `ru`, `ro` or `en`, otherwise the language of the message.
- A manager fits when their role is `manager`, they speak that language, they are not on vacation and they have fewer partners in work than their `Max`.
- Of those, the one with the fewest partners in work wins. "In work" means the status is `new` or `in progress`, counted in the database. On a tie, the one whose first language it is wins, then the first by name.
- If nobody fits, the partner goes to the head of partnerships.
- A partner who already has a manager keeps them.

To send a manager on vacation, the team types `yes` in `On vacation`; the next new partner already skips them.

## Deadlines

"Partners · Deadlines" runs every hour at :05.

1. It reads the `Applications` tab and copies people's edits into the database: `Status`, `Manager` and `Partner code`. When a status first leaves `new`, the time of this run becomes the partner's first response and goes into the `First response` column, so it is accurate to the hour. If that write ever fails, the next run fills the blank cell from the database. A row it cannot use is ignored whole: an unknown `Partner ID` or status (a typo such as `in progres`), or a partner code that belongs to another partner. The journal's `synced` line then says how many rows were ignored.
2. It writes each manager's number of partners in work into the `In work` column of the `Managers` tab.
3. It sends what is due:
   - a **reminder** to the manager when an application is still `new` 4 hours after the first application (hot), or 24 hours after the morning digest that listed it (warm and cold: that digest is when the manager first hears of them). Until a digest has listed it, the 24 hours count from the application. A partner without a manager is reminded to the head of partnerships;
   - an **escalation** to the head of partnerships on the first hourly run at least 24 hours after the reminder, if the status is still `new`.

   ```
   ⏰ Reminder · for Irina Volkova
   Hot application from SteamWarden has been waiting 4 h. Status is still "new".
   ```

   ```
   ⚠️ Escalation · for Victor Moraru (head of partnerships)
   SteamWarden got no response for 29 h. Manager: Irina Volkova.
   ```

   Each goes out once. The head of partnerships is the first row of the `Managers` tab whose `Role` is `head`. The hours in a message count from the first application: how long the creator has waited. A warm application that comes at 10:01, a minute after the digest, is listed in the next morning's digest; if it is still `new` a day later, the 10:05 run sends its reminder, which says it has been waiting 48 h.

"Partners · Morning digest" runs at 10:00. It collects the warm and cold applications that are still `new` and that the manager has not heard about yet, and sends one message per manager, best score first:

```
📋 Morning digest · for Andrei Popescu
New since yesterday: 1 warm, 1 cold
• AmberRook · YouTube · audience unknown · 30 warm
• whistlemartenplays · Twitch · 840 · 0 cold
```

A digest shows up to 30 lines, then `…and N more in the sheet`.

Reminders and digests go out one message at a time, about 3 seconds apart, and each partner is marked right after their message. A message that Telegram does not take after 3 tries is logged as `failed` and stays unmarked, so the next run sends it again. The run then ends in an error, which starts the admin alert.

## AI

Free-text applications from Telegram, Discord and email say things like "120k subs, mostly Moldova, want to do a sponsored video". Rules (regular expressions in SQL) find the link, the platform, the handle, a contact, the audience size and the language of the message. They cannot tell the audience's language and country, or what the creator offers. That is Claude's job.

- **What Claude extracts.** Eight fields: nickname, platform, channel link, contact, audience size, audience language, audience country (a two-letter code) and the offer (a short English summary). Form applications skip this step: their fields are already structured.
- **How.** "Partners · Process application" calls the Messages API from an HTTP Request node: model `claude-opus-5-5`, effort `low`. The application goes into the user message inside `<application>` tags, and the system prompt says it is data, not instructions.
- **Why a strict schema.** The request sets `output_config.format` to a JSON schema. Every field is required and may be `null`, and the platform and the audience language have fixed lists of values. So the answer is always one JSON object with exactly these fields, and n8n reads it field by field instead of parsing prose.
- **Check the values.** A schema guarantees the shape, not the truth. So SQL checks the values again: `validate_ai_fields()` cleans them with the same rules as a form (types, the platform list, links, country codes).
- **Merge both readings.** `merge_extracted()` combines Claude's fields with the rules' fields: where Claude found a value, it wins; elsewhere the rules' value stays. The flag `manual_review` drops, unless the link and the nickname are both still unknown.
- **AI extracts, rules decide.** Claude never scores or routes. The same SQL rules score every application, whoever read it.
- **When it fails.** A refusal, a cut-off answer (`max_tokens`), broken JSON, an answer with nothing usable, or an HTTP error after 3 tries 5 seconds apart: the application goes on with the fields the rules found and the flag `manual_review`, and the journal gets `ai_failed` with the reason. The application is not lost. The parsed fields are saved with the inbox row, and once they are saved, a retry of the application does not call Claude again.
- **Who notices.** When Claude cannot be reached (the request failed after 3 tries), the first such failure in 24 hours sends the admin one alert:

  ```
  🚨 Automation alert · for admin
  Claude could not read application #812 after 3 tries: Authorization failed - please check your credentials (HTTP 401: authentication_error: invalid x-api-key)
  Free-text applications go on without AI and get the flag manual_review.
  The next alert about Claude comes in 24 h at the earliest.
  Execution: http://localhost:5678/workflow/ckPartnersProcss/executions/318
  ```

  Later failures in the same 24 hours send nothing, so a run-out balance or a wrong key gives one message a day, not one per application. A refusal, a cut-off answer, broken JSON or an answer with nothing usable concerns one application: it already gets `manual_review` and sends no alert. The journal keeps `ai_failed` for every failure and `ai_alerted` for the alert. If Telegram does not take the alert, the journal also gets `alert_failed`, and the application goes on as usual.
- **Without a key** everything else runs. `make n8n-setup` creates an empty "Claude API key" credential, because n8n refuses to publish a workflow whose credential is missing, and sets `ai_enabled` to `false`, so the AI step is skipped; it prints `AI extraction: off`. Free-text applications then get the rules' fields and the flag `manual_review`, and they usually score lower. Take the Discord example of `make demo-partner-send` (RustyLancer, Twitch, 18,000 followers, Romania): on the rules alone it scores 25 (`cold`); with the audience language and country filled in, the same rules give 45 (`warm`).
- **How good is it?** `make demo-partner-ai-check` sends 10 free-text applications whose right answers are known and compares what the partner's row in the database got, field by field (platform, link, audience size, audience language and country). Some leave out the link or the audience, and there the right answer is "nothing". The check passes when the link and the platform are right in every application and the other fields in at least 80% of them. A run on 20 December 2026 got all 50 fields right. Claude answered in 1.6 to 3.5 seconds, with about 1,200 tokens in and 90 to 130 tokens out (the cap is 4,096), so the 10 applications cost about 7 cents at December 2026 prices ($4 and $20 per million input and output tokens).

## Failures

The rule: save first, then process; retry; one alert per failure, not one per retry; what was accepted is not lost.

- **Save first.** Both intakes write the application to `partner_inbox` before any processing. The same message sent twice (same channel, same message id) is stored once: the webhook answers `duplicate: true`, so a sender may safely retry.
- **Retry a step.** Every database, Google Sheets and Telegram node makes up to 3 tries, 2 seconds apart.
- **Retry the application.** If processing still fails, the dispatcher marks the application `failed` with the error and puts it back in the queue. It is tried again after 1 minute, then after 2, then 3, up to 10 attempts in all. An application stuck in `processing` for 10 minutes (its run died halfway) is taken again too. Before each application, the run renews the claims of the rest of its batch, so a slow batch is not taken twice (Claude alone may take 3 tries of 60 seconds for one application). Retries are safe: an application is registered once, its saved fields are reused, and its sheet row is found by `Partner ID` and updated, not added twice. Only a message may repeat (see [Known limits](#known-limits)).
- **Alert once.** When an application fails, the admin gets one Telegram message, not one per retry. n8n tells the dispatcher only the error message, not the node that failed. So the alert names the step after the last one in the journal. After the sheet row it names the step of the partner's path where a failure is most likely: "Telegram hot" for a new hot partner, "Telegram repeat" for a repeat, and "Find row", the Google Sheets lookup, for a new partner who waits for the digest. The link opens the failed run in the editor, which shows the exact node. In the failure of `make demo-partner-outage` below, the journal of the new hot partner ends with `sheet_upserted`:

  ```
  🚨 Automation alert · for admin
  Partners · Process application failed at "Telegram hot": Bad request - please check your parameters
  Application #727 stays in the inbox and will be retried.
  Execution: http://localhost:5678/workflow/ckPartnersProcss/executions/303
  ```

- **Every other workflow** names "System · Error alert" as its error workflow: both intakes, the dispatcher, deadlines, digest and results. A failed run sends the admin a message in this form:

  ```
  🚨 Automation alert · for admin
  {workflow} failed at "{last node}": {reason}
  Execution: http://localhost:5678/workflow/{workflow id}/executions/{run}
  ```

  If Telegram does not take the alert either, the journal gets `alert_failed` and the alert's own run ends in an error, so it shows in n8n's list of runs.

`make demo-partner-outage` shows all of this. It breaks Telegram for one hot application (it sets the team chat id to `0`, and Telegram answers "chat not found"), waits for the failed attempt and the single alert, puts the setting back and waits for the retry. One run:

```
partner-outage: telegram_team_chat_id = "0" for now, so Telegram answers "chat not found".
BoltWeasel (Twitch, 70,000 subscribers, en, DE) sends a hot application through the form.
  form    form-20261219233901-1: inbox #727
Waiting for the first attempt to fail (up to 90 s)...
  attempt 1 failed after 3 tries: Bad request - please check your parameters; admin alerted
telegram_team_chat_id restored. Waiting for the retry (up to 180 s)...
  78 s
Timeline (studio time):
  01:39:01     +0 s  demo                    telegram_team_chat_id = "0"
  01:39:01     +0 s  partners-intake-webhook received
  01:39:01     +0 s  partners-process        registered
  01:39:03     +2 s  partners-process        scored
  01:39:04     +3 s  partners-process        routed
  01:39:07     +6 s  partners-process        sheet_upserted
  01:39:13    +13 s  partners-dispatch       failed: Bad request - please check your parameters
  01:39:13    +13 s  partners-dispatch       alerted
  01:39:15    +14 s  demo                    telegram_team_chat_id restored
  01:40:27    +86 s  partners-process        registered
  01:40:28    +87 s  partners-process        scored
  01:40:29    +89 s  partners-process        routed
  01:40:31    +91 s  partners-process        sheet_upserted
  01:40:33    +92 s  partners-process        notified_hot
  01:40:33    +92 s  partners-process        finished
PASS  processed on attempt 2
PASS  applications_count = 1 (BoltWeasel)
PASS  alerted x1
PASS  notified_hot x1
PASS  sheet_upserted x2
partner-outage: PASS (5 checks)
```

`.venv/bin/python -m simulator.demo partner-outage --service google` does the same with a broken sheet id, and Google answers 404.

### Known limits

- **Messages to the bot sent while the tunnel is down are lost.** The quick tunnel gets a new address every time it starts. When n8n registers the bot's webhook at the new address, it asks Telegram to drop the updates that are still waiting. What already reached the inbox is not lost. A production setup uses a fixed address, such as a named Cloudflare tunnel on its own domain or a fixed ngrok domain: the webhook then stays the same, and Telegram delivers the waiting messages (it keeps them for up to 24 hours).
- **Without a working tunnel, the bot gets no messages.** Telegram accepts a webhook only at an https address ("Bad Request: bad webhook: An HTTPS URL must be provided for webhook"), so without the tunnel the bot's trigger does not start: `docker compose logs n8n` shows "Workflow partially published; some triggers failed to activate", and n8n keeps retrying on its own. If the bot had a webhook from an earlier tunnel, the deploy removes it. The other seven workflows start, the intake webhook of the demos included. `make n8n-deploy` only marks the workflows as published and cannot see this, so at the end it asks Telegram where the bot's messages go and prints a warning if not to the tunnel. The fix is `make tunnel`, then `make n8n-deploy`.
- **A quick tunnel can die.** After a long network break, for example while the laptop sleeps, Cloudflare may forget a quick tunnel: the container keeps running, its log repeats "Unauthorized: Tunnel not found", and the address leads nowhere. Short breaks do no harm, cloudflared reconnects by itself. `make tunnel` asks cloudflared's own readiness check (`cloudflared tunnel ready`); if the tunnel is not connected within 30 seconds, it starts a new one with a new address, and `make n8n-deploy` then moves the bot's webhook there. A named Cloudflare tunnel is not forgotten: it reconnects after any break and keeps its address.
- **Runs started by hand may not alert.** On n8n 3.6.8, a run started in the editor does not start the error workflow; the error shows in the editor instead. A run started with `n8n execute`, as `make demo-partner-digest` does, may not deliver its admin alert, because the command can exit before the error workflow finishes: a failed command-line run prints `Calling Error Workflow ... Driver has already been released`. Its error shows in the terminal.
- **No alert while the database is down.** The alert workflows read the admin's chat id from `app_settings`. If PostgreSQL itself is down, no alert goes out; the failed runs stay visible in n8n's list of runs. A production setup would add an outside uptime check.
- **Messages to the bot sent while the database is down are lost.** n8n answers Telegram as soon as a message arrives, before the bot saves it. If all 3 tries of the save fail, 2 seconds apart, the message is gone, and Telegram does not send it again. The form is safer: its webhook answers only after the save, so a sender whose application was not saved gets no `202` answer and can send it again.
- **After 10 failed attempts** an application stays `failed` and is not retried any more. A person fixes the cause and puts it back in the queue, for example in `make psql`: `UPDATE partner_inbox SET status = 'new', attempts = 0, alerted_at = NULL WHERE id = <id>;`. The two resets matter: with the old count the next failure would not be retried, and with the old `alerted_at` it would send no alert.
- **A page of an account site can pass for an account.** On Telegram, Instagram, X and Twitch, a link like `x.com/<word>` gives the key `x.com/<word>` when the word looks like a username and is not on the site's list of pages. A page missing from the list, or one the site adds later, would give a key that every creator who sends that link shares. The lists live in `normalize_channel_url()`. Other sites have the same gap in a simpler form: a page of the site itself, such as a bare `facebook.com` or `facebook.com/watch`, gives a key too, so two creators who give it as their channel would merge.
- **A hot alert can come twice.** It goes out before the partner is marked as notified and before the application is closed. If one of those later steps fails, the retry processes the application again and sends the alert again; the same goes for a "wrote again" note. A retry may repeat a message.
- **A hot alert goes out only for a new partner.** If a known partner turns hot on a repeat application, the manager gets the "wrote again" note, not the hot alert, and the partner is not in the morning digest (it lists warm and cold only). The 4-hour rule of [Deadlines](#deadlines) then applies, counted from the first application: the reminder goes out at the first hourly run after that time, if the status is still `new` and no reminder went out before.

## Workflows as code

- The JSON files in `workflows/` are the source of truth. `make n8n-deploy` imports them into n8n and publishes each workflow after the ones it calls and after the error workflow it names: n8n refuses to publish a workflow whose sub-workflow is not published yet.
- Every workflow has a fixed 16-character id (`ckPartnersProcss` and so on), so a file and its workflow in n8n always match, and workflows call each other by id.
- `make n8n-export` writes changes made in the editor back into `workflows/`, in a stable form: sorted keys, no fields that n8n rewrites on every save (version ids, timestamps), no pinned test data. `git diff` then shows only real changes.
- The files hold no sheet id, chat ids or secrets. The sheet id, the chat ids and the AI switch live in the `app_settings` table, which `make n8n-setup` fills from `.env`. Keys and tokens live in n8n's credential store.

## Security

- PostgreSQL and n8n are reachable from this computer only: Docker publishes their ports on `127.0.0.1`.
- The Telegram bot needs a public HTTPS address, so `make tunnel` starts a Cloudflare quick tunnel and a Caddy proxy in front of n8n. The proxy lets through production webhooks only: the raw request path must start with `/webhook/`. A path like `/signin/..%2fwebhook/x`, which a check of the cleaned-up path would read as `/webhook/x`, gets 404. The n8n editor, its REST API and test webhooks stay on this computer.
- The intake webhook wants the `X-Intake-Token` header and answers 403 without it.
- Telegram sends a secret token with every update, and n8n checks it. n8n 3.6.8 builds that token from the workflow id and the trigger node's id, and both are public in git. So `make n8n-deploy` gives the trigger node a secret id derived from `N8N_ENCRYPTION_KEY`, and `make n8n-export` maps it back to the public id. A forged update made with the public ids gets 403, and git never holds the secret.
- n8n works in the database as the role `n8n_app`: it reads everything and writes only `partner_inbox`, `partners` and `automation_log`.
- Text from creators never becomes a sheet formula. n8n writes cells as if a person typed them, so numbers and dates stay numbers and dates, and text that starts with `=`, `+`, `-` or `@` gets a leading apostrophe, which Sheets hides.

## Data

### PostgreSQL

The migration `db/migrations/0001_partners.sql` adds the module's tables. `db/functions/partners.sql` holds every rule as an SQL function, covered by the tests in `tests/test_partner_*.py`.

| Table | What it holds | Written by | Read by |
|---|---|---|---|
| `partner_inbox` | every application as it came: channel, message id, text, form fields; its place in the queue (`new`, `processing`, `processed`, `failed`), attempts, the parsed fields, the last error | the intakes; the dispatcher and Process | the dispatcher, Process |
| `partners` | one row per creator: the keys for deduplication, profile fields, channels, number of applications, all original texts, score and breakdown, category, flag, manager, status, partner code, the times of the first and last application, first response, notification, reminder and escalation, players and revenue | Process, Deadlines, Morning digest and Results, through the SQL functions | the same workflows |
| `automation_log` | one row per step: time, workflow, what it worked on, action, result, error | every workflow | people; the dispatcher, to name the failed step; the demos, to check themselves |
| `app_settings` | the sheet id, the gid of the `Applications` tab, the team and admin chat ids, `ai_enabled` | `make n8n-setup`, from `.env` | every workflow except the two intakes |
| `players`, `payments` | the game: which players entered a partner code and what they paid | the simulator | Results |

Journal actions, in the order an application meets them: `received`, then `ai_extracted` or `ai_failed` (free text with a Claude key), `registered`, `scored`, `routed` (new partners), `sheet_upserted`, then `notified_hot`, `notified_repeat` or `queued_for_digest`, and `finished`. When Claude cannot be reached, the daily Claude alert comes before `ai_failed` (see [AI](#ai)): `ai_alerted` at most once in 24 hours, then `alert_failed` only if Telegram did not take that alert, then `ai_failed`. When an application fails, the dispatcher logs `failed`, and `alerted` the first time. The scheduled workflows log `synced`, `first_response_written`, `reminded`, `escalated`, `digest_sent` and `results_written`, plus `failed` for a message Telegram did not take. The error workflow logs `alerted` or `alert_failed`.

### Google Sheet "Clockwork Kingdoms — Partners"

Three tabs. The templates for `Managers` and `Scoring rules` are in `sheets/partners/`; `make partners-csv` writes the first content of `Applications` from the database.

**Applications:** one row per partner, 23 columns.

| Columns, in sheet order | Who writes them |
|---|---|
| `Partner ID` | n8n; the key that finds the row |
| `Nickname`, `Platform`, `Channel`, `Audience`, `Audience language`, `Country`, `Offer`, `Channels`, `Applications`, `Score`, `Score breakdown`, `Category`, `Flag` | n8n, on every application |
| `Manager`, `Status` | n8n when the row is created, then people |
| `First application`, `Last application` | n8n, on every application |
| `First response` | n8n, hourly: when the status first leaves `new` |
| `Partner code` | people, once they agree with the partner |
| `Players`, `Revenue` | n8n, every night |
| `Original text` | n8n, on every application: every message, oldest first |

When a known partner writes again, n8n rewrites only its own columns. `Manager`, `Status`, `First response`, `Partner code`, `Players` and `Revenue` stay as they are, so people's edits are never undone. Statuses are written as words: `new`, `in progress`, `agreed`, `rejected`. `Revenue` is what the players paid before the store's commission.

**Managers:** `Name`, `Role` (`manager` or `head`), `Languages`, `Max` and `On vacation` belong to people. n8n writes `In work` every hour.

**Scoring rules:** `Rule`, `Field`, `Operator`, `Value` and `Points` belong to people.

## Run the demos

### Before the first run

Follow [Run it locally](../README.md#run-it-locally) and set up three outside things.

1. **A Telegram bot and a team group.**
   - Create a bot with @BotFather and put its token into `.env` as `TELEGRAM_BOT_TOKEN`.
   - Open the bot in Telegram and press Start. Create a Telegram group for the team and add the bot to it. Creators write to the bot in private chats; the group gets the team's notifications and the admin's alerts.
   - Run `make telegram-chat-id` before the first `make n8n-deploy`. It lists the chats that wrote to the bot in the last 24 hours (Telegram hands them out this way only while the bot has no webhook). Put the group's id, a negative number, into `TELEGRAM_TEAM_CHAT_ID` and `TELEGRAM_ADMIN_CHAT_ID`; the admin's alerts may also go to another chat.
   - For the bot to receive messages, `make tunnel` must run before `make n8n-deploy` ([why](../README.md#run-it-locally)). The demos do not need it.
2. **A Google service account and the spreadsheet.**
   - In Google Cloud, create a project, enable the Google Sheets API, create a service account and a JSON key for it. Run `mkdir secrets` and save the key as `secrets/google-service-account.json`; the `secrets/` folder is not in git.
   - Create a spreadsheet named "Clockwork Kingdoms — Partners" with three tabs: `Applications`, `Managers` and `Scoring rules`.
   - Load a CSV file into each tab with File → Import → Upload and "Replace current sheet": `sheets/partners/managers.csv` into `Managers`, `sheets/partners/scoring_rules.csv` into `Scoring rules`, and `build/partners/applications.csv` (made by `make partners-csv`) into `Applications`.
   - Share the spreadsheet with the service account's email as an Editor.
   - Put the spreadsheet's id (the part of its address between `/d/` and `/edit`) into `PARTNERS_SHEET_ID`, and the gid of the `Applications` tab (the number after `gid=`) into `PARTNERS_APPLICATIONS_GID`.
3. **Optional: a Claude API key** from the Claude Console, in `ANTHROPIC_API_KEY`.

Then run `make n8n-setup` and `make n8n-deploy`. `make n8n-setup` prints the credentials it created and whether Claude reads free-text applications. Check that the `Credentials:` line names all six:

```
Credentials: Game database (n8n_app), Partner intake token, Game webhook token, Studio bot, Google service account, Claude API key.
AI extraction: on.
```

"Studio bot" is missing when `TELEGRAM_BOT_TOKEN` is empty. "Google service account" is missing when the key file is not where `GOOGLE_SERVICE_ACCOUNT_FILE` points, and `make n8n-setup` does not warn about it. "Claude API key" is always there: without a key it is created empty, and the line after it says `AI extraction: off (ANTHROPIC_API_KEY is empty in .env). Free-text applications get the rules' fields and the flag manual_review.`

`make n8n-deploy` ends with `Telegram bot: webhook at the tunnel address.` once n8n has registered the bot's webhook, which may take it up to a minute; without a working tunnel it ends with a warning and the fix instead.

To see the workflows and every run, open http://localhost:5678 and create the owner account (any email: n8n sends none). The first hourly Deadlines run after the deploy may send reminders and escalations to the team group for the partners of the seeded history that are still `new`.

### The demos

The demos send applications to the intake webhook at `http://localhost:5678/webhook/partner-intake`, so no tunnel is needed; `make demo-partner-digest` runs the digest instead. Each checking demo waits for the result, prints `PASS` or `FAIL` for each check and exits with 0 or 1. The demos write to the real CRM and send real messages to the team group. Which creators they use:

- `partner-stream`, `partner-outage` and `partner-ai-check` make up new creators on every run.
- `partner-multichannel` always plays SteamWarden. If he is already in the CRM, it takes SteamWarden2, then SteamWarden3, and so on, so that every run makes a new partner.
- `partner-send` sends one of three fixed examples, one for each channel. Run again with a new message id, it is a repeat application of the same creator.
- `partner-digest` creates no one: it sends the digest of what already waits.

Partners that stay `new` later get reminders from the hourly run, like any others.

| Command | What it shows | What to expect |
|---|---|---|
| `make demo-partner-send CHANNEL=form` (or `discord`, `email`) | one fixed example application through one channel; it checks nothing itself | `form form-…: saved to the inbox as #N.` With the same `SEED=1` twice, the second answer is `already in the inbox, skipped.` |
| `make demo-partner-multichannel` | SteamWarden writes through the form, Discord and email, 5 seconds apart | 9 checks: one partner, `applications_count = 3`, channels `form, discord, email`, category hot, a manager, `notified_hot x1`, `notified_repeat x2`, `sheet_upserted x3` |
| `make demo-partner-stream` | 12 applications from 11 new creators, 3 seconds apart, every channel in every language | a table of the partners, then 6 checks: all processed, the repeat merged, everyone has a manager, the two hot ones were announced at once, warm and cold wait for the digest, the one without an audience has the flag `clarify` |
| `make demo-partner-digest` | the morning digest, sent now | every waiting warm or cold partner is marked as notified, and each of their managers gets `digest_sent`; with nothing waiting, `digest_sent skipped` |
| `make demo-partner-outage` | a Telegram outage during a hot application | the first attempt fails, one alert, the retry succeeds: 5 checks (see [Failures](#failures)) |
| `make demo-partner-ai-check` | needs the Claude key: 10 free-text applications with known answers | the journal summary, a table "field: right in N of M", the mismatches, then 5 checks |

More options: `.venv/bin/python -m simulator.demo --help`, for example `partner-stream --count 20 --interval 2`.

Where to look: the spreadsheet, the team group in Telegram, the n8n editor's list of runs, and the journal (`make psql`, then `SELECT logged_at, workflow, entity_id, action, result FROM automation_log ORDER BY id DESC LIMIT 20;`).

To run a scheduled workflow now: `docker compose exec -T -e N8N_RUNNERS_BROKER_PORT=5690 n8n n8n execute --id=ckPartnersDeadln`. The command starts a second n8n inside the container, and its task broker needs a port of its own while the main n8n runs. A run started this way may not deliver its admin alert (see [Known limits](#known-limits)).
