# Insider test fixtures — provenance

`fixtures/insider/*.xml` are **synthetic** Form 4 documents, written by
`make_insider_fixtures.py` to the published EDGAR ownership-XML structure
(schemaVersion X0508): real element names, real nesting, real `<value>`
wrapping.

They are synthetic because the SEC refused every request from the machine
these were built on. Both `www.sec.gov` and `data.sec.gov` answered with
Akamai's `403 Request Rate Threshold Exceeded` page, at gaps from 0.75s up to
100s, against a documented ceiling of 10 requests/second — an aggregate quota
on a shared cloud egress IP, not a pacing problem. No real filing could be
saved.

## What that does and does not undermine

Not undermined: everything about parsing, aggregation, point-in-time
filtering, amendment supersession, the cluster rules, the USD rules and the
state machine. Those are exercised against the real document shape.

**Still unverified: the 10b5-1 element name.** The fixtures write it as
`<aff10b5One>`, but the parser does **not** look for that name. It matches any
element whose tag contains `10b5` (case-insensitive) and records the tag it
actually matched on each record as `plan_flag_element`, which the `--insider`
CLI prints. So the fixtures stay valid whatever the real element is called,
and the real name is reported by the data rather than assumed by the code.
`test_plan_flag_element_name_is_discovered_not_assumed` pins that behaviour.

## Adding real filings

Save them here as `real_<ticker>_<accession>.xml`. Two tests pick them up
automatically: `test_all_fixtures_parse_without_raising` parses every `*.xml`,
and `test_real_fixtures_if_present_report_their_plan_element` prints which
element carried the flag.

Keep the synthetic ones. They cover cases that are hard to find on demand: a
clean 4/4-A amendment pair for the same period, an explicit zero price, a
same-day exercise-and-sale, and a two-owner filing with a single transaction.
