# 04 · Tests

We have **144 tests**. This chapter shows the tricks they use.

Run them:
```powershell
docker compose exec user-service pytest -q            # all tests of one service
docker compose exec user-service pytest -q -k refresh  # only tests with "refresh" in the name
```

---

## Basics

- A test is a function named `test_something` that uses `assert`.
- **pytest** finds and runs them.
- Tests use a **separate test database**, created at the start and deleted at the end. Your real data is never touched.

---

## Fixtures: ready-made ingredients

📄 File: `services/user_service/tests/conftest.py`

A fixture prepares something a test needs. The test just asks for it by name:

```python
def test_me(customer, client_for):    # pytest creates a customer and a logged-in client
    ...
```

So tests stay short and don't repeat setup code.

---

## Two kinds of database tests

| Marker | What happens | Use for |
|---|---|---|
| `@pytest.mark.django_db` | Everything is undone after the test | Almost all tests (fast) |
| `@pytest.mark.django_db(transaction=True)` | Data is really saved, then wiped | Tests with **several threads** |

**Why do threads need the second one?** Each thread has its own database connection. Unsaved data is invisible to other connections, so the threads wouldn't see the test user.

---

## Testing "at the same moment"

```python
barrier = threading.Barrier(5)   # wait until all 5 threads are ready...
barrier.wait()                   # ...then GO together
```

Without the barrier, one thread might finish before the next starts, and there's no real race.

Race tests can pass by luck, so we **run them 10–40 times**. They passed every time.

---

## Faking failures

How do you test "Redis is down" without stopping Redis? Replace it for one test:

```python
monkeypatch.setattr(Throttle, "cache", BrokenCache())   # a cache that always errors
```

After the test, the real one comes back automatically.

---

## Testing attacks

The security tests build bad tokens **by hand**, exactly like an attacker would. If our checks ever get weaker, these tests turn red.

---

## Testing the tests

A test that never fails is useless. So for the most dangerous bug (chapter 03, "raise inside the transaction"):
1. we **added the bug on purpose**,
2. the test **failed** ✅,
3. we removed the bug.

Now we *know* that test protects us.

---

## A lesson from a flaky test

One test failed about 1 time in 10. Why? It read the clock **twice**, and sometimes a new second started in between. Fix: read the time **once** (from the token itself).

> 💡 If a test reads the clock more than once, it can disagree with itself.

---

## Quick quiz

1. Why do thread tests need `transaction=True`?
2. What does `threading.Barrier` do?
3. How do we test "Redis is down"?
4. How do you prove a test really catches a bug?
