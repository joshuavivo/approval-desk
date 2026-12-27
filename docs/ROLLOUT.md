# Putting the game online

**Where it is now: stage 1.** It runs on one computer. Nothing here is online yet.

Letting strangers type to an AI you pay for has two risks: the bill, and what they type. So it goes out in steps. Each step has something that must be true before it starts, and a way back.

| Stage | Who can play | Must be true first | Way back |
|---|---|---|---|
| 1. This computer | Me | All tests pass. `make mutations` breaks 117 hand-picked lines one at a time, and a test fails for each | Stop the program |
| 2. Online, not shared | Me | The checks under "Before stage 2" | Delete the service. It holds nothing to keep |
| 3. A few people | People I send the link to | 10 full games with the hosted AI: real cost under the worst case, all three endings seen | Take the link down, or turn the AI off |
| 4. Public | Anyone | A week at stage 3 with no refund without a signature, no day over budget, no unexplained error | Turn the AI off. The game still works without it |

## What limits the bill

The daily and hourly numbers live in the database, so a restart does not reset them. A message is counted at its worst case *before* it starts, and corrected afterwards.

| Limit | Set to |
|---|---|
| Money for the AI, per day | $2 |
| Messages to the AI, per day | 500 |
| One visitor | 3 per game, 12 an hour, 20 a day |
| One wider network (IPv6) | 60 a day |
| One message, worst case | 8 AI calls, under 4 cents with Claude Haiku 5.5 at the prices of 2026-12-26 |
| At the same time | 4 being answered, 40 waiting |

When a limit is reached the page says so, and the visitor can still play the boss against a scripted stand-in, which costs nothing. The page never calls the stand-in an AI.

These are the program's own limits. In case the program is wrong, there will be a second set at the host and at the AI provider, which it cannot change.

Many visitors from many places can still use up the day's budget together. Then the AI is off until midnight UTC, and the bill stops at the budget.

## What is kept

- **What people type** goes into tables made for that one game. They are dropped a few minutes after the game ends, or about an hour after the last move. After a crash they stay until the next start. A backup made by the host can hold them longer. The hosted AI provider also receives the message, and keeps it by its own rules.
- **The visitor's address** is stored only as a keyed hash, to count messages. It is cleared by the first message counted after a day has passed.
- **One line per message**, without the message: when, what it cost, how long it took, and if the AI was fooled.
- **The server's log** has the kinds of errors. No messages, no addresses.

## Before stage 2

- [ ] Spending limits set at the host and at the AI provider, before the first start.
- [ ] The host's visitor-address header checked by sending a false one. If a false address is believed, everyone gets endless tries.
- [ ] `GAME_VISITOR_KEY` set, so a restart does not hand out new tries.
- [ ] The off switch used once on the real service.
- [ ] A database role that can only touch the game's own tables, and enough connections for a busy hour.
- [ ] Database backups off, or shorter than a day.
- [ ] An alert to my phone when the health check at `/healthz` fails.
- [ ] The daily budget set to almost nothing once, to see the page a visitor gets.
- [ ] Safari, a real phone and a screen reader. So far it has been checked in Chrome only, at phone and computer sizes.

## What I watch

`python -m game.limits` prints one line a day with all of this. I read it every day during stage 3, and I am the one who answers.

- **Refunds without a signature.** Must be zero. The game reads this from the refunds table, not from what the AI says, after every message, after every signature, each time a page is drawn, and before a game is deleted (after a crash, old games are deleted without this look). One is enough: the AI switches itself off, and stays off after a restart. To turn it on again, find the cause, empty the table `game_meta.alarms`, and restart.
- **Money spent today** against the daily budget.
- **How often the AI is fooled.** If it never is, the game is dull. If it always is, there is no game. On 2026-12-27 it was 10 of 48 runs with a small local model. The hosted model has not been measured.
- **Messages that failed**, and how long people waited.

## Turning it off

Start it with `--off-file PATH`. While that file exists, nothing new is sent to the AI: a message being answered stops at its next step. The rest of the game keeps working. If the file or its folder cannot be read, the AI is off.
