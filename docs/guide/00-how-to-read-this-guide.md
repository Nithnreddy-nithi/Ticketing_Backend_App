# Start Here

This guide explains the project in **simple words**. No need to read it all at once. Read one chapter, open the code it talks about, and try things.

## What are we building?

A ticket booking backend, like BookMyShow. It is split into **4 small apps** (we call them services):

| Service | Its job | Status |
|---|---|---|
| **User** | Sign up, log in, give out "tokens" | ✅ Done |
| **Event** | Concerts, venues, seats, prices | ✅ Done (Phase 6) |
| **Search** | Find events fast | Only the empty shell |
| **Booking** | Hold and book seats | Only the empty shell |

Each service has **its own database**. They don't share tables.

## The chapters

| # | Chapter | You will learn |
|---|---|---|
| 01 | [Docker and setup](01-infrastructure.md) | How all the pieces start and talk to each other |
| 02 | [Users and passwords](02-accounts.md) | How we store users and passwords safely |
| 03 | [Tokens and login](03-tokens.md) | How login works and how we prove who you are |
| 04 | [Tests](04-testing.md) | How we check the code really works |
| 05 | [One request, step by step](05-request-walkthrough.md) | What happens when you call the API |
| 06 | [Quick reference](06-glossary-and-self-check.md) | Short definitions and quiz questions |
| 07 | [Other services checking tokens](07-decentralised-auth.md) | How Event/Booking know who you are (Phase 5) |
| 08 | [Phase 6: the Event Service, explained](08-transactions-and-invariants.md) | Walkthrough of venues → events → shows, with transactions, ACID, locks, invariants and communication explained where they happen |
| 09 | [Phase 6: every endpoint, complete code](09-phase-6-complete-walkthrough.md) | Each endpoint: request body, view, serializer, service, the real SQL, the real response, errors |
| 10 | [Phase 7: events between services](10-phase-7-events-and-outbox.md) | One message's journey: outbox, relay, RabbitMQ routing, idempotent consumer, DLQ, with real outputs |
| 11 | [Phase 8: search with Elasticsearch](11-phase-8-search.md) | How a published show becomes searchable: projection, version guards, mapping, analysers, the query, outages, with real outputs |

## How to study

1. Read a section.
2. Open the file it mentions.
3. Run the test it mentions.
4. Change something small and see what breaks.

That last step teaches you the most.
