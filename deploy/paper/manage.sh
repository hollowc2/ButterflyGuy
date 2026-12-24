#!/bin/sh
# Operate the three paper services using an immutable, host-local release manifest.
set -eu

if [ "$#" -ne 3 ]; then
    echo "Usage: $0 <status|validate|plan|rollout> <compose-manifest> <gateway-env-file>" >&2
    exit 2
fi

action=$1
manifest=$2
gateway_env=$3
project_dir=${PAPER_PROJECT_DIR:-/opt/butterflyguy/infra}

case "$action" in
    status|validate|plan|rollout) ;;
    *) echo "Unknown paper group action: $action" >&2; exit 2 ;;
esac

compose() {
    docker compose --project-directory "$project_dir" -p infra \
        --profile ndx --profile xsp \
        --env-file "$project_dir/.env" --env-file "$gateway_env" \
        -f "$manifest" "$@"
}

# Check the actual Compose service set before executing even a dry-run.
services=$(compose config --services)
if [ "$(printf '%s\n' "$services" | LC_ALL=C sort)" != "$(printf '%s\n' app_ndx app_spx app_xsp)" ]; then
    echo "Paper release manifest must define exactly app_ndx, app_spx, and app_xsp" >&2
    exit 1
fi

case "$action" in
    status) compose ps app_spx app_ndx app_xsp ;;
    validate) compose config --quiet ;;
    plan) compose --dry-run up -d --no-deps --no-build --pull never app_spx app_ndx app_xsp ;;
    rollout) compose up -d --no-deps --no-build --pull never app_spx app_ndx app_xsp ;;
esac
