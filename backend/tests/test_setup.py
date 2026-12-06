from base64 import b64encode
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
import yaml

from backend.core.config import load_app_config
from backend.main import create_app


SETUP = "/api/v1/setup"
HEADERS = {"X-Local-Token": "setup-fixture-auth"}


def test_setup_manages_modules_and_trusted_files(tmp_path, monkeypatch):
    config_dir = tmp_path / "alternate"
    config_dir.mkdir()
    monkeypatch.delenv("MONITOR_PLUGINS_DIR", raising=False)
    stored = config_dir / "modules.yaml"
    stored.write_text("modules: []\nlocal_metadata: keep\n", encoding="utf-8")
    config = load_app_config(config_dir, tmp_path)
    source = Path("examples/plugins/example_agency.py").read_text(encoding="utf-8")
    marker = tmp_path / "loaded"
    source += f"\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n"
    with TestClient(create_app(config, local_token=HEADERS["X-Local-Token"])) as client:
        assert client.get(SETUP).status_code == 401
        client.headers.update(HEADERS)
        plugin = {"filename": "example_agency.py", "source": source, "trusted": True}
        assert client.post(SETUP + "/plugins", json={**plugin, "trusted": False}).status_code == 422
        assert client.post(SETUP + "/plugins", json={**plugin, "filename": "../invalid.py"}).status_code == 422
        assert client.post(SETUP + "/plugins", json=plugin).status_code == 201
        preview = client.get(SETUP + "/demo/example_agency", params={"category": "agency"})
        assert preview.status_code == 200
        assert preview.json()["name"] == "演示数据"
        assert preview.json()["category"] == "agency"
        assert not marker.exists()
        assert client.post(SETUP + "/plugins", json={**plugin, "filename": "duplicate.py"}).status_code == 409
        revision = client.get(SETUP).json()["revision"]
        assert not marker.exists()
        data = {
            "revision": revision, "module_id": "agency-a", "type": "example_agency", "category": "agency",
            "name": "Example", "enabled": True, "poll_interval_sec": 60, "timeout_sec": 15,
            "params": {"cash": 120, "headers": {"余额": {"width": 120}}},
        }
        assert client.post(SETUP + "/modules", json={**data, "params": {"api_key": "fixture"}}).status_code == 422
        response = client.post(SETUP + "/modules", json=data)
        assert response.status_code == 201
        assert client.put(SETUP + "/modules/agency-a", json=data).status_code == 409
        assert client.delete(SETUP + "/plugins/example_agency.py").status_code == 409
        data["revision"] = response.json()["revision"]
        assert client.put(SETUP + "/modules/agency-a", json={**data, "name": "Edited", "enabled": False}).status_code == 200
        assert client.get(SETUP).json()["modules"][0]["name"] == "Edited"
        assert client.get(SETUP).json()["modules"][0]["params"] == data["params"]
        assert yaml.safe_load(stored.read_bytes())["local_metadata"] == "keep"

    with TestClient(create_app(load_app_config(config_dir, tmp_path), local_token=HEADERS["X-Local-Token"])) as client:
        assert marker.exists()
        client.headers.update(HEADERS)
        revision = client.get(SETUP).json()["revision"]
        assert client.delete(SETUP + "/modules/agency-a", params={"revision": revision}).status_code == 200
        assert client.delete(SETUP + "/plugins/example_agency.py").status_code == 200
        assert not (tmp_path / "plugins" / "example_agency.py").exists()


def test_setup_validates_targets_and_hides_existing_credentials(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    stored = config_dir / "modules.yaml"
    stored.write_text("""
modules:
  - module_id: node
    type: server_node
    category: server
    name: Node
    enabled: false
    params:
      probe:
        source: http
        token: internal-sample
        url: http://example.invalid/metrics
""", encoding="utf-8")
    config = load_app_config(config_dir, tmp_path)
    with TestClient(create_app(config, local_token=HEADERS["X-Local-Token"]), headers=HEADERS) as client:
        data = client.get(SETUP).json()
        item = data["modules"][0]
        assert "token" not in item["params"]["probe"]
        item.update(revision=data["revision"], enabled=True, poll_interval_sec=20, timeout_sec=10)
        updated = client.put(SETUP + "/modules/node", json=item)
        assert updated.status_code == 200
        assert yaml.safe_load(stored.read_bytes())["modules"][0]["params"]["probe"]["token"] == "internal-sample"
        website = dict(item, revision=updated.json()["revision"], module_id="site", type="https_probe", category="website")
        assert client.post(SETUP + "/modules", json={**website, "params": {"url": "http://example.invalid"}}).status_code == 422
        assert client.post(SETUP + "/modules", json={**website, "params": {"url": "https://a:b@example.invalid"}}).status_code == 422
        assert client.post(SETUP + "/modules", json={**website, "parent_server_id": "node", "params": {"url": "https://example.invalid"}}).status_code == 201


def test_setup_hides_nested_credentials_and_keeps_them_when_other_fields_change(tmp_path, monkeypatch):
    monkeypatch.delenv("MONITOR_PLUGINS_DIR", raising=False)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    stored = config_dir / "modules.yaml"
    hidden = "not-a-real-secret-setup-canary"
    params = {
        "url": f"https://example.invalid/metrics?%58-Amz-Signature={hidden}",
        "headers": {"Authorization": hidden, "X-Custom-Label": "visible"},
        "options": {"accessToken": hidden, "ordinary": "remove me"},
        "mixed": [{"x-api-key": hidden}, {"ordinary": "array member"}],
        "keyword": "clear me",
    }
    module = {
        "module_id": "website",
        "type": "website",
        "category": "website",
        "name": "Website",
        "enabled": False,
        "poll_interval_sec": 20,
        "timeout_sec": 10,
        "params": params,
        "private_metadata": hidden,
    }
    stored.write_text(yaml.safe_dump({"modules": [module]}), encoding="utf-8")
    config = load_app_config(config_dir, tmp_path)
    with TestClient(create_app(config, local_token=HEADERS["X-Local-Token"]), headers=HEADERS) as client:
        response = client.get(SETUP)
        assert response.status_code == 200
        assert hidden not in response.text
        inventory = response.json()
        draft = inventory["modules"][0]
        assert draft["params"]["headers"] == {"X-Custom-Label": "visible"}
        assert draft["params"]["options"] == {"ordinary": "remove me"}
        assert "mixed" not in draft["params"]
        assert "url" not in draft["params"]
        revision = inventory["revision"]

        before = stored.read_bytes()
        unsafe_edits = [
            {"headers": {"X-API-Key": hidden}},
            {"options": {"accessToken": hidden}},
            {"mixed": [{"url": f"https://example.invalid/?%61ccess_token={hidden}"}]},
            {"url": f"https://example.invalid/?xGoogSignature={hidden}"},
            {"url": f"https://example.invalid/#accessToken={hidden}"},
        ]
        for request_params in unsafe_edits:
            rejected = client.put(SETUP + "/modules/website", json={
                **draft, "revision": revision, "params": request_params,
            })
            assert rejected.status_code == 422
            assert hidden not in rejected.text
            assert stored.read_bytes() == before

        updated = client.put(SETUP + "/modules/website", json={
            **draft, "name": "Edited", "enabled": True, "revision": revision,
            "params": {"headers": {"X-Custom-Label": "edited"}},
        })
        assert updated.status_code == 200
        assert hidden not in updated.text
        saved = yaml.safe_load(stored.read_bytes())["modules"][0]
        assert saved["name"] == "Edited"
        assert saved["private_metadata"] == hidden
        assert saved["params"] == {
            "url": params["url"],
            "headers": {"X-Custom-Label": "edited"},
            "options": {"accessToken": hidden},
            "mixed": params["mixed"],
        }
        assert hidden not in client.get(SETUP).text


def test_setup_hides_basic_credentials_and_rejects_new_values(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    stored = config_dir / "modules.yaml"
    encoded = b64encode(b"sample-user:sample-password").decode()
    module = dict(module_id="existing", type="mock", name="Fixture", category="custom",
                  params={"options": {"description": "Basic monitoring", "value": f"bAsIc {encoded}"}})
    stored.write_text(yaml.safe_dump({"modules": [module]}), encoding="utf-8")
    with TestClient(create_app(load_app_config(config_dir, tmp_path), local_token=HEADERS["X-Local-Token"]),
                    headers=HEADERS) as client:
        inventory = client.get(SETUP)
        assert encoded not in inventory.text
        before = stored.read_bytes()
        module = inventory.json()["modules"][0]
        assert module["params"] == {"options": {"description": "Basic monitoring"}}
        draft = dict(module, revision=inventory.json()["revision"], enabled=False, poll_interval_sec=60, timeout_sec=15)
        unsafe = {"options": [{"description": f"copy of 'Basic {encoded.rstrip('=')}'"}]}
        created = client.post(SETUP + "/modules", json=dict(draft, module_id="new", params=unsafe))
        edited = client.put(SETUP + "/modules/existing", json=dict(draft, params=unsafe))
        assert created.status_code == edited.status_code == 422
        assert encoded.rstrip("=") not in created.text + edited.text
        assert stored.read_bytes() == before
        assert client.post(SETUP + "/modules", json=dict(draft, module_id="normal")).status_code == 201


def test_setup_blocks_plaintext_headers_on_create_edit_and_legacy_read(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    stored = config_dir / "modules.yaml"
    canary = "setup-fictitious-header-value"
    sensitive = ("X-Access-Key", "X-Private-Key", "X-CSRF", "X-XSRF", "X-Sig", "X-Pwd",
                 "AuthToken", "AccessToken", "X-ApiKey", "SessionId", "SecretKey", "x-authtoken")
    params = {
        "headers": {**dict.fromkeys(sensitive, canary), "X-Demo-Trace": canary, "X-Team": "ops"},
        "secret_headers": ["x-demo-trace"],
        "probe_token_secret_key": "probe",
    }
    old = dict(module_id="site", type="website", category="website", name="Website",
               enabled=False, poll_interval_sec=60, timeout_sec=5, params=params)
    stored.write_text(yaml.safe_dump({"modules": [old]}), encoding="utf-8")
    config = load_app_config(config_dir, tmp_path)
    with TestClient(create_app(config, local_token=HEADERS["X-Local-Token"]), headers=HEADERS) as client:
        inventory = client.get(SETUP)
        assert canary not in inventory.text
        draft = inventory.json()["modules"][0]
        draft["revision"] = inventory.json()["revision"]
        assert draft["params"]["headers"] == {"X-Team": "ops"}

        before = stored.read_bytes()
        unsafe_headers = [(name, canary) for name in sensitive] + [
            ("X-Team", f"Basic {canary}"), ("Referer", f"https://example.invalid/?X-Amz-Signature={canary}"),
        ]
        for name, value in unsafe_headers:
            unsafe = {**draft, "params": {"headers": {name: value}}}
            for response in (client.post(SETUP + "/modules", json={**unsafe, "module_id": "new"}),
                             client.put(SETUP + "/modules/site", json=unsafe)):
                assert response.status_code == 422
                assert canary not in response.text
        alias = client.put(SETUP + "/modules/site", json={**draft, "params": {"headers": {"X-Demo-Trace": canary}}})
        assert alias.status_code == 422
        assert canary not in alias.text
        assert stored.read_bytes() == before

        assert client.put(SETUP + "/modules/site", json=draft).status_code == 200
        assert canary.encode() not in stored.read_bytes()
        saved = yaml.safe_load(stored.read_bytes())["modules"][0]["params"]
        assert saved == {**params, "headers": {"X-Team": "ops"}}


@pytest.mark.parametrize(("kind", "category", "malformed"), [
    ("website", "website", ["Authorization: setup-shape-canary"]),
    ("agency_demo", "agency", "X-Fixture: setup-shape-canary"),
])
def test_setup_malformed_http_headers_fail_closed(tmp_path, kind, category, malformed):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    stored = config_dir / "modules.yaml"
    old = dict(module_id="target", type=kind, category=category, name="Target", enabled=False,
               poll_interval_sec=30, timeout_sec=5, params={"headers": malformed})
    stored.write_text(yaml.safe_dump({"modules": [old]}), encoding="utf-8")
    with TestClient(create_app(load_app_config(config_dir, tmp_path), local_token=HEADERS["X-Local-Token"]),
                    headers=HEADERS) as client:
        inventory = client.get(SETUP)
        assert "setup-shape-canary" not in inventory.text
        draft = inventory.json()["modules"][0]
        assert draft["params"] == {}
        draft["revision"] = inventory.json()["revision"]
        unsafe = {**draft, "params": {"headers": malformed}}
        for response in (client.put(SETUP + "/modules/target", json=unsafe),
                         client.post(SETUP + "/modules", json={**unsafe, "module_id": "new"})):
            assert response.status_code == 422
            assert "setup-shape-canary" not in response.text
        assert client.put(SETUP + "/modules/target", json=draft).status_code == 200
        assert b"setup-shape-canary" not in stored.read_bytes()
