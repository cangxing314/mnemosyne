"""Streaming speech for the forge, with provider credentials kept server-side."""

import asyncio
from contextlib import aclosing, asynccontextmanager, suppress
import json
import logging
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

router = APIRouter(prefix="/voice")
logger = logging.getLogger(__name__)
ENDPOINT = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
ASR_LIMIT = asyncio.Semaphore(4)
TTS_LIMIT = asyncio.Semaphore(4)
TTS_RATE = 24000


class SpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=800)


class SpeechProfile(BaseModel):
    model: str = Field(default="cosyvoice-v2", min_length=1)
    voice: str = Field(default="longlaobo", min_length=1)
    rate: float = Field(default=1.01, ge=0.5, le=2)
    pitch: float = Field(default=0.93, ge=0.5, le=2)
    volume: int = Field(default=50, ge=0, le=100)
    instruction: str = ""
    bass_db: float = Field(default=2, ge=-12, le=12)


class SpeechError(Exception):
    pass


def voice_key():
    return os.getenv("DASHSCOPE_API_KEY", "").strip()


def speech_profile():
    profile = os.getenv("MNEMOSYNE_TTS_PROFILE", "").strip()
    if profile:
        try:
            return SpeechProfile.model_validate_json(profile)
        except ValidationError:
            logger.warning("MNEMOSYNE_TTS_PROFILE 格式有误，使用默认音色")
    return SpeechProfile()


def same_origin(headers):
    try:
        origin = urlsplit(headers.get("origin", ""))
    except ValueError:
        return False
    return origin.scheme in {"http", "https"} and origin.netloc.lower() == headers.get("host", "").lower()


def forge_transcript(text):
    """Recover a narrowly scoped homophone in the explicit pendant command."""
    return re.sub(r"^(?P<lead>(?:请)?(?:把)?)铜拍(?P<tail>给我[。！!]?\s*)$",
                  r"\g<lead>铜牌\g<tail>", text.strip())


def envelope(action, task, payload):
    return json.dumps({
        "header": {"action": action, "task_id": task, "streaming": "duplex"},
        "payload": payload,
    }, ensure_ascii=False)


@asynccontextmanager
async def task_for(key, config):
    async with connect(ENDPOINT, additional_headers={"Authorization": f"Bearer {key}"},
                       open_timeout=8, close_timeout=1, max_size=128 * 1024) as upstream:
        task = uuid4().hex
        await upstream.send(envelope("run-task", task, {**config, "input": {}}))
        reply = json.loads(await asyncio.wait_for(upstream.recv(), 8))
        if reply.get("header", {}).get("event") != "task-started":
            raise SpeechError("speech provider rejected the task")
        yield upstream, task


@router.get("/config")
def config():
    enabled = bool(voice_key())
    return {"streaming": enabled, "playback_rate": TTS_RATE, "playback_bass_db": speech_profile().bass_db}


@router.websocket("/listen")
async def listen(client: WebSocket):
    key = voice_key()
    if not key or not same_origin(client.headers):
        await client.close(code=1008)
        return
    if ASR_LIMIT.locked():
        await client.close(code=1013)
        return
    await client.accept()
    try:
        async with ASR_LIMIT, asyncio.timeout(300), task_for(key, {
            "task_group": "audio", "task": "asr", "function": "recognition",
            "model": "paraformer-realtime-v2",
            "parameters": {"format": "pcm", "sample_rate": 16000,
                           "max_sentence_silence": 650, "heartbeat": True,
                           "language_hints": ["zh"], "disfluency_removal_enabled": True},
        }) as (upstream, _):
            await client.send_json({"type": "ready"})

            async def forward_audio():
                async for frame in client.iter_bytes():
                    if not 0 < len(frame) <= 6400 or len(frame) % 2:
                        raise SpeechError("invalid PCM frame")
                    await upstream.send(frame)

            async def forward_transcript():
                async for frame in upstream:
                    event = json.loads(frame)
                    kind = event.get("header", {}).get("event")
                    if kind == "task-failed":
                        raise SpeechError("recognition task failed")
                    if kind == "task-finished":
                        return
                    if kind != "result-generated":
                        continue
                    sentence = event.get("payload", {}).get("output", {}).get("sentence", {})
                    if sentence.get("text") and not sentence.get("heartbeat"):
                        final = bool(sentence.get("sentence_end"))
                        text = forge_transcript(sentence["text"]) if final else sentence["text"]
                        await client.send_json({"type": "transcript", "text": text, "final": final})

            pumps = [asyncio.create_task(forward_audio()), asyncio.create_task(forward_transcript())]
            try:
                done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                for pump in done:
                    pump.result()
            finally:
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
    except (WebSocketDisconnect, RuntimeError):
        pass
    except TimeoutError:
        with suppress(WebSocketDisconnect, RuntimeError):
            await client.send_json({"type": "expired"})
    except (SpeechError, WebSocketException, OSError, KeyError, ValueError) as exc:
        logger.warning("实时识别连接中断（%s）", type(exc).__name__)
        with suppress(WebSocketDisconnect, RuntimeError):
            await client.send_json({"type": "error"})
    finally:
        with suppress(WebSocketDisconnect, RuntimeError):
            await client.close()


async def audio_frames(key, text):
    profile = speech_profile()
    parameters = {"text_type": "PlainText", "voice": profile.voice, "format": "pcm",
                  "sample_rate": TTS_RATE, "rate": profile.rate, "pitch": profile.pitch, "volume": profile.volume}
    if profile.instruction:
        parameters["instruction"] = profile.instruction
    async with asyncio.timeout(35), task_for(key, {
        "task_group": "audio", "task": "tts", "function": "SpeechSynthesizer",
        "model": profile.model, "parameters": parameters,
    }) as (upstream, task):
        await upstream.send(envelope("continue-task", task, {"input": {"text": text}}))
        await upstream.send(envelope("finish-task", task, {"input": {}}))
        async for frame in upstream:
            if isinstance(frame, bytes):
                yield frame
                continue
            event = json.loads(frame).get("header", {}).get("event")
            if event == "task-failed":
                raise SpeechError("synthesis task failed")
            if event == "task-finished":
                return


@router.post("/speech")
async def speech(request: Request, body: SpeechRequest):
    key = voice_key()
    if not key or not same_origin(request.headers):
        raise HTTPException(403, "语音服务不可用")
    if not body.text.strip():
        raise HTTPException(422, "没有要朗读的文字")
    if TTS_LIMIT.locked():
        raise HTTPException(503, "语音服务正忙")
    async def stream():
        try:
            async with TTS_LIMIT, aclosing(audio_frames(key, body.text)) as frames:
                async for frame in frames:
                    yield frame
        except (SpeechError, WebSocketException, OSError, ValueError, TimeoutError) as exc:
            logger.warning("语音播报暂时不可用（%s）", type(exc).__name__)

    return StreamingResponse(stream(), media_type="application/octet-stream",
                             headers={"Cache-Control": "no-store"})
