"""The pilot release renders workspace linking from Key Vault references."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "azure" / "deploy.sh"


@pytest.fixture
def pilot_env():
    return {
        "PATH": os.environ["PATH"],
        "AZ_SUBSCRIPTION_ID": "example-subscription",
        "AZ_RESOURCE_GROUP": "example-group",
        "AZ_LOCATION": "example-region",
        "AZ_ACR_NAME": "exampleregistry",
        "AZ_CONTAINERAPPS_ENV": "example-env",
        "AZ_APP_NAME": "example-app",
        "AZ_KEYVAULT_NAME": "example-vault",
        "AZ_POSTGRES_SERVER": "example-db",
        "AZ_IDENTITY_NAME": "example-identity",
        "AZ_ENV_STORAGE_NAME": "example-files",
        "AZ_COPILOT_VNET_ID": "/example/network",
    }


@pytest.mark.parametrize("cipher", ["", "vault", "kms"])
def test_workspace_release_profile(pilot_env, cipher):
    env = dict(pilot_env, OMNIGENT_CREDENTIAL_CIPHER=cipher)
    if cipher:
        env["ZOF_CONSOLE_ORIGIN"] = "https://console.example.test"
    result = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"], env=env, check=True, capture_output=True, text=True
    )
    manifest, _ = json.JSONDecoder().raw_decode(result.stdout)
    app = manifest["resources"][0]["properties"]
    server = app["template"]["containers"][0]
    settings = {item["name"]: item for item in server["env"]}
    if not cipher:
        assert "ZOF_CONSOLE_ORIGIN" not in settings
        assert "OMNIGENT_CREDENTIAL_CIPHER" not in settings
        return
    assert settings["ZOF_CONSOLE_ORIGIN"]["value"] == env["ZOF_CONSOLE_ORIGIN"]
    assert settings["OMNIGENT_CREDENTIAL_CIPHER"]["value"] == cipher
    assert f"OMNIGENT_EXTRAS={cipher}" in result.stderr
    protected = {
        item["name"] for item in app["configuration"]["secrets"] if item.get("keyVaultUrl")
    }
    if cipher == "vault":
        for key in ("VAULT_ADDR", "VAULT_TOKEN", "OMNIGENT_CREDENTIAL_VAULT_KEY"):
            assert settings[key]["secretRef"] in protected
        assert "AWS_SHARED_CREDENTIALS_FILE" not in settings
    else:
        assert settings["OMNIGENT_CREDENTIAL_KMS_KEY_ID"]["secretRef"] in protected
        assert settings["AWS_DEFAULT_REGION"]["secretRef"] in protected
        path = Path(settings["AWS_SHARED_CREDENTIALS_FILE"]["value"])
        mount = next(m for m in server["volumeMounts"] if m["mountPath"] == str(path.parent))
        volume = next(v for v in app["template"]["volumes"] if v["name"] == mount["volumeName"])
        assert volume["storageType"] == "Secret"
        assert any(
            v["path"] == path.name and v["secretRef"] in protected for v in volume["secrets"]
        )
        assert "VAULT_TOKEN" not in settings


@pytest.mark.parametrize(
    ("origin", "cipher"),
    [
        ("https://console.example.test", ""),
        ("", "vault"),
        ("https://console.example.test", "unknown"),
        ("http://console.example.test", "kms"),
        ("https://user:private-marker@console.example.test", "vault"),
    ],
)
def test_invalid_workspace_settings_refused_before_build(pilot_env, origin, cipher):
    result = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        env=dict(pilot_env, OMNIGENT_CREDENTIAL_CIPHER=cipher, ZOF_CONSOLE_ORIGIN=origin),
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "az acr build" not in result.stderr
    assert "private-marker" not in result.stderr
