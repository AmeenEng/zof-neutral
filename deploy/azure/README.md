# Zof Neutral pilot on Azure

`deploy.sh` builds the committed checkout with the `azure-pilot` target of the shared Dockerfile. It tags the image with the full Git SHA, takes the manifest digest from that build, and creates or updates one dedicated Container App by digest. Each run rebuilds the image. Updates to base images or OS packages can produce a different digest from the same Git SHA. Treat a new digest as a new release. The app serves HTTPS and WebSockets. Its single replica listens on port 8000, mounts Azure Files at `/data`, and uses `GET /health` for startup, readiness and liveness. That endpoint checks the server process. Chat and host connectivity require the separate acceptance checks below.

## Provisioning

Before a release, the operator provides these resources in the selected subscription and resource group.

- An Azure Container Registry with ACR Tasks build access and managed-identity image pulls enabled (ACR's ARM audience setting). The deployment identity needs permission to submit builds, read the resources below, deploy a Container App and assign its user-assigned identity.
- An externally reachable Container Apps environment on a dedicated subnet in the Copilot VNet. Confirm its DNS resolves the Key Vault, PostgreSQL, file share, registry and Copilot endpoints as required by their network policies. Confirm private Copilot ingress and routing from the server subnet. The script checks the environment subnet against the supplied VNet ID. Only the operator can confirm the service behind the private URL belongs to the intended tenant.
- A dedicated user-assigned managed identity with Key Vault Secrets User access to the listed secrets and pull permission on the pilot image (AcrPull, or the equivalent repository reader on an ABAC-enabled registry). Container Apps uses the identity for secret resolution and image pulls, with identity lifecycle `None`.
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

## Accounts and hosts

The pilot pins built-in accounts. An empty database gets the initial `admin` account before routes are served. The startup guard refuses an empty bootstrap password or cookie secret. Once a password account exists, public setup returns 409 and restarting with a new bootstrap secret leaves the existing password in effect. Rotate an existing account through the account or member settings. The accounts router requires an administrator to mint an invite and redeems it once before registration; OIDC sign-in and callback routes are absent in this mode. Invite URLs grant access and belong in a private channel.

### Connect a personal Zof Console account

Pass the trusted HTTPS `ZOF_CONSOLE_ORIGIN` and `OMNIGENT_CREDENTIAL_CIPHER` to `deploy.sh` on each release that offers workspace sign-in. The script builds the selected credential-store SDK into the image. Console must serve the `zof-neutral` device client with the single `copilot:read` scope.

| Cipher | Additional secrets in the pilot’s Azure Key Vault |
| --- | --- |
| `vault` | `neutral-transit-address` holds the HTTPS address, `neutral-transit-key` names a derived key, and `neutral-transit-token` grants encrypt/decrypt access on that key. Set `OMNIGENT_CREDENTIAL_VAULT_MOUNT` when the mount differs from `transit`. |
| `kms` | `neutral-kms-key` and `neutral-kms-region` identify the key. `neutral-kms-profile` contains the AWS shared credentials file with a `[default]` profile authorized for encrypt/decrypt on that key. The server reads the profile from a secret volume. The credential owner maintains its rotation. |
| `azure` | No additional startup secrets. Set `AZ_GRANT_KEY_ID` to the versionless Azure Key Vault key URL and `AZ_GRANT_IDENTITY_NAME` to the dedicated user-assigned identity that accesses that key. |

The pilot identity needs read access to the selected secrets. Run `deploy.sh --dry-run` to inspect the image build arguments and secret references before rollout.

For Azure, provide an RSA wrapping key and a separate grant identity in the app’s resource group. The key may belong to a centrally managed vault in a different resource group. Grant the identity **Key Vault Crypto Service Encryption User** on the key, or equivalent permission to read the key and wrap and unwrap keys. The deployment operator needs permission to attach the identity to the Container App. Allow the app to reach the vault’s data endpoint. Keep older key versions available to unwrap grants after rotation.

```sh
export OMNIGENT_CREDENTIAL_CIPHER=azure
export ZOF_CONSOLE_ORIGIN=https://console.example.com
export AZ_GRANT_IDENTITY_NAME=example-grants-identity
export AZ_GRANT_KEY_ID=https://example-vault.vault.azure.net/keys/neutral-grants
```

The script resolves the grant identity’s client ID and makes only that identity available to the main container. To test a disposable value on a Mac first, install the `azure` extra, set `OMNIGENT_CREDENTIAL_CIPHER=azure`, `OMNIGENT_CREDENTIAL_AZURE_KEY_ID` to the same key URL and `OMNIGENT_CREDENTIAL_AZURE_AUTH=cli`. Use a signed-in Azure CLI identity with the key-scoped permissions above to store, reopen and delete the test value.

Sign in to Neutral, open **Settings → Integrations → Zof**, and approve the displayed code in Console under the intended account and company. Return to Neutral and verify the connected company. **Disconnect** revokes that personal grant.

### Register an editor's pilot host

1. The operator provisions an isolated, trusted host for the editor, installs the same Neutral release, and prepares the approved repository and workspace. Configure the pilot's Claude Agent SDK connection on that host. Configure the Codex connection there if offering Codex. Use a pilot-scoped provider identity and a workspace appropriate for everyone who can run commands in it.
2. The administrator invites the editor to Zof. After redeeming the invite, the editor runs these commands in their dedicated host account. At the login prompt they replace the default `admin` username with their invited Zof username and enter their own password. The pilot supplies the model connection.

   ```sh
   omnigent login "$PILOT_HTTPS_URL"
   omnigent host --server "$PILOT_HTTPS_URL"
   ```

3. In New Chat, select that online host, its prepared workspace and **Claude Agent SDK** (`claude-advisory`), described as requiring a pilot-managed connection on the assigned host. Host registration belongs to the signed-in Zof user. Each editor sees their own registered hosts. If named session editing is enabled, the chat owner can grant another invited user **Can edit** on that chat. The registering user retains ownership of the host.

The Claude Agent SDK supports advisory diff review on the registered host. **Claude Code** uses ordinary Claude Native for terminal work with advisory disabled. **Codex** uses Codex Native and supports advisory on a turn bound to the exact submitted user input. Direct Zof also runs on a registered host. The pilot Container App coordinates these sessions. The Azure profile has no managed sandbox provider.

Keep the pilot's model connection on the trusted host. Keep the Copilot service token on the Neutral server, which checks the session and actor before contacting private Copilot. Keep provider secrets, host tokens and account passwords out of chat and invite links. The Container App omits server-side Anthropic and OpenAI keys. Optional server-side features requiring those providers need separate operator configuration.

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
3. Sign in as `admin` at the printed HTTPS origin. Check public setup is closed, registration without an invite is refused, and a single-use invite admits its recipient. As the invited editor, open a fresh Zof chat and verify a streamed advisory answer.
4. Make a distinctive, nonsecret edit to a tracked text file in the selected workspace and leave it unstaged. In the **Claude Agent SDK** chat, ask `@Zof review this diff`. Confirm the advisory tool receives the intended diff and the answer ends with the advisory notice. Repeat in **Codex** using its own submitted review request. Confirm that **Claude Code** supports terminal work with advisory unavailable. The phrase `@Zof, check this` on a change post is reserved for recorded verification.
5. With two invited editors, check the second account cannot select the first account's host in New Chat or open its private chat. Share only a disposable pilot-managed Claude chat with the second editor using edit access. Submit distinct requests from the two accounts in succession, using harmless markers. Check the advisory calls use the submitting editor and the correct turn for each request in authorized operator diagnostics. After removing edit access, confirm that account cannot submit a further request.
6. For the planned gate-off check, temporarily remove the `ZOF_COPILOT_URL` binding in an approved revision and confirm an existing chat shows the unconfigured message on its next turn. Post a RELEASE on the board with the Git SHA, image digest and acceptance result. For rollback, redeploy the previously recorded working digest against a compatible database. Keep credentials and invite URLs out of the board.
