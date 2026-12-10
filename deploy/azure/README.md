# Zof Neutral pilot on Azure

`deploy.sh` builds the committed checkout with the `azure-pilot` target of the shared Dockerfile. It tags the image with the full Git SHA, takes the manifest digest from that build, and creates or updates one dedicated Container App by digest. Each run rebuilds the image. Updates to base images or OS packages can produce a different digest from the same Git SHA. Treat a new digest as a new release. The app serves HTTPS and WebSockets. Its single replica listens on port 8000, mounts Azure Files at `/data`, and uses `GET /health` for startup, readiness and liveness. That endpoint checks the server process. Chat and host connectivity require the separate acceptance checks below.

## Provisioning

Before a release, the operator provides these resources in the selected subscription and resource group.

- An Azure Container Registry with ACR Tasks build access and managed-identity image pulls enabled (ACR's ARM audience setting). The deployment identity needs permission to submit builds, read the resources below, deploy a Container App and assign its user-assigned identity.
- An externally reachable Container Apps environment on a dedicated subnet in the Copilot VNet. Confirm its DNS resolves the Key Vault, PostgreSQL, file share, registry and Copilot endpoints as required by their network policies. Confirm private Copilot ingress and routing from the server subnet. The script checks the environment subnet against the supplied VNet ID. Only the operator can confirm the service behind the private URL belongs to the intended tenant.
- A dedicated user-assigned managed identity with Key Vault Secrets User access to the listed secrets and pull permission on the pilot image (AcrPull, or the equivalent repository reader on an ABAC-enabled registry). Container Apps uses the identity for secret resolution and image pulls. The application container is configured with identity lifecycle `None`.
- A PostgreSQL Flexible Server with public access disabled, a dedicated database, and an application login that can create and migrate the application schema. Set the `database-url` secret to a PostgreSQL URI with the Azure server FQDN, database name, percent-encoded userinfo, `sslmode=verify-full` and, where needed, `sslrootcert=/etc/ssl/certs/ca-certificates.crt`. These are the supported query parameters. The container checks the host and TLS settings before the Docker entrypoint reads `DATABASE_URL`.
- An Azure Files share registered as writable storage on the Container Apps environment. Use a dedicated share and database with a known account roster. The share holds artifacts in `/data/artifacts` and operator settings in `/data`. Keep public sharing disabled in the administrator settings. A persisted administrator override takes precedence over the boot default.
- A Key Vault populated by its owner. The script only handles secret references. Use a strong generated bootstrap password and at least 32 random bytes encoded as hex for the stable cookie signing secret.

| Key Vault secret | Server environment variable |
| --- | --- |
| `zof-copilot-url` | `ZOF_COPILOT_URL` |
| `zof-copilot-service-token` | `ZOF_COPILOT_SERVICE_TOKEN` |
| `zof-tenant-id` | `ZOF_TENANT_ID` |
| `database-url` | `DATABASE_URL` |
| `accounts-init-admin-password` | `OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD` |
| `accounts-cookie-secret` | `OMNIGENT_ACCOUNTS_COOKIE_SECRET` |
| `anthropic-api-key` | `ANTHROPIC_API_KEY` |
| `openai-api-key` | `OPENAI_API_KEY` |

## Accounts and hosts

The pilot pins built-in accounts. An empty database gets the initial `admin` account before routes are served. The startup guard refuses an empty bootstrap password or cookie secret. Once a password account exists, public setup returns 409 and restarting with a new bootstrap secret leaves the existing password in effect. Rotate an existing account through the account or member settings. The accounts router requires an administrator to mint an invite and redeems it once before registration; OIDC sign-in and callback routes are absent in this mode. Invite URLs grant access and belong in a private channel.

The server coordinates sessions. Direct Zof, Claude and Codex each need a compatible execution host. For this pilot an invited user installs the same release on a trusted machine, provisions the native CLI authentication and the workspace, then runs:

```sh
omnigent login "$PILOT_HTTPS_URL"
omnigent host --server "$PILOT_HTTPS_URL"
```

Select the registered host for the chat. A real repository diff comes from the workspace available to that host. The Azure profile has no managed sandbox provider. A separately provisioned managed host would require its own supported launcher and compatible host image. The Neutral server calls Copilot over the private network after checking the session and actor. Keep the shared Copilot token and server model keys out of browser code, host environments and agent shells.

## Preview locally

With Bash, Git and Python 3, the following command prints the Azure commands and the ARM template using synthetic resource metadata. It needs no login or credentials.

```sh
export AZ_SUBSCRIPTION_ID=00000000-0000-0000-0000-000000000000
export AZ_RESOURCE_GROUP=example-group AZ_LOCATION=example-region
export AZ_ACR_NAME=exampleregistry AZ_CONTAINERAPPS_ENV=example-env AZ_APP_NAME=example-app
export AZ_KEYVAULT_NAME=example-vault AZ_POSTGRES_SERVER=example-postgres
export AZ_IDENTITY_NAME=example-identity AZ_ENV_STORAGE_NAME=example-files
export AZ_COPILOT_VNET_ID="/subscriptions/$AZ_SUBSCRIPTION_ID/resourceGroups/$AZ_RESOURCE_GROUP/providers/Microsoft.Network/virtualNetworks/example-net"
bash -n deploy/azure/deploy.sh
shellcheck deploy/azure/deploy.sh
deploy/azure/deploy.sh --dry-run
```

## Operator release

1. Agree the rollout with the owner and post a CLAIM on the `dash` board. Confirm the private Copilot origin, tenant, registered host, DNS and access grants. Verify the expected Git revision contains the complete integration and pilot assets.
2. Set the resource variables above to the approved resources. Use Azure CLI with the Container Apps commands installed. Run `deploy/azure/deploy.sh` from the reviewed checkout. It uploads a Git archive of the commit. ARM updates the dedicated app in incremental mode. An existing app with a different ownership tag is refused.
3. Sign in as `admin` through the printed deployment's Container Apps HTTPS origin. Check public setup is closed, a registration without an invite is refused, and a single-use invite admits its recipient. In a fresh Zof chat verify a streamed advisory answer. In a Codex Native chat on a registered host, ask Zof to review a known diff and verify that the intended diff reaches Zof and the answer ends with the advisory notice. A pilot that also offers Claude SDK can run this check in that chat. For the planned gate-off check, the operator can temporarily remove the `ZOF_COPILOT_URL` environment binding in an approved revision and confirm the existing chat shows the unconfigured message on its next turn.
4. Post a RELEASE on the board with the Git SHA, image digest and acceptance result. For a rollback, redeploy the previously recorded working digest against a compatible database. Keep credentials and invite URLs out of the board.
