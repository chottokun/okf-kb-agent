---
name: KB Audit
description: Execute deterministic promotion-gate checks, reproducible numeric-claim sampling via okf claims, and evidence-backed audit recording before promoting staging notes or closing an OKF knowledge batch.
trigger_conditions:
  - audit
  - promotion gate
  - kb audit
  - 監査
  - 昇格ゲート
  - 抜き取り照合
  - 監査記録
---

# KB Audit

## 1. 射程の原則

> 監査は正しさの保証ではなく、反証可能な誤りの排除。設計目標は「明らかな間違いを拾う検査を、どこまで安く・漏れなく回すか」。道具は証拠だけ返し、判定は返さない。

監査の目的は、反証可能な誤り（出典との矛盾・来歴の不一致・内部不整合・解決できない識別子）の排除であり、正しさの証明ではない。これを越える厚さの検証は本線にしない。

## 2. 適用場面

- staging → 本番 KB への昇格前
- バッチの締め（closing gate）
- 監査対象：新規／変更ノート ＋ KB 全体のゲート

## 3. 決定的ゲート（順序固定）

以下の順序で全て実行し、pass/fail だけでなく**生の数値**を記録する。

1. **validate + check-evidence**：
   - `uv run okf validate <wiki> --strict-provenance --check-evidence --evidence-dir <wiki>/evidence --json`
   - 組成・見出しスコープ整合もゲート昇格する場合は `--fail-on S1,S2` を併用する（`[S1]`: 全 KB 対象、同一非特許ターゲットが `synergistic` / `gotchas` に無説明で重複、`[S2]`: `<KB_ROOT>/okfkb-domain.yaml` で `extensions.chemical_composition.enabled: true` を宣言した KB のみ有効、同一ノード内 `x-okfkb-domain` の `chemical_symbols` と `excluded_elements` の自己矛盾、`[D1]`/`[D2]`: `okfkb-domain.yaml` の設定診断）。
   - 対象 KB 自身の `--evidence-dir` を必ず明示する（呼び出し形式の詳細は `okf-design-conventions` に従う；共有キャッシュ型（§3 の証跡配置パターン B）の KB は、その共有キャッシュのパスを `--evidence-dir` に明示する）。
   - 記録値：errors / warnings、`referenced` / `missing` (`[E1]`) / `orphans` (`[E2]`) 件数、`[S1]` / `[S2]` 件数。
2. **index --check**：
   - `uv run okf index <wiki> --check --json`
   - 記録値：`ok`、stale 件数。
3. **links**：
   - `uv run okf links <wiki> --json`
   - 記録値：ノード数（`node_count`）・エッジ数（`edge_count`）・孤立数（`isolated_count`）・broken link 数。
4. **検索 eval**（クエリ集合がある KB のみ）：
   - `uv run okf eval-synonyms <wiki> --json`
   - 記録値：failure_rate・improved / regressed 件数。
5. **再監査フラグ（`x-okfkb-needs-reaudit`）の解消**：
   - 親ノードの訂正・更新時に `okf correct --propagate-reaudit` または `okf propagate-reaudit` で子ノードへ付与された `x-okfkb-needs-reaudit` を確認する。
   - 更新された親ノードに対して子ノードの主張を再照合し、問題なければ `okf stamp-verified --by <actor>` で `verified` イベントを追記したうえで `okf clear-reaudit <wiki> <child.md>` を実行する。

**MCP 経由の等価実行**（シェルを持たない監査者向け）：ゲート 1 は `okf_validate`（`check_evidence` / `evidence_dir` / `strict_provenance` オプションが CLI と同じ意味）、ゲート 3 は `okf_links` で等価に実行できる。候補の事前検査は `okf_candidate_check`。抜き取り照合のサンプリング（§4）は `okf_claims`（`sample` / `seed` / `notes`）で MCP でも等価に実行できる。ゲート 2（index --check）とゲート 4（eval-synonyms）は MCP 未露出であり、MCP のみの監査では未実施として §5 の未確認の範囲に記す（昇格時にハーネス側プロモータと CLI 側で再実行される）。

## 4. 抜き取り照合

1. **母集団抽出とサンプリング**：
   - `uv run okf claims <wiki> --sample <N> --seed <S>` を実行し、`seed` を必ず記録する（`--note <slug>` で対象ノートに絞ることもできる）。
   - サンプル数 `N` の基準：新規／変更ノートの主張が **15 件以下なら全件**（`--sample` なし）、**それ以外は 15–20 件**。
2. **証跡との照合**：
   - `okf claims` は構造化された `sources` エントリ（`id` と `resource`、任意の `title`、`x-okfkb-*` を含む）を返す。各サンプルについて、ノートの `sources` エントリ（`id` / `resource`）が指す引用元の証跡（`<wiki>/evidence/snapshots/`、全文、または `verify-source` キャッシュ）と照合する。
   - 証跡の在りかは KB の運用型で異なる（詳細は `okf-design-conventions` §3）：paper-centric／ops-record 型では KB 内 `evidence/`（`arxiv/`・全文・`snapshots/`）が正本で、ファイル名ではなく `.meta.json` の URL／identifier で照合する。共有キャッシュ型の KB では、Web スナップショットは共有キャッシュ側が正本になる。DOI メタデータと特許書誌のキャッシュ（verify-source／EPO OPS）は参照用で、KB へは複写しない。ローカル取り込みは frontmatter の識別子と本文中の証跡パス言及で解決する。
   - 結果は次の 3 値で記録する：
     - `supports`：証跡が主張の数値を裏付けている
     - `contradicts`：証跡と主張の数値・内容が矛盾している
     - `unverifiable`（理由つき）：証跡不足・未取得等で検証できない
3. **所見と grounding 規律**：
   - **所見（finding）になるのは `contradicts` のみ**。
   - 実験結果・性能数値を記述しているにもかかわらず、条件（モデル・ハードウェア・データセット・ベースライン）を伴わない数値は grounding 上の問題として記録する（paper-centric profile の規律）。

## 5. 記録の型

監査記録（Markdown）には次の項目を必ず含める。保存先は運用者の定める記録置き場（例: KB ルートと同列の `records/`。ミラー配布している場合はその同期対象に含める）。

- **対象 KB・ユニット**
- **構築者（Builder）** / **監査者（Auditor）** / **日付**
- **ゲート出力の数値**（validate / check-evidence / index --check / links / 検索 eval の生の件数）
- **サンプル情報**（`seed`・`N`・`total_claims`・各主張の 3 値結果と理由）
- **所見（Findings）**（`contradicts` および grounding 上の問題）
- **未確認の範囲**（`unverifiable` の内訳・対象外とした範囲）
- **昇格の可否と決めた者**

## 6. 役割と差し戻し

- **相互監査**が本線、**自己監査**も正規ルートとする。いずれの場合も構築者と監査者を必ず記録する。
- `contradicts` が 1 件でも出たユニットは昇格を止め、構築者が修正したうえで**影響範囲だけを再監査**する。
- 監査の成果物は **verdict**（unit / verdict（pass または fail）/ auditor / date / claims_checked / contradictions）であり、昇格の機械的実行（ゲート再実行・照合つきコピー・記録追記）は verdict を入力とする決定的プロモータ（ハーネス層）が担う。監査結果の検証記録はノートの `verified` リストへイベント `[{by, at}]`（監査アクター名、例: `process:<audit-job>` や `human:<actor>`）を追記することで残し、`verified_at` を編集してはならない（trust tier は保存せず消費者側が計算する）。監査者は本番 KB へ手作業でコピーしない。

## 7. 委譲先の明示

本スキルは監査の手順だけを持ち、他スキルの内容を二重記述しない：

- ノート構造・frontmatter・`[P1]`–`[P9]` 来歴規則・indexing → `.agents/skills/okf-wiki/SKILL.md`
- DOI / arXiv / Web 出典検証・スナップショット取得 → `.agents/skills/source-verify/SKILL.md`
- 値域・鮮度・証拠配置・タグ階層・ゲート呼び出し規約 → `.agents/skills/okf-design-conventions/SKILL.md`
- 候補選定・バッチ運営・報告・Reflection → `.agents/skills/kb-batch-discipline/SKILL.md`

> **記述規約**: 本スキルは環境に依存しない。特定のローカルパス・KB名・ホスト名・個人名・運用形態を必須化せず、具体構成は例示としてのみ記す（現場固有の運用はハーネス層／運用記録へ）。
