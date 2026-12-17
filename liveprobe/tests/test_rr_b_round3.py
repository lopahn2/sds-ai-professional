"""Round three regressions for opt-in RBAC and empty HBA policies."""
import hashlib
from pathlib import Path
import subprocess

import pytest
import yaml

from app import dependency_exec
from app.dependency_exec import DependencyError
from test_rr_b_writes import HBA_LINE, HbaPod, executor, hba_step


DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
EXECUTOR = "liveprobe-dependency-executor"
RELOAD = "SELECT pg_catalog.pg_reload_conf()"


def rendered_resources(kustomization):
    result = subprocess.run(["kubectl", "kustomize", str(DEPLOY / kustomization)],
                            check=True, capture_output=True, text=True)
    return list(yaml.safe_load_all(result.stdout))


@pytest.mark.parametrize("kustomization", ["base", "overlays/portable-example"])
def test_default_install_has_no_dependency_namespace_requirement(kustomization):
    resources = rendered_resources(kustomization)
    for resource in resources:
        metadata = resource["metadata"]
        assert metadata.get("namespace") != "liveprobe-data"
        assert metadata["name"] not in {"liveprobe-data", EXECUTOR, f"{EXECUTOR}-token"}

    dep = next(resource for resource in resources
               if resource["kind"] == "Deployment" and resource["metadata"]["name"] == "liveprobe-api")
    volumes = dep["spec"]["template"]["spec"]["volumes"]
    volume = next(volume for volume in volumes if volume["name"] == "dependency-executor")
    assert volume["secret"]["secretName"] == f"{EXECUTOR}-token"
    assert volume["secret"]["optional"] is True


def test_rancher_install_provisions_namespace_before_dependency_rbac():
    resources = rendered_resources("overlays/rancher-desktop")
    kinds = [(resource["kind"], resource["metadata"].get("namespace"), resource["metadata"]["name"])
             for resource in resources]
    namespace = kinds.index(("Namespace", None, "liveprobe-data"))
    assert namespace < kinds.index(("Role", "liveprobe-data", EXECUTOR))
    assert namespace < kinds.index(("RoleBinding", "liveprobe-data", EXECUTOR))
    assert ("ServiceAccount", "liveprobe-system", EXECUTOR) in kinds


@pytest.fixture
def allow_dormant_writes(monkeypatch):
    monkeypatch.setattr(dependency_exec, "WRITES_ENABLED", True)






