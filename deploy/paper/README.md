# Paper deployment group

SPX, NDX and XSP paper strategies share one approved release and one deployment command on Helios. Each strategy retains its own container, configuration, credentials, metrics endpoint and lifecycle. The paper group uses the existing `infra` Compose project and `monitoring_net` network. SPX live and the subminute recorder use their own Compose projects and deployment procedures.

## Release preparation

Stage the tested image by immutable digest and build a host-local Compose release manifest containing exactly `app_spx`, `app_ndx` and `app_xsp`. Preserve each service's effective configuration, environment-file references, permissions, mounts, ports, credentials and collector offsets. Resolve the existing release's per-service Compose stacks using their recorded environment files and profiles. When consolidating those stacks, compare the fully rendered old and new service definitions in memory and report only the names of changed fields. Keep the generated manifest and its rollback record on Helios with restricted permissions. Never copy secret values into Git or print the rendered environment. Record the previous commands and image IDs before a rollout.

On December 23, 2026, the paper group's first consolidated manifest was staged at `/opt/butterflyguy-releases/paper-group-01b81d4/compose.json`. The existing three service config hashes matched exactly and activation preserved every running container. The release's gateway credential file remains at its existing protected location. The host convenience command `/opt/butterflyguy/infra/paper-compose` points to this release; update that pointer only after verifying a replacement release.

## Manage the group

Use the previous section's release manifest and protected gateway environment file. These commands validate or inspect all three paper services, or preview a rollout:

```bash
deploy/paper/manage.sh validate "$PAPER_MANIFEST" "$GATEWAY_ENV_FILE"
deploy/paper/manage.sh status "$PAPER_MANIFEST" "$GATEWAY_ENV_FILE"
deploy/paper/manage.sh plan "$PAPER_MANIFEST" "$GATEWAY_ENV_FILE"
```

For an approved production rollout, first verify that the paper and live databases have no open positions or unresolved order intents, the broker is flat, and the live pilot is stopped. Use the staged rollback record and health checks. Execute the group command during the approved deployment window:

```bash
deploy/paper/manage.sh rollout "$PAPER_MANIFEST" "$GATEWAY_ENV_FILE"
```

The command targets the three paper services explicitly, bypasses dependency recreation and requires the staged image to be available locally. It does not fetch or build an image. Avoid `docker compose down` and `--remove-orphans` in the shared `infra` project, which also contains persistent infrastructure.

After rollout, check the image digest and effective paper guards for all three strategies, `/health` and `/ready` on ports 8000, 8001 and 8003, Prometheus scrape health, and the position and order databases. NDX and XSP can legitimately report `gateway_market_closed` outside market hours. Verify that the live and recorder container identities were preserved. Restore the recorded service configurations if validation fails. Use [the live session runbook](../spx-live/README.md) separately for real-money trading.
