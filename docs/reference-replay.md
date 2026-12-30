# Reference replay

The real coordinator runs over 38 invented input series. Every decision of 6.10.1
is frozen in `tests/reference` and compared exactly. It proves that moving code
changed nothing.

```bash
python3 -m pytest tests/test_reference_replay.py -n auto        # part of the suite
python3 -m tools.offline_replay.reference check                 # all, with differences
python3 -m tools.offline_replay.reference check peak_near scatter_rules_102
```

| Layer | Holds | May change in |
|---|---|---|
| `decisions` | flags, limits, setpoints, plans | a commit that changes a rule |
| `texts` | reasons | a commit that changes texts |
| `entities` | state and attributes of every entity, every 15th step | a commit that changes entities |
| `final` | stored files, tracked entities, errors, notifications | a commit that changes storage |

To try one own situation: copy `tools/offline_replay/own_situation.py`, change the
values and run it as a module. It prints every change of a decision with its reason.

Rules:

* A commit that moves code never touches `tests/reference`.
* A commit that means to change something records only the affected series, with
  `record --reason "..." <series>`, and shows the output of `check` from before that.
* The harness replaces only what belongs to Home Assistant (states, Nord Pool,
  recorder statistics, storage, clocks). Do not make it call internal functions.
* A new clock (`time`, `datetime.now`) in a module needs a replacement in the harness.

The series are in `tools/offline_replay/reference_scenarios.py`. The `scatter_*`
series draw unrelated values and switches at random; they are not real days, but
they find most mistakes. Not covered: config flow, migrations, dashboard creation,
the recorder query of the old transport sensor, and entity actions (`turn_on`).
Those have ordinary tests.
