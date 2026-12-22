# Players module

Customer segmentation, RFM, churn risk, win-back campaigns and VIP loyalty for the players of a mobile game.

> Demo on simulated data. Clockwork Kingdoms is a fictional game: every player, payment, manager and message on this page is made up. More about the project in the [README](../README.md).

Every night the database gives each player a stage, a value and a churn risk. In the morning, win-back campaigns go out at 10:00 in each player's own time zone, and a control group shows whether they work. A whale (a player who pays a lot) who is about to leave becomes a task for a person, the VIP manager, instead of a push. After every payment a player may reach a new VIP level and get its reward; the players of the top level get the VIP manager.

It runs on **n8n** (5 workflows), **PostgreSQL** (every rule is an SQL function covered by tests), **Google Sheets** (the settings, the texts, the VIP levels, the VIP manager's list and the campaign results) and **Telegram** (tasks, reminders and a daily summary for the team, alerts for the admin). This module uses no AI.

The rules live in the database. Stage, value, RFM, churn risk, the choice of campaign, the control group, the effect and the VIP levels are SQL functions in `db/functions/players.sql`, and so are the texts of the team's messages. n8n runs these functions on a schedule or on a webhook, passes them the tabs of the sheet, writes the results back to the sheet and sends the messages. Its own nodes check the input, choose a branch, build queries and escape the texts for Telegram.

**Contents:** [Problem](#problem) · [How it works](#how-it-works) · [Segments](#segments) · [Campaigns](#campaigns) · [Measuring the effect](#measuring-the-effect) · [VIP levels](#vip-levels) · [Failures](#failures) · [Data](#data) · [Run the demos](#run-the-demos)

## Problem

- Every player gets the same messages.
- The studio learns too late that a player is leaving.
- The most valuable players get no personal attention.
- Nobody tries to bring back the players who left.

| Problem | What the module does |
|---|---|
| The same messages for everyone | Every night each player gets a stage, a value and a churn risk. Each campaign is meant for one group of players and goes out in the player's own language, at 10:00 in their time zone. |
| Leaving noticed too late | The churn risk compares each player with their own usual play, so a player who stops is noticed within days, long before 14 days of absence make them "sleeping". A whale at risk becomes a task for the VIP manager the same morning. |
| Valuable players without attention | VIP levels with a reward after every payment. The top level gets a personal VIP manager: a "New VIP" message, a work list and a reminder after 2 days without contact. |
| Nobody brings back those who left | The comeback gift and the favourite pack offer go out on their own, once per departure, with a control group that measures whether they work. |

## How it works

### A night and a morning, step by step

Three made-up players show one night and one morning of the module. BrassDuke and GoldenCog7 are built like the players of two demos, `make demo-whale-leaving` and `make demo-vip-level-up`. The messages below are real ones from 22 December 2026, from runs of those demos and of the workflows, so they carry the nicknames the demos gave: BrassDuke and GoldenCog. The hours are those of the schedule.

**03:00, the Night.** "Players · Night" first asks whether the game data is fresh: on 22 December the last session was at 01:58, an hour before. Then `recalculate_segments()` writes a row for each player into `player_segments` for the day: stage, value, RFM and churn risk. That night it counted 13,625 players: 1,051 `new`, 7,613 `churned`, 2,449 `sleeping`, 371 `at_risk` and 2,141 `active`; 18 of them were whales.

- **RustyRaven** (ro, Romania, Android, pushes on) registered 40 days ago, last played 15 days ago and has never paid. Their stage is `sleeping` and their value `non_payer`.
- **BrassDuke** (ru, Kazakhstan) played twice a day for weeks and paid $249.95 in the last 30 days, $549.89 in all: VIP level 4. Six days ago they stopped. Both churn signals fire: in the last 7 days they played fewer than half their usual sessions, and their break is longer than two of their usual breaks. Their stage is `at_risk`, their value `whale` and their churn risk `high`.

Then the Night takes in what the VIP manager wrote into the `VIP players` tab (`Last contact`, `Notes`) and writes the tab again from the database.

**03:30, the payment check.** "Players · Payment check" looks for players whose VIP level is lower than their payments give. Usually there are none, as on 22 December: the payment webhook has already handled every payment.

**07:00 in Chisinau, 10:00 in Almaty.** "Players · Campaigns" runs every hour and takes the players whose local time has just reached 10:00. BrassDuke is a whale with a high churn risk, so they get no push. Instead the VIP manager, Daria Ceban, gets a task in the team's Telegram group:

```
🐋 Whale at risk · for Daria Ceban (VIP manager)
BrassDuke · ru · KZ · VIP level 4
Paid $249.95 in 30 days, $549.89 in all
Last login 6 days ago. Churn risk: high
No push was sent: please reach out in person.
VIP players: https://docs.google.com/spreadsheets/d/…
```

BrassDuke also joins her work list. After the next Night they show in the `VIP players` tab with "Whale at risk since …" in the `Open task` column, until she writes the date of a contact.

**10:00 in Chisinau, 10:00 in Bucharest.** RustyRaven is a sleeping non-payer with pushes on, so the comeback gift fits them. A hash of their id, the campaign and the date of their last session puts them in the main group, and `player_messages` gets a push in Romanian:

```
Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale.
```

Another sleeping player whose hash falls into the control group gets the same row with the channel `none`: written, never sent.

**11:00, the daily results.** "Players · Daily results" measures the campaign weeks that are ready, writes the `Campaign results` tab again and sends the studio head, Mihai Rotaru, the results of yesterday and of the last measured week:

```
📣 Player campaigns · for Mihai Rotaru (studio head)
Yesterday, Dec 21:
• Comeback gift: 127 pushes, 9 in the control group
• Favourite pack: 2 pushes, 0 in the control group
Last measured week, Dec 7–13:
• Comeback gift: 10.6% came back with a push, 3.4% without → +7.2 pp (802 and 89 players)
• Favourite pack: too few players to measure (control group 2, needs 30)
Example push (ru): Мы скучаем! Заходите в игру: вас ждут 200 кристаллов.
```

**A payment.** GoldenCog7 (en, US) has paid $479.89 in all: VIP level 3, Gold. They buy `crystals_huge` for $49.99. The game tells n8n about the payment, and "Players · VIP level" sees $529.88 in all, which reaches the $500 of level 4, Platinum. It answers the game at once, before any message. Then:

- `vip_history` gets a row "3 → 4, reward 3,000 crystals";
- `player_messages` gets a congratulation in their language, outside the 7-day limit of the campaigns;
- they get the VIP manager and join her list, which the `VIP players` tab shows after the next Night;
- Daria Ceban gets a message in the team group:

```
👑 New VIP · for Daria Ceban (VIP manager)
GoldenCog · en · US reached VIP 4 Platinum: $529.88 paid in all
Reward: 3000 crystals and a congratulation push (en)
Please say hello within 2 days.
VIP players: https://docs.google.com/spreadsheets/d/…
```

If no contact date is in the tab 2 days later, the 11:00 run reminds her. A reminder has this form:

```
⏰ VIP reminder · for Daria Ceban (VIP manager)
{nickname} (VIP level {level}) has had no contact for {days} days.
VIP players: https://docs.google.com/spreadsheets/d/…
```

In the demo one Telegram group stands for the whole team, so each message starts with whom it is for.

![The team group after the demos: the daily summary, the whale task and the New VIP message](img/players-telegram.png)

![The VIP players tab after the demos and a run of the Night: BrassDuke's open task, the new VIPs GoldenCog and GoldenCog2](img/players-vip-tab.png)

### The whole picture

```mermaid
flowchart LR
  GAME[Game: make live, the demos]
  DB[(PostgreSQL: game data and SQL rules)]
  TABS[Sheet tabs: Settings, Campaigns, VIP levels]
  NIGHT[Night, 03:00]
  PC[Payment check, 03:30]
  VIP[VIP level]
  CAMP[Campaigns, every hour]
  DAILY[Daily results, 11:00]
  VT[Sheet tab: VIP players]
  CR[Sheet tab: Campaign results]
  TEAM[Telegram: team group]
  ADMIN[Telegram: admin]
  ERR[Error alert: any failed run]

  GAME -->|sessions, payments| DB
  GAME -->|a payment, by webhook| VIP
  PC -->|missed level-ups| VIP
  TABS -->|rules, texts| NIGHT
  TABS --> CAMP
  TABS --> VIP
  TABS --> PC
  TABS --> DAILY
  NIGHT -->|segments| DB
  CAMP -->|pushes, control rows, whale tasks| DB
  VIP -->|level, reward, congratulation| DB
  DAILY -->|measured weeks| DB
  VT -->|contacts, notes| NIGHT
  NIGHT -->|the list| VT
  DAILY -->|weeks| CR
  CAMP -->|whale tasks| TEAM
  VIP -->|New VIP| TEAM
  DAILY -->|summary, reminders| TEAM
  NIGHT -->|stale data| ADMIN
  ERR --> ADMIN
```

### The workflows

| File in `workflows/` | Name in n8n | Starts | What it does |
|---|---|---|---|
| `players-night.json` | Players · Night | every night at 03:00 | checks that the game data is fresh and recalculates the segments of the day; then takes the VIP manager's edits into the database and writes the `VIP players` tab again. On stale data it alerts the admin and recalculates nothing, so the campaigns wait, but it still takes in her edits and writes the tab |
| `players-payment-check.json` | Players · Payment check | every night at 03:30 | finds the players whose level is lower than their payments give and runs VIP level for each |
| `players-vip.json` | Players · VIP level | `POST /webhook/player-payment`; called by Payment check | one payment: the level, the reward and the congratulation; at the top level, the VIP manager and the "New VIP" message |
| `players-campaigns.json` | Players · Campaigns | every hour at :00 | the campaigns of the players whose campaign hour has come: pushes, control rows and tasks about whales at risk |
| `players-daily.json` | Players · Daily results | every day at 11:00 | measures the weeks that are ready, writes the `Campaign results` tab, sends the summary of yesterday and the due VIP reminders |

Times are studio time (Europe/Chisinau). All but VIP level also have a "Run now" trigger, so they can be started from the n8n command line; the "Run now" of Campaigns takes every player whose campaign hour has come today. All five name "System · Error alert", the error workflow of the Partners module, for their failed runs. The workflows are JSON files in `workflows/`, deployed and exported like those of the Partners module ([Workflows as code](partners.md#workflows-as-code)).

### In the n8n editor

**Players · Night.** At 03:00 it asks `game_data_fresh()` and, with fresh data, `recalculate_segments()`; with stale data it sends the admin an alert instead. Either way it then reads the `VIP players` tab, takes the manager's edits in with `vip_sync_contacts()`, clears the tab and writes it again from `vip_players_rows()`.

![Players · Night in the n8n editor](img/players-night.png)

**Players · Payment check.** At 03:30 it reads the `VIP levels` tab, finds the players behind with `vip_missed_level_ups()` and runs VIP level for each with their latest payment, one at a time, 7 seconds apart.

![Players · Payment check in the n8n editor](img/players-payment-check.png)

**Players · VIP level.** One payment per run, from the game's webhook or from the payment check. It checks the payment id, reads the `VIP levels`, `Campaigns` and `Settings` tabs and calls `vip_after_payment()`. The game gets its answer at once; a new VIP then gets the "New VIP" message.

![Players · VIP level in the n8n editor](img/players-vip.png)

**Players · Campaigns.** Every hour at :00 it reads the `Settings` and `Campaigns` tabs and calls `plan_campaigns()`, which writes the pushes and the control rows. It sends the tasks about whales at risk to the team group one at a time. Before the Night has run, it only logs `campaigns_waiting`.

![Players · Campaigns in the n8n editor](img/players-campaigns.png)

**Players · Daily results.** At 11:00 it measures the weeks that are ready with `evaluate_campaigns()`, writes the `Campaign results` tab again, sends the summary from `campaign_day_summary()`, then the due VIP reminders one at a time.

![Players · Daily results in the n8n editor](img/players-daily.png)

## Segments

Every night at 03:00 `recalculate_segments()` writes a row for each player into `player_segments` for the studio day: stage, value, RFM and churn risk. A second run on the same day replaces that day's rows; the other days stay. Only what happened before the run counts, so any past night can be recalculated: `make backfill` does this for the last 30 days of the history.

### Stage

The first that fits, in this order:

| Stage | Who |
|---|---|
| `new` | registered less than 7 days ago |
| `churned` | 30 days or more without playing |
| `sleeping` | 14 days or more without playing |
| `at_risk` | a high churn risk (see [Churn risk](#churn-risk)) |
| `active` | everyone else |

The order goes from facts to guesses. A new player has no habits yet to be judged by, so they are `new` whatever they do. Days without playing are a fact, so they come next, the longer absence first: 40 days away is also 14 days away. The churn risk is a guess, so it decides only for players who still play. Each player gets exactly one stage.

### Value

| Value | Who |
|---|---|
| `whale` | paid $100 or more in the last 30 days (`whale_usd_30d` in the `Settings` tab) |
| `payer` | has paid at least once |
| `non_payer` | has never paid |

Money is always successful payments, before the store's fee. A whale is about now: what the player paid in the last 30 days. Their VIP level is about all time (see [VIP levels](#vip-levels)).

### RFM

Only payers get RFM: three scores from 1 to 5.

- **R, recency:** days since the last payment. Fewer days score higher.
- **F, frequency:** payments in the last 90 days.
- **M, money:** money paid in the last 90 days.

A score is the fifth of the payers a player falls into: 1 plus 5 times their percentile rank among the payers, rounded down, and 5 for the top value. Equal values share a rank, so they share a score. For example, five payers with 1, 1, 2, 3 and 8 payments in 90 days get the F scores 1, 1, 3, 4 and 5.

Then the group, the first that fits:

| Group | Scores |
|---|---|
| `champions` | R ≥ 4 and F ≥ 4 |
| `at_risk` | R ≤ 2 and F ≥ 3 |
| `loyal` | F ≥ 4 |
| `hibernating` | R ≤ 2 and F ≤ 2 |
| `regular` | everyone else |

The RFM group `at_risk` is about money: a player who used to buy often and has not bought for a while. The stage `at_risk` is about play.

### Churn risk

Each player is compared with their own usual play, not with other players: a player who plays once a week is not at risk after 4 days away, a player who plays every day may be. There are two signals.

- **Drop.** In the last 7 days they played fewer than half the sessions of their usual week. Their usual week comes from their sessions in the 4 weeks before those 7 days, or in a shorter time for a younger player, but never less than a week.
- **Break.** They have been away longer than two of their usual breaks between days with play, and more than 3 days. Their usual break is the median break of the last 35 days.

Both signals give `high`, one gives `medium`, none gives `low`. New players get no churn risk, because they have no usual play yet, and neither do churned ones, because they are already gone. Sleeping players keep theirs: the task about a whale at risk depends on it.

BrassDuke of `make demo-whale-leaving` played twice a day. In the 4 weeks before the last 7 days they played 56 times, 14 a week; in the last 7 days, twice. 2 is fewer than half of 14: the drop signal. They played every day, so their usual break is 1 day, and they have been away for 6 days: more than two usual breaks and more than 3 days, the break signal. Both signals: `high`.

## Campaigns

### Who gets what

The `Campaigns` tab holds three campaigns and the congratulation after a VIP level-up:

| Campaign | Who | Offer | Goal |
|---|---|---|---|
| `comeback_gift` | sleeping non-payers: 14 to 29 days without playing | 200 crystals | came back within 7 days |
| `favourite_pack` | payers, whales included, whose last purchase was 60 or more days ago | 30% off the pack they bought most often | bought within 7 days |
| `whale_at_risk` | whales with a high churn risk | a task for the VIP manager, no push | not measured |
| `vip_level_up` | players who reached a new VIP level | the reward of the level | not measured |

The tab holds the texts too, in Russian, Romanian and English, with placeholders: `{gift}`, `{pack}`, `{discount}`, `{level}` and `{reward}`. The English comeback gift says "We miss you! Come back to the game: {gift} crystals are waiting for you." A typo in a placeholder, such as `{gfit}`, stops the run with an error that names the campaign and the column, so a broken text never reaches the players.

### The rules

- **Pushes go only to players who allow them, in their own language** (Russian, Romanian or English). The whale task is for the VIP manager, so it does not need the player's pushes, and it is written in English.
- **At most one campaign message in 7 days** (`message_gap_days`). Control rows and whale tasks count; VIP congratulations do not. A control player counts because their row is a message for the evaluation: if they got another campaign 3 days later, their comeback could no longer be compared fairly.
- **Each campaign once per departure.** The key `cycle_key` is the date of the last session before the player left (comeback gift, whale task) or of the last purchase (favourite pack). The database keeps one row per player, campaign and key (`UNIQUE (player_id, campaign, cycle_key)`), so a second run cannot write it twice. A player who comes back and leaves again has a new key.
- **One campaign per player at a time,** the first that fits: whale at risk, then favourite pack, then comeback gift.
- **Not today's players.** Nobody who played today gets a comeback gift or a whale task, and nobody who bought today gets the favourite pack. The segments are from 03:00, and a player who played at 08:00 should not get "We miss you!".
- **At the player's hour.** Campaigns go out at `campaign_local_hour`, 10:00, in the player's own time zone. The workflow runs every hour at :00 and takes the players whose 10:00 has begun within the last hour. In studio time in winter that is 07:00 for Almaty and Tashkent, 10:00 for Chisinau and Bucharest, 11:00 for Berlin and Warsaw, 12:00 for London and 17:00 for New York. "Run now" takes everyone whose 10:00 has already come today; the demos use it.
- **Only after the Night.** A player needs a segment of the day. Before the Night has run, a run plans nothing and logs `campaigns_waiting`.

### The control group

10% of the players a push campaign picks (`control_share_pct`) form its control group: their row is written with the channel `none` and `is_control = true`, and no push goes out. The effect of a campaign is the difference between the two groups (see [Measuring the effect](#measuring-the-effect)).

A hash decides who is in the control group, not a random number. A player is in it when a hash of their id, the campaign and the `cycle_key` falls below 10 out of 100. So the answer is the same on every run, a retry included; nothing the player does changes it; and a test can check it.

The whale task has no control group. Whales are few, and each one is too valuable to risk in a test of whether a call helps.

## Measuring the effect

Every day at 11:00 "Players · Daily results" measures the campaign weeks that are ready and keeps their counts in `campaign_results`.

- **By week, not by day.** A week runs Monday to Sunday, studio time. A day is too small: with 10% in the control group, a campaign that writes 100 messages a day has about 10 control players a day, and one of them coming back moves their share by 10 points. A week of such days has about 70. On 21 December the comeback gift wrote 127 pushes and 9 control rows, and its full weeks in the table below have 61 to 89 players in the control group.
- **When it is ready.** A week is measured when its last message has had its 7 days: 14 days after its Monday, and only once the game data reaches that far. A measured week does not change.
- **Each campaign has its own goal.** The comeback gift worked if the player came back to the game within 7 days of the message. The favourite pack worked if they bought something within 7 days: many of these payers still play, and the point is to bring them back to buying. The whale task and the VIP congratulation are not measured.
- **The effect** is the share that reached the goal with a push minus the share in the control group, in percentage points. Both shares are rounded to one decimal first, so the numbers the team reads add up, for example 12.4% − 5.3% = +7.1 pp.
- **Too few players.** With fewer than 30 players in the control group, one player more or less moves its share by more than 3 points, so the row says "too few players to measure" instead of an effect. The favourite pack picks few players, so its weeks usually say this: in the table below its control group has 0 to 3 players a week.

**The effect in the history is simulated.** Made-up players cannot be persuaded by anything, so `make backfill` simulates their answer. After a comeback gift push a player comes back within 7 days with a chance of 12%, without the push with a chance of 5%; for the favourite pack the chances to buy are 10% and 4% (`CAMPAIGN_RESPONSE` in `simulator/config.py`). The evaluation does not know these numbers. It only compares the players who got the push with the control group, and finds the difference that was built in, about +7 points for the comeback gift, within the error of a sample. In the generated history a player who left never comes back on their own, so the comeback gift's effect comes from the simulated answer alone. The favourite pack's goal, a purchase, can also be reached by purchases the history already has. There is no real effect in made-up data: what this page shows is the method. The control group separates the effect of a campaign from the players who would have come back anyway.

Two more things to know when reading the table:

- **The first week of the history is bigger than the others.** On the first of the 30 replayed days the gift goes to every player who is asleep by then, as if the automation was switched on that day. After that it goes only to the players who fall asleep each day. In the table below the week of 16 November holds only that first day, Sunday 22 November, and still has the most: 1,411 pushes and 179 in the control group, against 598 to 802 pushes in the full weeks after it.
- **Single weeks wander around the +7 points that were built in, often by up to 5 points either way.** That is the error of a sample of a few hundred players, not a bug. On 13 test histories the weeks averaged +7.6 points; in the table below the comeback gift's weeks give +3.6 to +10.1.

The `Campaign results` tab on 22 December 2026:

| Campaign | Week | Goal | Sent | Control | Reached goal with push, % | Reached goal in control, % | Effect, pp | Evaluated |
|---|---|---|---|---|---|---|---|---|
| Comeback gift | 2026-11-16 | came back | 1411 | 179 | 11.4 | 7.8 | 3.6 | 2026-11-30 11:00 |
| Comeback gift | 2026-11-23 | came back | 605 | 61 | 10.1 | 0 | 10.1 | 2026-12-07 11:00 |
| Favourite pack | 2026-11-23 | bought | 21 | 3 | 4.8 | 33.3 | too few players to measure | 2026-12-07 11:00 |
| Comeback gift | 2026-11-30 | came back | 598 | 74 | 12.2 | 8.1 | 4.1 | 2026-12-14 11:00 |
| Favourite pack | 2026-11-30 | bought | 17 | 0 | 17.6 |  | too few players to measure | 2026-12-14 11:00 |
| Comeback gift | 2026-12-07 | came back | 802 | 89 | 10.6 | 3.4 | 7.2 | 2026-12-21 11:00 |
| Favourite pack | 2026-12-07 | bought | 16 | 2 | 18.8 | 50 | too few players to measure | 2026-12-21 11:00 |

## VIP levels

After every payment, the player's successful payments over all time, before the store's fee, give their VIP level. The levels and their rewards are rows of the `VIP levels` tab:

| Level | Name | From | Reward |
|---|---|---|---|
| 1 | Bronze | $10 | 100 crystals |
| 2 | Silver | $50 | 300 crystals |
| 3 | Gold | $200 | 1,000 crystals |
| 4 | Platinum | $500 | 3,000 crystals |

- **All time, not 30 days.** A level rewards everything the player has paid. What they paid lately is the other measure, the value `whale`.
- **Levels never go down.** If the team raises a threshold in the sheet, players who already reached the level keep it.
- **A jump pays every level passed.** A player who has paid $4.99 and then buys the $49.99 pack has $54.98 in all: they go from level 0 to 2 and get the rewards of Bronze and Silver, 400 crystals.
- **One level-up, one transaction.** It writes the `vip_history` row with the reward, the new level in `players.vip_level`, a congratulation in the player's language and, at the top level, the VIP manager. The congratulation goes out as a push, or is only written (channel `none`) when the player has turned pushes off, and the 7-day limit of the campaigns does not apply to it.
- **The top level gets the VIP manager** named in `vip_manager` of the `Settings` tab. The player joins her list, `vip_players`, and she gets the "New VIP" message. The `VIP players` tab shows them from the next Night on. If her list has no contact date for them 2 days later (`vip_contact_days`), the 11:00 run sends her one reminder.

### The VIP manager

Some game studios give their biggest spenders a personal manager: a person at the studio who keeps in touch with them. At Zynga, the publisher of FarmVille and Words With Friends, VIP players get regular check-ins from personal account managers, who help with technical problems and keep detailed notes on the players' preferences ([The New York Times, as published by The Star](https://www.thestar.com.my/tech/tech-news/2026/01/22/the-secretive-vip-programmes-that-keep-gamers-spending)). One of the people who built Zynga's VIP programme gives the reason in the article: keeping big spenders is essential in mobile games, where roughly 90% of the revenue can come from less than 5% of the players.

In the demo the automation decides who needs a person and when: it sends the task about a whale at risk, the "New VIP" message and the reminder, and it keeps her list in the `VIP players` tab. The contact itself happens outside the system: the manager writes its date into `Last contact`, and anything worth keeping into `Notes`. In the history of `make backfill` these dates are made up. She "contacts" each new VIP and each whale with a task 1 or 2 days later, and nobody is sent anything. The needs of the history's last day or two are still waiting for her, so the demo has an open task and a reminder to show.

### The payment webhook and the nightly check

The game writes each payment to the database first, then sends `POST /webhook/player-payment` with `{"payment_id": N}` and a secret `X-Game-Token` header. In the demo the game is the simulator: `make live` and `make demo-vip-level-up`. The message only says "look at payment N".

"Players · VIP level" calls `vip_after_payment()` and answers the game at once, before any Telegram message: the game needs only the level, and it is already saved.

| Answer | When |
|---|---|
| `200` with the result: found, changed, the player, the old and the new level, the reward, whether a push went out, whether the player is a new VIP | a known payment; never with the VIP manager's text and its sheet link |
| `404` `{"error": "no such payment"}` | no payment with this id |
| `400` `{"error": "payment_id must be a positive whole number"}` | the id is missing or not a positive whole number |
| `403` with n8n's text `Authorization data is wrong!` | the `X-Game-Token` header is wrong or missing |

A payment reported twice changes nothing the second time. The level is a function of all the player's successful payments. The player's row is locked while the level is worked out, so two webhooks of one player run one after the other. The congratulation and the list row have unique keys. `make demo-vip-level-up` reports the same payment twice and checks that the second time adds no row.

A webhook can be lost, for example while n8n is down, so the payments themselves are the source of truth. Every night at 03:30 "Players · Payment check" finds the players whose level is lower than their successful payments give and runs VIP level for each with their latest payment. No list of handled payments is needed, and a second check repeats nothing.

## Failures

- **Up to 3 tries.** Every database, Google Sheets and Telegram node makes up to 3 tries, 2 seconds apart.
- **One alert per failed run.** All five workflows name "System · Error alert" as their error workflow. A run that still fails sends the admin one Telegram message: the workflow, the step, the reason and a link to the run (the same alert as in the [Partners module](partners.md#failures)).
- **Messages one at a time.** Whale tasks and VIP reminders go out one at a time, 3.1 seconds apart: Telegram lets a bot send about 20 messages a minute to a group. A message that Telegram refuses after 3 tries does not stop the others. The journal gets `whale_task_failed` or `vip_reminder_failed` with the reason, the bot's token cut out, and the loop goes on. At the end the run fails, which sends the one alert. A reminder that was not sent stays unmarked and goes out at 11:00 the next day. A whale task is saved before it is sent, so it is not sent again; the `VIP players` tab shows it under `Open task` after the next Night.
- **Fresh game data, 36 hours.** The Night first asks `game_data_fresh()` whether there was a session in the last 36 hours. Without one, every player would soon look gone, and the morning would send hundreds of pushes on data that stopped coming. So on stale data the Night sends the admin an alert, logs `stale_data` and recalculates nothing; the campaigns wait, and each hourly run logs `campaigns_waiting`. Then it still takes in the VIP manager's edits and writes the `VIP players` tab, so her contacts reach the database and a new VIP shows in the tab. The alert has this form:

  ```
  🚨 Automation alert · for admin
  Players · Night: no new game data since {Mon D, HH:MM}. Segments were not recalculated, so the campaigns wait.
  Run make backfill or make live.
  ```

  What to do: run `make backfill`, which writes a new history that ends yesterday, or keep `make live` running.

What was accepted is not lost:

- A payment is in the database before n8n hears of it. If the webhook is lost or fails, the payment check raises the level at 03:30.
- The game gets its answer before the "New VIP" message. If Telegram refuses that message, the level, the reward, the congratulation and the list row are already saved; the admin gets an alert, and the reminder after 2 days without a contact still comes.
- The Night takes the VIP manager's edits into the database before it clears the `VIP players` tab. If clearing or writing the tab fails, the next run writes it again from the database.

### Known limits

**Messages**

- **Pushes are not really sent.** A push is a row in `player_messages` with the channel `push`; a real game would hand it to a push service.
- **A message Telegram refuses after 3 tries is not sent again,** if it is a whale task, a "New VIP" message or an admin alert. It shows in the journal (`whale_task_failed`, or the alert of the failed run), and a whale task stays under `Open task` in the `VIP players` tab.
- **A lost database reply can lose a run's messages.** This is rare: the plan of the campaigns or a level-up is saved, but its reply does not reach n8n. The retry then finds nothing new, and that run's whale tasks or "New VIP" message do not go out.

**Timing**

- **The hourly run reaches a time zone only when its 10:00 comes after the 03:00 Night** of the studio day. All the game's time zones, from New York to Almaty, are fine; "Run now" reaches everyone.
- **A failed or missed hourly run delays its players by a day,** not more: the next run looks back only one hour. The "Run now" of Campaigns makes up for it the same day.
- **If the Night does not run,** for example while n8n is down at 03:00, the campaigns wait all day, and no alert says so. Run the Night, then the "Run now" of Campaigns.
- **Before the Night, each hourly run logs `campaigns_waiting`.** Three such rows, at 00:00, 01:00 and 02:00, are normal every night.

**Stale data**

- **While the game data is stale** (no session for 36 hours), the segments are not recalculated, the campaigns wait, the admin gets an alert every night, and the 11:00 summary says "No campaign messages".
- **Between demos,** stop the stack with `make down`, or run `make backfill` before the next demo.
- **`make live` started days after the history ended** makes the data fresh again, and the next morning acts on the gap: many players look at risk at once. Run `make backfill` first if the history ended more than a day ago.

**History and live mode**

- **The history does not congratulate VIP level-ups.** `make backfill` gives the levels without any messages.
- **`make live` does not simulate an answer to the campaigns,** so a week with live days shows a smaller effect.
- **`make live` adds no new players** (stage 4 will). More than 6 days after the last `make backfill`, the "all five stages" check of `make demo-night-and-morning` fails: nobody is `new`.
- **`make backfill` and the demos read the templates in `sheets/players/`,** not the real sheet. If the team changes the VIP thresholds in the real sheet, the next 03:30 check may move players up to match, and `make demo-vip-level-up` still expects the template's numbers.
- **`make backfill` removes the VIP manager's contacts and notes.** It replaces the players, and their list rows with them; the next Night writes the tab again without them. It is the one path that removes her edits.

**The sheet**

- **Write whole numbers, as the templates do.** A comma reads as a thousands separator: "0,5" in `Settings` is 5, and "49,99" in `VIP levels` is 4999.
- **`campaign_local_hour` and the `Days` of `favourite_pack` have no range check:** 10.5 is rounded.
- **A duplicate row in `Settings` or `Campaigns` is not an error:** one of the two wins, without a warning.
- **In `VIP players`, format `Notes` as plain text:** otherwise Sheets turns "50%" into 0.5. `Last contact` must be a date Sheets recognises or one of the text forms in [Data](#data); anything else is ignored and the old date stays, but the note of the row is still taken. A row with another player's nickname is ignored.
- **While the sheet cannot be read, every payment webhook fails** with an alert, and the game gets an error answer. The payment check raises the levels once the sheet can be read again.

**The VIP list**

- **A whale put on the list by a task stays on it,** even after they stop paying. The reminder comes once per player on the list, for a new VIP and for a whale task alike.
- **A contact written between 03:00 and 11:00 on the day of a reminder does not stop that reminder:** the Night read the tab before it was written.
- **If writing the `Campaign results` tab fails after 3 tries,** the run stops before the summary and the reminders. The admin gets the alert, and the "Run now" of Daily results makes up for it.

**Runs started by hand**

- **A run started with `n8n execute`, as the demos do, may not deliver its alert when it fails:** the command can end before the alert has finished. The demo stops and prints the error in the terminal.

**Cosmetic**

- **The whale task's "Paid … in 30 days" is counted at the campaign hour,** and the value `whale` at 03:00, so the two can differ a little.
- **A lone payer, or payers who are all equal, get the RFM group `hibernating`.**

## Data

### PostgreSQL

The migration `db/migrations/0002_players.sql` adds two tables, `vip_players` and `campaign_results`, their indexes and the rights n8n needs. The other tables of the module were in the game database from the start (`db/schema.sql`). `db/functions/players.sql` holds every rule as an SQL function, covered by the tests in `tests/test_players_*.py`.

| Table | What it holds | Written by | Read by |
|---|---|---|---|
| `player_segments` | per day and player: stage, value, R, F and M scores, RFM group, churn risk | Night; `make backfill` for 30 days | Campaigns, the `VIP players` tab |
| `player_messages` | campaign, `cycle_key`, channel (`push`; `none` for the control group and for a congratulation to a player with pushes off; `telegram_demo` for a whale task), language, text, control or not, time | Campaigns, VIP level; `make backfill` | the 7-day limit, the evaluation, the daily summary |
| `vip_history` | every level-up with its reward | VIP level; `make backfill` (without messages) | people, the demos |
| `players.vip_level` | the current level | VIP level; `make backfill` | everything about VIP |
| `vip_players` | the VIP manager's list: manager, on the list since, last contact, notes, when the reminder went out | VIP level (top level), Campaigns (whale task), Night (her edits), Daily results (reminders); `make backfill` | Night (the tab), Daily results (reminders) |
| `campaign_results` | campaign, week, goal, pushes sent, control rows, how many reached the goal in each group, when it was measured | Daily results; `make backfill` | the `Campaign results` tab, the daily summary |
| `app_settings` | new keys: the id of the "Players and reports" sheet and the gid of its `VIP players` tab | `make n8n-setup`, from `.env` | every workflow of the module |
| `automation_log` | one row per important step: time, workflow, what it worked on, action, result, error | every workflow | people; the demos, to check themselves |

What each function writes:

| Function | Called by | Writes |
|---|---|---|
| `game_data_fresh()` | Night | nothing: whether there was a session in the last 36 hours, and the alert's text |
| `recalculate_segments()` | Night; `make backfill` | the day's rows of `player_segments` |
| `plan_campaigns()` | Campaigns; `make backfill` | `player_messages`; `vip_players` for a whale task |
| `evaluate_campaigns()` | Daily results; `make backfill` | `campaign_results` |
| `campaign_results_rows()`, `campaign_day_summary()` | Daily results | nothing: the rows of the tab and the summary's text |
| `vip_after_payment()` | VIP level | `vip_history`, `players.vip_level`, the congratulation in `player_messages`, `vip_players` at the top level |
| `vip_missed_level_ups()` | Payment check | nothing: who is behind, with their latest payment |
| `vip_sync_contacts()` | Night | `last_contact` and `notes` of `vip_players`, from the tab |
| `vip_players_rows()` | Night | nothing: the rows of the tab |
| `vip_reminders_due()`, `mark_vip_reminded()` | Daily results; `make backfill` | when the reminder went out, in `vip_players` |
| `vip_backfill()` | `make backfill` | `vip_history`, `players.vip_level`, `vip_players`; no messages |

n8n works in the database as the role `n8n_app`. For this module it may also add and delete the rows of `player_segments`, add rows to `player_messages`, `vip_history` and `campaign_results`, add and change rows of `vip_players`, and change one column of `players`: `vip_level`.

Journal actions, by workflow:

- `players-night`: `stale_data` (skipped), `segments_recalculated`, `vip_contacts_synced` ("N updated, M ignored"), `vip_tab_written` (the number of rows);
- `players-payment-check`: `missed_level_ups` (how many);
- `players-vip`: `level_up`, `no_level_change`, `unknown_payment`, `new_vip_sent`;
- `players-campaigns`: `campaigns_planned` or `campaigns_waiting`, then `whale_task_sent` or `whale_task_failed` for each task;
- `players-daily`: `weeks_evaluated`, `results_tab_written`, `summary_sent`, then `vip_reminder_sent` or `vip_reminder_failed` for each reminder.

### Google Sheet "Clockwork Kingdoms — Players and reports"

Five tabs. Their templates are in `sheets/players/`. n8n reads the tabs on every run, so a change in the sheet counts from the next run.

**Settings:** `Setting`, `Value` and `Meaning` belong to people.

| Setting | Value | Meaning |
|---|---|---|
| `whale_usd_30d` | 100 | A whale paid at least this much in 30 days, in $ before the store fee |
| `control_share_pct` | 10 | Share of the chosen players kept as the control group, in % |
| `message_gap_days` | 7 | At most one campaign message per player in this many days |
| `campaign_local_hour` | 10 | Campaigns go out at this hour of the player's local time |
| `vip_manager` | Daria Ceban | Gets the tasks about whales at risk and new VIPs |
| `studio_head` | Mihai Rotaru | Gets the daily campaign results |
| `vip_contact_days` | 2 | A reminder comes when a new VIP had no contact for this many days |

**Campaigns:** `Campaign`, `Enabled`, `Who`, `Offer`, `Days`, `Goal`, `Text ru`, `Text ro` and `Text en` belong to people. A campaign is on when `Enabled` is `yes`, `true` or `1`. The `Days` of `comeback_gift` is empty on purpose: 14 days is the rule of the stage `sleeping`, and a cell that changed nothing would mislead. The 60 `Days` of `favourite_pack` count the studio's calendar days, so a second run on the same day adds nothing.

**VIP levels:** `Level`, `Name`, `From, $` and `Reward, crystals` belong to people. A broken row stops the run with an error that names the level and the column, and so does a level that needs no more money than the one below it: a typo such as 50 for 500 would make a $50 payer Platinum.

**VIP players:** the VIP manager's list, 14 columns. `Last contact` and `Notes` belong to her; n8n writes the rest. Every night n8n first takes her edits into the database, then clears the tab and writes it again, the biggest payers first. So her edits stay, and after `make backfill` the rows of the old history disappear.

| Columns | What they show |
|---|---|
| `Player ID`, `Nickname`, `Language`, `Country` | the player |
| `Level` | the VIP level |
| `Paid in all, $`, `Paid in 30 days, $` | successful payments, before the store's fee |
| `Last login` | the last session, studio time |
| `Churn risk` | from the player's latest segment |
| `Manager`, `VIP since` | who has the player, and since when |
| `Last contact`, `Notes` | the VIP manager's |
| `Open task` | "Whale at risk since …" until a contact on or after that day |

`Last contact` takes a date that Sheets recognises, or text in the form `2026-12-20` or `20.12.2026`. Anything else, a day that does not exist, or a year before 2000 or after 2099 is ignored: the old date comes back into the tab, and the note of the same row is still taken. A row counts only when its `Player ID` and its `Nickname` belong to the same player on the list.

**Campaign results:** n8n writes it every day at 11:00 from `campaign_results`: `Campaign`, `Week` (its Monday), `Goal`, `Sent`, `Control`, `Reached goal with push, %`, `Reached goal in control, %`, `Effect, pp` and `Evaluated`. A measured week never changes. After `make backfill` the weeks of the history appear at the next run.

## Run the demos

### Before the first run

Follow [Run it locally](../README.md#run-it-locally) first. It sets up the database, the Telegram bot and group and the Google service account; this module uses the same ones as the Partners module. Then:

1. Create a spreadsheet named "Clockwork Kingdoms — Players and reports" with five tabs: `Settings`, `Campaigns`, `VIP levels`, `VIP players` and `Campaign results`.
2. Load a CSV file into each tab with File → Import → Upload and "Replace current sheet": `settings.csv`, `campaigns.csv`, `vip_levels.csv`, `vip_players.csv` and `campaign_results.csv` from `sheets/players/`.
3. In `VIP players` and `Campaign results`, freeze the first row. In `VIP players`, format the `Notes` column as plain text.
4. Share the spreadsheet with the service account's email as an Editor, as with the Partners sheet.
5. Put three values into `.env`: the spreadsheet's id (the part of its address between `/d/` and `/edit`) into `PLAYERS_SHEET_ID`, the gid of the `VIP players` tab (the number after `gid=`) into `PLAYERS_VIP_GID`, and a long random string, for example from `openssl rand -hex 32`, into `GAME_WEBHOOK_TOKEN`.
6. Run `make migrate`, then `make backfill`. The backfill writes the history with this module's data and ends with a `Players:` line. On 22 December it read:

   ```
   Players: 30 days of segments; VIP 1+ 169, 2+ 85, 3+ 23, 4+ 12; 4,260 pushes, 489 in control groups, 8 tasks for the VIP manager; 4 campaign weeks measured
   ```

7. Run `make n8n-setup` and `make n8n-deploy`. The `Credentials:` line of `make n8n-setup` must now name six, `Game webhook token` among them. If `PLAYERS_SHEET_ID` or `PLAYERS_VIP_GID` is empty, the line `empty settings:` above it names `players_sheet_id` or `players_vip_gid`.

   ```
   Credentials: Game database (n8n_app), Partner intake token, Game webhook token, Studio bot, Google service account, Claude API key.
   ```

The game data must be fresh for the demos. The history of `make backfill` ends yesterday, and 36 hours after the last session the Night stops recalculating (see [Failures](#failures)). Run `make backfill` on the day of the demos, or keep `make live` running.

### The demos

The demos run the real workflows in n8n with `n8n execute`, then check in the database what they wrote. Each prints `PASS` or `FAIL` for each check and exits with 0 or 1. They write to the real sheet and send real messages to the team group. The whale and the new VIP are new made-up players on every run, with a nickname nobody has yet: BrassDuke, then BrassDuke2, and so on; GoldenCog, then GoldenCog2.

| Command | What it shows | What it checks |
|---|---|---|
| `make demo-night-and-morning` | the Night, the morning campaigns (twice, with "Run now") and the daily results, at once | 9 checks: a segment of today for every player; all five stages; RFM for every payer and nobody else; today's campaign messages; the control group's share within three standard deviations of 10%; every push to a player who allows pushes, in their language; nobody with two campaign messages within 7 days; the second campaign run added nothing; the daily summary went to Telegram |
| `make demo-whale-leaving` | a new whale who played twice a day for weeks and stopped 6 days ago; then the Night and the campaigns | 5 checks: stage `at_risk`, value `whale`, churn risk `high`; a task for the VIP manager; no push to the whale; the whale on the VIP manager's list; `whale_task_sent` in the journal |
| `make demo-vip-level-up` | a new player with $479.89 paid, level 3, buys `crystals_huge` for $49.99; the game reports the payment, then the same payment again | 7 checks: n8n answered 200 with a level-up; level 3 → 4; a `vip_history` row with 3,000 crystals; a congratulation push in the player's language; the player on the VIP manager's list; `new_vip_sent` in the journal; the second report changed nothing |

Here is a real run of `make demo-whale-leaving`, from 22 December 2026:

```
BrassDuke (ru, KZ, Asia/Almaty) registered 60 days ago and played twice a day until 6 days ago. Paid $249.95 in 30 days, $549.89 in all: VIP level 4.
Running "Players · Night" now (n8n execute)...
Running "Players · Campaigns" now (n8n execute)...
The task for the VIP manager:
  🐋 Whale at risk · for Daria Ceban (VIP manager)
  BrassDuke · ru · KZ · VIP level 4
  Paid $249.95 in 30 days, $549.89 in all
  Last login 6 days ago. Churn risk: high
  No push was sent: please reach out in person.
  VIP players: https://docs.google.com/spreadsheets/d/…
PASS  segment of Dec 22: at_risk, whale, churn risk high
PASS  a task for the VIP manager: whale_at_risk via telegram_demo
PASS  no push to BrassDuke
PASS  BrassDuke is on the VIP manager's list: Daria Ceban
PASS  whale_task_sent ok
players-whale-leaving: PASS (5 checks)
```

`make demo-night-and-morning` ended that morning with these checks:

```
PASS  a segment of Dec 22 for each of 13,625 players
PASS  all five stages: new, active, at_risk, sleeping, churned
PASS  RFM for each of 566 payers and nobody else
PASS  campaign messages of Dec 22: 30, 1 of them from this run
PASS  control group 3.3% of 30 messages, expected 10% ± 16.4%
PASS  every push of Dec 22 went to a player who allows pushes, in the player's language
PASS  no player has two campaign messages within 7 days
PASS  the second run of Campaigns added nothing
PASS  the daily summary went to Telegram: summary_sent ok
players-night-and-morning: PASS (9 checks)
```

and `make demo-vip-level-up` with these:

```
PASS  n8n answered 200 with a level-up
PASS  level 3 -> 4
PASS  vip_history 3 -> 4, reward 3000 crystals
PASS  congratulation push in en
PASS  GoldenCog is on the VIP manager's list: Daria Ceban
PASS  new_vip_sent ok
PASS  the same payment again: no change and no new rows
players-vip-level-up: PASS (7 checks)
```

When a demo stops instead of running:

- `make demo-night-and-morning` and `make demo-whale-leaving` need fresh game data. Without it they stop and say when the last session was.
- They also need the first campaign hour of the day: 10:00 in Almaty, which is 07:00 studio time in winter and 08:00 in summer. Before it, "Run now" would plan nothing, so they stop and say when to run.
- `make demo-night-and-morning` does not start within 5 minutes before a campaign hour: two campaign runs around it would plan different players, and the check that the second run adds nothing would fail without a fault. It says when to run it.
- "All five stages" needs players who registered less than 7 days ago. `make live` adds no new players, so more than 6 days after the last `make backfill` this check fails.
- `make demo-vip-level-up` takes the VIP levels from the template in `sheets/players/`, so it expects the template's thresholds. It also runs on stale game data.

`make demo-night-and-morning` does the morning's work for real: the campaigns of everyone whose 10:00 has come today, and one more daily summary in the team group.

Where to look: the `VIP players` and `Campaign results` tabs of the sheet (the `VIP players` tab changes only when the Night runs: at 03:00, or now with the command below), the team group in Telegram, the list of runs in the n8n editor, and the journal (`make psql`, then `SELECT logged_at, workflow, entity_id, action, result FROM automation_log WHERE workflow LIKE 'players-%' ORDER BY id DESC LIMIT 20;`).

To run a scheduled workflow now: `docker compose exec -T -e N8N_RUNNERS_BROKER_PORT=5690 n8n n8n execute --id=ckPlayersNightly`, or `ckPlayersPayChck`, `ckPlayersCampgns`, `ckPlayersDailyRs`. The command starts a second n8n inside the container, and its task broker needs a port of its own while the main n8n runs.

### Live mode

`make live` plays the game in real time, in a terminal of its own, until Ctrl+C. The players who played in the last 7 days keep playing at their usual rate, 20 times faster; `make live SPEED=50` makes it 50 times. Payers pay about as often per session as in their history and buy the packs they bought before. Each payment is saved first, then reported to the payment webhook, as a real game would do. The terminal shows a line for each session, for each payment with n8n's answer, and for each level-up. Ctrl+C prints the totals.

```
live: 20x speed, 2,466 players who played in the last 7 days, 296 of them payers. Ctrl+C to stop.
08:32:15  session   SteamKnight413 (ro, RO)    11 min
08:32:16  session   RoyalForge968 (ru, UZ)     15 min
08:32:16  session   SteamRaven234 (ru, UZ)     30 min
08:32:18  session   SteamLancer875 (ru, UZ)    17 min
08:32:18  session   GrimSpring568 (en, PL)     16 min
…
08:33:22  payment   RoyalCog829 (ro, RO)       crystals_small $4.99 -> n8n 200
…
live: stopped after 1 min: 91 sessions, 1 payment, 0 level-ups
```

If n8n does not answer, the payment stays in the database, its line says `n8n unreachable (the nightly check will catch it)`, and the 03:30 check raises the level. There are no new installs, stage 4 adds them, and no catch-up of the days since the history ended.
