# Hermes Scout — Sentry Agent Tracing Challenge entry

A small tool-calling triage agent that runs on the same free VPS as our
Hermes Agent, calls the same free model providers Hermes uses, and reads
Hermes hunt reports from the agent bridge outbox.

## Run it

```bash
python3 agent.py --mode buggy    # re-reads the same report in full, 3 passes
python3 agent.py --mode fixed    # caches + truncates
```

Send both traces to Sentry (sentry-sdk 3.1.0 in an isolated venv):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
echo 'SENTRY_DSN=https://...' > .env && chmod 600 .env
./run-traces.sh   # buggy then fixed, DSN never printed
```

Agent itself is stdlib only. Provider keys are read from `/root/.hermes/.env` on the box
(`OPENROUTER_API_KEY`, `MALIBU_API_KEY`) and never printed. Span trees are
mirrored to `traces/trace-<mode>.json` with or without a DSN.

## What the traces showed

- The configured primary model slug `upstage/solar-mini-4-5:free` now
  returns HTTP 404 "unavailable for free" on OpenRouter. Every run paid a
  dead first call before falling back.
- The fallback (Malibu free pool) intermittently returns HTTP 429 when
  congested, so a single attempt is not enough; retry with backoff works.
- Buggy mode re-sent the full report text to the model on every pass.
  Fixed mode caches the tool result and truncates to 4,000 chars.
  See `traces/` for the measured token and latency difference.

Note: `traces/` holds local span-tree mirrors from the sending run. The
traces verified in Sentry Explore > AI Agents are buggy
`b0e698a9516c4db6888fd6b1569a32e0` (23 spans, 14,804 tokens, 2.81 min)
and fixed `fddba1aeebeb4aec9ba7f60a916c8f1c` (9 spans, 3,955 tokens,
1.48 min), Errors 0 in both. Screenshots are in `screenshots/`.
