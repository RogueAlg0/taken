"""Fuzz target for GraphQL response decoding.

Covers the gh, httpx and persistent transports, transport.api_graphql,
_raise_for_errors and the data check in _cached_or_fetch.

Run locally on Linux with atheris installed:

    cd fuzz && mkdir -p /tmp/corpus
    python graphql_response_fuzzer.py -dict=json.dict /tmp/corpus corpus/graphql_response_fuzzer

New inputs go to the first directory, so the committed seed corpus stays as is.
"""

import sys

import atheris

with atheris.instrument_imports(include=["taken"]):
    import harness


def TestOneInput(data):
    harness.graphql_one_input(data)


def main():
    harness.setup()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
