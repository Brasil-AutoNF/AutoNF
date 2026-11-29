"""Durable monitoring of a deployment from outside it (CONTRACT §7, "vigia").

Two halves, split by where they run:

- `sonda` runs **inside the container** as `washfiscal vigia`. It opens the
  database `mode=ro`, reads the same selectors the emitter and `status` use,
  scans the persisted logs past a cursor, and prints one JSON document. It
  never emits, never writes, never probes an external system.
- `avaliar` + `monitor` run **on the dev machine** under a systemd user timer.
  They fetch that JSON over a forced-command SSH key, keep a small state file,
  and speak only on a *transition* (a condition starting or ending, a reboot,
  a restart, a new rejection, a log line nobody has classified as benign).

The monitor decides nothing fiscal and has no remedy path. Everything it can
say is a question for a human, the same standing as `saldo` and `conferencia`.
"""
