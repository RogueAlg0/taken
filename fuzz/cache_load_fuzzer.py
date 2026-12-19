"""Fuzz target for cache file loading.

Writes the input as the cache file for a REST or GraphQL request, then runs the
request: _cache_read, _cache_entry and the cached GraphQL payload must treat a
corrupted file as a miss.

Run locally on Linux with atheris installed:

    cd fuzz && mkdir -p /tmp/corpus
    python cache_load_fuzzer.py -dict=json.dict /tmp/corpus corpus/cache_load_fuzzer

New inputs go to the first directory, so the committed seed corpus stays as is.
"""

import sys

import atheris

with atheris.instrument_imports(include=["taken"]):
    import harness


def TestOneInput(data):
    harness.cache_one_input(data)


def main():
    harness.setup()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
