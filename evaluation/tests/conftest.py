import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_inherited_application_store(monkeypatch):
    """Evaluation admission reads the Application store named by the environment; a test sets its own store."""
    for key in ("APPLICATION_DATABASE_URL", "APPLICATION_DATABASE_URL_FILE"):
        monkeypatch.delenv(key, raising=False)

@pytest.fixture
def compound_images():
    from evaluation.compound.k8s import ORDER_IMAGE, STOCK_IMAGE

    return {
        "shop-stock": STOCK_IMAGE.rsplit(":", 1)[0] + "@sha256:" + "a" * 64,
        "shop-order": ORDER_IMAGE.rsplit(":", 1)[0] + "@sha256:" + "b" * 64,
    }


@pytest.fixture
def compound_images_file(tmp_path, monkeypatch, compound_images):
    from liveprobe.application_runner.profiles import Registry
    from liveprobe.application_runner.provenance import record_receipt, source_hashes, stage_source
    from liveprobe.application_runner.provision_proofs import repository_source

    registry = Registry(Path(__file__).resolve().parents[2])
    store = tmp_path / 'provenance'
    monkeypatch.setenv('APPLICATION_PROVENANCE_DIR', str(store))
    for service, image in compound_images.items():
        profile = registry.get(service)
        files = repository_source(registry, profile)
        source = tmp_path / service
        source.mkdir()
        stage_source(source, files)
        record_receipt(store, profile, image, source, source_hashes(files))

    path = tmp_path / "fixture-images.json"
    path.write_text(json.dumps(compound_images))
    return path
