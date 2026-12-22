"""Tests for subarulink connection functions."""

import asyncio
import json
import time

from unittest.mock import patch

import pytest

import subarulink
from subarulink.connection import API_VERSION_RETRY_LIMIT
from subarulink._subaru_api.const import (
    API_MAX_SESSION_AGE_MINS,
    API_2FA_AUTH_VERIFY,
    API_2FA_CONTACT,
    API_2FA_SEND_VERIFICATION,
    API_CONDITION,
    API_G2_FETCH_RES_SUBARU_PRESETS,
    API_G2_FETCH_RES_USER_PRESETS,
    API_G2_LOCATE_STATUS,
    API_G2_LOCATE_UPDATE,
    API_HORN_LIGHTS,
    API_LIGHTS,
    API_LOCATE,
    API_LOGIN,
    API_REMOTE_SVC_STATUS,
    API_SELECT_VEHICLE,
    API_VALIDATE_SESSION,
    API_VEHICLE_HEALTH,
    API_VEHICLE_STATUS,
)
from subarulink.const import FETCH_INTERVAL, ODOMETER, POLL_INTERVAL, VEHICLE_STATUS
from subarulink.exceptions import SubaruException

from tests.api_responses import (
    ERROR_403,
    ERROR_VEHICLE_SETUP,
    ERROR_VIN_NOT_FOUND,
    FETCH_SUBARU_CLIMATE_PRESETS,
    FETCH_USER_CLIMATE_PRESETS_EV,
    LOCATE_G2,
    LOGIN_ERRORS,
    LOGIN_INVALID_PASSWORD,
    LOGIN_MULTI_REGISTERED,
    LOGIN_SINGLE_NOT_REGISTERED,
    LOGIN_SINGLE_REGISTERED,
    REMOTE_CMD_INVALID_PIN,
    REMOTE_SERVICE_EXECUTE,
    REMOTE_SERVICE_STATUS_FINISHED_SUCCESS,
    REMOTE_SERVICE_STATUS_STARTED,
    SELECT_VEHICLE_1,
    SELECT_VEHICLE_2,
    SELECT_VEHICLE_3,
    VALIDATE_SESSION_FAIL,
    VALIDATE_SESSION_SUCCESS,
    VEHICLE_CONDITION_EV,
    VEHICLE_HEALTH_EV,
    VEHICLE_STATUS_EV,
    VEHICLE_STATUS_EXECUTE,
    VEHICLE_STATUS_FINISHED_SUCCESS,
    VEHICLE_STATUS_STARTED,
)
from tests.conftest import (
    TEST_DEVICE_ID,
    TEST_DEVICE_NAME,
    TEST_PASSWORD,
    TEST_PIN,
    TEST_USERNAME,
    TEST_VIN_1_G1,
    TEST_VIN_2_EV,
    TEST_VIN_3_G2,
    TEST_VIN_4_SAFETY_PLUS,
    TEST_VIN_5_G1_SECURITY,
    server_js_response,
)


def test_subaruexception_message_preserved():
    """SubaruException message must be accessible via str(), args, and .message."""
    msg = "something went wrong"
    ex = SubaruException(msg)
    assert str(ex) == msg
    assert ex.args[0] == msg
    assert ex.message == msg


async def test_connect_incomplete_credentials():
    controller = subarulink.Controller(
        None,
        TEST_USERNAME,
        None,
        TEST_DEVICE_ID,
        TEST_PIN,
        TEST_DEVICE_NAME,
    )
    task = asyncio.create_task(controller.connect())

    with pytest.raises(subarulink.SubaruException):
        await task


async def test_no_dns(http_redirect):
    controller = subarulink.Controller(
        http_redirect.session,
        TEST_USERNAME,
        TEST_PASSWORD,
        TEST_DEVICE_ID,
        TEST_PIN,
        TEST_DEVICE_NAME,
    )
    task = asyncio.create_task(controller.connect())

    with pytest.raises(subarulink.SubaruException):
        await task


async def test_connect_fail_authenticate(test_server, controller):
    task = asyncio.create_task(controller.connect())

    await server_js_response(test_server, LOGIN_INVALID_PASSWORD, path=API_LOGIN)
    with pytest.raises(subarulink.SubaruException):
        await task


async def test_handle_404(test_server, controller):
    """A persistent HTTP 404 bumps the API version on each retry, then raises."""
    conn = controller._connection
    original_version = conn._api_version
    task = asyncio.create_task(controller.connect())

    # The original request plus one per allowed retry all return 404.
    for _ in range(API_VERSION_RETRY_LIMIT + 1):
        request = await test_server.receive_request()
        assert request.path.endswith(API_LOGIN)
        test_server.send_response(
            request, text=json.dumps(LOGIN_INVALID_PASSWORD), content_type="application/json", status=404
        )
    with pytest.raises(subarulink.SubaruException):
        await task

    # The version was incremented up to the retry limit and persists on the connection.
    assert conn._api_version != original_version


async def test_api_version_bump_on_404_then_recover(test_server, controller):
    """An HTTP 404 increments the API version and the next request uses the new version."""
    conn = controller._connection
    original_version = conn._api_version
    task = asyncio.create_task(controller.connect())

    # First login attempt 404s, simulating a server-side API version bump.
    request = await test_server.receive_request()
    assert request.path == f"{original_version}{API_LOGIN}"
    test_server.send_response(
        request, text=json.dumps(LOGIN_INVALID_PASSWORD), content_type="application/json", status=404
    )

    # The client retries against an incremented API version path.
    request = await test_server.receive_request()
    assert conn._api_version != original_version
    assert request.path == f"{conn._api_version}{API_LOGIN}"
    assert request.path.endswith(API_LOGIN)
    # Respond with a normal (non-404) auth failure to cleanly terminate connect().
    test_server.send_response(
        request, text=json.dumps(LOGIN_INVALID_PASSWORD), content_type="application/json", status=200
    )
    with pytest.raises(subarulink.SubaruException):
        await task


async def test_connect_device_registration_success(test_server, controller):
    task = asyncio.create_task(controller.connect())

    await server_js_response(test_server, LOGIN_SINGLE_NOT_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_1,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_1_G1, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server, {"success": True, "data": {"userName": "test@test.com"}}, path=API_2FA_CONTACT
    )
    assert await task

    task = asyncio.create_task(controller.request_auth_code("userName"))
    await server_js_response(test_server, {"success": True}, path=API_2FA_SEND_VERIFICATION)
    assert await task

    task = asyncio.create_task(controller.submit_auth_code("123456"))
    await server_js_response(test_server, {"success": True}, path=API_2FA_AUTH_VERIFY)
    await server_js_response(test_server, LOGIN_SINGLE_NOT_REGISTERED, path=API_LOGIN)
    await server_js_response(test_server, LOGIN_SINGLE_NOT_REGISTERED, path=API_LOGIN)
    await server_js_response(test_server, LOGIN_SINGLE_REGISTERED, path=API_LOGIN)
    assert await task


async def test_connect_device_registration_bad_input(test_server, controller):
    task = asyncio.create_task(controller.connect())

    await server_js_response(test_server, LOGIN_SINGLE_NOT_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_1,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_1_G1, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server, {"success": True, "data": {"userName": "test@test.com"}}, path=API_2FA_CONTACT
    )
    assert await task

    task = asyncio.create_task(controller.request_auth_code("invalid_auth_type"))
    assert not await task

    task = asyncio.create_task(controller.submit_auth_code("invalid_code_format"))
    assert not await task


async def test_connect_single_car(single_vehicle_controller):
    assert single_vehicle_controller.get_vehicles() == [TEST_VIN_1_G1]
    assert single_vehicle_controller.get_ev_status(TEST_VIN_1_G1) is False


async def test_connect_multi_car(multi_vehicle_controller):
    vehicles = multi_vehicle_controller.get_vehicles()
    assert TEST_VIN_1_G1 in vehicles
    assert TEST_VIN_2_EV in vehicles
    assert TEST_VIN_3_G2 in vehicles
    assert TEST_VIN_4_SAFETY_PLUS in vehicles
    assert TEST_VIN_5_G1_SECURITY in vehicles
    assert not multi_vehicle_controller.get_ev_status(TEST_VIN_1_G1)
    assert multi_vehicle_controller.get_ev_status(TEST_VIN_2_EV)
    assert not multi_vehicle_controller.get_remote_status(TEST_VIN_1_G1)
    assert multi_vehicle_controller.get_remote_status(TEST_VIN_3_G2)
    assert not multi_vehicle_controller.get_res_status(TEST_VIN_1_G1)
    assert multi_vehicle_controller.get_remote_status(TEST_VIN_3_G2)
    assert not multi_vehicle_controller.get_safety_status(TEST_VIN_1_G1)
    assert multi_vehicle_controller.get_safety_status(TEST_VIN_4_SAFETY_PLUS)


async def test_login_fail(test_server, controller):
    for fail_msg in LOGIN_ERRORS:
        task = asyncio.create_task(controller.connect())
        await server_js_response(test_server, fail_msg, path=API_LOGIN)
        with pytest.raises(subarulink.SubaruException):
            await task


async def test_test_pin_success(test_server, multi_vehicle_controller):
    assert multi_vehicle_controller.is_pin_required()
    task = asyncio.create_task(multi_vehicle_controller.test_pin())
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, VEHICLE_STATUS_EV, path=API_G2_LOCATE_UPDATE)
    assert await task


async def test_test_pin_fail(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.test_pin())
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, REMOTE_CMD_INVALID_PIN, path=API_G2_LOCATE_UPDATE)
    with pytest.raises(subarulink.InvalidPIN):
        await task

    assert not multi_vehicle_controller.update_saved_pin(TEST_PIN)
    assert multi_vehicle_controller.update_saved_pin("0000")


async def test_test_pin_not_needed(single_vehicle_controller):
    assert not single_vehicle_controller.is_pin_required()
    task = asyncio.create_task(single_vehicle_controller.test_pin())
    assert not await task


async def test_switch_vehicle_success(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.lights(TEST_VIN_2_EV))

    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, REMOTE_SERVICE_EXECUTE, path=API_LIGHTS)
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_STARTED,
        path=API_REMOTE_SVC_STATUS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_FINISHED_SUCCESS,
        path=API_REMOTE_SVC_STATUS,
    )

    assert await task


async def test_switch_vehicle_fail(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.lights(TEST_VIN_2_EV))

    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        ERROR_VIN_NOT_FOUND,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    with pytest.raises(SubaruException):
        await task


async def test_switch_vehicle_setup_fail(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.horn(TEST_VIN_2_EV))

    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        ERROR_VEHICLE_SETUP,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, LOGIN_SINGLE_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_EXECUTE,
        path=API_HORN_LIGHTS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_STARTED,
        path=API_REMOTE_SVC_STATUS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_FINISHED_SUCCESS,
        path=API_REMOTE_SVC_STATUS,
    )
    assert await task


async def test_expired_session(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.horn(TEST_VIN_3_G2))

    await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_3,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_3_G2, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_EXECUTE,
        path=API_HORN_LIGHTS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_STARTED,
        path=API_REMOTE_SVC_STATUS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_FINISHED_SUCCESS,
        path=API_REMOTE_SVC_STATUS,
    )

    assert await task


async def test_validate_session_http_401(test_server, multi_vehicle_controller):
    """A bare HTTP 401 from validateSession.json re-authenticates instead of raising (homeassistant-subaru#169)."""
    conn = multi_vehicle_controller._connection
    task = asyncio.create_task(multi_vehicle_controller.horn(TEST_VIN_3_G2))

    request = await test_server.receive_request()
    assert request.path.endswith(API_VALIDATE_SESSION)
    test_server.send_response(
        request, text="<html><title>AdminPortal</title></html>", content_type="text/html", status=401
    )
    await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_3,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_3_G2, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, REMOTE_SERVICE_EXECUTE, path=API_HORN_LIGHTS)
    await server_js_response(test_server, REMOTE_SERVICE_STATUS_STARTED, path=API_REMOTE_SVC_STATUS)
    await server_js_response(test_server, REMOTE_SERVICE_STATUS_FINISHED_SUCCESS, path=API_REMOTE_SVC_STATUS)

    assert await task
    assert conn._current_vin == TEST_VIN_3_G2


async def test_http_401_outside_validate_session_raises(test_server, controller):
    """A 401 on any other endpoint still surfaces as SubaruException."""
    task = asyncio.create_task(controller.connect())

    request = await test_server.receive_request()
    test_server.send_response(request, text="<html></html>", content_type="text/html", status=401)
    with pytest.raises(SubaruException, match="HTTP 401"):
        await task


async def server_http_401(server, path):
    """Respond with a bare HTTP 401 HTML page, as the Subaru API does for a rejected session."""
    request = await server.receive_request()
    assert request.path.endswith(path.replace("api_gen", "g2"))
    server.send_response(request, text="<html><title>AdminPortal</title></html>", content_type="text/html", status=401)


async def test_http_401_during_vehicle_status_retries(test_server, multi_vehicle_controller):
    """A 401 on vehicleStatus.json (validateSession still OK) clears the session, re-authenticates and retries once."""
    conn = multi_vehicle_controller._connection
    task = asyncio.create_task(multi_vehicle_controller.get_data(TEST_VIN_2_EV))

    with patch.object(conn, "reset_session", wraps=conn.reset_session) as reset:
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(
            test_server,
            SELECT_VEHICLE_2,
            path=API_SELECT_VEHICLE,
            query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
        )
        await server_http_401(test_server, API_VEHICLE_STATUS)

        # Cookie cleared, so validateSession fails and the client logs in again
        await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
        await server_js_response(
            test_server,
            SELECT_VEHICLE_2,
            path=API_SELECT_VEHICLE,
            query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
        )
        await server_js_response(test_server, VEHICLE_STATUS_EV, path=API_VEHICLE_STATUS)

        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, VEHICLE_CONDITION_EV, path=API_CONDITION)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, LOCATE_G2, path=API_LOCATE)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, VEHICLE_HEALTH_EV, path=API_VEHICLE_HEALTH)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, FETCH_SUBARU_CLIMATE_PRESETS, path=API_G2_FETCH_RES_SUBARU_PRESETS)
        await server_js_response(test_server, FETCH_USER_CLIMATE_PRESETS_EV, path=API_G2_FETCH_RES_USER_PRESETS)

        result = await task
        reset.assert_called_once()
    assert result[VEHICLE_STATUS][ODOMETER] == int(VEHICLE_STATUS_EV["data"]["odometerValue"])


async def test_http_401_during_remote_query_retries(test_server, multi_vehicle_controller):
    """A 401 on condition/execute.json right after a successful validateSession recovers in the same fetch (#169)."""
    conn = multi_vehicle_controller._connection
    task = asyncio.create_task(multi_vehicle_controller.get_data(TEST_VIN_2_EV))

    with patch.object(conn, "reset_session", wraps=conn.reset_session) as reset:
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(
            test_server,
            SELECT_VEHICLE_2,
            path=API_SELECT_VEHICLE,
            query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
        )
        await server_js_response(test_server, VEHICLE_STATUS_EV, path=API_VEHICLE_STATUS)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_http_401(test_server, API_CONDITION)

        await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
        await server_js_response(
            test_server,
            SELECT_VEHICLE_2,
            path=API_SELECT_VEHICLE,
            query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
        )
        await server_js_response(test_server, VEHICLE_CONDITION_EV, path=API_CONDITION)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, LOCATE_G2, path=API_LOCATE)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, VEHICLE_HEALTH_EV, path=API_VEHICLE_HEALTH)
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(test_server, FETCH_SUBARU_CLIMATE_PRESETS, path=API_G2_FETCH_RES_SUBARU_PRESETS)
        await server_js_response(test_server, FETCH_USER_CLIMATE_PRESETS_EV, path=API_G2_FETCH_RES_USER_PRESETS)

        await task
        reset.assert_called_once()


async def test_http_401_during_remote_query_twice_raises(test_server, multi_vehicle_controller):
    """A remote query that still gets 401 after re-authenticating gives up and raises."""
    task = asyncio.create_task(multi_vehicle_controller.get_data(TEST_VIN_2_EV))

    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, VEHICLE_STATUS_EV, path=API_VEHICLE_STATUS)
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_http_401(test_server, API_CONDITION)
    await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_http_401(test_server, API_CONDITION)

    with pytest.raises(SubaruException, match="HTTP 401"):
        await task


async def test_http_401_during_remote_command_not_retried(test_server, multi_vehicle_controller):
    """A 401 on a remote command clears the session and raises without re-sending the command."""
    conn = multi_vehicle_controller._connection
    task = asyncio.create_task(multi_vehicle_controller.horn(TEST_VIN_3_G2))

    with patch.object(conn, "reset_session", wraps=conn.reset_session) as reset:
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(
            test_server,
            SELECT_VEHICLE_3,
            path=API_SELECT_VEHICLE,
            query={"vin": TEST_VIN_3_G2, "_": str(int(time.time()))},
        )
        await server_http_401(test_server, API_HORN_LIGHTS)

        with pytest.raises(SubaruException, match="HTTP 401"):
            await task
        reset.assert_called_once()


async def test_aged_session_triggers_reset(test_server, multi_vehicle_controller):
    """An aged session triggers reset_session() and re-authentication before validate_session."""
    conn = multi_vehicle_controller._connection

    # Simulate a session that has exceeded the max age
    conn._session_login_time = time.time() - (API_MAX_SESSION_AGE_MINS + 1) * 60

    task = asyncio.create_task(multi_vehicle_controller.horn(TEST_VIN_3_G2))

    # validate_session calls reset_session() (clears cookies) then proceeds with validation.
    # The validate call succeeds, but since cookies were cleared, a re-auth is needed.
    await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_3,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_3_G2, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_EXECUTE,
        path=API_HORN_LIGHTS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_STARTED,
        path=API_REMOTE_SVC_STATUS,
    )
    await server_js_response(
        test_server,
        REMOTE_SERVICE_STATUS_FINISHED_SUCCESS,
        path=API_REMOTE_SVC_STATUS,
    )

    assert await task


async def test_403_during_remote_query(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.get_data(TEST_VIN_2_EV))

    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, VEHICLE_STATUS_EV, path=API_VEHICLE_STATUS)
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, ERROR_403, path=API_CONDITION)
    await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)

    await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(test_server, VEHICLE_CONDITION_EV, path=API_CONDITION)
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, LOCATE_G2, path=API_LOCATE)
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, VEHICLE_HEALTH_EV, path=API_VEHICLE_HEALTH)
    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, FETCH_SUBARU_CLIMATE_PRESETS, path=API_G2_FETCH_RES_SUBARU_PRESETS)
    await server_js_response(test_server, FETCH_USER_CLIMATE_PRESETS_EV, path=API_G2_FETCH_RES_USER_PRESETS)

    await task


async def test_403_during_remote_command(test_server, multi_vehicle_controller):
    task = asyncio.create_task(multi_vehicle_controller.update(TEST_VIN_2_EV))

    await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_2,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server,
        ERROR_403,
        path=API_G2_LOCATE_UPDATE,
    )

    # 403 Handling and reattempt
    await server_js_response(test_server, VALIDATE_SESSION_FAIL, path=API_VALIDATE_SESSION)
    await server_js_response(test_server, LOGIN_MULTI_REGISTERED, path=API_LOGIN)
    await server_js_response(
        test_server,
        SELECT_VEHICLE_3,
        path=API_SELECT_VEHICLE,
        query={"vin": TEST_VIN_2_EV, "_": str(int(time.time()))},
    )
    await server_js_response(
        test_server,
        VEHICLE_STATUS_EXECUTE,
        path=API_G2_LOCATE_UPDATE,
    )

    # Back to normal
    await server_js_response(test_server, VEHICLE_STATUS_STARTED, path=API_G2_LOCATE_STATUS)
    await server_js_response(
        test_server,
        VEHICLE_STATUS_FINISHED_SUCCESS,
        path=API_G2_LOCATE_STATUS,
    )

    assert await task


async def test_interval_functions(multi_vehicle_controller):
    INVALID_NEW_INTERVAL = 25
    VALID_NEW_INTERVAL = 500

    assert multi_vehicle_controller.get_update_interval() == POLL_INTERVAL
    multi_vehicle_controller.set_update_interval(INVALID_NEW_INTERVAL)
    assert multi_vehicle_controller.get_update_interval() == POLL_INTERVAL
    multi_vehicle_controller.set_update_interval(VALID_NEW_INTERVAL)
    assert multi_vehicle_controller.get_update_interval() == VALID_NEW_INTERVAL
    assert multi_vehicle_controller.get_fetch_interval() == FETCH_INTERVAL
    multi_vehicle_controller.set_fetch_interval(INVALID_NEW_INTERVAL)
    assert multi_vehicle_controller.get_fetch_interval() == FETCH_INTERVAL
    multi_vehicle_controller.set_fetch_interval(VALID_NEW_INTERVAL)
    assert multi_vehicle_controller.get_fetch_interval() == VALID_NEW_INTERVAL


async def test_concurrent_queries_for_different_vehicles_do_not_interleave(test_server, multi_vehicle_controller):
    """Validate, select vehicle and request run as one unit, so one vehicle cannot switch the server context mid-query."""
    task_a = asyncio.create_task(multi_vehicle_controller._remote_query(TEST_VIN_2_EV, API_LOCATE))
    task_b = asyncio.create_task(multi_vehicle_controller._remote_query(TEST_VIN_3_G2, API_LOCATE))

    for vin, select in ((TEST_VIN_2_EV, SELECT_VEHICLE_2), (TEST_VIN_3_G2, SELECT_VEHICLE_3)):
        await server_js_response(test_server, VALIDATE_SESSION_SUCCESS, path=API_VALIDATE_SESSION)
        await server_js_response(
            test_server,
            select,
            path=API_SELECT_VEHICLE,
            query={"vin": vin, "_": str(int(time.time()))},
        )
        await server_js_response(test_server, LOCATE_G2, path=API_LOCATE)

    assert (await task_a)["success"]
    assert (await task_b)["success"]
