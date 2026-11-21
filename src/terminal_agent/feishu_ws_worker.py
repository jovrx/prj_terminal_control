"""Isolate the SDK's event loop and keep credentials and events off the command line."""

import asyncio
import base64
import json
import logging
import os
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .feishu_network import (
    Addresses,
    NetworkFailure,
    connect_with_fallback,
    discover,
    local_proxy,
    open_websocket,
)

MAX_EVENT = 262144
# Feishu allows three seconds for a card response. Leave time to send the frame.
CARD_RESPONSE_TIMEOUT = 2.0
CARD_NOT_ACCEPTED = "服务繁忙，本次操作未受理，请稍后重试。"
CARD_IN_PROGRESS = "操作响应较慢，请先查看结果，再决定是否重试。"


def emit(value):
    print(json.dumps(value, ensure_ascii=True, separators=(",", ":")), flush=True)


class PipeDispatcher:
    # SDK 1.7.5 calls this before sending its acknowledgement to Feishu.
    def _do_without_validation(self, payload):
        if len(payload) > MAX_EVENT:
            return
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeError):
            return
        emit({"event": event})
        acknowledgement = sys.stdin.readline(2_000_000).strip()
        if acknowledgement == "ok":
            return
        try:
            result = json.loads(acknowledgement)
            if isinstance(result, dict) and result.get("ok") is True:
                return result.get("response")
        except ValueError:
            pass
        if acknowledgement != "ok":
            raise RuntimeError("event could not be persisted")


async def handle_data_frame(sdk, client, frame, pipe_lock):
    """Use the SDK's acknowledgement protocol for both event and card frames."""

    def get(key):
        return sdk._get_by_key(frame.headers, key)

    payload = frame.payload
    if int(get(sdk.HEADER_SUM)) > 1:
        payload = client._combine(
            get(sdk.HEADER_MESSAGE_ID), int(get(sdk.HEADER_SUM)), get(sdk.HEADER_SEQ), payload
        )
        if payload is None:
            return
    started = time.monotonic()
    is_card = get(sdk.HEADER_TYPE) == sdk.MessageType.CARD.value
    dispatched = False

    async def dispatch():
        nonlocal dispatched
        # Each request must consume its own acknowledgement before the next write.
        async with pipe_lock:
            if is_card and time.monotonic() - started >= CARD_RESPONSE_TIMEOUT:
                return {"toast": {"type": "warning", "content": CARD_NOT_ACCEPTED}}
            dispatched = True
            return await asyncio.to_thread(client._event_handler._do_without_validation, payload)

    handler = None
    reply = sdk.Response(code=200)
    try:
        try:
            if is_card:
                handler = asyncio.create_task(dispatch())
                remaining = max(0, CARD_RESPONSE_TIMEOUT - (time.monotonic() - started))
                done, _ = await asyncio.wait({handler}, timeout=remaining)
                if done:
                    result = handler.result()
                elif dispatched:
                    result = {"toast": {"type": "warning", "content": CARD_IN_PROGRESS}}
                else:
                    handler.cancel()
                    result = {"toast": {"type": "warning", "content": CARD_NOT_ACCEPTED}}
            else:
                result = await dispatch()
            if result is not None:
                reply.data = base64.b64encode(sdk.JSON.marshal(result).encode("utf-8"))
        except Exception:
            reply = sdk.Response(code=500)
        duration = frame.headers.add()
        duration.key = sdk.HEADER_BIZ_RT
        duration.value = str(int((time.monotonic() - started) * 1000))
        frame.payload = sdk.JSON.marshal(reply).encode("utf-8")
        await client._write_message(frame.SerializeToString())
    finally:
        if handler is not None:
            # An in-flight request still owns the pipe until its reply has been read.
            if not dispatched:
                handler.cancel()
            await asyncio.gather(handler, return_exceptions=True)


def watch_parent(pid):
    import win32api
    import win32event

    try:
        handle = win32api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        win32event.WaitForSingleObject(handle, win32event.INFINITE)
    finally:
        os._exit(0)


def make_client(sdk, credentials):
    pipe_lock = asyncio.Lock()
    addresses = Addresses(
        credentials.get("dns", {}),
        lambda host, ips, until: emit({"dns": [host, ips, until]}),
    )

    class Client(sdk.Client):
        async def _handle_data_frame(self, frame):
            if sdk._get_by_key(frame.headers, sdk.HEADER_TYPE) in {
                sdk.MessageType.CARD.value, sdk.MessageType.EVENT.value,
            }:
                await handle_data_frame(sdk, self, frame, pipe_lock)
            else:
                await super()._handle_data_frame(frame)

        async def connect_route(self, route, endpoint, proxy):
            proxy = proxy if route == "proxy" else None
            response = await discover(
                endpoint, route, proxy, addresses,
                {**self._headers, "locale": "zh", sdk.USER_AGENT: self._user_agent},
                {"AppID": self._app_id, "AppSecret": self._app_secret},
            )
            if response.status_code != 200:
                raise NetworkFailure("endpoint")
            try:
                result = sdk.JSON.unmarshal(response.text, sdk.EndpointResp)
            except (ValueError, TypeError) as exc:
                raise NetworkFailure("endpoint") from exc
            if result.code is None:
                raise NetworkFailure("endpoint")
            if result.code in {sdk.SYSTEM_BUSY, sdk.INTERNAL_ERROR}:
                raise NetworkFailure("endpoint")
            if result.code != sdk.OK:
                raise sdk.ClientException(result.code, "Feishu endpoint rejected credentials")
            url = result.data.URL if result.data is not None else None
            if not isinstance(url, str):
                raise NetworkFailure("endpoint")
            if route == "proxy" and not local_proxy(url):
                raise NetworkFailure("proxy_bypassed")
            parameters = parse_qs(urlsplit(url).query)
            try:
                conn_id = parameters[sdk.DEVICE_ID][0]
                service_id = parameters[sdk.SERVICE_ID][0]
            except KeyError as exc:
                raise NetworkFailure("endpoint") from exc
            connection = await open_websocket(
                url, route, proxy, addresses, self._connection_headers,
                sdk._parse_ws_conn_exception,
            )
            if result.data.ClientConfig is not None:
                self._configure(result.data.ClientConfig)
            self._conn_url, self._conn_id, self._service_id = url, conn_id, service_id
            return connection

        async def _connect(self):
            async with self._lock:
                if self._conn is not None:
                    return
                endpoint = self._domain + sdk.GEN_ENDPOINT_URI
                proxy = local_proxy(endpoint)
                self.route, self._conn = await connect_with_fallback(
                    lambda route: self.connect_route(route, endpoint, proxy),
                    proxy=bool(proxy), preferred=credentials.get("preferred", ""),
                    avoid=credentials.get("avoid", ""),
                    failed=lambda route, reason: emit({"network_failure": reason, "route": route}),
                )
                emit({"state": "connected", "route": self.route})
                sdk.loop.create_task(self._receive_message_loop())

        async def _receive_message_loop(self):
            try:
                await super()._receive_message_loop()
            except Exception:
                emit({"state": "disconnected", "network_failure": "closed", "route": self.route})
            finally:
                sdk.loop.stop()

    return Client(
        credentials["app_id"], credentials["app_secret"],
        event_handler=PipeDispatcher(), auto_reconnect=False,
    )


def main():
    if sys.platform == "win32":
        threading.Thread(target=watch_parent, args=(int(sys.argv[1]),), daemon=True).start()
    try:
        from lark_oapi.ws import client as sdk

        # SDK logs can include signed connection URLs and message bodies.
        logging.getLogger("Lark").disabled = True
        credentials = json.loads(sys.stdin.readline(32768))
        emit({"state": "connecting"})
        make_client(sdk, credentials).start()
    except Exception as exc:
        reason = "auth_error" if type(exc).__name__ == "ClientException" else "disconnected"
        emit({"state": reason})


if __name__ == "__main__":
    main()
