---
type: Concept
title: Paper-grounded note (synthetic example)
description: Minimal OKF v0.3 paper-profile note with structured sources and verification events
tags: [example, synthetic, paper-profile]
basis: external
sources:
  - id: doi-10-0000-example-0001
    resource: https://example.invalid/paper/10.0000/example.0001
    title: Synthetic example paper (fictional)
    x-okfkb-kind: paper
    x-okfkb-issued: "2026-01-01"
generated:
  by: synthetic-example/1
  at: "2026-10-29T00:00:00Z"
verified:
  - by: process:example-audit
    at: "2026-10-29T00:00:00Z"
---
# Paper-grounded note (synthetic example)

This fictional note shows the paper profile: claims are grounded in the
`sources` entry above, and the audit event is recorded in `verified`.
See also [OKF progressive disclosure](okf-progressive-disclosure.md)
and the [ops-record example](ops-record-example.md).
