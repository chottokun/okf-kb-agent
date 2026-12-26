---
type: Gotcha
title: ライセンス制約で利用不可
description: 社内ライセンス確認前の環境ではこのスクリーニング手順を実行してはいけない
tags: [gotcha, license, constraint]
timestamp: 2026-10-30T00:00:00Z
scope: gotchas
basis: ops-record
sources:
  - id: snapshot-license-check-example
    resource: https://example.invalid/ops/license-check
    x-okfkb-kind: ops-record
generated:
  by: synthetic-example/1
  at: "2026-10-29T00:00:00Z"
verified:
  - by: process:example-audit
    at: "2026-10-29T00:00:00Z"
---
# ライセンス制約で利用不可

## Gotchas / Anti-Pitfalls

INCOMPATIBLE_EXPLICIT: ライセンス確認が完了するまで、この手順を本番環境で実行しない。

## Taxonomy

- 関連手順: [Fe基アモルファス合金の絞り込み手順](../workflows/fe-amorphous-screening.md)
