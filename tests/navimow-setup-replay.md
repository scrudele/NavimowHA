# Offline Navimow setup replay

This review helper checks how the integration classifies setup errors with the
published `navimow-sdk` 0.1.2 wheel. It does not change the integration's
dependency constraint, need a Home Assistant installation, or contact Navimow,
MQTT, or any device. It executes the checked-out integration's
`async_setup_entry` function with fake HA services and HTTP transport, while
the API client and its error types are loaded directly from the verified SDK
wheel.

From the NavimowHA checkout, using Python 3.11 or newer:

```sh
# Preparation needs package index access. The replay itself does not.
replay_env="$(mktemp -d)"
python3 -m venv "$replay_env/venv"
python="$replay_env/venv/bin/python"
"$python" -m pip download --only-binary=:all: --dest "$replay_env/wheels" navimow-sdk==0.1.2
"$python" -m pip install --no-index --find-links "$replay_env/wheels" navimow-sdk==0.1.2
wheel="$replay_env/wheels/navimow_sdk-0.1.2-py3-none-any.whl"
"$python" -B tests/replay_setup_http_outcomes.py --sdk-wheel "$wheel"
```

The script refuses any wheel that does not match the [official 0.1.2 wheel
SHA-256](https://pypi.org/project/navimow-sdk/0.1.2/#files):
`e6282af7436c49bcff728dd84a7bd96062df0596680e17fced0caf0d5524dd70`.

At review head `f87ca5a1f21b81b8d7c53b6ed02b77a6712e0577`, both
device discovery and MQTT-info classify HTTP 401 as reauthentication and HTTP
503, a plain timeout, and an SDK-wrapped connection error as retryable.
Failures do not install the integration entry or forward platforms. A clean
positive control crosses the two successful endpoints and forwards once.
This is nine cases against the real SDK request/error path, not an end-to-end
HA, MQTT or live device test.

For a historical control, extract the exact pre-fix source without changing
the current checkout and run the same replay in baseline-expectation mode:

```sh
baseline="$replay_env/baseline"
mkdir -p "$baseline/custom_components/navimow"
git show 2331841f1fbb5b28440228426469d2ceab0cbb28:custom_components/navimow/__init__.py \
  > "$baseline/custom_components/navimow/__init__.py"
"$python" -B tests/replay_setup_http_outcomes.py --sdk-wheel "$wheel" --repo "$baseline" --before
```

The baseline reproduces both 401s incorrectly retrying and the discovery
timeout incorrectly requesting reauthentication. Omitting `--before` makes the
regression replay reject those old outcomes.
