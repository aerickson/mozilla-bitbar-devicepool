# mozilla-taskcluster-devicepool

[![CI](https://github.com/mozilla-platform-ops/mozilla-bitbar-devicepool/actions/workflows/ci.yml/badge.svg)](https://github.com/mozilla-platform-ops/mozilla-bitbar-devicepool/actions/workflows/ci.yml)


This project enables the execution of Mozilla's [Taskcluster](https://taskcluster.net/) tests on Android hardware devices via API integrations with various vendors.

Currently supported vendors are [Bitbar](https://bitbar.com/) and [Lambdatest](https://www.lambdatest.com/).

## Devicepool inventory

See the configured pools and device counts for Bitbar, Bitbar v3, and LambdaTest in the
[Devicepool inventory](https://mozilla-platform-ops.github.io/mozilla-bitbar-devicepool/).
The page links to the source configs at the commit used to generate it.

The **Publish devicepool inventory** workflow refreshes the site after relevant changes
on `master` and supports manual runs from that branch. The repository's Pages source
is **GitHub Actions**.

## GitHub Actions dependency lockfile

Install the GitHub CLI extension with `gh extension install github/gh-actions-lock`.
Run `gh actions-lock` from the repository root after adding or removing a workflow
or changing a `uses:` reference. Commit the generated
[`actions.lock`](.github/workflows/actions.lock) with the workflow changes.
Run `gh actions-lock --verify-local` to check coverage offline or
`gh actions-lock --verify` to verify the pins against GitHub.

## Installation

```bash
# Clone the repository
git clone https://github.com/bclary/mozilla-bitbar-devicepool.git
cd mozilla-bitbar-devicepool

# if needed, install poetry
#   - see https://python-poetry.org/docs/ for more options and info
curl -sSL https://install.python-poetry.org | python3 -

# install poetry shell plugin
poetry self add poetry-plugin-shell

# ensure poetry and plugins are up to date
poetry self update

# activate the virtual environment
poetry shell

# install dependencies (with dev deps)
poetry install --with=dev

```

## Updates

```bash
# Update the repository
cd mozilla-bitbar-devicepool
git pull --rebase

# ensure poetry and plugins are up to date
poetry self update

# activate the virtual environment
poetry shell

# install any updated dependencies
poetry install

# Restart the service
```

## Development

```bash
poetry shell  # activate venv
pre-commit install  # install the pre-commit hook
# make changes
# commit
# test
# make a PR
```

## Testing (Unit Tests)

You must install the development requirements first.  See the "Development" section above.

```bash
# activate venv
poetry shell

# run once
pytest
#
# pytest with coverage (html and terminal)
pytest --cov --cov-report=html --cov-report=term

 # monitors files for changes and reruns
pytest-watch

# pytest-watch with coverage and double verbose
pytest-watch -- -v --cov --cov-report=html --cov-report=term

```

## Running and More Documentation

For Bitbar, see `README.bb.md`.

For Lamdatest, see `README.lt.md`.
