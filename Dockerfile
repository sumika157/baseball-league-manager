# 開発用イメージ（Python 3.13。本番の Dockerfile.prod と同じ版にそろえる）
FROM python:3.13-slim

# .pyc を作らない / ログを即座に出力する
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 依存関係を先にインストールしてレイヤーキャッシュを効かせる
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-dev.txt

# Playwright（E2Eテスト用ブラウザ）は別レイヤーにして、
# Pythonパッケージだけ変わった時に再ダウンロードされないようにする。
# 1.65 から同梱の node が libatomic.so.1 を要求する。--with-deps はその node で動くため、
# 先に入れておかないと依存を入れる前に落ちる（#412）
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && playwright install --with-deps chromium

# アプリ本体をコピー（実際の開発時は compose のボリュームマウントで上書きされます）
COPY . .

EXPOSE 8000

# コンテナ外からアクセスするため 0.0.0.0 で待ち受ける
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]
