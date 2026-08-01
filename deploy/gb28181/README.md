# 真实 GB28181 服务

本目录使用官方 WVP-Pro 与 ZLMediaKit 提供真实的 GB/T 28181 SIP/RTP 能力。WVP-Pro 固定到提交 `642a9fce82cd22246be28a233c046d696a88f283`，CVOPS 适配器负责鉴权、目录归一化和点播地址转换。

## 启动

使用设备能够访问的本机局域网 IP：

```powershell
.\deploy\gb28181\start.ps1 -AdvertisedIp 192.168.1.20
```

脚本会启动 Docker Desktop、克隆固定版本的 WVP-Pro、生成随机 SIP/WVP/适配器密码并启动 MySQL、Redis、WVP-Pro、ZLMediaKit 和 CVOPS 适配器。连接信息保存在 `server/data/wvp-runtime/cvops-connection.json`，该文件包含密码，不应提交到版本库。

主要端口：

- `8116/UDP,TCP`：设备或下级平台注册的 SIP 端口。
- `10003/UDP,TCP`：RTP/PS 收流端口。
- `10002/UDP,TCP`：ZLMediaKit RTSP 播放端口。
- `8080/TCP`：WVP-Pro 管理页面以及浏览器 FLV/WebSocket 视频代理。
- `18082/TCP`：CVOPS WVP 适配器。

## 设备配置

在摄像机或 NVR 的 GB28181 页面填写连接文件中的：

- SIP 服务器 ID、域、IP、端口和认证密码。
- 设备自身必须使用唯一的 20 位设备编码；每个通道也必须有唯一的 20 位通道编码。
- 传输优先使用 `UDP`，跨网或丢包环境可按设备能力改用 `TCP`。

设备成功注册后，可在 WVP-Pro 页面确认在线状态、注册时间、心跳时间和通道目录。

WVP-Pro 页面生成的实时视频地址应使用管理页面的同一端口，例如
`ws://192.168.1.20:8080/rtp/...`。如果地址显示为 `:80`，说明服务仍在使用
未修复的旧容器配置，需要重新执行启动脚本以重建媒体节点、WVP 和 Nginx。

## CVOPS 配置

在 CVOPS 的“视频资源 -> 国标平台”创建下级平台配置：

- 媒体网关：`WVP-Pro + ZLMediaKit`
- 网关 API 地址：`http://127.0.0.1:18082`
- 健康检查：`http://127.0.0.1:18082/health`
- 注册：`/adapter/platform/register`
- 注销：`/adapter/platform/unregister`
- 心跳：`/adapter/platform/heartbeat`
- 目录：`/adapter/platform/catalog`
- 点播：`/adapter/play/start`
- 停止点播：`/adapter/play/stop`

将连接文件中的 `adapter_token` 存入 CVOPS 密钥管理，再把密钥引用填入“网关密钥引用”。对端 SIP ID 填真实设备或 NVR 的 20 位设备编码。

## 验收标准

真实设备在线后依次执行“测试网关、执行注册、心跳检查、同步目录、请求播放、停止播放”。只有 WVP-Pro 确认设备在线并返回真实 ZLMediaKit 媒体地址时，适配器才返回成功；无设备、无 SIP 状态或无媒体流都会失败。

停止服务：

```powershell
.\deploy\gb28181\stop.ps1
```
