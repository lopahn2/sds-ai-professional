"""Named owner reads and their deployed read-only authorization."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app.k8s import Kube


ROOT = Path(__file__).resolve().parents[2]


class ApiError(Exception):
    def __init__(self, status):
        self.status = status


@pytest.mark.parametrize("method,group,api_method", [
    ("get_deployment", "apps", "read_namespaced_deployment"),
    ("get_replicaset", "apps", "read_namespaced_replica_set"),
    ("get_statefulset", "apps", "read_namespaced_stateful_set"),
    ("get_daemonset", "apps", "read_namespaced_daemon_set"),
    ("get_job", "batch", "read_namespaced_job"),
    ("get_cronjob", "batch", "read_namespaced_cron_job"),
])
def test_named_owner_reads_return_resource_handle_404_and_propagate_errors(method, group, api_method):
    read = Mock(return_value={"metadata": {"name": "owner"}})
    api = SimpleNamespace(**{api_method: read})
    kube = object.__new__(Kube)
    kube.api_client = object()
    kube.apps = api if group == "apps" else SimpleNamespace()
    batch_api = Mock(return_value=api if group == "batch" else SimpleNamespace())
    kube.client = SimpleNamespace(ApiException=ApiError, BatchV1Api=batch_api)
    kube.to_dict = lambda value: value

    assert getattr(kube, method)("target", "owner") == {"metadata": {"name": "owner"}}
    read.assert_called_once_with("owner", "target", _request_timeout=8)
    if group == "batch":
        batch_api.assert_called_once_with(kube.api_client)
    else:
        batch_api.assert_not_called()
    read.side_effect = ApiError(404)
    assert getattr(kube, method)("target", "owner") is None
    read.side_effect = ApiError(403)
    with pytest.raises(ApiError) as error:
        getattr(kube, method)("target", "owner")
    assert error.value.status == 403


def test_core_reader_can_get_each_owner_kind_without_write_grants():
    documents = yaml.safe_load_all((ROOT / "deploy/base/liveprobe/liveprobe.yaml").read_text())
    role = next(d for d in documents if d["kind"] == "ClusterRole" and d["metadata"]["name"] == "liveprobe-reader")
    for group, resource in (("apps", "deployments"), ("apps", "replicasets"),
                            ("apps", "statefulsets"), ("apps", "daemonsets"),
                            ("batch", "jobs"), ("batch", "cronjobs")):
        assert any(group in r["apiGroups"] and resource in r["resources"] and "get" in r["verbs"]
                   and not r.get("resourceNames") for r in role["rules"])
    assert all(set(r["verbs"]) <= {"get", "list", "watch"} for r in role["rules"])
