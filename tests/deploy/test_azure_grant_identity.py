"""Render the pilot ARM template without Azure credentials or network access."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/azure/deploy.sh"
SUBSCRIPTION = "00000000-0000-0000-0000-000000000000"
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/example-group/providers"
IDENTITIES = GROUP + "/Microsoft.ManagedIdentity/userAssignedIdentities/"
GRANT_SETTINGS = {
    "OMNIGENT_CREDENTIAL_CIPHER": "azure",
    "AZ_GRANT_IDENTITY_NAME": "grant-identity",
    "AZ_GRANT_KEY_ID": "https://example-vault.vault.azure.net/keys/neutral-grants",
    "ZOF_CONSOLE_ORIGIN": "https://console.example.com",
}


def dry_run(settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        env={
            "PATH": os.environ["PATH"],
            "AZ_SUBSCRIPTION_ID": SUBSCRIPTION,
            "AZ_RESOURCE_GROUP": "example-group",
            "AZ_LOCATION": "eastus",
            "AZ_ACR_NAME": "exampleregistry",
            "AZ_CONTAINERAPPS_ENV": "example-environment",
            "AZ_APP_NAME": "example-app",
            "AZ_KEYVAULT_NAME": "example-vault",
            "AZ_POSTGRES_SERVER": "example-postgres",
            "AZ_IDENTITY_NAME": "startup-identity",
            "AZ_ENV_STORAGE_NAME": "example-files",
            "AZ_COPILOT_VNET_ID": GROUP + "/Microsoft.Network/virtualNetworks/example-vnet",
            **settings,
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("use_grants", [False, True])
def test_only_dedicated_grant_identity_reaches_main_container(use_grants: bool):
    result = dry_run(GRANT_SETTINGS if use_grants else {})
    assert result.returncode == 0, result.stderr
    template, _ = json.JSONDecoder().raw_decode(result.stdout)
    app = template["resources"][0]
    config = app["properties"]["configuration"]
    startup = IDENTITIES + "startup-identity"
    grant = IDENTITIES + "grant-identity"
    expected = {startup: "None"}
    if use_grants:
        expected[grant] = "Main"
    assert {item["identity"]: item["lifecycle"] for item in config["identitySettings"]} == expected
    assert set(app["identity"]["userAssignedIdentities"]) == set(expected)
    assert {s["identity"] for s in config["secrets"]} == {startup}
    assert {r["identity"] for r in config["registries"]} == {startup}
    env = app["properties"]["template"]["containers"][0]["env"]
    grant_env = {
        item["name"]: item["value"]
        for item in env
        if item["name"].startswith("OMNIGENT_CREDENTIAL_") or item["name"] == "ZOF_CONSOLE_ORIGIN"
    }
    if use_grants:
        assert grant_env == {
            "ZOF_CONSOLE_ORIGIN": GRANT_SETTINGS["ZOF_CONSOLE_ORIGIN"],
            "OMNIGENT_CREDENTIAL_CIPHER": "azure",
            "OMNIGENT_CREDENTIAL_AZURE_KEY_ID": GRANT_SETTINGS["AZ_GRANT_KEY_ID"],
            "OMNIGENT_CREDENTIAL_AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000001",
        }
    else:
        assert grant_env == {}
    assert ("OMNIGENT_EXTRAS=azure" in result.stderr) == use_grants


@pytest.mark.parametrize(
    "setting,value",
    [
        ("AZ_GRANT_IDENTITY_NAME", ""),
        ("AZ_GRANT_IDENTITY_NAME", "STARTUP-IDENTITY"),
        ("AZ_GRANT_KEY_ID", ""),
        ("AZ_GRANT_KEY_ID", GRANT_SETTINGS["AZ_GRANT_KEY_ID"] + "/pinned-version"),
        ("AZ_GRANT_KEY_ID", "https://example.com/keys/grants"),
        ("ZOF_CONSOLE_ORIGIN", ""),
        ("ZOF_CONSOLE_ORIGIN", "http://console.example.com"),
        ("ZOF_CONSOLE_ORIGIN", "https://user@console.example.com"),
        ("ZOF_CONSOLE_ORIGIN", "https://console.example.com/account"),
    ],
)
def test_invalid_grant_inputs_stop_before_build(setting: str, value: str):
    result = dry_run({**GRANT_SETTINGS, setting: value})
    assert result.returncode != 0
    assert "az acr build" not in result.stderr
