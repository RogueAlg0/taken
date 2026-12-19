"""Replay the fuzz seed corpus under plain pytest (issue #468).

The fuzz targets in fuzz/ run under atheris in ClusterFuzzLite, which
needs Linux and a native build. Replaying their corpus here keeps the
harness importable and the fail-closed contract checked on every CI run
and every platform: each input must end in parsed data or a TakenError,
never in another exception.
"""

import random
import sys
from pathlib import Path

import pytest

FUZZ_DIR = Path(__file__).resolve().parent.parent / "fuzz"
sys.path.insert(0, str(FUZZ_DIR))

import harness  # noqa: E402

TARGETS = {
    "rest_response_fuzzer": harness.rest_one_input,
    "graphql_response_fuzzer": harness.graphql_one_input,
    "cache_load_fuzzer": harness.cache_one_input,
}


def _corpus():
    for target in TARGETS:
        for path in sorted((FUZZ_DIR / "corpus" / target).iterdir()):
            yield pytest.param(target, path, id=f"{target}/{path.name}")


@pytest.fixture
def fuzz_env(monkeypatch, tmp_path):
    harness.setup(monkeypatch.setattr, cache_root=tmp_path)


@pytest.mark.parametrize(("target", "path"), list(_corpus()))
def test_seed_corpus_fails_closed(fuzz_env, target, path):
    TARGETS[target](path.read_bytes())


@pytest.mark.parametrize("target", list(TARGETS))
def test_random_inputs_fail_closed(fuzz_env, target):
    """A few hundred deterministic mutations of the seeds, no atheris needed."""
    rng = random.Random(468)
    seeds = [p.read_bytes() for p in sorted((FUZZ_DIR / "corpus" / target).iterdir())]
    for _ in range(300):
        data = bytearray(rng.choice(seeds))
        for _ in range(rng.randint(1, 4)):
            pos = rng.randrange(len(data) + 1)
            if data and rng.random() < 0.5:
                del data[min(pos, len(data) - 1)]
            else:
                data.insert(pos, rng.randrange(256))
        TARGETS[target](bytes(data))
