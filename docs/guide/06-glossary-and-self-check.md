# 06 · Quick Reference

## Words in one line

| Word | Simple meaning |
|---|---|
| **Access token** | 5-minute pass sent with every request |
| **Argon2** | Slow password scrambler; makes guessing expensive |
| **Container** | A running app inside Docker |
| **Fail open / closed** | When something breaks: let people through / block everyone |
| **Fixture** | Ready-made test ingredient |
| **Hash** | One-way scramble; you can't get the password back |
| **Idempotent** | Doing it twice = doing it once |
| **JWT** | Signed note: `header.payload.signature` |
| **JWKS** | Public list of keys for checking tokens |
| **kid** | Label saying which key signed a token |
| **Migration** | A script that changes the database tables |
| **Private / public key** | Signs / checks. Only the User Service has the private one |
| **Race condition** | Two things at the same moment cause a wrong result |
| **Refresh token** | 14-day ticket that gets you new access tokens |
| **Revocation** | Cancelling tokens |
| **Row lock** | "Wait, someone else is editing this row" |
| **Salt** | Random extra bit so equal passwords hash differently |
| **Serializer** | Checks input, formats output |
| **Transaction** | All steps happen, or none do |
| **UNIQUE constraint** | The database refuses duplicates |
| **UUID** | Long random ID that can't be guessed |
| **401 / 403** | "Who are you?" / "You're not allowed" |
| **429** | "Too many tries, slow down" |
| **503** | "We're having trouble, try again later" |

## Quiz yourself

**Setup**
1. How do containers find each other?
2. Why does each service have its own database login?
3. Why doesn't `/health/live` check the database?

**Users**
4. Why is Argon2 slow on purpose?
5. How does the UNIQUE rule stop duplicate accounts?
6. What's a transaction? Give our example.

**Tokens**
7. Why two tokens (5 min and 14 days)?
8. Why can't a hacked Booking Service make fake tokens?
9. What happens when a used refresh token comes back?
10. How do we handle two tabs refreshing at once?

**Phase 5**
11. How do Event and Booking check tokens without calling the User Service?
12. What happens when the User Service is down?
13. When do we answer 503 instead of 401?

**Think about it** (no single right answer)
14. Should logout kill the access token instantly? What would it cost?
15. Is a 10-second grace window too long or too short?
