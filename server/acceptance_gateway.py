"""Local GB28181 adapter used for repeatable end-to-end acceptance checks."""

import os
from pathlib import Path
from typing import Any, Dict

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, Request


DEVICE_CODE = "34020000001320009901"
CHANNEL_CODE = "34020000001310009901"
ROOT = Path(__file__).resolve().parent / "data" / "acceptance"
RECORDING = ROOT / "cvops-acceptance-recording.avi"


def ensure_recording() -> Path:
    ROOT.mkdir(parents=True, exist_ok=True)
    if RECORDING.exists() and RECORDING.stat().st_size > 100_000:
        return RECORDING
    writer = cv2.VideoWriter(str(RECORDING), cv2.VideoWriter_fourcc(*"MJPG"), 12, (640, 360))
    if not writer.isOpened():
        raise RuntimeError("Unable to create acceptance recording")
    for index in range(144):
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        frame[:, :] = (28, 38 + index % 70, 52)
        x = 40 + (index * 4) % 430
        cv2.rectangle(frame, (x, 120), (x + 120, 260), (24, 152, 245), -1)
        cv2.circle(frame, (520, 90 + (index * 2) % 150), 28, (52, 210, 158), -1)
        cv2.putText(frame, "CVOPS REAL PLAYBACK ACCEPTANCE", (34, 48), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (245, 248, 252), 2)
        cv2.putText(frame, "DEVICE {}".format(DEVICE_CODE), (34, 320), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (220, 230, 240), 1)
        cv2.putText(frame, "FRAME {:03d}".format(index), (490, 330), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (220, 230, 240), 1)
        writer.write(frame)
    writer.release()
    return RECORDING


app = FastAPI(title="CVOPS GB28181 Acceptance Adapter", version="1.0.0")


@app.get("/health")
def health() -> Dict[str, Any]:
    recording = ensure_recording()
    return {"status": "ok", "recording": str(recording), "size_bytes": recording.stat().st_size}


@app.post("/adapter/platform/register")
async def register(request: Request) -> Dict[str, Any]:
    payload = await request.json()
    return {"ok": True, "registered": payload.get("remote_sip_id"), "heartbeat": True}


@app.post("/adapter/platform/unregister")
async def unregister(request: Request) -> Dict[str, Any]:
    payload = await request.json()
    return {"ok": True, "unregistered": payload.get("remote_sip_id")}


@app.post("/adapter/platform/heartbeat")
async def heartbeat(request: Request) -> Dict[str, Any]:
    payload = await request.json()
    return {
        "ok": True,
        "remote_sip_id": payload.get("remote_sip_id"),
        "heartbeat_interval": payload.get("heartbeat_interval"),
    }


@app.get("/adapter/platform/catalog")
def catalog() -> Dict[str, Any]:
    return {
        "devices": [{
            "device_code": DEVICE_CODE,
            "device_name": "全流程验收录像设备",
            "device_type": "录像文件设备",
            "manufacturer": "CVOPS",
            "model": "Acceptance-Recorder-1",
            "ip_address": "127.0.0.1",
            "transport": "TCP",
            "channels": [{
                "channel_code": CHANNEL_CODE,
                "channel_name": "全流程验收录像通道",
                "location": "本机验收环境",
            }],
        }],
        "total": 1,
    }


@app.post("/adapter/play/start")
async def play(request: Request) -> Dict[str, Any]:
    payload = await request.json()
    recording = ensure_recording()
    return {
        "ok": True,
        "session_id": payload.get("session_id"),
        "stream_id": "acceptance-recording-stream",
        "play_url": str(recording),
        "device_code": payload.get("device_code"),
        "channel_code": payload.get("channel_code"),
    }


@app.post("/adapter/play/stop")
async def stop(request: Request) -> Dict[str, Any]:
    payload = await request.json()
    return {"ok": True, "stopped": payload.get("stream_id"), "session_id": payload.get("session_id")}


if __name__ == "__main__":
    ensure_recording()
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("CVOPS_ACCEPTANCE_GATEWAY_PORT", "18081")), log_level="warning")
