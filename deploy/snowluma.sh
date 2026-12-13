#!/bin/sh
# Manage the bundled SnowLuma QQ gateway lifecycle independently of Bot and Manager.
# Yuki publishes no SnowLuma image; see docs/deployment/snowluma.md.
# Compose files follow COMPOSE_FILE, as for any docker compose command here.
set -eu
cd "$(dirname "$0")/.."

usage() {
    cat >&2 <<'EOF'
Usage:
  sh deploy/snowluma.sh <your SnowLuma image>    Enable/update image and start bot + snowluma
  sh deploy/snowluma.sh enable <image>           Same as above
  sh deploy/snowluma.sh start                    Start snowluma only (does not restart bot/manager)
  sh deploy/snowluma.sh stop                     Stop snowluma only (keeps bot/manager running)
  sh deploy/snowluma.sh restart                  Recreate/restart snowluma only
  sh deploy/snowluma.sh disable                  Stop/remove snowluma and disable in .env (keeps QQ data)
  sh deploy/snowluma.sh status                   Show SnowLuma container, supervisor, RSS, and OneBot status
  sh deploy/snowluma.sh logs [lines]             Show SnowLuma container logs (default 200 lines)
EOF
}

if [ "$#" -lt 1 ] || [ -z "$1" ]; then
    usage
    exit 2
fi

enable_with_image() {
    image="$1"
    if [ -z "$image" ]; then
        usage
        exit 2
    fi
    # As install.sh migrates an upgrade: root in a one-off Bot; .env keeps its owner.
    docker compose run --rm --no-deps -T --user 0:0 --entrypoint yuki \
        --volume "$(pwd):/deploy" bot \
        setup snowluma --deployment-root /deploy --image "$image" >/dev/null
    docker compose up -d bot snowluma
    printf 'SnowLuma is starting with %s.\n' "$image"
    printf 'Sign in to QQ: in Yuki Desktop open the computer window, choose "QQ 登入"\n'
    printf '(QQ sign-in) and scan the code with QQ on your phone.\n'
}

case "$1" in
    -h|--help|help)
        usage
        exit 0
        ;;
    enable)
        if [ "$#" -ne 2 ] || [ -z "$2" ]; then
            usage
            exit 2
        fi
        enable_with_image "$2"
        ;;
    start)
        if [ "$#" -ne 1 ]; then
            usage
            exit 2
        fi
        docker compose up -d --no-deps snowluma
        ;;
    stop)
        if [ "$#" -ne 1 ]; then
            usage
            exit 2
        fi
        docker compose --profile snowluma stop snowluma
        ;;
    restart)
        if [ "$#" -ne 1 ]; then
            usage
            exit 2
        fi
        docker compose up -d --no-deps --force-recreate snowluma
        ;;
    disable)
        if [ "$#" -ne 1 ]; then
            usage
            exit 2
        fi
        # Stop and remove SnowLuma while it is still enabled in COMPOSE_PROFILES so
        # graceful stop_grace_period runs before the profile is removed from .env.
        snowluma_cid=$(docker compose --profile snowluma ps -a -q snowluma 2>/dev/null || true)
        if [ -n "$snowluma_cid" ]; then
            docker compose --profile snowluma stop snowluma
            docker compose --profile snowluma rm -f snowluma
        fi
        docker compose run --rm --no-deps -T --user 0:0 --entrypoint yuki \
            --volume "$(pwd):/deploy" bot \
            setup snowluma --deployment-root /deploy --disable >/dev/null
        docker compose up -d --no-deps bot
        printf 'SnowLuma has been disabled; persistent QQ data in ./snowluma-* was kept.\n'
        ;;
    status)
        if [ "$#" -ne 1 ]; then
            usage
            exit 2
        fi
        docker compose --profile snowluma ps --all snowluma
        if [ -n "$(docker compose --profile snowluma ps --status running -q snowluma 2>/dev/null || true)" ]; then
            docker compose --profile snowluma exec -T snowluma \
                python3 /usr/local/lib/yuki-snowluma/healthcheck.py --json || true
        fi
        ;;
    logs)
        if [ "$#" -gt 2 ]; then
            usage
            exit 2
        fi
        tail_lines="${2:-200}"
        docker compose --profile snowluma logs --tail "$tail_lines" --no-color snowluma
        ;;
    *)
        if [ "$#" -ne 1 ]; then
            usage
            exit 2
        fi
        enable_with_image "$1"
        ;;
esac
