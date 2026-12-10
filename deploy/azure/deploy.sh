#!/usr/bin/env bash
# Build one committed server image and converge the dedicated pilot Container App.
set -euo pipefail
umask 077
die() { printf '%s\n' "$*" >&2; exit 1; }
dry=false
case "$#:${1:-}" in 0:) ;; 1:--dry-run) dry=true ;; *) die "Usage: $0 [--dry-run]" ;; esac

for key in AZ_SUBSCRIPTION_ID AZ_RESOURCE_GROUP AZ_LOCATION AZ_ACR_NAME AZ_CONTAINERAPPS_ENV AZ_APP_NAME AZ_KEYVAULT_NAME AZ_POSTGRES_SERVER AZ_IDENTITY_NAME AZ_ENV_STORAGE_NAME AZ_COPILOT_VNET_ID; do
    [[ -n "${!key:-}" ]] || die "Missing $key"
done
[[ $AZ_APP_NAME =~ ^[a-z]([a-z0-9-]{0,30}[a-z0-9])?$ && $AZ_APP_NAME != *--* ]] || die "Invalid Container App name"
cipher=${OMNIGENT_CREDENTIAL_CIPHER:-}
console_origin=${ZOF_CONSOLE_ORIGIN:-}
if [[ -n $cipher || -n $console_origin ]]; then
    [[ $cipher == vault || $cipher == kms || $cipher == azure ]] || die 'Set OMNIGENT_CREDENTIAL_CIPHER to vault, kms, or azure for workspace sign-in'
    python3 - <<'PY'
import os
from urllib.parse import urlsplit

raw = os.environ.get("ZOF_CONSOLE_ORIGIN", "")
try:
    url = urlsplit(raw)
    valid = (raw.isascii() and raw.isprintable() and not any(c in raw for c in " #?\\")
             and url.scheme == "https" and url.hostname and url.username is None
             and url.path in ("", "/") and url.port != 0)
except ValueError:
    valid = False
if not valid:
    raise SystemExit("Set ZOF_CONSOLE_ORIGIN to the bare HTTPS origin of the trusted Console")
PY
fi
grant_identity=
grant_client_id=
if [[ $cipher == azure ]]; then
    [[ ${AZ_GRANT_IDENTITY_NAME:-} =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{2,127}$ ]] || die 'Set AZ_GRANT_IDENTITY_NAME to the dedicated managed identity name'
    shopt -s nocasematch
    [[ $AZ_GRANT_IDENTITY_NAME != "$AZ_IDENTITY_NAME" ]] || die 'The grant identity must be separate from the image and startup-secret identity'
    shopt -u nocasematch
    [[ ${AZ_GRANT_KEY_ID:-} =~ ^https://([a-z][a-z0-9-]{1,22}[a-z0-9])\.vault\.azure\.net/keys/[a-zA-Z0-9-]{1,127}$ && ${BASH_REMATCH[1]} != *--* ]] || die 'Set AZ_GRANT_KEY_ID to a versionless Azure Key Vault key URL'
fi
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
sha=$(git -C "$root" rev-parse HEAD)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

# Each command reads metadata only or provisions from references. No secret values are inputs.
azure() {
    if [[ $dry == true ]]; then
        printf 'az ' >&2
        printf '%q ' "$@" --subscription "$AZ_SUBSCRIPTION_ID" >&2
        printf '\n' >&2
    else
        az "$@" --subscription "$AZ_SUBSCRIPTION_ID"
    fi
}
lookup() {
    local placeholder=$1
    shift
    azure "$@" --output tsv || return $?
    if [[ $dry == true ]]; then printf '%s\n' "$placeholder"; fi
}
group=(--resource-group "$AZ_RESOURCE_GROUP")
env_args=("${group[@]}" --name "$AZ_CONTAINERAPPS_ENV")
base="/subscriptions/$AZ_SUBSCRIPTION_ID/resourceGroups/$AZ_RESOURCE_GROUP/providers"
env_id=$(lookup "$base/Microsoft.App/managedEnvironments/$AZ_CONTAINERAPPS_ENV" containerapp env show "${env_args[@]}" --query id)
region=$(lookup "$AZ_LOCATION" containerapp env show "${env_args[@]}" --query location)
subnet=$(lookup "$AZ_COPILOT_VNET_ID/subnets/pilot" containerapp env show "${env_args[@]}" --query properties.vnetConfiguration.infrastructureSubnetId)
exposure=$(lookup public containerapp env show "${env_args[@]}" --query "((properties.vnetConfiguration.internal == \`true\` || properties.publicNetworkAccess == 'Disabled') && 'private') || 'public'")
domain=$(lookup 'apps.example.invalid' containerapp env show "${env_args[@]}" --query properties.defaultDomain)
identity=$(lookup "$base/Microsoft.ManagedIdentity/userAssignedIdentities/$AZ_IDENTITY_NAME" identity show "${group[@]}" --name "$AZ_IDENTITY_NAME" --query id)
if [[ $cipher == azure ]]; then
    expected="$base/Microsoft.ManagedIdentity/userAssignedIdentities/$AZ_GRANT_IDENTITY_NAME"
    metadata=$(lookup "$expected|00000000-0000-0000-0000-000000000001" identity show "${group[@]}" --name "$AZ_GRANT_IDENTITY_NAME" --query "join('|', [id, clientId])")
    IFS='|' read -r grant_identity grant_client_id <<< "$metadata"
    shopt -s nocasematch
    [[ $grant_identity == "$expected" && $grant_identity != "$identity" && $grant_client_id =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || die 'Invalid grant managed identity metadata'
    shopt -u nocasematch
fi
registry=$(lookup 'registry.example.invalid' acr show "${group[@]}" --name "$AZ_ACR_NAME" --query loginServer)
vault=$(lookup 'https://vault.example.invalid/' keyvault show "${group[@]}" --name "$AZ_KEYVAULT_NAME" --query properties.vaultUri)
storage=$(lookup ReadWrite containerapp env storage show "${env_args[@]}" --storage-name "$AZ_ENV_STORAGE_NAME" --query properties.azureFile.accessMode)
db_host=$(lookup 'postgres.example.invalid' postgres flexible-server show "${group[@]}" --name "$AZ_POSTGRES_SERVER" --query fullyQualifiedDomainName)
db_public=$(lookup Disabled postgres flexible-server show "${group[@]}" --name "$AZ_POSTGRES_SERVER" --query network.publicNetworkAccess)
owner=$(lookup '' containerapp list "${group[@]}" --query "[?name=='$AZ_APP_NAME'].not_null(tags.pilotOwner, 'unmanaged') | [0]")
[[ -z $owner || $owner == zof-neutral ]] || die 'An existing app with this name is outside the pilot'
if [[ $owner == zof-neutral && -z $cipher ]]; then
    existing=$(lookup 0 containerapp show "${group[@]}" --name "$AZ_APP_NAME" --query "length(properties.template.containers[?name=='$AZ_APP_NAME'].env[] | [?name=='ZOF_CONSOLE_ORIGIN' || name=='OMNIGENT_CREDENTIAL_CIPHER'])")
    [[ $existing == 0 ]] || die 'This pilot already has workspace sign-in settings; supply its Console origin and cipher to retain them'
fi
[[ -n $env_id && -n $identity && -n $registry && $vault == https://* && -n $db_host && -n $domain ]] || die 'Incomplete Azure resource metadata'
[[ $exposure == public && $region == "$AZ_LOCATION" && $storage == ReadWrite && $db_public == Disabled ]] || die 'Check public environment ingress, location, writable Azure Files mount and private PostgreSQL'
shopt -s nocasematch
[[ $subnet == "${AZ_COPILOT_VNET_ID%/}/subnets/"?* ]] || die 'Container Apps environment is outside the supplied Copilot VNet'
shopt -u nocasematch

# Build only the committed tree. Untracked files, local credentials and ignored files stay off ACR.
if [[ $dry == false ]]; then
    mkdir "$tmp/source"
    git -C "$root" archive "$sha" | tar -xf - -C "$tmp/source"
    for packaged in config.yaml branding-assets/logo.png branding-assets/favicon.png branding-assets/logo-dark.png \
        agents/zof/config.yaml agents/claude-advisory/config.yaml; do
        [[ -s "$tmp/source/deploy/azure/$packaged" ]] || die "Missing from committed image source: deploy/azure/$packaged"
    done
fi
digest=$(lookup "sha256:$(printf '%064d' 0)" acr build "${group[@]}" --registry "$AZ_ACR_NAME" --file "$tmp/source/deploy/docker/Dockerfile" \
    --target azure-pilot --platform linux/amd64 --build-arg "OMNIGENT_EXTRAS=$cipher" --image "$AZ_APP_NAME:$sha" --no-logs \
    --query "(outputImages || properties.outputImages)[?repository=='$AZ_APP_NAME' && tag=='$sha'].digest | [0]" "$tmp/source")
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]] || die 'ACR build returned no matching image digest'
image="$registry/$AZ_APP_NAME@$digest"

python3 - "$env_id" "$identity" "$registry" "$vault" "$domain" "$db_host" "$image" "$grant_identity" "$grant_client_id" > "$tmp/pilot.json" <<'PY'
import json
import os
import sys

environment, identity, registry, vault, domain, db_host, image, grant_identity, grant_client_id = sys.argv[1:]
name = os.environ["AZ_APP_NAME"]
secrets = {
    "ZOF_COPILOT_URL": "zof-copilot-url",
    "ZOF_COPILOT_SERVICE_TOKEN": "zof-copilot-service-token",
    "ZOF_TENANT_ID": "zof-tenant-id",
    "DATABASE_URL": "database-url",
    "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD": "accounts-init-admin-password",
    "OMNIGENT_ACCOUNTS_COOKIE_SECRET": "accounts-cookie-secret",
}
settings = {
    "OMNIGENT_AUTH_ENABLED": "1", "OMNIGENT_AUTH_PROVIDER": "accounts",
    "OMNIGENT_ACCOUNTS_BASE_URL": f"https://{name}.{domain}", "OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME": "admin",
    "OMNIGENT_PUBLIC_SHARING": "0", "OMNIGENT_DEFAULT_PUBLIC_SESSIONS": "off",
    "OMNIGENT_ADMIN_CREDENTIALS_PATH": "/data/admin-credentials",
    "OMNIGENT_BUILTIN_AGENT_DIRS": "/app/deploy/azure/agents/zof:/app/deploy/azure/agents/claude-advisory",
    "OMNIGENT_CONFIG": "/app/deploy/azure/config.yaml", "PILOT_DB_HOST": db_host,
}
cipher = os.environ.get("OMNIGENT_CREDENTIAL_CIPHER")
identities = {identity: {}}
identity_settings = [{"identity": identity, "lifecycle": "None"}]
volumes = [{"name": "data", "storageType": "AzureFile", "storageName": os.environ["AZ_ENV_STORAGE_NAME"]}]
mounts = [{"volumeName": "data", "mountPath": "/data"}]
if cipher:
    settings.update(ZOF_CONSOLE_ORIGIN=os.environ["ZOF_CONSOLE_ORIGIN"],
                    OMNIGENT_CREDENTIAL_CIPHER=cipher)
if cipher == "vault":
    secrets.update(VAULT_ADDR="neutral-transit-address", VAULT_TOKEN="neutral-transit-token",
                   OMNIGENT_CREDENTIAL_VAULT_KEY="neutral-transit-key")
    settings["OMNIGENT_CREDENTIAL_VAULT_MOUNT"] = os.environ.get("OMNIGENT_CREDENTIAL_VAULT_MOUNT") or "transit"
elif cipher == "kms":
    secrets.update(OMNIGENT_CREDENTIAL_KMS_KEY_ID="neutral-kms-key", AWS_DEFAULT_REGION="neutral-kms-region")
    settings["AWS_SHARED_CREDENTIALS_FILE"] = "/var/run/neutral-kms/credentials"
    mounts.append({"volumeName": "kms-credentials", "mountPath": "/var/run/neutral-kms"})
    volumes.append({"name": "kms-credentials", "storageType": "Secret",
                    "secrets": [{"secretRef": "neutral-kms-profile", "path": "credentials"}]})
elif cipher == "azure":
    identities[grant_identity] = {}
    identity_settings.append({"identity": grant_identity, "lifecycle": "Main"})
    settings.update(OMNIGENT_CREDENTIAL_AZURE_KEY_ID=os.environ["AZ_GRANT_KEY_ID"],
                    OMNIGENT_CREDENTIAL_AZURE_CLIENT_ID=grant_client_id)
secret_names = list(secrets.values())
if cipher == "kms":
    secret_names.append("neutral-kms-profile")
# Check prerequisites in the server process before the public setup route can exist.
guard = """import os
from sqlalchemy.engine import make_url
try:
    url = make_url(os.environ["DATABASE_URL"])
    valid = (url.drivername in ("postgres", "postgresql", "postgresql+psycopg")
             and url.host == os.environ["PILOT_DB_HOST"] and bool(url.database) and bool(url.username) and bool(url.password)
             and set(url.query) <= {"sslmode", "sslrootcert"}
             and url.query.get("sslmode") == "verify-full")
except Exception:
    valid = False
if not valid or not os.getenv("OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD", "").strip() or not os.getenv("OMNIGENT_ACCOUNTS_COOKIE_SECRET"):
    raise SystemExit("Invalid private database or accounts bootstrap configuration")
os.execvp("python", ["python", "/app/entrypoint.py"])
"""
probe = {"path": "/health", "port": 8000, "scheme": "HTTP"}
container = {
    "name": name, "image": image, "command": ["python", "-c"], "args": [guard],
    "resources": {"cpu": 1, "memory": "2Gi"},
    "env": ([{"name": k, "secretRef": v} for k, v in secrets.items()]
            + [{"name": k, "value": v} for k, v in settings.items()]),
    "volumeMounts": mounts,
    "probes": [{"type": kind, "httpGet": probe, "periodSeconds": period, "timeoutSeconds": 5, "failureThreshold": failures}
               for kind, period, failures in [("Startup", 10, 30), ("Readiness", 10, 3), ("Liveness", 30, 3)]],
}
app = {
    "type": "Microsoft.App/containerApps", "apiVersion": "2025-01-01", "name": name,
    "location": os.environ["AZ_LOCATION"], "tags": {"pilotOwner": "zof-neutral"},
    "identity": {"type": "UserAssigned", "userAssignedIdentities": identities},
    "properties": {"managedEnvironmentId": environment, "configuration": {
        "activeRevisionsMode": "Single",
        "ingress": {"external": True, "allowInsecure": False, "targetPort": 8000, "transport": "auto",
                    "traffic": [{"latestRevision": True, "weight": 100}]},
        "registries": [{"server": registry, "identity": identity}],
        "identitySettings": identity_settings,
        "secrets": [{"name": v, "keyVaultUrl": f"{vault.rstrip('/')}/secrets/{v}", "identity": identity} for v in secret_names],
    }, "template": {"containers": [container], "scale": {"minReplicas": 1, "maxReplicas": 1},
                    "volumes": volumes}},
}
json.dump({"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
           "contentVersion": "1.0.0.0", "resources": [app]}, sys.stdout, indent=2)
PY
if [[ $dry == true ]]; then cat "$tmp/pilot.json"; printf '\n'; fi
azure deployment group create "${group[@]}" --name "$AZ_APP_NAME-pilot" --mode Incremental --template-file "$tmp/pilot.json" --output none
printf 'Git %s\nImage %s\nOrigin https://%s.%s\n' "$sha" "$image" "$AZ_APP_NAME" "$domain"
