"""Standalone offline contract replay for NavimowHA setup; see README."""
import argparse
import ast
import asyncio
import hashlib
import logging
import sys
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

WHEEL_SHA = "e6282af7436c49bcff728dd84a7bd96062df0596680e17fced0caf0d5524dd70"
SOURCE = Path("custom_components/navimow/__init__.py")
ENDPOINTS = ("/openapi/smarthome/authList", "/openapi/mqtt/userInfo/get/v2")
ORIGIN = "https://navimow.invalid"


class Retry(Exception):
    pass


class Reauth(Exception):
    pass


class OAuth:
    async def async_get_valid_token(self):
        return {"access_token": "fabricated-token"}


class FakeSDK:
    def __init__(self, **kwargs):
        self._mqtt = NS(on_message=None, client=NS())

    def connect(self):
        pass


def load_authentic_sdk(wheel):
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != WHEEL_SHA:
        raise ValueError("wrong wheel digest; use the official navimow-sdk 0.1.2 wheel")
    sys.path.insert(0, str(wheel.resolve()))
    import aiohttp
    from mower_sdk import sdk
    from mower_sdk.api import MowerAPI
    from mower_sdk.errors import MowerAPIError

    with zipfile.ZipFile(wheel) as archive:
        for module in (sdk, sys.modules[MowerAPI.__module__], sys.modules[MowerAPIError.__module__]):
            assert module.__file__.startswith(str(wheel.resolve()) + "/"), module.__file__
            module_path = module.__name__.replace(".", "/") + ".py"
            assert module.__loader__.get_data(module.__file__) == archive.read(module_path)
    return aiohttp, sdk, MowerAPIError


class FakeSession:
    closed = True  # Does not own any transport resources.

    def __init__(self, index, outcome, aiohttp):
        self.index, self.outcome, self.aiohttp = index, outcome, aiohttp
        self.calls = []

    def request(self, method, url, **kwargs):
        i = len(self.calls)
        assert i < len(ENDPOINTS) and method == "GET" and url == ORIGIN + ENDPOINTS[i]
        assert kwargs["headers"]["Authorization"] == "Bearer fabricated-token"
        self.calls.append(url)
        result = self.outcome if i == self.index else "ok"
        aiohttp = self.aiohttp

        class Response:
            status = result if isinstance(result, int) else 200

            async def __aenter__(self):
                if result == "timeout":
                    raise asyncio.TimeoutError("synthetic total timeout")
                if result == "connection":
                    raise aiohttp.ClientConnectionError("synthetic disconnect")
                return self

            async def __aexit__(self, *exc):
                return None

            async def text(self):
                return "synthetic HTTP failure"

            async def json(self):
                return {"code": 1, "data": {"payload": {"devices": []}}}

        return Response()


async def run_case(source, endpoint, result, modules):
    aiohttp, sdk, api_error = modules
    target = next(node for node in ast.parse(source.read_bytes()).body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry")
    transport = FakeSession(endpoint, result, aiohttp)

    async def executor_job(fn, *args):
        return fn(*args)

    hass = NS(data={}, loop=asyncio.get_running_loop(), async_add_executor_job=executor_job,
              async_create_task=lambda coroutine: coroutine.close(),
              config_entries=NS(async_forward_entry_setups=AsyncMock()))
    globals_ = dict(
        __package__="navimow_replay", Any=object, ConfigEntry=object, HomeAssistant=object,
        DOMAIN="navimow", asyncio=asyncio, ConfigEntryAuthFailed=Reauth, ConfigEntryNotReady=Retry,
        config_entry_oauth2_flow=NS(
            async_get_config_entry_implementation=AsyncMock(return_value=OAuth()),
            OAuth2Session=lambda *args: OAuth(),
        ),
        NavimowOAuth2Implementation=OAuth, async_get_clientsession=lambda _: transport,
        API_BASE_URL=ORIGIN, MQTT_BROKER="mqtt.invalid", MQTT_USERNAME="", MQTT_PASSWORD="",
        MQTT_PORT=8883, _LOGGER=logging.getLogger("navimow_replay"), urlparse=urlparse,
        PLATFORMS=[], async_setup_services=lambda *args: None,
    )
    coordinator = ModuleType("navimow_replay.coordinator")
    coordinator.NavimowCoordinator = object
    exec(compile(ast.Module(body=[target], type_ignores=[]), str(source), "exec"), globals_)
    entry = NS(data={}, entry_id="fixture")
    with patch.object(sdk, "NavimowSDK", FakeSDK), patch.dict(sys.modules, {coordinator.__name__: coordinator}):
        try:
            assert await globals_["async_setup_entry"](hass, entry) is True
        except (Retry, Reauth) as error:
            assert not hass.data["navimow"] and not hass.config_entries.async_forward_entry_setups.await_count
            assert len(transport.calls) == endpoint + 1
            chain = []
            cause = error.__cause__
            while cause is not None:
                chain.append(cause)
                cause = cause.__cause__
            if isinstance(result, int):
                assert any(type(c) is api_error and c.status_code == result for c in chain), chain
            elif result == "timeout":
                assert any(type(c) is asyncio.TimeoutError for c in chain), chain
                assert not any(type(c) is api_error for c in chain), chain
            elif result == "connection":
                assert any(type(c) is api_error and c.status_code is None for c in chain), chain
            return type(error).__name__
    assert len(transport.calls) == len(ENDPOINTS) and "fixture" in hass.data["navimow"]
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
    return "success"


async def replay(repo, modules, before=False):
    for i, endpoint in enumerate(ENDPOINTS):
        for result in (401, 503, "timeout", "connection"):
            expected = "Reauth" if result == 401 else "Retry"
            if before and result == 401:
                expected = "Retry"
            if before and i == 0 and result == "timeout":
                expected = "Reauth"
            actual = await run_case(repo / SOURCE, i, result, modules)
            assert actual == expected, (endpoint, result, expected, actual)
            print(f"{endpoint} {result}: {actual}")
    assert await run_case(repo / SOURCE, 0, "ok", modules) == "success"
    print("Both endpoints success control passed; 9 cases total.")


def main():
    if not __debug__:
        raise RuntimeError("run without Python optimization; assertions are required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-wheel", required=True, type=Path)
    parser.add_argument("--repo", default=Path.cwd(), type=Path)
    parser.add_argument("--before", action="store_true", help="expect historical base behavior")
    args = parser.parse_args()
    logging.disable()
    with patch("socket.socket.connect", side_effect=AssertionError("network prohibited")), patch(
        "socket.getaddrinfo", side_effect=AssertionError("DNS prohibited")
    ):
        modules = load_authentic_sdk(args.sdk_wheel)
        asyncio.run(replay(args.repo, modules, args.before))


if __name__ == "__main__":
    main()
