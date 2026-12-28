# 各社電力需給・JEPXスポット価格 自動収集＆検索ダッシュボード

全国10電力エリアの30分値需給実績CSVとJEPXスポット価格CSVを **GitHub Actions で毎日朝 6:05（JST）に自動収集** し、GitHub Pages 上の静的ダッシュボード（検索エンジン非公開：`noindex` + `robots.txt`）で期間・エリア・粒度別に検索閲覧できるツールです。

---

## サイト側のデータ処理・一時欠損に対する工夫

電力会社サイト側のバッチ更新・データ差し替え・メンテナンス等により一時的にファイルが消えたり欠損したりするケースに備え、以下の保護ロジックを [power_core.py](power_core.py) に組み込んでいます。

1. **行単位マージ＆データ消失保護（上書き破壊防止）**
   - 既存CSVと新規取得CSVを `(日付, 時刻)` キー（JEPXは `(受渡日, 時刻コード)` キー）で突き合わせてマージします。
   - サイト側の処理中で **既存にあった過去日・時間帯の行が消えている／空欄化している場合でも、ローカルの既存行を勝手に削除せず保持** します。
   - 空ファイル・メンテナンスHTML応答・有効データ0件・スキーマ変化＋行数大幅減少時は上書きを自動拒否します。
2. **アトミック書き込み**
   - 一時ファイルへ書き込んでから `os.replace` で差し替えるため、通信切断や途中終了でCSVが破損しません。
3. **リトライ＆2パス再試行**
   - 指数バックオフ付きHTTPリトライ（一時的な 404・5xx・タイムアウト対応）に加え、`--retry-pass` でエラーが出たエリアだけ待機後に再試行します。
4. **公開遅延・一時非公開の自動バックフィル**
   - 直近4ヶ月分を毎回再チェックし、さらに2024年4月以降の未取得月・日数が欠けている過去完了月も自動で再チェックして取りこぼしを回収します（東北電力などの公開遅延にも対応）。
   - 中部電力の年度ZIPは1回の実行内で重複ダウンロードしないよう最適化しています。
5. **取得状況の可視化**
   - 毎回の実行結果と保護発動履歴を `power_data/fetch_status.json`・GitHub Actions の Job Summary・Webダッシュボードの「🩺 データ取得状況」タブに記録します。

---

## GitHub での初期セットアップ手順（Public リポジトリ）

### 1. GitHub 上で Public リポジトリを作成
1. GitHub で新しいリポジトリを作成します（**Public** を選択、`README` や `.gitignore` の自動作成はオフ）。

### 2. ローカルフォルダを初回プッシュ
このフォルダで PowerShell を開き、以下を実行します（`<USER>`・`<REPO>` はご自身のものに置換）：

```powershell
git init -b main
git add .
git commit -m "Initial commit: power data + automated daily collector & dashboard"
git remote add origin https://github.com/<USER>/<REPO>.git
git push -u origin main
```

### 3. GitHub Pages と Actions 権限を有効化
1. リポジトリの **Settings → Pages** を開き、**Build and deployment → Source** を **GitHub Actions** に変更します。
2. **Settings → Actions → General → Workflow permissions** が **Read and write permissions** になっていることを確認します（ワークフロー側にも `contents: write` / `pages: write` を明記済み）。

### 4. 初回動作確認（手動実行）
1. リポジトリの **Actions** タブ → **Daily Power Data Update & Pages Deploy** → **Run workflow** をクリックします。
2. 完了後、**Settings → Pages** に表示される URL（`https://<USER>.github.io/<REPO>/`）を開くと検索ダッシュボードが表示されます。

> **検索エンジン除け (`noindex`) についての注意**
> - GitHub Pages で公開されるサイトには `robots.txt`（`Disallow: /`）と `<meta name="robots" content="noindex, nofollow, noarchive, nosnippet, noimageindex">` を設定しているため、Google等の検索エンジンへのインデックス登録を抑止できます。
> - なお、GitHub の Public リポジトリ本体（コード・CSVファイル）は URL を知る人や GitHub 内検索からは閲覧可能です。

---

## ローカルでの使い方

- **手動で最新データを保護付き取得**:
  ```powershell
  python update_data.py --retry-pass
  ```
- **静的ダッシュボードをローカルで生成して確認**:
  ```powershell
  python build_site.py --out site
  python -m http.server 8000 --directory site
  # → http://127.0.0.1:8000 をブラウザで開く
  ```
- **従来の Dash アプリを起動**（ダウンロードボタンにも保護ロジックが適用済み）:
  ```powershell
  pip install -r requirements-local.txt
  python power_dashboard.py
  ```
- **月次・電源別の電力量をCSVに書き出す**:
  ```powershell
  python monthly_summary.py --unit GWh
  ```
- **テスト**（欠けた月・読めないファイルの検出など）:
  ```powershell
  python -m unittest discover -s tests -v
  ```

## 英国のデータの出典とライセンス

英国（グレートブリテン・北アイルランドを除く）の30分値は [Elexon Insights Solution](https://bmrs.elexon.co.uk/) から取得しています。

> Contains BMRS data © Elexon Limited copyright and database right 2026（[ライセンス](https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/copyright-licence-bmrs-data/)）

- 「需要」は系統需要（INDO）に太陽光の推計を加えた値です。配電網側の小規模な風力などは含みません。
- 計測が落ちて需要と大きく合わない時刻は、発電を空欄にしています。

## インドのデータの出典とライセンス

`power_data/overseas/in/` は、NLDC / Grid-India の日報（15分値）を収集・公開している [Grid-Sentinel](https://github.com/HalcyonVector/Grid-Sentinel) のデータを、30分平均への変換と計測欠落の除外を行って保存したものです。元データと同じ [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) で提供します。

`power_data/overseas/curtail/in.csv` は、[Every Last Joule](https://github.com/honeybeesquad/every-last-joule-dashboard)（データは [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)）が Grid-India の日報から集計した再エネ出力抑制のうち、通常抑制の州別値を日ごとに合計したものです。`in_states.csv` は同じ値の州別の内訳です。

画面では、緊急抑制（TRAS）も収録する [india-renewable-power-research](https://github.com/insightLegion/india-renewable-power-research) を優先して表示します。こちらはライセンスの記載がないため、このリポジトリには複製せず、閲覧時にブラウザーが元データを直接読み込みます。
