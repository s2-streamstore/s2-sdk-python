# s2-sdk
<div>
  <p>
    <!-- PyPI -->
    <a href="https://pypi.org/project/s2-sdk/"><img src="https://img.shields.io/pypi/v/s2-sdk" /></a>
    <!-- Read the docs -->
    <a href="https://s2-sdk.readthedocs.io/"><img src="https://img.shields.io/readthedocs/s2-sdk/latest" /></a>
    <!-- Discord -->
    <a href="https://discord.gg/vTCs7kMkAf"><img src="https://img.shields.io/discord/1209937852528599092?logo=discord" /></a>
    <!-- LICENSE -->
    <a href="https://github.com/s2-streamstore/s2-sdk-python/blob/main/LICENSE"><img src="https://img.shields.io/github/license/s2-streamstore/s2-sdk-python" /></a>
  </p>
</div>

`s2-sdk` is the Python SDK for [S2](https://s2.dev/).

## Project links

- [PyPI](https://pypi.org/project/s2-sdk/)
- [Documentation](https://s2-sdk.readthedocs.io/)
- [GitHub](https://github.com/s2-streamstore/s2-sdk-python)
- [Migration guide](https://github.com/s2-streamstore/s2-sdk-python/blob/main/MIGRATION.md) for upgrading from an earlier version

## SDK specification

This SDK conforms to revision 1 (draft) of the [S2 SDK specification](https://github.com/s2-streamstore/s2-specs/blob/main/sdk/spec.md).
Run `uv run poe conformance-report` to inspect specification rule coverage.

## Requirements

Python >= 3.11

## Installation

You can install the package from the [Python Package Index](https://pypi.org/project/s2-sdk) using the package manager of your choice. E.g., with `pip`:

```bash
pip install s2-sdk
```

## Benchmarking a stream

From a checkout, set `S2_ACCESS_TOKEN` and choose an existing basin.
For local S2 Lite, set both `S2_ACCOUNT_ENDPOINT` and `S2_BASIN_ENDPOINT`
to `http://127.0.0.1:8080` and use a dummy token.

```sh
uv run poe bench my-basin -b 8192 -t 1 --warmup 2s -d 10s -w 1s
uv run poe bench --help
```

Like `s2 bench`, this writes to a temporary stream, verifies every record
on a live read and a catch-up read using a rolling hash, then deletes the
stream. Throughput includes warmup and drain. Latencies cover records
submitted after warmup. Total latency starts at submission and wire latency
at the winning send. Both end at acknowledgement or live read delivery.
Submit-to-accept time can include an event-loop turn or a wait for capacity.
Schedule lag measures how far the writer fell behind before submission.

## Get in touch

Join our [Discord](https://discord.gg/vTCs7kMkAf) server. We would love to hear
from you.

You can also email us at [hi@s2.dev](mailto:hi@s2.dev).
