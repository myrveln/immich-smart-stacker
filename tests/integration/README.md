# Disposable Immich integration tests

These tests run the current checkout against a temporary Immich server, not an
existing photo library. Compose starts Immich, machine learning, PostgreSQL and
Valkey with a randomly assigned loopback port and isolated Docker volumes. The
harness creates temporary users and credentials, uploads fixtures, and makes
real stack writes **only in that disposable server**. It does not need your
Immich credentials or a repository `.env` file.

## Prerequisites

- Python 3.12 (the version used by CI).
- Docker with Compose v2 and a running Docker daemon.
- Network access to pull the Compose images. Wikimedia access is optional.

From the repository root, create a virtual environment if needed and install
the application dependencies:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

The first run may take several minutes while Docker downloads the images. The
server version is pinned in [`immich-version.env`](./immich-version.env), the
same file used by the pull-request workflow.

## Run locally

Run this complete block from the repository root in an interactive local
terminal using Bash or Zsh. It starts the services, runs the checks, and
continues streaming their logs until you press **Ctrl+C**:

```sh
(
  set -eu
  unset IMMICH_SERVER_VERSION IMMICH_EXPECTED_SERVER_VERSION
  unset IMMICH_TEST_APP_IMAGE IMMICH_TEST_APP_VERSION IMMICH_TEST_DOCKER_NETWORK
  unset IMMICH_TEST_APP_API_URL IMMICH_TEST_SUMMARY_FILE GITHUB_STEP_SUMMARY
  export COMPOSE_FILE=tests/integration/compose.yaml
  export COMPOSE_PROJECT_NAME="immich-local-$(date +%s)-$$"
  export IMMICH_TEST_PRINT_CREDENTIALS=true

  cleanup() {
    docker compose --env-file tests/integration/immich-version.env down --volumes --remove-orphans
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  docker compose --env-file tests/integration/immich-version.env up --detach --wait --wait-timeout 300

  port="$(docker compose --env-file tests/integration/immich-version.env port immich-server 2283 | awk -F: '{ print $NF }')"
  printf 'Disposable Immich UI: http://127.0.0.1:%s\n' "$port"
  IMMICH_TEST_API_URL="http://127.0.0.1:${port}/api" \
    IMMICH_TEST_WIKIMEDIA=true \
    .venv/bin/python -m tests.integration.provision

  printf '\nTests finished. Streaming service logs; press Ctrl+C to stop and clean up.\n'
  docker compose --env-file tests/integration/immich-version.env logs --follow
)
```

The harness prints generated admin and test-user email/password pairs to your
terminal; API keys are not printed. Open the displayed loopback UI URL and sign
in with a test account while the logs stream. The credentials are not included
in the JSON summary or Actions artifacts. Treat them as secrets: do not share,
record, or paste the terminal output into logs. Credential printing is rejected
in CI or without an interactive terminal.

Ctrl+C stops the log stream and removes this project's containers and volumes.
Cleanup also runs if setup or the tests fail. If the shell is forcibly terminated
before cleanup can run, identify the `immich-local-...` project using
`docker compose ls -a`, then run:

```sh
docker compose --project-name <project-name> --file tests/integration/compose.yaml \
  --env-file tests/integration/immich-version.env down --volumes --remove-orphans
```

Replace `<project-name>` with the specific test project name; this deletes that
project's volumes, generated credentials and all its test data. The test removes
user B's synthetic stack between scenarios; after a successful Wikimedia run,
user B has the Wikimedia stack and user A has the synthetic stack.

## What is checked

The required synthetic scenarios check incoming partner visibility with the
timeline setting disabled and enabled, exclusion of an unrelated user,
mixed-owner candidate detection, and owner-local stack creation for both
users. Each real-write scenario is preceded by a dry-run.

With `IMMICH_TEST_WIKIMEDIA=true`, the harness also downloads the current UTC
Wikimedia Commons Picture of the Day at a requested width of 800 pixels. It
generates four slightly different JPEGs, uploads two per partner, and tests
mixed-owner similarity detection and a real owner-local stack for user B. A
download or unsupported-image failure skips only this optional check and
includes the reason in the summary; a comparison or stack assertion failure
fails the run.

Apart from the displayed disposable login credentials, the harness prints a
sanitized JSON summary. Counts are **per scenario**, not
cumulative: `stacksCreated` in a dry-run counts stacks that *would* be created.
The Wikimedia `inputAssetsTotal` is measured before the time filter; the
scenario asserts that four assets remain after filtering. Images are not saved
as artifacts.

To additionally save the summary, add
`IMMICH_TEST_SUMMARY_FILE=/path/to/summary.json` alongside
`IMMICH_TEST_API_URL` in the command above. If `GITHUB_STEP_SUMMARY` is set,
the harness also writes a Markdown summary there; the block unsets it to avoid
writing to an unrelated Actions summary.

For the separate offline unit suite, install development dependencies and run:

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```
