---
name: KB Create
description: Create a new OKF knowledge base end to end — fix the frame decisions with the owner, scaffold with okf init at an operator-chosen location, seed under Stage-1 full verification, then wire the new KB into whatever sync, catalog, queue, and viewer integration points the operator runs.
trigger_conditions:
  - 新規KB
  - KB作成
  - KB立ち上げ
  - new KB
  - create a knowledge base
---

# KB Create — 新しい KB を作る流れ

概念の追加は kb-intake の仕事。このスキルは **KB そのものの新設**を扱う。部品（`okf init`、設計規約、バッチ規律）は既にあるので、ここではそれらを一続きの手順に繋ぎ、配線の抜けを防ぐ。

## 0. フレーム決定（オーナーと決める）

次は形そのものの決定なので、オーナーの判断を先に受ける。決まった後の作業は機械的に進めてよい。

- **slug**: `kb-<name>` 形式（lowercase kebab）。
- **形／プロファイル**: paper-centric／patent-centric／ops-record のどれか（判断材料は `okf-design-conventions` と `kb-batch-discipline/references/` の各プロファイル）。
- **対象範囲と種の規模**: 何を扱う KB か、最初の種を何件程度にするか。
- **配布形態**: export バンドルや単独HTMLなどの配布対象にするかどうか（配布は任意のハーネス層）。

## 1. 骨格（配置先は運用者の任意）

ストレージと同期は分離する。KB の配置先（ローカルディレクトリ、Git リポジトリ、共有ストレージ等）は運用者の任意であり、このスキルは特定の配置を必須にしない。ただし `okf validate` 等の読み書き・検証は低遅延なローカル作業ディレクトリ上で行い、リモート同期やミラー配布（rclone / Git push / CI デプロイ等）は任意のハーネス層の責務とする。

> 運用構成の一例（Reference Architecture）: ローカルに正本を置き、クラウドドライブへ一方向ミラーする形。ミラー側の編集は正本へ戻らない、と宣言しておくと競合が起きない。

1. 選んだ配置先に `<slug>/` を作る。同期・配布の対象に加えるのは骨格と種が揃ってからでよい。
2. `okf init <dir>` で index／log／エージェントガイドを生成する。生成されるルート `index.md` の frontmatter には `okf_version: "0.3"` と `license: Apache-2.0` を宣言する（`title` / `description` も必要に応じて設定）。
3. プロファイルに従い `concepts/` と証跡の置き場（`evidence/` 配下の構成、共有キャッシュ型かどうか）を用意する。証跡運用は KB の型で決まる（kb-audit の証跡節と `okf-design-conventions` §3・§7）。

## 2. 種の投入（Stage 1 全件検証）

新しいドメインの KB は `kb-batch-discipline` の **Stage 1: Full Verification** で種を入れる：staging で起草し（ノートの `sources:` には OKF v0.3 エントリ形式 `id` / `resource` / `x-okfkb-*` と `generated: {by, at}` を使用）、トピック外ノードを除き、ゲート全緑（validate／index --check／links）を確認し、全ノートを出典と照合してから本番へ merge する。昇格後の運用は通常の成長ループ（kb-intake → 構築 → kb-audit）に移る。

## 3. 配線チェックリスト（外部ハーネス連携ポイント、任意）

新 KB を運用者の既存の仕組みが拾えるよう、該当する連携ポイントへ登録する。実ファイル名やジョブ名は運用者側のハーネスのものであり、ここでは契約だけを定める：

1. **読み取り同期**: 読み取り側（MCP サーバ等）が参照するコピーへ新 KB が同期されること。本番と staging の区別がある場合は、未昇格分を含む staging を配布・公開のソースにしない。
2. **カタログ登録**: 読み取り側エージェントが KB 一覧を引くカタログに slug と説明が載ること。
3. **キュー投入マッピング**: 候補・ユニット変換が新 KB を対象にできること（接頭辞等の命名が既存 KB と重ならないこと）。
4. **ビューア再生成**: export 対象と表示順に slug が入り、件数が正本と一致すること。
5. **配布**（§0 で対象と決めた場合のみ）: 配布先で単独HTML／export JSON を生成できる状態にすること。
6. **MCP**: okf-mcp は同期済みコピーをそのまま読むため、ツール側の追加作業はない。

## 4. 疎通確認

- 本番 KB で validate／index --check／links が通る。
- ビューア／export に新しい KB が入り、件数が一致する（配布する場合）。
- 読み取り側エージェントがカタログと MCP 経由で新しい KB を読める。
- 試験 unit を1件キューに流し、staging 構築→監査→昇格の経路が通る（種の投入と兼ねてもよい）。

## 5. 記録

作成を運用記録（運用記録 KB や records/ 等、運用者の定める場所）に記録する：slug、形／プロファイル、フレーム決定者と日付、種の規模、配布対象かどうか。以後の変更もそこへ追記する。

> **記述規約**: 本スキルは環境に依存しない。特定のローカルパス・KB名・ホスト名・個人名・運用形態を必須化せず、具体構成は例示としてのみ記す（現場固有の運用はハーネス層／運用記録へ）。
