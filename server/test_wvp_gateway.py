import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from server.wvp_gateway import WvpSettings, create_wvp_gateway_app


DEVICE_CODE = "34020000001320008801"
CHANNEL_CODE = "34020000001310008801"


class WvpStubHandler(BaseHTTPRequestHandler):
    token = "wvp-jwt"

    def log_message(self, fmt, *args):
        return

    def respond(self, data, status=200):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path == "/api/user/login":
            if query.get("username") != ["admin"] or query.get("password") != ["21232f297a57a5a743894a0e4a801fc3"]:
                return self.respond({"code": 100, "msg": "bad login", "data": None})
            return self.respond({"code": 0, "msg": "成功", "data": {"accessToken": self.token}})
        if self.headers.get("access-token") != self.token:
            return self.respond({"detail": "unauthorized"}, 401)
        if path == "/api/platform/server_config":
            return self.respond({"code": 0, "msg": "成功", "data": {"username": "34020000002000000001", "devicePort": 8116}})
        if path == "/api/device/query/devices":
            device = {
                "deviceId": DEVICE_CODE, "name": "真实测试NVR", "manufacturer": "CVOPS",
                "model": "NVR", "firmware": "1.0", "transport": "UDP", "ip": "192.168.1.80",
                "port": 5060, "hostAddress": "192.168.1.80:5060", "onLine": True,
                "registerTimeStamp": 1000, "keepaliveTimeStamp": 2000, "heartBeatInterval": 60,
                "heartBeatCount": 0,
            }
            return self.respond({"code": 0, "msg": "成功", "data": {"list": [device], "total": 1}})
        if path == "/api/device/query/devices/{}/channels".format(DEVICE_CODE):
            channel = {
                "deviceId": CHANNEL_CODE, "name": "园区入口", "status": "ON",
                "manufacturer": "CVOPS", "model": "IPC", "ipAddress": "192.168.1.81", "port": 5060,
            }
            return self.respond({"code": 0, "msg": "成功", "data": {"list": [channel], "total": 1}})
        if path == "/api/device/query/devices/{}/sync".format(DEVICE_CODE):
            return self.respond({"code": 0, "msg": "成功", "data": {"errorMsg": None}})
        if path == "/api/device/query/devices/{}/status".format(DEVICE_CODE):
            return self.respond({"code": 0, "msg": "成功", "data": "OK"})
        if path == "/api/device/query/devices/{}".format(DEVICE_CODE):
            return self.respond({"code": 0, "msg": "成功", "data": {
                "deviceId": DEVICE_CODE, "onLine": True, "transport": "UDP",
                "hostAddress": "192.168.1.80:5060", "registerTimeStamp": 1000,
                "keepaliveTimeStamp": 2000, "heartBeatInterval": 60, "heartBeatCount": 0,
            }})
        if path == "/api/play/start/{}/{}".format(DEVICE_CODE, CHANNEL_CODE):
            return self.respond({"code": 0, "msg": "成功", "data": {
                "app": "rtp", "stream": "real-stream-01", "mediaServerId": "zlm-01",
                "rtsp": "rtsp://172.20.0.3:10002/rtp/real-stream-01",
                "fmp4": "http://172.20.0.3:8080/rtp/real-stream-01.live.mp4",
                "flv": "http://172.20.0.3:8080/rtp/real-stream-01.live.flv",
                "hls": "http://172.20.0.3:8080/rtp/real-stream-01/hls.m3u8",
                "mediaInfo": {"videoCodec": "H264"},
            }})
        if path == "/api/play/stop/{}/{}".format(DEVICE_CODE, CHANNEL_CODE):
            return self.respond({"code": 0, "msg": "成功", "data": {"deviceId": DEVICE_CODE, "channelId": CHANNEL_CODE}})
        return self.respond({"detail": "not found"}, 404)


class WvpGatewayTestCase(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), WvpStubHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        settings = WvpSettings(
            base_url="http://127.0.0.1:{}".format(self.server.server_address[1]),
            username="admin",
            password="admin",
            adapter_token="adapter-secret",
            stream_host_override="127.0.0.1",
        )
        self.client = TestClient(create_wvp_gateway_app(settings))
        self.headers = {"Authorization": "Bearer adapter-secret"}

    def tearDown(self):
        self.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_health_auth_catalog_heartbeat_and_real_playback_contract(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200, health.text)
        self.assertTrue(health.json()["real_protocol_stack"])
        self.assertEqual(self.client.get("/adapter/platform/catalog").status_code, 401)

        platform = {
            "direction": "downstream",
            "local_sip_id": "34020000002000000001",
            "remote_sip_id": DEVICE_CODE,
        }
        registered = self.client.post("/adapter/platform/register", headers=self.headers, json=platform)
        self.assertEqual(registered.status_code, 200, registered.text)
        self.assertTrue(registered.json()["registered"])
        self.assertEqual(registered.json()["evidence"]["transport"], "UDP")

        heartbeat = self.client.post("/adapter/platform/heartbeat", headers=self.headers, json=platform)
        self.assertEqual(heartbeat.status_code, 200, heartbeat.text)
        self.assertEqual(heartbeat.json()["evidence"]["device_status_response"], "OK")

        catalog = self.client.get("/adapter/platform/catalog", headers=self.headers)
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertEqual(catalog.json()["device_total"], 1)
        self.assertEqual(catalog.json()["total"], 1)
        self.assertEqual(catalog.json()["devices"][0]["channels"][0]["channel_code"], CHANNEL_CODE)

        played = self.client.post("/adapter/play/start", headers=self.headers, json={
            "session_id": "PLAY-REAL", "device_code": DEVICE_CODE, "channel_code": CHANNEL_CODE,
        })
        self.assertEqual(played.status_code, 200, played.text)
        self.assertEqual(played.json()["stream_id"], "real-stream-01")
        self.assertEqual(played.json()["play_url"], "rtsp://127.0.0.1:10002/rtp/real-stream-01")
        self.assertEqual(played.json()["play_urls"]["fmp4"], "http://127.0.0.1:8080/rtp/real-stream-01.live.mp4")
        self.assertEqual(played.json()["play_urls"]["hls"], "http://127.0.0.1:8080/rtp/real-stream-01/hls.m3u8")
        self.assertEqual(played.json()["evidence"]["available_protocols"], ["rtsp", "fmp4", "flv", "hls"])
        self.assertEqual(played.json()["evidence"]["engine"], "WVP-Pro + ZLMediaKit")

        stopped = self.client.post("/adapter/play/stop", headers=self.headers, json={
            "session_id": "PLAY-REAL", "stream_id": "real-stream-01",
            "device_code": DEVICE_CODE, "channel_code": CHANNEL_CODE,
        })
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()["stopped"], "real-stream-01")


if __name__ == "__main__":
    unittest.main()
