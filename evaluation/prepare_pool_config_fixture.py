"""Stage a real JDBC workload whose capacity is controlled by Kubernetes configuration."""

from argparse import ArgumentParser
import json
from pathlib import Path
import shutil

from evaluation.matched_recovery_campaign import canonical_digest
from evaluation.prepare_jdbc_fixture import FIXTURE, JAVA_PACKAGE


CONFIG = Path("src/main/resources/application.properties")


def prepare(destination: Path) -> dict:
    destination = destination.resolve()
    if destination.is_relative_to(FIXTURE.parents[2]) or not destination.parent.is_dir():
        raise ValueError("build the fixture in a new external directory")
    common = FIXTURE / "common"
    overrides = FIXTURE / "pool"
    shutil.copytree(common, destination)
    for relative in (CONFIG, JAVA_PACKAGE / "ReservationQuery.java"):
        shutil.copyfile(overrides / relative.name, destination / relative)
    source = {p.relative_to(destination).as_posix(): p.read_text() for p in sorted(destination.rglob("*")) if p.is_file()}
    return {"source_digest": canonical_digest(source), "config_key": "RESERVATION_POOL_MAX",
            "healthy_pool": 4, "faulted_pool": 1, "query_hold_ms": 550, "connection_wait_ms": 250}


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    print(json.dumps(prepare(parser.parse_args().destination)))
