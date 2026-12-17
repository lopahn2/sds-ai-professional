"""Package one sealed Spring reservation JAR using the existing local Java runtime."""

from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from evaluation.jdbc_product_source import sealed_source
from evaluation.matched_recovery_campaign import write_new
from liveprobe.app.application.catalog import DEV_RESERVATION_PROFILE
from liveprobe.application_runner.host import local_build_host
from liveprobe.application_runner.image_build import inspect_image, local_image, write_build_receipts
from liveprobe.application_runner.provenance import provenance_directory, source_hashes
from liveprobe.application_runner.source import source_files


RUNTIME = "eclipse-temurin@sha256:49e21e16e3c86eb7816a44a67549910ed090fbeb40c29c525d58bf5e02e91b0f"
LABEL = "liveprobe.io/eval-artifact"


def inspect(image):
    with local_build_host() as host:
        return inspect_image(host, image)


def package(jar: Path, *, hashes, provenance=None, expected_jar_digest=None) -> dict:
    jar = jar.resolve(strict=True)
    source = jar.parent.parent
    if source_hashes(source_files(source)) != hashes:
        raise ValueError("the packaged source differs from the verified build")
    if jar.suffix != ".jar" or not 100_000 < jar.stat().st_size < 48 * 1024 * 1024:
        raise ValueError("expected one bounded Spring Boot JAR")
    with ZipFile(jar) as archive:
        main = "BOOT-INF/classes/io/liveprobe/trial/ReservationApplication.class"
        workload = "BOOT-INF/classes/io/liveprobe/trial/ReservationQuery.class"
        if archive.namelist().count(main) != 1 or archive.namelist().count(workload) != 1 or archive.testzip():
            raise ValueError("the expected reservation application archive is absent")
    digest = sha256(jar.read_bytes()).hexdigest()
    if expected_jar_digest is not None and digest != expected_jar_digest:
        raise ValueError("the packaged archive differs from the verified build")
    profile = DEV_RESERVATION_PROFILE
    repository = profile['image_repository']
    with local_build_host() as host, TemporaryDirectory(prefix='reservation-jar-') as scratch:
        base = inspect_image(host, RUNTIME)
        if RUNTIME not in base["RepoDigests"]:
            raise ValueError("the sealed local runtime image is unavailable")
        artifact = Path(scratch) / 'app.jar'
        shutil.copyfile(jar, artifact)
        if sha256(artifact.read_bytes()).hexdigest() != digest:
            raise ValueError("the packaged archive changed")

        (artifact.parent / 'Dockerfile').write_text(
            f'FROM {RUNTIME}\nCOPY app.jar /app.jar\nUSER 10001\nEXPOSE 8080\n'
            'ENTRYPOINT ["java"]\nCMD ["-XX:ActiveProcessorCount=2", "-jar", "/app.jar"]\n'
            f'LABEL {LABEL}={digest}\n'
        )

        def produce(private):
            if host.invoke(['build', '--pull=false', '--network=none', '--tag', private, str(artifact.parent)],
                           timeout=150).returncode:
                raise ValueError('reservation_runtime_build_failed')

        def validate(private, image):
            config = image["Config"]
            if (config["Labels"].get(LABEL) != digest or config["Entrypoint"] != ["java"]
                    or config["Cmd"] != ["-XX:ActiveProcessorCount=2", "-jar", "/app.jar"]
                    or config["User"] != "10001" or image["RootFS"]["Layers"][:-1] != base["RootFS"]["Layers"]
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", image["Id"])):
                raise ValueError("the local image does not prove the expected artifact and base")

        def record(image):
            write_build_receipts(provenance_directory(provenance), {}, profile, image, source, hashes)

        reference, image = local_image(host, repository, 'artifact-' + digest[:20], produce, record, validate=validate)
    return {"image": reference, "runtime_image_id": image["Id"], "jar_sha256": digest, "source_runtime": RUNTIME}


def package_sealed(compiled, variant, *, provenance=None):
    archive, hashes = sealed_source(compiled, variant)
    return package(archive, hashes=hashes, provenance=provenance,
                   expected_jar_digest=compiled['jar_sha256'][variant])


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--compiled", type=Path, required=True)
    parser.add_argument("--variant", required=True)
    parser.add_argument("--provenance-dir", type=Path)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    row = package_sealed(json.loads(args.compiled.read_bytes()), args.variant, provenance=args.provenance_dir)
    write_new(args.receipt, row)
    print(json.dumps(row))
