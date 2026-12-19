"""Fuzz target for REST response decoding.

Drives checks.gh_api on the gh and httpx transports and the shape check each
caller applies to the result (_require_dict, _require_list, search_issues_page).

Run locally on Linux with atheris installed:

    cd fuzz && mkdir -p /tmp/corpus
    python rest_response_fuzzer.py -dict=json.dict /tmp/corpus corpus/rest_response_fuzzer

New inputs go to the first directory, so the committed seed corpus stays as is.
"""

import sys

import atheris

with atheris.instrument_imports(include=["taken"]):
    import harness


def TestOneInput(data):
    harness.rest_one_input(data)


def main():
    harness.setup()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
