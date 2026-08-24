#!/bin/sh
set -eu

cd /var/www/open-webui

# Load secrets + config (this file is intentionally a shell script, not a strict .env)
set -a
. /var/www/open-webui/.env
set +a

OPEN_WEBUI_VERSION="$(
  /var/www/open-webui/.venv/bin/python - <<'PY'
import importlib.metadata as m

print(m.version("open-webui"))
PY
)"

case "$OPEN_WEBUI_VERSION" in
  *+pepper.*)
    echo "[info] open-webui=$OPEN_WEBUI_VERSION: skipping apply_local_patches.py (patches baked into fork wheel)"
    ;;
  *)
    /var/www/open-webui/.venv/bin/python /var/www/open-webui/deploy/apply_local_patches.py
    ;;
esac

/var/www/open-webui/.venv/bin/python /var/www/open-webui/deploy/sync_openai_provider_keys_from_env.py
/var/www/open-webui/.venv/bin/python /var/www/open-webui/deploy/ensure_openai_provider_prefixes.py
/var/www/open-webui/.venv/bin/python /var/www/open-webui/deploy/ensure_default_models.py \
  --force \
  --default-model "cerebras.gpt-oss-120b" \
  --pinned-models "cerebras.gpt-oss-120b" \
  --task-model-external "cerebras.gpt-oss-120b"

/var/www/open-webui/.venv/bin/python /var/www/open-webui/deploy/ensure_user_default_models.py \
  --force \
  --email "peppersclothescult@gmail.com" \
  --models "cerebras.gpt-oss-120b" \
  --pinned-models "cerebras.gpt-oss-120b"

sudo s6-svc -r /service/open-webui
