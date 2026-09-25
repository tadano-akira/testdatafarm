"""ダミーアクセスログ生成コア。

Djangoに依存しない純粋なPythonパッケージとして実装し、Webアプリ・CLI・テストから共通に使う。
既存の generate_dummy_logs.py を基盤に、仕様書第2.2節の修正点を反映している。
"""

GENERATOR_VERSION = "1.0.0"
SCHEMA_VERSION = 1
TIMEZONE_LABEL = "Asia/Tokyo (JST, UTC+09:00)"
