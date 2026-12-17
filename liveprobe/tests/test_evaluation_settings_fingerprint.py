import os
import subprocess
import sys
from pathlib import Path

from pydantic import BaseModel

from app.config import AppConfig
from app.evaluation_settings import config_fingerprint, fingerprint


def test_config_fingerprint_is_stable_across_hash_seeds():
    script = """\
from app.config import AppConfig
from app.evaluation_settings import config_fingerprint
cfg = AppConfig(workload_state_signal_workloads={'alpha', 'bravo', 'charlie', 'delta', 'echo'})
print(config_fingerprint(cfg))
"""
    hashes = [subprocess.check_output(
        [sys.executable, '-c', script],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, 'PYTHONHASHSEED': seed},
        text=True,
    ).strip() for seed in ('1', '2', '3')]
    assert len(set(hashes)) == 1


def test_config_fingerprint_canonicalizes_nested_sets_and_preserves_list_order():
    class Config(BaseModel):
        entries: list[dict[str, set[str] | frozenset[str]]]
        ordered: list[str]

    first = Config(entries=[{'group': {'beta', 'alpha'}, 'frozen': frozenset({'two', 'one'})}],
                   ordered=['alpha', 'beta'])
    equivalent = Config(entries=[{'frozen': frozenset({'one', 'two'}), 'group': {'alpha', 'beta'}}],
                        ordered=['alpha', 'beta'])
    reordered = equivalent.model_copy(update={'ordered': ['beta', 'alpha']})
    changed = equivalent.model_copy(update={'entries': [{'group': {'alpha'}, 'frozen': frozenset({'one', 'two'})}]})
    assert config_fingerprint(first) == config_fingerprint(equivalent)
    assert config_fingerprint(first) != config_fingerprint(reordered)
    assert config_fingerprint(first) != config_fingerprint(changed)


def test_config_fingerprint_keeps_existing_hash_for_config_without_sets():
    cfg = AppConfig()
    assert config_fingerprint(cfg) == fingerprint(cfg.model_dump(mode='json'))


def test_config_fingerprint_keeps_sorted_set_json_representation():
    cfg = AppConfig(workload_state_signal_workloads={'charlie', 'alpha', 'bravo'})
    serialized = cfg.model_dump(mode='json')
    serialized['workload_state_signal_workloads'] = ['alpha', 'bravo', 'charlie']
    assert config_fingerprint(cfg) == fingerprint(serialized)
