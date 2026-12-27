# Changelog

## 0.2.0

- **A game on top of the desk.** Trick the AI out of $129, then be the boss who decides if the money moves. `make game`.
- Limits for a public page: a daily budget, tries per visitor, a waiting line and an off switch.
- A refund without a signature switches the AI off by itself. `python -m game.limits` shows how each day went.
- A hosted Claude model as an option, with a fixed worst-case cost per message. The local model still works.
- [How it goes online](docs/ROLLOUT.md), step by step.
- `make mutations` covers the game too. It gives every broken copy its own database, and first checks that unbroken copies pass.

## 0.1.0

- The desk: an agent whose refunds and replies wait for a person.
