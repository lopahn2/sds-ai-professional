"""The source runner's isolated Docker client directory accepts only its config and the Docker CLI's housekeeping."""
from pathlib import Path

from application_runner.cli import docker_client_entry_allowed


def setup(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    directory = tmp_path / "docker-client"
    directory.mkdir()
    cfg = directory / "config.json"
    cfg.write_text("{}")
    return directory, cfg, plugins


def test_config_and_cli_housekeeping_are_allowed(tmp_path):
    directory, cfg, plugins = setup(tmp_path)
    for name in (".token_seed", ".token_seed.lock"):
        (directory / name).write_text("")
    assert all(docker_client_entry_allowed(path, cfg) for path in directory.iterdir())


def test_credentials_symlinks_and_directories_are_refused(tmp_path):
    directory, cfg, plugins = setup(tmp_path)
    (directory / "credentials.json").write_text("{}")
    (directory / "contexts").mkdir()
    outside = tmp_path / "outside"
    outside.write_text("")
    (directory / ".token_seed").symlink_to(outside)
    refused = {path.name for path in directory.iterdir() if not docker_client_entry_allowed(path, cfg)}
    assert refused == {"credentials.json", "contexts", ".token_seed"}


def test_credential_free_config_is_retained_without_a_plugin_directory(tmp_path):
    directory, cfg, plugins = setup(tmp_path)
    plugins.rmdir()
    assert docker_client_entry_allowed(cfg, cfg)
