# TestDataFarm

検証用のテストデータを生成するWebサービスです。現在の機能は、架空のアクセスログ(CSV)を条件指定で生成し、マイページからダウンロードすることです。
仕様は `Dummy_Log_Service_Specification.md`(v0.1)に基づきます。既存の `generate_dummy_logs.py` を基盤に、生成コアを `generator/` へ分離・改修しています。

指定URLへの実アクセスは行いません。URLはログ内の文字列としてのみ使用します。

## 構成

| パス | 役割 |
|---|---|
| `generator/` | Djangoに依存しない生成コア。設定検証、時間帯配分、分割生成、ZIP・manifest作成 |
| `logsvc/` | Djangoアプリ。画面、保存条件、ジョブ管理、利用枠、ダウンロード認可、期限削除 |
| `config/` | Django設定、Celery設定 |
| `tests/` | 受入条件(仕様書第16節)に対応するテスト |
| `scripts/benchmark.py` | 指定サーバーでの稼働検証用(仕様書第15.2節) |
| `docker-compose.yml` / `deploy/` | 個人サーバー向けの本番構成(web / worker / scheduler / db / redis / nginx) |

既存の `generate_dummy_logs.py`、`log_generator_lib.py`、ノートブック、`logs/` は変更していません。

## 開発環境(Windows / ローカル)

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
$env:DJANGO_DEBUG = "1"
$env:LOGSVC_DEV_EAGER = "1"   # Redis・ワーカーなしで、登録時にその場で生成する(開発専用)
.venv\Scripts\python manage.py migrate
.venv\Scripts\python manage.py createsuperuser
.venv\Scripts\python manage.py runserver
```

- 確認メールはコンソールに出力されます。表示されたリンクを開くと登録が完了します。
- Google認証を試す場合は `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` を設定します。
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
4. 起動し、最初の管理者を作成します。

   ```bash
   docker compose up -d --build
   docker compose exec web python manage.py create_verified_user you@example.com --superuser
   ```

   - `create_verified_user` はメール確認済みのユーザーを作ります。SMTP未設定の間は、ユーザーの追加もこのコマンドで行います。
   - 通常の `createsuperuser` で作ったユーザーは、メール未確認のためログインできません。
5. SMTPを設定したら、`ACCOUNT_SIGNUP_OPEN=1` にしてメールでの新規登録を開放します。
6. Googleログインを使う場合は、Google Cloud Console の承認済みリダイレクトURIに `https://farm.mopeo.org/accounts/google/login/callback/` を登録します。

ホストのポートは公開しません。外部からは Cloudflare Tunnel(cloudflared コンテナ)→ nginx の経路だけで到達します。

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

## 未実測・未確認事項

- 最大条件での処理時間とピークメモリは、個人サーバーで未測定です。`scripts/benchmark.py` で測定し、`LOGSVC_CHUNK_SIZE`、`LOGSVC_MAX_RUNTIME_SECONDS`、`LOGSVC_MIN_FREE_BYTES` を決めてください。
- 並列化の単位は「1時間」です。1時間に100%を集中させた配分では、その時間は1プロセスで生成されます。
- 最大長URLでは1行約2KBになり、2,400万行のCSVは約48GBになります。
- Ubuntuのバージョン、空き容量、公開方式、上り帯域は未確認です。
