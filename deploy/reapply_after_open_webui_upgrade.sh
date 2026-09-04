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
    # The fork wheel bakes in the audio-cartesia and openai-provider-timing
    # patches, so those are skipped here. It does NOT bake in the OAuth
    # app-redirect patch: +pepper wheels ship a pristine utils/oauth.py
    # (verified against open_webui-0.11.0+pepper.1), so a reinstall/upgrade
    # silently reverts native app login (?app=1 voice, ?app=chat) unless we
    # re-apply it. --fail-on-unpatched makes anchor drift a loud failure
    # instead of a silent no-op under `set -e`.
    echo "[info] open-webui=$OPEN_WEBUI_VERSION: baked patches skipped; re-applying oauth-app-redirect"
    /var/www/open-webui/.venv/bin/python /var/www/open-webui/deploy/apply_local_patches.py \
      --only oauth-app-redirect \
      --fail-on-unpatched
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
