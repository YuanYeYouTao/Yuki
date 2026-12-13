#!/bin/sh
set -eu

yuki_uid=${YUKI_RUNTIME_UID:-10001}
yuki_gid=${YUKI_RUNTIME_GID:-10001}

mkdir -p /app/data
mkdir -p /app/workspace /app/social-transfer
mkdir -p /app/character /app/webui-config
chown -R "$yuki_uid:$yuki_gid" /app/character
# The admin API writes model settings here; the installer created them as its own user.
chown -R "$yuki_uid:$yuki_gid" /app/webui-config
chmod 750 /app/character
chown "$yuki_uid:$yuki_gid" /app/workspace /app/social-transfer
chmod 755 /app/social-transfer
chown -R "$yuki_uid:$yuki_gid" /app/data

if [ -d /run/yuki-snowluma-runtime ]; then
    yuki render-snowluma-runtime --output /run/yuki-snowluma-runtime
fi

case ",${COMPOSE_PROFILES:-}," in
  *,snowluma,*)
    if [ -n "${SNOWLUMA_CONFIG_OUTPUT:-}" ]; then
    mkdir -p /app/snowluma-data/config
    snowluma_uid=${SNOWLUMA_UID:-1000}
    snowluma_gid=${SNOWLUMA_GID:-1000}
    case "$snowluma_uid" in
        ''|*[!0-9]*) printf '%s\n' "Invalid SnowLuma UID" >&2; exit 1 ;;
    esac
    case "$snowluma_gid" in
        ''|*[!0-9]*) printf '%s\n' "Invalid SnowLuma GID" >&2; exit 1 ;;
    esac
    yuki render-snowluma-config --output "$SNOWLUMA_CONFIG_OUTPUT"
    chown -R "$snowluma_uid:$snowluma_gid" /app/snowluma-data/config
    chmod 600 "$SNOWLUMA_CONFIG_OUTPUT"
    fi
    ;;
esac

# The installer records the character name of a new deployment; an existing character
# keeps its own name (init-db never renames it).
if [ -n "${YUKI_CHARACTER_NAME:-}" ]; then
    setpriv --reuid="$yuki_uid" --regid="$yuki_gid" --clear-groups \
        yuki init-db --character-name "$YUKI_CHARACTER_NAME"
else
    setpriv --reuid="$yuki_uid" --regid="$yuki_gid" --clear-groups yuki init-db
fi
exec setpriv --reuid="$yuki_uid" --regid="$yuki_gid" --clear-groups yuki-bot
