# TestDataFarm

検証用のテストデータを生成するWebサービスです。現在の機能は、架空のアクセスログ(CSV)を条件指定で生成し、マイページからダウンロードすることです。
仕様は [docs/Dummy_Log_Service_Specification.md](docs/Dummy_Log_Service_Specification.md)(v0.1)に基づきます。生成コア(`generator/`)は、以前の単体スクリプト `generate_dummy_logs.py` を基盤に改修したものです。元のスクリプトと解析用のノートブックはこのリポジトリには含めていません。

指定URLへの実アクセスは行いません。URLはログ内の文字列としてのみ使用します。

## 構成

| パス | 役割 |
|---|---|
| `generator/` | Djangoに依存しない生成コア。設定検証、時間帯配分、分割生成、ZIP・manifest作成 |
| `logsvc/` | Djangoアプリ。画面、保存条件、ジョブ管理、利用枠、ダウンロード認可、期限削除 |
| `config/` | Django設定、Celery設定 |
| `tests/` | 受入条件(仕様書第16節)に対応するテスト |
| `scripts/benchmark.py` | 指定サーバーでの稼働検証用(仕様書第15.2節) |
| `docker-compose.yml` / `deploy/` | 個人サーバー向けの本番構成(web / worker / scheduler / db / redis / nginx / cloudflared) |
| `docs/` | 仕様書などの資料 |

## 開発環境(Windows / ローカル)

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
$env:DJANGO_DEBUG = "1"
$env:LOGSVC_DEV_EAGER = "1"   # Redis・ワーカーなしで、登録時にその場で生成する(開発専用)
.venv\Scripts\python manage.py migrate
.venv\Scripts\python manage.py create_user you@example.com --superuser
.venv\Scripts\python manage.py runserver
```

- ログインはメールのリンク(マジックリンク)かGoogleで行います。パスワードは使いません。
- 開発環境ではメールを送らず、サーバーのコンソールにログインリンクを出力します。
- Googleログインを試す場合は `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` を設定します。リダイレクトURIは `http://127.0.0.1:8000/auth/google/callback/` です。
- 非同期実行を試す場合は `LOGSVC_DEV_EAGER` を外し、Redisを起動して次を実行します。

```powershell
.venv\Scripts\celery -A config worker -Q generate -P solo -c 1 --prefetch-multiplier=1
.venv\Scripts\python manage.py run_maintenance --loop 60
```

## テスト

```powershell
.venv\Scripts\python -m pytest            # 通常のテスト
.venv\Scripts\python -m pytest --runslow  # 24,000,000行の実生成を含む
```

## 本番環境(個人サーバー / Ubuntu)

1. HDDを準備します(次節「HDDの準備」)。
2. Cloudflare Zero Trust でトンネルを作成し、トークンを控えます。
   - Networks > Tunnels > Create a tunnel(Cloudflared)
   - Public Hostname は `farm.mopeo.org`、Service は `HTTP` / `nginx:80` にします。
3. `.env.example` を `.env` にコピーし、次の値を設定します。
   - 秘密鍵、DBパスワード
   - `CLOUDFLARE_TUNNEL_TOKEN`、`LOGSVC_HOST_DATA_DIR`。どちらも未設定だと起動しません。
4. ログインの設定を `.env` に入れます(次節「ログイン」)。
5. 起動し、最初の管理者を作成します。

   ```bash
   docker compose up -d --build
   docker compose exec web python manage.py create_user you@example.com --superuser
   ```

   作成後は、そのメールアドレスでマジックリンクかGoogleからログインします。

ホストのポートは公開しません。外部からは Cloudflare Tunnel(cloudflared コンテナ)→ nginx の経路だけで到達します。

### ログイン

kaikei-django と同じ方式です。パスワードは使いません。

| 方式 | 内容 |
|---|---|
| メール(マジックリンク) | 入力したアドレスにリンクを送ります。有効期限は15分で、1回使うと無効になります |
| Google | OAuth 2.0 の認可コードフローです。Google側でメールアドレスが確認済みの場合だけ受け付けます |

- 初回のログイン時にアカウントを作成します。別の新規登録画面はありません。
- 同じメールアドレスのアカウントには、メールでもGoogleでも同じアカウントとしてログインします。
- 管理画面(`/admin/`)も同じ方法でログインします。管理者は `create_user --superuser` で作成します。
- 送信回数は、同じアドレスに1分1回・1時間5回、同じ接続元IPから1時間20回までです。超えても画面の表示は変えません。
- ログインの成功・失敗とメール送信は、管理画面の「認証ログ」で確認できます。

`.env` の設定項目は次のとおりです。

| 項目 | 内容 |
|---|---|
| `PUBLIC_BASE_URL` | `https://farm.mopeo.org`。メール内のリンクとGoogleのリダイレクトURIの基点 |
| `EMAIL_HOST` ほか `EMAIL_*`、`DEFAULT_FROM_EMAIL` | メール送信(Brevo SMTP を想定) |
| `EMAIL_DAILY_LIMIT` / `EMAIL_DAILY_WARN` | 1日あたりの送信上限と警告値 |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | 未設定ならGoogleボタンを表示しない |

Google Cloud Console の OAuth クライアントには、次を登録します。

- 承認済みの JavaScript 生成元:`https://farm.mopeo.org`
- 承認済みのリダイレクト URI:`https://farm.mopeo.org/auth/google/callback/`

### プロセス構成

| サービス | 内容 |
|---|---|
| web | gunicorn(2ワーカー)。画面・認可・ジョブ登録 |
| worker | Celery 生成キュー専用。`solo` プール1プロセス。その中で `ProcessPoolExecutor(max_workers=3)` を起動 |
| scheduler | `run_maintenance --loop 60`。期限切れ・削除・停滞検出・取りこぼし回収 |
| db / redis | PostgreSQL / Redis。ポートは外部公開しない |
| nginx | 静的ファイル、認可後の大容量ファイル転送(X-Accel-Redirect) |
| cloudflared | Cloudflare Tunnel。外部からの唯一の入口 |

## 採用した仕様上の判断

仕様書第18節の確認事項は、すべて本書の「提案」を初期値として採用しました。一部は設定で切り替えられます。

| 論点 | 採用内容 | 切り替え |
|---|---|---|
| 10万件/時の意味 | 24時間平均の上限。ピーク時間は10万件を超えうる | `LOGSVC_STRICT_HOURLY_CAP=1` で各時間の上限として入力エラーにする |
| エラー率 | 通常エラー率。スパイク由来の500は追加分 | なし |
| 率の扱い | エラー・スパイクは確率。日別・時間別件数は整数配分で確定 | なし |
| CSV列 | 元の5列＋末尾に `url` 列 | `LOGSVC_CSV_INCLUDE_URL=0` で5列(base URLはmanifestに記録) |
| タイムゾーン | JST固定、1時間単位、毎日同じ配分 | なし |
| メール認証 | メール＋パスワード＋確認リンク | なし |
| 保存期限 | 完了から24時間で取得不可、物理削除は1分間隔 | `LOGSVC_RETENTION_HOURS` |
| 利用枠 | 同時1ジョブ/ユーザー、24時間で2,400万行、待機20件、条件100件 | `LOGSVC_*` 各設定 |

## 現行スクリプトとの差異

- 同じシードでも現行スクリプトとは異なるCSVになります。時刻の割り当てを多項分布方式へ変えたためです。
- 乱数シードを未指定にすると、ジョブごとに新しいシードを発行して保存します。現行は常に0を基準にしていました。
- 任意のエラーコード(429、502など)でも応答時間は必ず設定されます。4xxと5xxは範囲で分類します。
- 時間帯別件数は日別総件数からの整数配分です。どの日も合計が必ず `平均×24` になります。

## 個人サーバー での計測結果(2026-09-25)

仕様書第15.2節の稼働検証です。`scripts/measure_server.sh` で計測しました。

**計測条件**
- 本番と同じイメージ・同じ優先度(nice 10)で実行しました。
- 生成ワーカーは3、チャンクは5万行、ZIPの圧縮レベルは6です。
- 他の常駐サービス(Dify など)が動いている状態で計測しました。
- 「改善後」は、HDDへの二重書き込みをなくした版(下記「書き込み方式の改善」)です。

| | A:均等配分・短いURL | B:1時間に100%集中・短いURL | C:均等配分・最大長URL |
|---|---|---|---|
| 行数 | 24,000,000 | 24,000,000 | 24,000,000 |
| CSV合計 / 1行あたり | 1.89GB / 79B | 1.89GB / 79B | 48.4GB / 2,016B |
| 全体の処理時間(改善前 → 改善後) | 50秒 → 45秒 | 55秒 → 未計測 | 1,676秒 → 996秒 |
| うちCSV生成(改善前 → 改善後) | 18秒 → 16秒 | 19秒 → 未計測 | 1,185秒 → 471秒 |
| ZIPサイズ | 0.11GB | 0.09GB | 0.30GB |
| プロセスのメモリ(改善後、RSS) | 制御57MB、ワーカー最大64MB | — | 制御56MB、ワーカー最大83MB |
| CPU使用率(改善後、最大 / 平均) | 80% / 49% | — | 74% / 25% |
| 公開サイトの応答(改善後、平均 / 最大) | 175ms / 275ms | — | 148ms / 216ms |
| 公開サイトのエラー | 0件 | 0件 | 0件 |

**メモリの測り方**
- 表のメモリは各プロセスのRSS(実際に使っている物理メモリ)です。
- `docker stats` のメモリ表示は、書き込んだファイルのページキャッシュを含みます。そのため、Cでは2GBを超えて表示されますが、これは再利用可能なキャッシュです。
- 計測中、サーバー全体の空きメモリは常に10GB以上ありました。

**わかったこと**
- **メモリ**:生成処理は合計約0.3GB(制御1+ワーカー3)でした。仕様書の目標(合計1GB程度)に収まっています。スワップは増えませんでした。
- **律速**:短いURLではCPU、最大長URLではHDDの速度(約125MB/s)が律速です。
- **集中配分**:1時間に集中させても遅くなりません。並列化の単位は「日×時間」なので、日数分の集中時間を並列に処理できます。1日分だけの場合は、集中した1時間を1プロセスで生成します。
- **既存サービスへの影響**:計測中も公開サイトの応答は平均150〜175msで、エラーは0件でした。

**この結果に基づく設定**
- 実行時間の上限(`LOGSVC_MAX_RUNTIME_SECONDS`)は1時間です。最悪ケースのCでも約17分です。
- チャンクサイズ(5万行)と最低空き容量(20GB)は変更していません。
- 容量見積もりの係数(`LOGSVC_DISK_ESTIMATE_FACTOR=2.2`)は、Cで約106GBを予約します。実際の使用は約49GBなので、安全側に大きく見積もっています。利用状況を見て調整します。

### 書き込み方式の改善

改善前は、各ワーカーが1時間分を一時ファイルに書き、制御プロセスが日別CSVへ連結していました。同じデータをHDDに2回書き、1回読み戻していました。

改善後は次の3段階です。

1. **サイズ計算**:各時間のCSVのバイト数を、行の文字列を作らずに計算します。乱数系列は決定的なので、実際に書く内容と一致します。
2. **書き込み**:日別CSVの領域を先に確保し、各ワーカーが担当位置へ直接書き込みます。
3. **圧縮**:日別CSVを1回だけ読み、ZIPへの書き込みとSHA-256の計算を同時に行います。

**安全策**
- 書き込んだバイト数が事前計算と違う場合は、ジョブを失敗にします。
- 同じシードなら、改善前と完全に同じCSVを出力します。改善前の出力のSHA-256と照合して確認しました。

**効果**
- CのCSV生成は1,185秒から471秒(−60%)に、全体は1,676秒から996秒(−41%)になりました。
- ZIP作成(約8.5分)は、48GBを読むHDDの速度で決まります。

**未確認事項**
- サーバー側回線の上り帯域と、大きなファイルを同時にダウンロードしたときの影響は未確認です。
