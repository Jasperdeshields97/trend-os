# Loop Pre-Flight

```
LOOP: daily dated trend records and a digest
TRIGGER: systemd timer on the box, 04:10 UTC
MAKER: source adapters (no model); optional model for "why", set by TREND_OS_WHY_CMD
CHECKER: schema validation and known-good / known-broken probes (code);
         for "why", a separate command set by TREND_OS_CHECK_CMD that can reject but never fix
BRAKES: 1 run a day; per-host gap and daily cap; 15 min wall clock;
        20 model calls a run; 2 runs with no new records halts until `resume`;
        done = every source has a state and the digest is written
AUTONOMY: L1 report-only. Nothing posts, sends or writes outside its own folder
CONTEXT: all output to files; STATE.md rewritten each run
```

Worthiness gate: repeats daily, code can reject bad output, runs end to end, and "done" is objective for gathering. Taste claims are not objective, so the "why" layer stays report-only.
