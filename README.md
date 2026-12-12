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

This SDK targets revision 1 (draft) of the [S2 SDK specification](https://github.com/s2-streamstore/s2-specs/blob/main/sdk/spec.md).
Conformance is in progress: `uv run poe conformance-report` lists each rule with
whether its tests pass, and `tests/conformance/known_gaps.txt` lists the shared
vector cases not satisfied yet.

## Requirements

Python >= 3.11

## Installation

You can install the package from the [Python Package Index](https://pypi.org/project/s2-sdk) using the package manager of your choice. E.g., with `pip`:

```bash
pip install s2-sdk
```

## Get in touch

Join our [Discord](https://discord.gg/vTCs7kMkAf) server. We would love to hear
from you.

You can also email us at [hi@s2.dev](mailto:hi@s2.dev).
