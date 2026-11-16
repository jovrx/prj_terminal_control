"""Local channel management and authenticated platform callbacks."""

import json
import xml.etree.ElementTree as ET
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool

from .channel_models import IncomingMessage
from .channel_settings import CHANNEL_NAMES
from .channel_transports import WecomCrypto, normalize_onebot


async def limited_body(request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, "渠道消息过大")
    return bytes(body)


def parse_xml(value):
    if "<!DOCTYPE" in value.upper() or "<!ENTITY" in value.upper():
        raise ValueError("不支持 XML 实体")
    return ET.fromstring(value)


def channel_router(service, protected):
    router = APIRouter()

    def require_channel(channel):
        if channel not in CHANNEL_NAMES:
            raise HTTPException(404, "渠道不存在")
        return channel

    def snapshot():
        return {"settings": service.public(), "status": service.status()}

    @router.get("/api/channels", dependencies=protected)
    def channels():
        return snapshot()

    @router.get("/api/channels/{channel}", dependencies=protected)
    def get_channel(channel: str):
        require_channel(channel)
        return {"settings": service.public()[channel], "status": service.status()[channel]}

    @router.patch("/api/channels/{channel}", dependencies=protected)
    def update(channel: str, body: Annotated[dict, Body()]):
        require_channel(channel)
        try:
            service.update(channel, body)
        except ValueError:
            # Validation errors can include write-only credentials in their input/repr.
            raise HTTPException(
                422, "渠道配置无效，请核对必需凭证、授权 ID 和本机桥接地址"
            ) from None
        return snapshot()

    @router.post("/api/channels/{channel}/pairing", dependencies=protected)
    def pairing(channel: str):
        require_channel(channel)
        code = service.issue_pairing(channel)
        return JSONResponse({"command": f"绑定 {code}"}, headers={"Cache-Control": "no-store"})

    @router.delete("/api/channels/{channel}/pairing", dependencies=protected)
    def revoke(channel: str):
        service.revoke(require_channel(channel))
        return snapshot()

    @router.post("/channels/qq/events")
    async def qq_event(request: Request):
        body = await limited_body(request)
        with service.lock:
            config, generation = service.configs["qq"], service.generations["qq"]
            if not config.enabled or not service.verify_onebot(
                body, request.headers.get("x-signature", "")
            ):
                raise HTTPException(403, "OneBot 消息签名无效或渠道已停用")
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("object required")
            event = normalize_onebot(data, config.app_id)
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(400, "OneBot 消息格式无效") from None
        if event:
            await run_in_threadpool(service.handle, "qq", event, generation=generation)
        return {}

    def wecom_context():
        with service.lock:
            config, generation = service.configs["wecom"], service.generations["wecom"]
            if not config.enabled or not config.ready("wecom"):
                raise HTTPException(503, "企业微信渠道未启用或凭证不完整")
            return (
                config,
                generation,
                WecomCrypto(config.verification_token, config.encrypt_key, config.app_id),
            )

    def decode(crypto, encrypted, request):
        query = request.query_params
        return crypto.decrypt(
            encrypted,
            query.get("msg_signature", ""),
            query.get("timestamp", ""),
            query.get("nonce", ""),
        )

    @router.get("/channels/wecom/events")
    def wecom_challenge(request: Request):
        _, _, crypto = wecom_context()
        try:
            echo = decode(crypto, request.query_params.get("echostr", ""), request)
        except (ValueError, TypeError, IndexError):
            raise HTTPException(403, "企业微信回调验证失败") from None
        return PlainTextResponse(echo)

    @router.post("/channels/wecom/events")
    async def wecom_event(request: Request):
        body = await limited_body(request)
        config, generation, crypto = wecom_context()
        try:
            envelope = parse_xml(body.decode())
            raw = decode(crypto, envelope.findtext("Encrypt", ""), request)
            event = parse_xml(raw)
            if (
                event.findtext("ToUserName") != config.app_id
                or event.findtext("AgentID") != config.agent_id
            ):
                raise ValueError("recipient mismatch")
        except (ValueError, TypeError, IndexError, ET.ParseError):
            raise HTTPException(403, "企业微信回调验证失败") from None
        if event.findtext("MsgType") == "text":
            user = event.findtext("FromUserName", "")
            message = IncomingMessage(
                event.findtext("MsgId", ""), user, user, event.findtext("Content", ""), True
            )
            await run_in_threadpool(service.handle, "wecom", message, generation=generation)
            with service.lock:
                if service.generations["wecom"] == generation:
                    service.states["wecom"]["state"] = "connected"
        return PlainTextResponse("success")

    return router
