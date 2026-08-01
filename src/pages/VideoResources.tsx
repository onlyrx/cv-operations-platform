import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { SyntheticEvent } from "react";
import {
  BadgeCheck,
  Camera,
  CheckCircle2,
  CircleDot,
  CircleX,
  ClipboardCheck,
  Clock3,
  LoaderCircle,
  Map as MapIcon,
  Maximize2,
  MonitorPlay,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  RadioTower,
  Search,
  Server,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  Video,
} from "lucide-react";
import { apiRequest, getActiveProjectId, useApi } from "../api/client";
import type {
  CameraRecord,
  CameraStreamState,
  GbAcceptanceRun,
  GbPlatformRecord,
  ListResponse,
  VideoDeviceRecord,
} from "../api/types";
import {
  Button,
  InlineState,
  Modal,
  MoreButton,
  Notice,
  PageHeader,
  PrimaryCreate,
  Status,
  Segmented,
  Toolbar,
} from "../components/Primitives";
import { useConfirmDialog } from "../components/ConfirmDialogProvider";

const emptyCameras: ListResponse<CameraRecord> = { items: [], total: 0 };
const emptyGbPlatforms: ListResponse<GbPlatformRecord> = { items: [], total: 0 };
const emptyGbAcceptanceRuns: ListResponse<GbAcceptanceRun> = { items: [], total: 0 };
const emptyDevices: ListResponse<VideoDeviceRecord> = { items: [], total: 0 };
const defaultGbDraft = {
  name: "", direction: "upstream", local_sip_id: "34020000002000000001", local_domain: "3402000000",
  local_ip: "", local_port: 5060, remote_sip_id: "", remote_domain: "3402000000", remote_host: "",
  remote_port: 5060, transport: "UDP", username: "", secret_ref: "", register_expires: 3600,
  sip_password: "", clear_sip_password: false,
  heartbeat_interval: 60, catalog_subscribe: true, media_gateway_type: "WVP-GB28181", gateway_base_url: "",
  gateway_secret_ref: "", gateway_auth_mode: "none", gateway_auth_username: "", gateway_auth_param: "access_token",
  gateway_credential: "", clear_gateway_credential: false, media_ip: "", rtp_port_min: 30000, rtp_port_max: 30500,
  health_url: "", register_path: "", unregister_path: "", heartbeat_path: "", catalog_path: "", play_path: "", stop_play_path: "",
  play_session_ttl_seconds: 120,
};
const emptyStreamState: CameraStreamState = {
  camera_id: "",
  project_id: "",
  desired_state: "stopped",
  state: "stopped",
  session_id: "",
  playback_mode: "stopped",
  gateway_stream_id: "",
  frames_read: 0,
  input_fps: 0,
  effective_fps: 0,
  width: 0,
  height: 0,
  reconnect_count: 0,
  stall_count: 0,
  last_frame_gap_ms: 0,
  first_frame_latency_ms: 0,
  open_alerts: 0,
  last_error: "",
  updated_at: "",
};

function withPlaybackToken(url: string, token: string) {
  if (!url) return "";
  const separator = url.includes("?") ? "&" : "?";
  return `${url}${separator}cvops_session=${encodeURIComponent(token || "active")}`;
}

export default function VideoResources() {
  const confirm = useConfirmDialog();
  const { data, loading, error, problem, reload } = useApi<ListResponse<CameraRecord>>(
    "/api/cameras",
    emptyCameras,
  );
  const gbApi = useApi<ListResponse<GbPlatformRecord>>("/api/gb-platforms", emptyGbPlatforms);
  const devicesApi = useApi<ListResponse<VideoDeviceRecord>>("/api/video-devices", emptyDevices);
  const [resourceTab, setResourceTab] = useState("视频点位");
  const [selectedId, setSelectedId] = useState("");
  const [query, setQuery] = useState("");
  const [groupFilter, setGroupFilter] = useState("");
  const [onlineOnly, setOnlineOnly] = useState(false);
  const [viewMode, setViewMode] = useState<"video" | "map">("video");
  const [showCreate, setShowCreate] = useState(false);
  const [cameraEditingId, setCameraEditingId] = useState("");
  const [showGbCreate, setShowGbCreate] = useState(false);
  const [gbEditingId, setGbEditingId] = useState("");
  const [showDeviceCreate, setShowDeviceCreate] = useState(false);
  const [deviceEditingId, setDeviceEditingId] = useState("");
  const [channelDeviceId, setChannelDeviceId] = useState("");
  const [channelPlaybackId, setChannelPlaybackId] = useState("");
  const [streamBusy, setStreamBusy] = useState(false);
  const [videoReady, setVideoReady] = useState(false);
  const [videoBuffering, setVideoBuffering] = useState(false);
  const [browserPlaybackFailed, setBrowserPlaybackFailed] = useState(false);
  const [streamRetry, setStreamRetry] = useState(0);
  const [gbStep, setGbStep] = useState(1);
  const [gbBusyId, setGbBusyId] = useState("");
  const [acceptancePlatformId, setAcceptancePlatformId] = useState("");
  const [acceptanceCameraId, setAcceptanceCameraId] = useState("");
  const [acceptanceTimeout, setAcceptanceTimeout] = useState(10);
  const [selectedAcceptanceId, setSelectedAcceptanceId] = useState("");
  const [acceptanceBusy, setAcceptanceBusy] = useState(false);
  const [confirmationBusy, setConfirmationBusy] = useState(false);
  const [confirmationDraft, setConfirmationDraft] = useState({
    external_operator: "",
    external_ticket: "",
    catalog_visible: false,
    playback_verified: false,
    note: "",
  });
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [noticeTone, setNoticeTone] = useState<"success" | "error">("success");
  const [draft, setDraft] = useState({
    device_id: "",
    device_code: "",
    channel_code: "",
    name: "",
    group_name: "默认分组",
    protocol: "RTSP",
    stream_uri: "",
    location: "",
    algorithms: "",
  });
  const [deviceDraft, setDeviceDraft] = useState({
    device_code: "", name: "", device_type: "IPC", manufacturer: "", model: "",
    ip_address: "", port: 0, transport: "TCP", status: "在线", gb_platform_id: "",
  });
  const [gbDraft, setGbDraft] = useState({ ...defaultGbDraft });
  const [gbStoredCredentials, setGbStoredCredentials] = useState({ sip: false, gateway: false });
  const videoStageRef = useRef<HTMLDivElement>(null);
  const streamRetryTimer = useRef<number | null>(null);
  const playbackFallbackTimer = useRef<number | null>(null);
  const deviceChannelsApi = useApi<ListResponse<CameraRecord>>(
    channelDeviceId ? `/api/video-devices/${channelDeviceId}/channels` : null,
    emptyCameras,
  );
  const acceptanceApi = useApi<ListResponse<GbAcceptanceRun>>(
    acceptancePlatformId ? `/api/gb-platforms/${acceptancePlatformId}/acceptance-runs` : null,
    emptyGbAcceptanceRuns,
  );

  useEffect(() => {
    if (!selectedId && data.items.length) setSelectedId(data.items[0].id);
  }, [data.items, selectedId]);

  const visibleRows = useMemo(() => {
    const normalized = query.trim().toLowerCase();
    return data.items.filter((row) =>
      (!normalized || [row.id, row.name, row.group_name].some((value) =>
        value.toLowerCase().includes(normalized),
      )) && (!groupFilter || row.group_name === groupFilter) && (!onlineOnly || row.status === "在线"),
    );
  }, [data.items, groupFilter, onlineOnly, query]);

  const selected =
    data.items.find((row) => row.id === selectedId) ?? data.items[0];
  const channelDevice = devicesApi.data.items.find((item) => item.id === channelDeviceId);
  const acceptancePlatform = gbApi.data.items.find((item) => item.id === acceptancePlatformId);
  const acceptanceCameras = data.items.filter((item) => item.gb_platform_id === acceptancePlatformId);
  const selectedAcceptance = acceptanceApi.data.items.find((item) => item.id === selectedAcceptanceId)
    ?? acceptanceApi.data.items[0];
  const streamApi = useApi<CameraStreamState>(
    selected ? `/api/cameras/${selected.id}/stream` : null,
    emptyStreamState,
  );
  const runtime =
    selected && streamApi.data.camera_id === selected.id
      ? streamApi.data
      : emptyStreamState;
  const gbSession = runtime.gb_session;
  const sessionTerminalFailure = Boolean(gbSession && ["invite_failed", "failed", "expired"].includes(gbSession.state));
  const gbSessionStages = gbSession ? [
    {
      label: "SIP INVITE",
      state: gbSession.invite_succeeded_at ? "done" : sessionTerminalFailure ? "error" : "pending",
      detail: gbSession.invite_succeeded_at ? new Date(gbSession.invite_succeeded_at).toLocaleTimeString("zh-CN") : gbSession.error || "等待网关响应",
    },
    {
      label: "RTP首包",
      state: gbSession.rtp_first_packet_at ? "done" : sessionTerminalFailure ? "error" : gbSession.decode_first_frame_at ? "unknown" : "pending",
      detail: gbSession.rtp_first_packet_at ? new Date(gbSession.rtp_first_packet_at).toLocaleTimeString("zh-CN") : gbSession.decode_first_frame_at ? "网关未回报" : "等待媒体回报",
    },
    {
      label: "解码首帧",
      state: gbSession.decode_first_frame_at ? "done" : sessionTerminalFailure ? "error" : "pending",
      detail: gbSession.decode_first_frame_at ? new Date(gbSession.decode_first_frame_at).toLocaleTimeString("zh-CN") : runtime.last_error || "等待真实画面",
    },
  ] : [];
  useEffect(() => {
    if (!selected || runtime.desired_state !== "running") return;
    let cancelled = false;
    let timer = 0;
    const poll = async () => {
      if (document.visibilityState === "visible") await streamApi.reload({ silent: true });
      if (!cancelled) timer = window.setTimeout(() => void poll(), 1500);
    };
    timer = window.setTimeout(() => void poll(), 1500);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [runtime.desired_state, selected?.id, streamApi.reload]);
  useEffect(() => {
    if (streamRetryTimer.current) window.clearTimeout(streamRetryTimer.current);
    if (playbackFallbackTimer.current) window.clearTimeout(playbackFallbackTimer.current);
    setVideoReady(false);
    setVideoBuffering(false);
    setBrowserPlaybackFailed(false);
  }, [selected?.id, runtime.session_id, runtime.desired_state]);
  useEffect(() => () => {
    if (streamRetryTimer.current) window.clearTimeout(streamRetryTimer.current);
    if (playbackFallbackTimer.current) window.clearTimeout(playbackFallbackTimer.current);
  }, []);
  const groups = useMemo(() => {
    const counts = new Map<string, number>();
    data.items.forEach((row) =>
      counts.set(row.group_name, (counts.get(row.group_name) ?? 0) + 1),
    );
    return Array.from(counts.entries());
  }, [data.items]);

  const flash = (message: string, tone: "success" | "error" = "success") => {
    setNotice(message);
    setNoticeTone(tone);
    window.setTimeout(() => setNotice(""), 2400);
  };

  const toggleAlgorithms = async () => {
    if (!selected) return;
    try {
      await apiRequest<CameraRecord>(
        `/api/cameras/${selected.id}/algorithm-state`,
        {
          method: "POST",
          body: JSON.stringify({ running: !selected.algorithm_running }),
        },
      );
      await reload();
      flash(selected.algorithm_running ? "点位算法已暂停" : "点位算法已启动");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "操作失败", "error");
    }
  };

  const toggleStream = async () => {
    if (!selected || streamBusy) return;
    const shouldStop = runtime.desired_state === "running";
    setStreamBusy(true);
    try {
      const nextState = await apiRequest<CameraStreamState>(
        `/api/cameras/${selected.id}/stream/${shouldStop ? "stop" : "start"}`,
        { method: "POST" },
      );
      streamApi.setData(nextState);
      flash(shouldStop ? "视频点播已停止" : "播放请求已提交，正在解码");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "拉流操作失败", "error");
      await streamApi.reload();
    } finally {
      setStreamBusy(false);
    }
  };

  const restartStream = async () => {
    if (!selected || streamBusy) return;
    setStreamBusy(true);
    let releaseWarning = "";
    try {
      try {
        await apiRequest(`/api/cameras/${selected.id}/stream/stop`, { method: "POST" });
      } catch (reason) {
        releaseWarning = reason instanceof Error ? reason.message : "旧会话释放异常";
      }
      const nextState = await apiRequest<CameraStreamState>(`/api/cameras/${selected.id}/stream/start`, { method: "POST" });
      setBrowserPlaybackFailed(false);
      setVideoReady(false);
      setVideoBuffering(true);
      setStreamRetry((value) => value + 1);
      streamApi.setData(nextState);
      flash(releaseWarning ? `已重新拉流；旧会话提示：${releaseWarning}` : "已重新拉流，正在获取首帧", releaseWarning ? "error" : "success");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "重新拉流失败", "error");
      await streamApi.reload();
    } finally {
      setStreamBusy(false);
    }
  };

  const createCamera = async () => {
    if (!draft.name.trim()) return flash("请输入点位名称", "error");
    if (!draft.device_id && !draft.device_code.trim()) return flash("请选择已有设备或填写设备编码", "error");
    if (!draft.channel_code.trim()) return flash("请填写视频通道编码", "error");
    setSaving(true);
    try {
      const created = await apiRequest<CameraRecord>(cameraEditingId ? `/api/cameras/${cameraEditingId}` : "/api/cameras", {
        method: cameraEditingId ? "PATCH" : "POST",
        body: JSON.stringify({
          ...draft,
          algorithms: draft.algorithms
            .split(/[、,，/]/)
            .map((item) => item.trim())
            .filter(Boolean),
          owner: "平台运营中心",
        }),
      });
      await Promise.all([reload(), devicesApi.reload()]);
      setSelectedId(created.id);
      setShowCreate(false);
      setCameraEditingId("");
      setDraft({
        device_id: "",
        device_code: "",
        channel_code: "",
        name: "",
        group_name: "默认分组",
        protocol: "RTSP",
        stream_uri: "",
        location: "",
        algorithms: "",
      });
      flash(cameraEditingId ? `视频点位 ${created.name} 已更新` : `视频点位 ${created.name} 已接入`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "接入失败", "error");
    } finally {
      setSaving(false);
    }
  };

  const createDevice = async () => {
    if (!deviceDraft.name.trim() || !deviceDraft.device_code.trim()) return flash("请填写设备名称和设备编码", "error");
    setSaving(true);
    try {
      const created = await apiRequest<VideoDeviceRecord>(deviceEditingId ? `/api/video-devices/${deviceEditingId}` : "/api/video-devices", {
        method: deviceEditingId ? "PATCH" : "POST",
        body: JSON.stringify(deviceDraft),
      });
      await devicesApi.reload();
      setShowDeviceCreate(false);
      setDeviceEditingId("");
      setDeviceDraft({ device_code: "", name: "", device_type: "IPC", manufacturer: "", model: "", ip_address: "", port: 0, transport: "TCP", status: "在线", gb_platform_id: "" });
      flash(deviceEditingId ? `设备 ${created.device_code} 已更新` : `设备 ${created.device_code} 已登记`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "设备登记失败", "error");
    } finally {
      setSaving(false);
    }
  };

  const editCamera=(camera:CameraRecord)=>{
    setSelectedId(camera.id);setCameraEditingId(camera.id);setDraft({device_id:camera.device_id,device_code:camera.device_code,channel_code:camera.channel_code,name:camera.name,group_name:camera.group_name,protocol:camera.protocol,stream_uri:camera.stream_uri,location:camera.location,algorithms:camera.algorithms.join('，')});setShowCreate(true)
  };
  const deleteCamera=async(camera:CameraRecord)=>{
    if(!await confirm({title:"删除视频点位",message:`将删除“${camera.name}”；被事件引用的点位仍会被服务端阻止删除。`,confirmLabel:"确认删除",tone:"danger"}))return
    try{await apiRequest(`/api/cameras/${camera.id}`,{method:'DELETE'});if(selectedId===camera.id)setSelectedId('');await Promise.all([reload(),devicesApi.reload()]);flash('视频点位已删除')}
    catch(reason){flash(reason instanceof Error?reason.message:'删除视频点位失败','error')}
  };
  const editDevice=(device:VideoDeviceRecord)=>{
    setDeviceEditingId(device.id);setDeviceDraft({device_code:device.device_code,name:device.name,device_type:device.device_type,manufacturer:device.manufacturer,model:device.model,ip_address:device.ip_address,port:device.port,transport:device.transport,status:device.status,gb_platform_id:device.gb_platform_id});setShowDeviceCreate(true)
  };
  const deleteDevice=async(device:VideoDeviceRecord)=>{
    if(!await confirm({title:"删除视频设备",message:`将删除“${device.name}”；设备仍有通道时服务端会阻止删除。`,confirmLabel:"确认删除",tone:"danger"}))return
    try{await apiRequest(`/api/video-devices/${device.id}`,{method:'DELETE'});await devicesApi.reload();flash('视频设备已删除')}
    catch(reason){flash(reason instanceof Error?reason.message:'删除视频设备失败','error')}
  };
  const deleteGbPlatform=async(platform:GbPlatformRecord)=>{
    if(!await confirm({title:"删除国标平台",message:`将删除“${platform.name}”。请确认平台已注销，并且不再需要其目录与级联配置。`,confirmLabel:"确认删除",tone:"danger"}))return
    try{await apiRequest(`/api/gb-platforms/${platform.id}`,{method:'DELETE'});await Promise.all([gbApi.reload(),devicesApi.reload(),reload()]);flash('国标平台已删除')}
    catch(reason){flash(reason instanceof Error?reason.message:'删除国标平台失败','error')}
  };
  const openGbCreate = () => {
    setGbEditingId("");
    setGbStep(1);
    setGbDraft({ ...defaultGbDraft });
    setGbStoredCredentials({ sip: false, gateway: false });
    setShowGbCreate(true);
  };
  const closeGbCreate = () => {
    setShowGbCreate(false);
    setGbEditingId("");
    setGbStep(1);
    setGbDraft({ ...defaultGbDraft });
    setGbStoredCredentials({ sip: false, gateway: false });
  };

  const createGbPlatform = async () => {
    if (!gbDraft.name.trim() || !gbDraft.remote_sip_id.trim() || !gbDraft.remote_host.trim())
      return flash("请完整填写平台名称、对端SIP编号和对端地址", "error");
    if (gbDraft.gateway_auth_mode === "basic" && !gbDraft.gateway_auth_username.trim())
      return flash("HTTP Basic 鉴权需要填写网关用户名", "error");
    if (gbDraft.gateway_auth_mode !== "none" && !gbDraft.gateway_credential && (!gbStoredCredentials.gateway || gbDraft.clear_gateway_credential))
      return flash("所选网关鉴权方式需要填写凭据", "error");
    setSaving(true);
    try {
      const {
        health_url,
        register_path,
        unregister_path,
        heartbeat_path,
        catalog_path,
        play_path,
        stop_play_path,
        play_session_ttl_seconds,
        clear_sip_password,
        clear_gateway_credential,
        ...platformPayload
      } = gbDraft;
      await apiRequest<GbPlatformRecord>(gbEditingId ? `/api/gb-platforms/${gbEditingId}` : "/api/gb-platforms", {
        method: gbEditingId ? "PATCH" : "POST",
        body: JSON.stringify({
          ...platformPayload,
          ...(gbEditingId ? { clear_sip_password, clear_gateway_credential } : {}),
          config: {
            health_url,
            register_path,
            unregister_path,
            heartbeat_path,
            catalog_path,
            play_path,
            stop_play_path,
            play_session_ttl_seconds,
          },
        }),
      });
      await gbApi.reload();
      setShowGbCreate(false); setGbStep(1); setGbEditingId("");
      setGbDraft({ ...defaultGbDraft });
      setGbStoredCredentials({ sip: false, gateway: false });
      flash(gbEditingId ? "GB28181平台配置已更新，请重新测试后注册" : "GB28181平台配置已保存，请先测试网关再执行注册");
    } catch (reason) { flash(reason instanceof Error ? reason.message : "国标平台保存失败", "error"); }
    finally { setSaving(false); }
  };

  const editGbPlatform = (platform: GbPlatformRecord) => {
    const config = platform.config ?? {};
    setGbDraft({
      name: platform.name, direction: platform.direction, local_sip_id: platform.local_sip_id, local_domain: platform.local_domain,
      local_ip: platform.local_ip, local_port: platform.local_port, remote_sip_id: platform.remote_sip_id, remote_domain: platform.remote_domain,
      remote_host: platform.remote_host, remote_port: platform.remote_port, transport: platform.transport, username: platform.username,
      secret_ref: platform.secret_ref, sip_password: "", clear_sip_password: false, register_expires: platform.register_expires, heartbeat_interval: platform.heartbeat_interval,
      catalog_subscribe: platform.catalog_subscribe, media_gateway_type: platform.media_gateway_type, gateway_base_url: platform.gateway_base_url,
      gateway_secret_ref: platform.gateway_secret_ref, gateway_auth_mode: platform.gateway_auth_mode || (platform.gateway_secret_ref ? "bearer" : "none"),
      gateway_auth_username: platform.gateway_auth_username || "", gateway_auth_param: platform.gateway_auth_param || "access_token",
      gateway_credential: "", clear_gateway_credential: false, media_ip: platform.media_ip, rtp_port_min: platform.rtp_port_min, rtp_port_max: platform.rtp_port_max,
      health_url: String(config.health_url ?? ""), register_path: String(config.register_path ?? ""), unregister_path: String(config.unregister_path ?? ""),
      heartbeat_path: String(config.heartbeat_path ?? ""), catalog_path: String(config.catalog_path ?? ""), play_path: String(config.play_path ?? ""), stop_play_path: String(config.stop_play_path ?? ""),
      play_session_ttl_seconds: Number(config.play_session_ttl_seconds ?? 120),
    });
    setGbStoredCredentials({ sip: platform.has_sip_password, gateway: platform.has_gateway_credential });
    setGbEditingId(platform.id);
    setGbStep(1);
    setShowGbCreate(true);
  };

  const runGbAction = async (platform: GbPlatformRecord, action: "test" | "register" | "unregister" | "heartbeat" | "sync-catalog") => {
    setGbBusyId(`${platform.id}:${action}`);
    try {
      const result = await apiRequest<GbPlatformRecord>(`/api/gb-platforms/${platform.id}/${action}`, { method: "POST" });
      await gbApi.reload();
      flash(action === "test" ? (result.probe?.connected ? "媒体网关连接正常" : "媒体网关连接失败") : action === "sync-catalog" ? `目录同步完成，共 ${result.channel_count} 个通道` : action === "heartbeat" ? "SIP心跳检查成功" : action === "register" ? "SIP平台注册任务已提交" : "SIP平台已注销", result.last_error ? "error" : "success");
    } catch (reason) { flash(reason instanceof Error ? reason.message : "网关操作失败", "error"); }
    finally { setGbBusyId(""); }
  };

  const openGbAcceptance = (platform: GbPlatformRecord) => {
    const firstCamera = data.items.find((item) => item.gb_platform_id === platform.id);
    setAcceptancePlatformId(platform.id);
    setAcceptanceCameraId(firstCamera?.id ?? "");
    setSelectedAcceptanceId(platform.latest_acceptance?.id ?? "");
    setConfirmationDraft({external_operator:"",external_ticket:"",catalog_visible:false,playback_verified:false,note:""});
  };

  const closeGbAcceptance = () => {
    if (acceptanceBusy || confirmationBusy) return;
    setAcceptancePlatformId("");
    setAcceptanceCameraId("");
    setSelectedAcceptanceId("");
  };

  const runGbAcceptance = async () => {
    if (!acceptancePlatformId) return;
    setAcceptanceBusy(true);
    try {
      const result = await apiRequest<GbAcceptanceRun>(`/api/gb-platforms/${acceptancePlatformId}/acceptance-runs`, {
        method: "POST",
        body: JSON.stringify({camera_id: acceptanceCameraId, timeout_seconds: acceptanceTimeout}),
      });
      setSelectedAcceptanceId(result.id);
      await Promise.all([acceptanceApi.reload(), gbApi.reload(), devicesApi.reload(), reload()]);
      flash(result.technical_passed ? "七步技术验收已通过，等待上级平台人工确认" : `技术验收失败：${result.error}`, result.technical_passed ? "success" : "error");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "国标整链验收执行失败", "error");
    } finally {
      setAcceptanceBusy(false);
    }
  };

  const confirmGbAcceptance = async () => {
    if (!acceptancePlatformId || !selectedAcceptance) return;
    setConfirmationBusy(true);
    try {
      const result = await apiRequest<GbAcceptanceRun>(
        `/api/gb-platforms/${acceptancePlatformId}/acceptance-runs/${selectedAcceptance.id}/external-confirmation`,
        {method:"POST",body:JSON.stringify(confirmationDraft)},
      );
      setSelectedAcceptanceId(result.id);
      await Promise.all([acceptanceApi.reload(), gbApi.reload()]);
      flash("上级平台确认已留痕，生产验收通过");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "上级平台确认提交失败", "error");
    } finally {
      setConfirmationBusy(false);
    }
  };

  const requestChannelPlayback = async (channel: CameraRecord) => {
    setChannelPlaybackId(channel.id);
    try {
      await apiRequest<CameraStreamState>(`/api/cameras/${channel.id}/stream/start`, { method: "POST" });
      if (selected?.id === channel.id) await streamApi.reload();
      setSelectedId(channel.id);
      setChannelDeviceId("");
      setResourceTab("视频点位");
      flash(`已按通道编码 ${channel.channel_code} 请求播放`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "视频通道点播失败", "error");
    } finally {
      setChannelPlaybackId("");
    }
  };

  const streamLabels: Record<CameraStreamState["state"], string> = {
    stopped: "未拉流",
    connecting: "连接中",
    streaming: "拉流中",
    reconnecting: "重连中",
  };
  const streamTone =
    runtime.state === "streaming"
      ? "green"
      : runtime.state === "reconnecting"
        ? "red"
        : runtime.state === "connecting"
          ? "amber"
          : "gray";
  const snapshotUrl =
    selected && runtime.desired_state === "running" && runtime.frames_read > 0
      ? `/api/cameras/${selected.id}/stream/snapshot?project_id=${encodeURIComponent(getActiveProjectId() || selected.project_id || "PRJ-CVOPS")}&v=${encodeURIComponent(runtime.last_frame_at || runtime.updated_at)}`
      : "";
  const mjpegUrl =
    selected && runtime.desired_state === "running"
      ? `/api/cameras/${selected.id}/stream/mjpeg?project_id=${encodeURIComponent(getActiveProjectId() || selected.project_id || "PRJ-CVOPS")}&fps=15&session=${encodeURIComponent(runtime.session_id || runtime.requested_at || "active")}&retry=${streamRetry}`
      : "";
  const playbackToken = runtime.session_id || runtime.requested_at || "active";
  const directVideoUrl =
    ["native_video", "fmp4"].includes(runtime.browser_playback_kind || "") && runtime.browser_playback_url && !browserPlaybackFailed
      ? withPlaybackToken(runtime.browser_playback_url, playbackToken)
      : "";

  const markVideoReady = useCallback(() => {
    if (streamRetryTimer.current) window.clearTimeout(streamRetryTimer.current);
    if (playbackFallbackTimer.current) {
      window.clearTimeout(playbackFallbackTimer.current);
      playbackFallbackTimer.current = null;
    }
    setVideoReady(true);
    setVideoBuffering(false);
  }, []);

  const recoverVideo = useCallback(() => {
    if (playbackFallbackTimer.current) {
      window.clearTimeout(playbackFallbackTimer.current);
      playbackFallbackTimer.current = null;
    }
    setVideoReady(false);
    setVideoBuffering(true);
    if (streamRetryTimer.current) window.clearTimeout(streamRetryTimer.current);
    streamRetryTimer.current = window.setTimeout(() => setStreamRetry((value) => value + 1), 1200);
  }, []);

  const useCompatiblePlayback = (message: string) => {
    if (playbackFallbackTimer.current) {
      window.clearTimeout(playbackFallbackTimer.current);
      playbackFallbackTimer.current = null;
    }
    setBrowserPlaybackFailed(true);
    setVideoReady(false);
    setVideoBuffering(true);
    setStreamRetry((value) => value + 1);
    flash(message);
  };

  const markVideoBuffering = () => {
    setVideoBuffering(true);
    if (browserPlaybackFailed || !["native_video", "fmp4"].includes(runtime.browser_playback_kind || "")) return;
    if (playbackFallbackTimer.current) window.clearTimeout(playbackFallbackTimer.current);
    playbackFallbackTimer.current = window.setTimeout(() => {
      useCompatiblePlayback("低延迟播放连续缓冲，已自动切换兼容模式");
    }, 4000);
  };

  const toggleBrowserPlaybackMode = () => {
    if (playbackFallbackTimer.current) {
      window.clearTimeout(playbackFallbackTimer.current);
      playbackFallbackTimer.current = null;
    }
    const nextCompatible = !browserPlaybackFailed;
    setBrowserPlaybackFailed(nextCompatible);
    setVideoReady(false);
    setVideoBuffering(true);
    setStreamRetry((value) => value + 1);
    flash(nextCompatible ? "已切换到兼容播放" : "已切回低延迟播放");
  };

  const ensureDirectVideoPlayback = (event: SyntheticEvent<HTMLVideoElement>) => {
    const video = event.currentTarget;
    if (!video.paused) {
      markVideoReady();
      return;
    }
    void video.play()
      .then(markVideoReady)
      .catch(() => useCompatiblePlayback("浏览器未能恢复低延迟播放，已切换兼容模式"));
  };

  const openFullscreen = async () => {
    if (!videoStageRef.current) return;
    try {
      await videoStageRef.current.requestFullscreen();
    } catch {
      flash("浏览器未允许进入全屏模式", "error");
    }
  };

  return (
    <div className="page video-page">
      <Notice message={notice} tone={noticeTone} />
      <PageHeader
        title="视频资源"
        description="统一管理视频点位、GB28181级联平台、SIP目录与媒体网关"
        actions={
          <>
            {resourceTab === "视频点位" ? <Button icon={<MapIcon size={16} />} onClick={() => setViewMode((mode) => mode === "video" ? "map" : "video")}>{viewMode === "video" ? "地图模式" : "视频模式"}</Button> : <Button icon={<RefreshCw size={16}/>} onClick={() => void (resourceTab === "设备管理" ? devicesApi.reload() : gbApi.reload())}>刷新状态</Button>}
            <PrimaryCreate onClick={() => resourceTab === "视频点位" ? setShowCreate(true) : resourceTab === "设备管理" ? setShowDeviceCreate(true) : openGbCreate()}>
              {resourceTab === "视频点位" ? "接入视频通道" : resourceTab === "设备管理" ? "添加设备" : "添加国标平台"}
            </PrimaryCreate>
          </>
        }
      />
      <div className="resource-tabs"><Segmented items={["视频点位", "设备管理", "国标平台"]} active={resourceTab} onChange={setResourceTab}/></div>
      {resourceTab === "视频点位" ? <>
      {error ? (
        <InlineState error={error} problem={problem} onRetry={() => void reload()} />
      ) : null}
      {!loading && !data.items.length ? <section className="production-empty video-empty"><Camera size={34}/><h2>尚未接入视频点位</h2><p>RTSP、HTTP与ONVIF独立视频源在这里接入；GB28181设备请先到“国标平台”完成级联和目录同步。</p><div><Button variant="primary" icon={<Plus size={16}/>} onClick={() => setShowCreate(true)}>接入独立视频源</Button><Button icon={<Server size={16}/>} onClick={() => setResourceTab("国标平台")}>配置国标平台</Button></div></section> : <>
      <div className="video-layout">
        <section className="panel camera-list-panel">
          <div className="compact-toolbar">
            <div className="inner-search">
              <Search size={15} />
              <input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索名称、编号或分组"
              />
            </div>
            <label className={`online-filter-toggle ${onlineOnly ? "active" : ""}`} title="仅显示在线点位">
              <input type="checkbox" aria-label="仅显示在线点位" checked={onlineOnly} onChange={(event) => setOnlineOnly(event.target.checked)} />
              <SlidersHorizontal size={16} />
            </label>
          </div>
          <div className="tree-head">
            <strong>全部视频资源</strong>
            <span>{data.total} 路</span>
          </div>
          <div className="tree-groups">
            <button className={groupFilter ? "" : "active"} onClick={() => setGroupFilter("")}>
              全部点位 <b>{data.total}</b>
            </button>
            {groups.map(([name, count]) => (
              <button key={name} className={groupFilter === name ? "active" : ""} onClick={() => setGroupFilter(name)}>
                {name} <b>{count}</b>
              </button>
            ))}
          </div>
          <div className="camera-point-head">
            <strong>点位通道</strong>
            <span>{visibleRows.length} 路</span>
          </div>
          <div className="camera-point-list">
            {visibleRows.map((row) => (
              <button
                type="button"
                key={row.id}
                className={row.id === selected?.id ? "active" : ""}
                aria-pressed={row.id === selected?.id}
                onClick={() => setSelectedId(row.id)}
                title={`${row.name} · ${row.channel_code}`}
              >
                <span className="camera-point-icon"><Video size={15} /></span>
                <span className="camera-point-copy">
                  <strong>{row.name}</strong>
                  <small>{row.channel_code}</small>
                </span>
                <i className={row.status === "在线" ? "online" : ""} title={row.status} />
              </button>
            ))}
            {!visibleRows.length ? (
              <div className="camera-point-empty">当前筛选条件下没有点位</div>
            ) : null}
          </div>
        </section>
        <section className="panel video-preview-panel">
          {viewMode === "map" ? (
            <div className="camera-map-view">
              <header><div><h2>视频点位地图</h2><p>{visibleRows.length} 路点位 · 点击标记切换当前点位</p></div><Status tone={visibleRows.some((row) => row.status !== "在线") ? "amber" : "green"}>{visibleRows.filter((row) => row.status === "在线").length} 路在线</Status></header>
              <div className="camera-map-canvas">
                <span className="map-road road-a"/><span className="map-road road-b"/><span className="map-road road-c"/>
                {visibleRows.map((row, index) => (
                  <button key={row.id} className={`camera-map-marker ${row.status === "在线" ? "online" : "offline"} ${row.id === selected?.id ? "selected" : ""}`} style={{left:`${14 + (index * 19) % 68}%`,top:`${18 + (index * 27) % 58}%`}} onClick={() => setSelectedId(row.id)} title={`${row.name} · ${row.location || row.group_name}`}>
                    <Camera size={15}/><span>{row.name}</span>
                  </button>
                ))}
                {!visibleRows.length ? <div className="map-empty">当前筛选条件下没有视频点位</div> : null}
              </div>
            </div>
          ) : (
          <>
          <div className="video-stage" ref={videoStageRef}>
            {directVideoUrl ? (
              <video src={directVideoUrl} poster={snapshotUrl || undefined} aria-label={runtime.browser_playback_kind === "fmp4" ? "国标视频实时画面" : "本地录像实时画面"} autoPlay muted loop={runtime.browser_playback_kind === "native_video"} playsInline preload="auto" onCanPlay={ensureDirectVideoPlayback} onPlaying={markVideoReady} onWaiting={markVideoBuffering} onStalled={markVideoBuffering} onError={() => useCompatiblePlayback("低延迟播放不可用，已切换兼容模式")} />
            ) : mjpegUrl ? (
              <img src={mjpegUrl} alt="实时视频画面" decoding="async" onLoad={markVideoReady} onError={recoverVideo} />
            ) : null}
            {!videoReady ? <div className="video-idle">
              {streamBusy || runtime.desired_state === "running" ? <LoaderCircle className="spin" size={34}/> : <Play size={34}/>}
              <strong>{streamBusy ? "正在请求国标视频" : runtime.desired_state === "running" && runtime.state === "streaming" ? "正在恢复实时画面" : runtime.desired_state === "running" ? "正在获取首帧" : "尚未请求播放"}</strong>
              <span>{selected ? `${selected.device_code} / ${selected.channel_code}` : "请选择视频通道"}</span>
            </div> : null}
            <div className="video-top-overlay">
              <Status tone={streamTone}>{streamLabels[runtime.state]}</Status>
              <span>
                {selected?.device_code ?? "—"} / {selected?.channel_code ?? "—"} · {selected?.name ?? "未选择通道"}
              </span>
              {videoBuffering && runtime.desired_state === "running" ? <em className="video-buffering-state"><LoaderCircle className="spin" size={12}/>缓冲中</em> : null}
              <b>{selected?.stream.split(" · ")[0] ?? "—"}</b>
            </div>
            <div className="video-controls">
              <button disabled={streamBusy} onClick={() => void toggleStream()} aria-label={runtime.desired_state === "running" ? "停止播放" : "请求播放"}>
                {streamBusy ? <LoaderCircle className="spin" size={16}/> : runtime.desired_state === "running" ? (
                  <Pause size={16} />
                ) : (
                  <Play size={16} />
                )}
              </button>
              <div className="live-progress">
                <span style={{width:runtime.state === "streaming" ? "100%" : "0%"}} />
              </div>
              <small>{runtime.state === "streaming" ? "LIVE" : runtime.state.toUpperCase()}</small>
              <button disabled={!snapshotUrl} aria-label="打开当前快照" title="打开当前快照" onClick={() => snapshotUrl && window.open(snapshotUrl, "_blank", "noopener,noreferrer")}>
                <CircleDot size={16} />
              </button>
              <button aria-label="全屏播放" title="全屏播放" onClick={() => void openFullscreen()}>
                <Maximize2 size={16} />
              </button>
            </div>
          </div>
          <div className="preview-meta">
            <div>
              <span>连接状态</span>
              <Status tone={streamTone}>{streamLabels[runtime.state]}</Status>
            </div>
            <div>
              <span>浏览器播放</span>
              <strong>{runtime.browser_playback_kind === "fmp4" && !browserPlaybackFailed ? "低延迟 fMP4" : runtime.browser_playback_kind === "native_video" && !browserPlaybackFailed ? "原生录像" : runtime.desired_state === "running" ? "MJPEG 兼容" : "—"}</strong>
            </div>
            <div>
              <span>解码帧率</span>
              <strong>{runtime.effective_fps ? `${runtime.effective_fps} fps` : "—"}</strong>
            </div>
            <div>
              <span>解码分辨率</span>
              <strong>{runtime.width ? `${runtime.width} × ${runtime.height}` : "—"}</strong>
            </div>
            <div>
              <span>首帧耗时</span>
              <strong>{runtime.first_frame_latency_ms ? `${runtime.first_frame_latency_ms} ms` : "—"}</strong>
            </div>
          </div>
          </>
          )}
        </section>
        <aside className="panel camera-inspector">
          <div className="panel-header">
            <div>
              <h2>点位画像</h2>
              <p>{selected?.id ?? "请选择点位"}</p>
            </div>
            <MoreButton />
          </div>
          <div className="camera-title">
            <span>
              <Camera size={20} />
            </span>
            <div>
              <strong>{selected?.name ?? "暂无点位"}</strong>
              <small>
                {selected?.group_name ?? "—"} · {selected?.protocol ?? "—"}
              </small>
            </div>
          </div>
          <div className="inspector-section basic-info-section">
            <h3>基础信息</h3>
            <dl>
              <div><dt>设备编码</dt><dd>{selected?.device_code || "—"}</dd></div>
              <div><dt>通道编码</dt><dd>{selected?.channel_code || "—"}</dd></div>
              <div>
                <dt>视频协议</dt>
                <dd>
                  {selected?.protocol ?? "—"} / {selected?.stream ?? "—"}
                </dd>
              </div>
              <div>
                <dt>位置</dt>
                <dd>{selected?.location || "未填写"}</dd>
              </div>
              <div>
                <dt>责任单位</dt>
                <dd>{selected?.owner || "未填写"}</dd>
              </div>
              <div>
                <dt>敏感等级</dt>
                <dd>{selected?.sensitivity ?? "—"}</dd>
              </div>
            </dl>
          </div>
          <div className="inspector-section stream-runtime-section">
            <div className="stream-runtime-head"><h3>点播会话</h3><Status tone={streamTone}>{streamLabels[runtime.state]}</Status></div>
            <dl>
              <div><dt>会话号</dt><dd>{runtime.session_id || "—"}</dd></div>
              <div><dt>点播模式</dt><dd>{runtime.playback_mode === "gb28181_gateway" ? "GB28181网关" : runtime.playback_mode === "local_recording" ? "本地录像" : runtime.playback_mode === "direct_stream" ? "直连视频流" : "—"}</dd></div>
              <div><dt>累计解码</dt><dd>{runtime.frames_read.toLocaleString()} 帧</dd></div>
              <div><dt>最后一帧</dt><dd>{runtime.last_frame_at ? new Date(runtime.last_frame_at).toLocaleTimeString("zh-CN") : "—"}</dd></div>
              <div><dt>输入帧率</dt><dd>{runtime.input_fps ? `${runtime.input_fps} fps` : "—"}</dd></div>
              <div><dt>首帧耗时</dt><dd>{runtime.first_frame_latency_ms ? `${runtime.first_frame_latency_ms} ms` : "—"}</dd></div>
              <div><dt>卡顿 / 重连</dt><dd>{runtime.stall_count} / {runtime.reconnect_count} 次</dd></div>
              <div><dt>最近帧间隔</dt><dd>{runtime.last_frame_gap_ms ? `${runtime.last_frame_gap_ms} ms` : "—"}</dd></div>
            </dl>
            {gbSessionStages.length ? <div className="gb-session-chain" aria-label="国标点播链路">
              {gbSessionStages.map(stage => <div className={stage.state} key={stage.label} title={stage.detail}>
                <i/><span>{stage.label}</span><small>{stage.detail}</small>
              </div>)}
            </div> : null}
            {runtime.latest_alert ? <p className="stream-error">{runtime.latest_alert.level}级告警 · {runtime.latest_alert.message}</p> : runtime.last_error ? <p className="stream-error">{runtime.last_error}</p> : null}
            <div className="stream-actions">
              {runtime.desired_state === "running" && ["native_video", "fmp4"].includes(runtime.browser_playback_kind || "") ? <Button disabled={streamBusy} onClick={toggleBrowserPlaybackMode} icon={<MonitorPlay size={15}/>}>{browserPlaybackFailed ? "切回低延迟" : "使用兼容播放"}</Button> : null}
              {runtime.desired_state === "running" ? <Button disabled={streamBusy} onClick={() => void restartStream()} icon={<RefreshCw size={15}/>}>重新拉流</Button> : null}
              <Button
                disabled={streamBusy}
                onClick={() => void toggleStream()}
                variant={runtime.desired_state === "running" ? "secondary" : "primary"}
                icon={streamBusy ? <LoaderCircle className="spin" size={15}/> : runtime.desired_state === "running" ? <Pause size={15}/> : <Play size={15}/>}
              >
                {streamBusy ? "请求处理中" : runtime.desired_state === "running" ? "停止播放" : "请求播放"}
              </Button>
            </div>
          </div>
          <div className="inspector-section algorithm-section">
            <h3>已绑定算法</h3>
            {selected?.algorithms.length ? (
              selected.algorithms.map((algorithm, index) => (
                <div className="binding" key={algorithm}>
                  <i className={index ? "road" : "fire"} />
                  <p>
                    <strong>{algorithm}</strong>
                    <small>已绑定到当前点位</small>
                  </p>
                  <Status tone={selected.algorithm_running ? "green" : "gray"}>
                    {selected.algorithm_running ? "运行中" : "已暂停"}
                  </Status>
                </div>
              ))
            ) : (
              <InlineState loading={loading} />
            )}
          </div>
          <Button
            className="full-width"
            onClick={() => void toggleAlgorithms()}
            variant={selected?.algorithm_running ? "secondary" : "primary"}
            icon={
              selected?.algorithm_running ? (
                <Pause size={15} />
              ) : (
                <Play size={15} />
              )
            }
          >
            {selected?.algorithm_running ? "暂停点位算法" : "启动点位算法"}
          </Button>
        </aside>
      </div>
      <section className="panel camera-table-panel">
        <Toolbar>
          <strong>点位列表</strong>
          <Status tone="gray">
            在线 {data.items.filter((row) => row.status === "在线").length}
          </Status>
          <Status tone="red">
            离线 {data.items.filter((row) => row.status !== "在线").length}
          </Status>
        </Toolbar>
        {loading ? (
          <InlineState loading />
        ) : (
          <table>
            <thead>
              <tr>
                <th>点位名称</th>
                <th>所属分组</th>
                <th>状态</th>
                <th>视频质量</th>
                <th>码流</th>
                <th>运行算法</th>
                <th>帧率</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {visibleRows.map((row) => (
                <tr
                  key={row.id}
                  className={`clickable-row ${row.id === selected?.id ? "selected-row" : ""}`}
                  onClick={() => setSelectedId(row.id)}
                >
                  <td>
                    <div className="name-cell">
                      <span className="camera-thumb">
                        <Video size={16} />
                      </span>
                      <p>
                        <strong>{row.name}</strong>
                        <small>{row.id}</small>
                      </p>
                    </div>
                  </td>
                  <td>{row.group_name}</td>
                  <td>
                    <Status tone={row.status === "在线" ? "green" : "red"}>
                      {row.status}
                    </Status>
                  </td>
                  <td>{row.quality}</td>
                  <td>{row.stream}</td>
                  <td>{row.algorithms.join(" / ") || "未绑定"}</td>
                  <td>{row.fps ? `${row.fps} fps` : "—"}</td>
                  <td><div className="row-actions" onClick={(event)=>event.stopPropagation()}><Button variant="ghost" icon={<Play size={14}/>} title="选择播放" onClick={()=>setSelectedId(row.id)}/><Button variant="ghost" icon={<Pencil size={14}/>} title="编辑点位" onClick={()=>editCamera(row)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title="删除点位" onClick={()=>void deleteCamera(row)}/></div></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      </>}
      </> : resourceTab === "设备管理" ? <section className="device-management-page">
        <div className="device-summary">
          <article><RadioTower/><span>设备总数</span><strong>{devicesApi.data.total}</strong><small>独立设备与国标设备</small></article>
          <article><ShieldCheck/><span>在线设备</span><strong>{devicesApi.data.items.filter(item=>["在线","已注册"].includes(item.status)).length}</strong><small>注册或心跳正常</small></article>
          <article><Video/><span>视频通道</span><strong>{devicesApi.data.items.reduce((sum,item)=>sum+item.channel_count,0)}</strong><small>按通道编码管理</small></article>
        </div>
        {devicesApi.loading ? <InlineState loading/> : devicesApi.error ? <InlineState error={devicesApi.error} problem={devicesApi.problem} onRetry={()=>void devicesApi.reload()}/> : !devicesApi.data.items.length ? <div className="production-empty"><RadioTower size={34}/><h2>尚未登记视频设备</h2><p>设备编码是视频资源的主身份；每个设备可关联一个或多个通道编码，并由通道发起真实点播。</p><Button variant="primary" icon={<Plus size={16}/>} onClick={()=>setShowDeviceCreate(true)}>添加第一个设备</Button></div> : <section className="panel camera-table-panel device-table-panel"><Toolbar><strong>设备目录</strong><Status tone="gray">{devicesApi.data.total} 台设备</Status></Toolbar><table><thead><tr><th>设备编码</th><th>设备名称</th><th>类型</th><th>来源平台</th><th>网络地址</th><th>通道数</th><th>最后心跳</th><th>状态</th><th>操作</th></tr></thead><tbody>{devicesApi.data.items.map(device=><tr key={device.id}><td><strong>{device.device_code}</strong></td><td>{device.name}</td><td>{device.device_type}</td><td>{gbApi.data.items.find(item=>item.id===device.gb_platform_id)?.name || "独立接入"}</td><td>{device.ip_address ? `${device.ip_address}${device.port?`:${device.port}`:""}` : "—"}</td><td>{device.channel_count} 路</td><td>{device.last_heartbeat_at?new Date(device.last_heartbeat_at).toLocaleString("zh-CN"):"—"}</td><td><Status tone={["在线","已注册"].includes(device.status)?"green":device.status.includes("离线")?"red":"amber"}>{device.status}</Status></td><td><div className="row-actions"><Button variant="ghost" disabled={!device.channel_count} onClick={()=>setChannelDeviceId(device.id)}>通道</Button><Button variant="ghost" icon={<Pencil size={14}/>} title="编辑设备" onClick={()=>editDevice(device)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title="删除设备" onClick={()=>void deleteDevice(device)}/></div></td></tr>)}</tbody></table></section>}
      </section> : <section className="gb-platform-page">
        <div className="gb-platform-summary">
          <article><Server/><span>平台总数</span><strong>{gbApi.data.total}</strong><small>上级与下级平台</small></article>
          <article><ShieldCheck/><span>链路健康</span><strong>{gbApi.data.items.filter(item => item.registration_state === "registered" && item.heartbeat_state === "healthy").length}</strong><small>注册与心跳均正常</small></article>
          <article><Video/><span>目录通道</span><strong>{gbApi.data.items.reduce((sum,item)=>sum+item.channel_count,0)}</strong><small>最近一次同步结果</small></article>
        </div>
        {gbApi.loading ? <InlineState loading/> : gbApi.error ? <InlineState error={gbApi.error} problem={gbApi.problem} onRetry={() => void gbApi.reload()}/> : !gbApi.data.items.length ? <div className="production-empty"><Server size={34}/><h2>尚未配置GB28181级联平台</h2><p>通过 WVP-GB28181、ZLMediaKit 或自定义 SIP 网关完成上级/下级平台注册、心跳和目录同步。</p><Button variant="primary" icon={<Plus size={16}/>} onClick={openGbCreate}>添加国标平台</Button></div> : <div className="gb-platform-list">
          {gbApi.data.items.map(platform => <article className="panel gb-platform-card" key={platform.id}>
            <header><span className={`gb-direction ${platform.direction}`}><Server size={18}/></span><div><h2>{platform.name}</h2><p>{platform.direction === "upstream" ? "对接上级平台" : "接入下级平台"} · {platform.transport}</p></div><Status tone={platform.registration_state === "registered" && platform.heartbeat_state === "healthy" ? "green" : platform.status.includes("失败") || platform.heartbeat_state === "timeout" ? "red" : "amber"}>{platform.status}</Status></header>
            <div className="gb-health-chain">
              {[
                {label:"网关",state:platform.gateway_state === "reachable" ? "done" : platform.gateway_state === "unreachable" ? "error" : "pending",detail:platform.gateway_checked_at ? new Date(platform.gateway_checked_at).toLocaleString("zh-CN") : "未测试"},
                {label:"SIP注册",state:platform.registration_state === "registered" ? "done" : platform.registration_state === "failed" ? "error" : "pending",detail:platform.registered_at ? new Date(platform.registered_at).toLocaleString("zh-CN") : "未注册"},
                {label:"心跳",state:platform.heartbeat_state === "healthy" ? "done" : ["failed","timeout"].includes(platform.heartbeat_state) ? "error" : "pending",detail:platform.last_heartbeat_at ? new Date(platform.last_heartbeat_at).toLocaleString("zh-CN") : "尚无心跳"},
                {label:"目录",state:platform.catalog_state === "synced" ? "done" : platform.catalog_state === "failed" ? "error" : "pending",detail:platform.catalog_synced_at ? `${platform.channel_count} 路 · ${new Date(platform.catalog_synced_at).toLocaleString("zh-CN")}` : "未同步"},
              ].map(stage=><div className={stage.state} key={stage.label} title={stage.detail}><i/><span>{stage.label}</span><small>{stage.detail}</small></div>)}
            </div>
            <div className={`gb-acceptance-status ${platform.latest_acceptance?.production_accepted ? "accepted" : platform.latest_acceptance?.technical_passed ? "waiting" : platform.latest_acceptance ? "failed" : "empty"}`}>
              {platform.latest_acceptance?.production_accepted ? <BadgeCheck size={18}/> : platform.latest_acceptance?.technical_passed ? <Clock3 size={18}/> : platform.latest_acceptance ? <CircleX size={18}/> : <ClipboardCheck size={18}/>}
              <p><strong>{platform.latest_acceptance?.production_accepted ? "生产验收通过" : platform.latest_acceptance?.technical_passed ? "技术通过，待上级确认" : platform.latest_acceptance ? "技术验收失败" : "尚未整链验收"}</strong><small>{platform.latest_acceptance ? `${platform.latest_acceptance.id} · ${new Date(platform.latest_acceptance.created_at).toLocaleString("zh-CN")}` : "无可追溯验收记录"}</small></p>
              <Button variant="ghost" onClick={()=>openGbAcceptance(platform)}>联调验收</Button>
            </div>
            <dl><div><dt>本地SIP</dt><dd>{platform.local_sip_id}</dd></div><div><dt>对端SIP</dt><dd>{platform.remote_sip_id}</dd></div><div><dt>对端地址</dt><dd>{platform.remote_host}:{platform.remote_port}</dd></div><div><dt>媒体网关</dt><dd>{platform.media_gateway_type}</dd></div><div><dt>目录通道</dt><dd>{platform.channel_count} 路</dd></div><div><dt>最后心跳</dt><dd>{platform.last_heartbeat_at ? new Date(platform.last_heartbeat_at).toLocaleString("zh-CN") : "尚无"}</dd></div></dl>
            {platform.last_error ? <p className="gb-platform-error">{platform.last_error}</p> : null}
            <footer><Button disabled={Boolean(gbBusyId)} onClick={() => editGbPlatform(platform)}>编辑配置</Button><Button disabled={Boolean(gbBusyId)} onClick={() => void runGbAction(platform,"test")}>{gbBusyId===`${platform.id}:test`?"测试中…":"测试网关"}</Button>{platform.registration_state === "registered" ? <Button disabled={Boolean(gbBusyId)} onClick={() => void runGbAction(platform,"unregister")}>注销</Button> : <Button disabled={Boolean(gbBusyId)} variant="primary" onClick={() => void runGbAction(platform,"register")}>{platform.registration_state === "registering" ? "检查注册" : "执行注册"}</Button>}<Button disabled={Boolean(gbBusyId) || platform.registration_state !== "registered"} onClick={() => void runGbAction(platform,"heartbeat")}>{gbBusyId===`${platform.id}:heartbeat`?"检查中…":"心跳检查"}</Button><Button disabled={Boolean(gbBusyId)} icon={<RefreshCw size={15}/>} onClick={() => void runGbAction(platform,"sync-catalog")}>同步目录</Button><Button variant="ghost" disabled={Boolean(gbBusyId)} icon={<Trash2 size={14}/>} title="删除国标平台" onClick={()=>void deleteGbPlatform(platform)}/></footer>
          </article>)}
        </div>}
      </section>}
      {channelDeviceId ? <Modal title={`${channelDevice?.name ?? "设备"} · 视频通道`} description={`设备编码 ${channelDevice?.device_code ?? "—"}；播放请求按通道编码发起`} onClose={()=>setChannelDeviceId("")} footer={<Button onClick={()=>setChannelDeviceId("")}>关闭</Button>}>
        {deviceChannelsApi.loading ? <InlineState loading/> : deviceChannelsApi.error ? <InlineState error={deviceChannelsApi.error} problem={deviceChannelsApi.problem} onRetry={()=>void deviceChannelsApi.reload()}/> : !deviceChannelsApi.data.items.length ? <div className="production-empty compact"><Video size={28}/><h2>该设备暂无视频通道</h2><p>可手工接入通道，或从GB28181平台同步目录。</p></div> : <div className="device-channel-list">
          {deviceChannelsApi.data.items.map(channel=><article key={channel.id}><div><span><Video size={17}/></span><p><strong>{channel.name}</strong><small>{channel.channel_code}</small></p></div><dl><div><dt>协议</dt><dd>{channel.protocol}</dd></div><div><dt>状态</dt><dd>{channel.status}</dd></div><div><dt>位置</dt><dd>{channel.location || "—"}</dd></div></dl><Button variant="primary" icon={<Play size={15}/>} disabled={Boolean(channelPlaybackId)} onClick={()=>void requestChannelPlayback(channel)}>{channelPlaybackId===channel.id?"请求中…":"请求播放"}</Button></article>)}
        </div>}
      </Modal> : null}
      {acceptancePlatformId ? <Modal title={`${acceptancePlatform?.name ?? "GB28181平台"} · 联调验收`} description="技术链路与上级平台人工确认分开留痕" onClose={closeGbAcceptance} footer={<Button disabled={acceptanceBusy || confirmationBusy} onClick={closeGbAcceptance}>关闭</Button>}>
        <div className="gb-acceptance-console" data-testid="gb-acceptance-console">
          <section className="gb-acceptance-controls">
            <label>验收通道<select value={acceptanceCameraId} onChange={event=>setAcceptanceCameraId(event.target.value)}><option value="">目录同步后自动选择</option>{acceptanceCameras.map(camera=><option value={camera.id} key={camera.id}>{camera.channel_code} · {camera.name}</option>)}</select></label>
            <label>首帧超时<input type="number" min="3" max="30" value={acceptanceTimeout} onChange={event=>setAcceptanceTimeout(Math.min(30,Math.max(3,Number(event.target.value) || 3)))}/><span>秒</span></label>
            <Button variant="primary" icon={acceptanceBusy?<LoaderCircle className="spin" size={15}/>:<ClipboardCheck size={15}/>} disabled={acceptanceBusy || confirmationBusy} onClick={()=>void runGbAcceptance()}>{acceptanceBusy?"正在执行七步验收":"开始整链验收"}</Button>
          </section>

          <section className="gb-acceptance-history">
            <header><div><strong>验收记录</strong><small>{acceptanceApi.data.total ? `共 ${acceptanceApi.data.total} 次` : "尚无记录"}</small></div>{acceptanceApi.data.items.length ? <select aria-label="选择验收记录" value={selectedAcceptance?.id ?? ""} onChange={event=>setSelectedAcceptanceId(event.target.value)}>{acceptanceApi.data.items.map(run=><option key={run.id} value={run.id}>{new Date(run.created_at).toLocaleString("zh-CN")} · {run.status}</option>)}</select> : null}</header>
            {acceptanceApi.loading ? <InlineState loading/> : acceptanceApi.error ? <InlineState error={acceptanceApi.error} problem={acceptanceApi.problem} onRetry={()=>void acceptanceApi.reload()}/> : !selectedAcceptance ? <div className="gb-acceptance-empty"><ClipboardCheck size={28}/><strong>等待首次整链验收</strong></div> : <>
              <div className={`gb-acceptance-verdict ${selectedAcceptance.production_accepted?"accepted":selectedAcceptance.technical_passed?"waiting":"failed"}`}>
                {selectedAcceptance.production_accepted?<BadgeCheck size={22}/>:selectedAcceptance.technical_passed?<Clock3 size={22}/>:<CircleX size={22}/>}<p><strong>{selectedAcceptance.status}</strong><small>{selectedAcceptance.id} · 执行人 {selectedAcceptance.created_by || "—"}</small></p><Status tone={selectedAcceptance.production_accepted?"green":selectedAcceptance.technical_passed?"amber":"red"}>{selectedAcceptance.production_accepted?"生产可用":selectedAcceptance.technical_passed?"待外部确认":"禁止生产"}</Status>
              </div>
              <div className="gb-acceptance-steps">{selectedAcceptance.steps.map((step,index)=><article className={step.status} key={step.key}><span>{step.status==="passed"?<CheckCircle2 size={16}/>:step.status==="failed"?<CircleX size={16}/>:<Clock3 size={16}/>}</span><p><b>{index+1}. {step.label}</b><small>{step.detail}</small></p><time>{step.duration_ms} ms</time></article>)}</div>
              <dl className="gb-acceptance-evidence">
                <div><dt>设备编码</dt><dd>{selectedAcceptance.evidence.camera?.device_code || "—"}</dd></div>
                <div><dt>通道编码</dt><dd>{selectedAcceptance.evidence.camera?.channel_code || "—"}</dd></div>
                <div><dt>点播会话</dt><dd>{selectedAcceptance.evidence.play_session?.id || "—"}</dd></div>
                <div><dt>网关流ID</dt><dd>{selectedAcceptance.evidence.play_session?.gateway_stream_id || "—"}</dd></div>
                <div><dt>首帧时间</dt><dd>{selectedAcceptance.evidence.play_session?.decode_first_frame_at ? new Date(selectedAcceptance.evidence.play_session.decode_first_frame_at).toLocaleString("zh-CN") : "—"}</dd></div>
                <div><dt>端口释放</dt><dd>{selectedAcceptance.evidence.play_session?.port_released ? "已释放" : "未确认"}</dd></div>
              </dl>
              {selectedAcceptance.error ? <p className="gb-acceptance-error">{selectedAcceptance.error}</p> : null}
              {selectedAcceptance.production_accepted ? <section className="gb-external-confirmed"><BadgeCheck size={20}/><p><strong>{selectedAcceptance.external_operator} · {selectedAcceptance.external_ticket}</strong><small>{selectedAcceptance.confirmed_at?new Date(selectedAcceptance.confirmed_at).toLocaleString("zh-CN"):"—"} · 平台确认人 {selectedAcceptance.confirmed_by || "—"}</small>{selectedAcceptance.external_note?<span>{selectedAcceptance.external_note}</span>:null}</p></section> : selectedAcceptance.technical_passed ? <section className="gb-external-confirmation">
                <header><div><strong>上级平台人工确认</strong><small>技术验收通过不等于上级平台已接收</small></div><Status tone="amber">待确认</Status></header>
                <div className="modal-form two"><label>上级平台确认人<input value={confirmationDraft.external_operator} onChange={event=>setConfirmationDraft({...confirmationDraft,external_operator:event.target.value})} placeholder="真实确认人姓名"/></label><label>工单 / 验收单号<input value={confirmationDraft.external_ticket} onChange={event=>setConfirmationDraft({...confirmationDraft,external_ticket:event.target.value})} placeholder="例如 UAT-GB-20260731"/></label><label className="gb-checkbox"><input type="checkbox" checked={confirmationDraft.catalog_visible} onChange={event=>setConfirmationDraft({...confirmationDraft,catalog_visible:event.target.checked})}/>上级平台目录已可见</label><label className="gb-checkbox"><input type="checkbox" checked={confirmationDraft.playback_verified} onChange={event=>setConfirmationDraft({...confirmationDraft,playback_verified:event.target.checked})}/>上级平台点播已成功</label><label className="span-two">确认备注<textarea value={confirmationDraft.note} onChange={event=>setConfirmationDraft({...confirmationDraft,note:event.target.value})} placeholder="记录上级平台、设备通道和验证时间"/></label></div>
                <footer><Button variant="primary" icon={confirmationBusy?<LoaderCircle className="spin" size={15}/>:<BadgeCheck size={15}/>} disabled={confirmationBusy || !confirmationDraft.external_operator.trim() || !confirmationDraft.external_ticket.trim() || !confirmationDraft.catalog_visible || !confirmationDraft.playback_verified} onClick={()=>void confirmGbAcceptance()}>{confirmationBusy?"正在提交":"确认生产验收通过"}</Button></footer>
              </section> : null}
            </>}
          </section>
        </div>
      </Modal> : null}
      {showCreate ? (
        <Modal
          title={cameraEditingId ? "编辑视频通道" : "接入视频通道"}
          description="用于RTSP、HTTP或ONVIF独立视频源；GB28181通道由国标平台目录同步产生"
          onClose={() => {setShowCreate(false);setCameraEditingId("")}}
          footer={
            <>
              <Button onClick={() => {setShowCreate(false);setCameraEditingId("")}}>取消</Button>
              <Button variant="primary" onClick={() => void createCamera()}>
                {saving ? "保存中…" : cameraEditingId ? "保存修改" : "确认接入"}
              </Button>
            </>
          }
        >
          <div className="modal-form two">
            <label className="span-two">所属设备<select value={draft.device_id} onChange={(event)=>{const device=devicesApi.data.items.find(item=>item.id===event.target.value);setDraft({...draft,device_id:event.target.value,device_code:device?.device_code??draft.device_code})}}><option value="">新建设备并接入单通道</option>{devicesApi.data.items.map(device=><option key={device.id} value={device.id}>{device.device_code} · {device.name}</option>)}</select></label>
            <label>设备编码<input value={draft.device_code} readOnly={Boolean(draft.device_id)} onChange={(event)=>setDraft({...draft,device_code:event.target.value})} placeholder="例如：34020000001320000001"/></label>
            <label>通道编码<input value={draft.channel_code} onChange={(event)=>setDraft({...draft,channel_code:event.target.value})} placeholder="例如：34020000001310000001"/></label>
            <label>
              点位名称
              <input
                value={draft.name}
                onChange={(event) =>
                  setDraft({ ...draft, name: event.target.value })
                }
                placeholder="例如：滨江大道西向"
              />
            </label>
            <label>
              所属分组
              <input
                value={draft.group_name}
                onChange={(event) =>
                  setDraft({ ...draft, group_name: event.target.value })
                }
              />
            </label>
            <label>
              接入协议
              <select
                value={draft.protocol}
                onChange={(event) =>
                  setDraft({ ...draft, protocol: event.target.value })
                }
              >
                <option>RTSP</option>
                <option>HTTP</option>
                <option>ONVIF</option>
                <option>本地录像</option>
              </select>
            </label>
            <label className="span-two">
              实际播放地址
              <input
                value={draft.stream_uri}
                onChange={(event) =>
                  setDraft({ ...draft, stream_uri: event.target.value })
                }
                placeholder="rtsp://camera.example/live 或本地录像绝对路径"
              />
            </label>
            <label>
              算法标签
              <input
                value={draft.algorithms}
                onChange={(event) =>
                  setDraft({ ...draft, algorithms: event.target.value })
                }
                placeholder="烟火、占道经营"
              />
            </label>
            <label className="span-two">
              安装位置
              <input
                value={draft.location}
                onChange={(event) =>
                  setDraft({ ...draft, location: event.target.value })
                }
                placeholder="填写详细位置"
              />
            </label>
          </div>
        </Modal>
      ) : null}
      {showDeviceCreate ? <Modal title={deviceEditingId?"编辑视频设备":"添加视频设备"} description="设备编码是设备主身份，创建后可继续添加一个或多个视频通道" onClose={()=>{setShowDeviceCreate(false);setDeviceEditingId("")}} footer={<><Button onClick={()=>{setShowDeviceCreate(false);setDeviceEditingId("")}}>取消</Button><Button variant="primary" disabled={saving} onClick={()=>void createDevice()}>{saving?"保存中…":deviceEditingId?"保存修改":"保存设备"}</Button></>}><div className="modal-form two"><label>设备编码<input value={deviceDraft.device_code} onChange={e=>setDeviceDraft({...deviceDraft,device_code:e.target.value})} placeholder="例如：34020000001320000001"/></label><label>设备名称<input value={deviceDraft.name} onChange={e=>setDeviceDraft({...deviceDraft,name:e.target.value})}/></label><label>设备类型<select value={deviceDraft.device_type} onChange={e=>setDeviceDraft({...deviceDraft,device_type:e.target.value})}><option>IPC</option><option>NVR</option><option>编码器</option><option>录像文件设备</option></select></label><label>来源平台<select value={deviceDraft.gb_platform_id} onChange={e=>setDeviceDraft({...deviceDraft,gb_platform_id:e.target.value})}><option value="">独立接入</option>{gbApi.data.items.map(platform=><option key={platform.id} value={platform.id}>{platform.name}</option>)}</select></label><label>厂商<input value={deviceDraft.manufacturer} onChange={e=>setDeviceDraft({...deviceDraft,manufacturer:e.target.value})}/></label><label>型号<input value={deviceDraft.model} onChange={e=>setDeviceDraft({...deviceDraft,model:e.target.value})}/></label><label>设备IP<input value={deviceDraft.ip_address} onChange={e=>setDeviceDraft({...deviceDraft,ip_address:e.target.value})}/></label><label>端口<input type="number" min="0" max="65535" value={deviceDraft.port} onChange={e=>setDeviceDraft({...deviceDraft,port:Number(e.target.value)})}/></label><label>传输协议<select value={deviceDraft.transport} onChange={e=>setDeviceDraft({...deviceDraft,transport:e.target.value})}><option>TCP</option><option>UDP</option><option>TLS</option></select></label><label>设备状态<select value={deviceDraft.status} onChange={e=>setDeviceDraft({...deviceDraft,status:e.target.value})}><option>在线</option><option>未注册</option><option>离线</option></select></label></div></Modal> : null}
      {showGbCreate ? <Modal title={gbEditingId ? "编辑GB28181级联平台" : "添加GB28181级联平台"} description="面向WVP、ZLMediaKit和上级国标平台配置；凭据由平台自动加密保存" onClose={closeGbCreate} footer={<><Button onClick={closeGbCreate}>取消</Button>{gbStep > 1 ? <Button onClick={() => setGbStep(step => step - 1)}>上一步</Button> : null}{gbStep < 4 ? <Button variant="primary" onClick={() => setGbStep(step => step + 1)}>下一步</Button> : <Button variant="primary" disabled={saving} onClick={() => void createGbPlatform()}>{saving ? "保存中…" : gbEditingId ? "保存修改" : "保存平台配置"}</Button>}</>}>
        <div className="gb-wizard">
          <ol>{["平台身份","对端SIP","注册与媒体","网关适配"].map((label,index)=><li key={label} className={gbStep===index+1?"active":gbStep>index+1?"done":""}><b>{index+1}</b><span>{label}</span></li>)}</ol>
          {gbStep===1 ? <div className="modal-form two"><label>平台名称<input value={gbDraft.name} onChange={e=>setGbDraft({...gbDraft,name:e.target.value})} placeholder="例如：市级视频共享平台"/></label><label>级联方向<select value={gbDraft.direction} onChange={e=>setGbDraft({...gbDraft,direction:e.target.value})}><option value="upstream">对接上级平台</option><option value="downstream">接入下级平台</option></select></label><label>本地SIP编号<input value={gbDraft.local_sip_id} onChange={e=>setGbDraft({...gbDraft,local_sip_id:e.target.value})}/></label><label>本地域<input value={gbDraft.local_domain} onChange={e=>setGbDraft({...gbDraft,local_domain:e.target.value})}/></label><label>本地监听IP<input value={gbDraft.local_ip} onChange={e=>setGbDraft({...gbDraft,local_ip:e.target.value})} placeholder="由网关决定可留空"/></label><label>本地SIP端口<input type="number" value={gbDraft.local_port} onChange={e=>setGbDraft({...gbDraft,local_port:Number(e.target.value)})}/></label></div> : null}
          {gbStep===2 ? <div className="modal-form two"><label>对端SIP编号<input value={gbDraft.remote_sip_id} onChange={e=>setGbDraft({...gbDraft,remote_sip_id:e.target.value})} placeholder="20位国标编码"/></label><label>对端域<input value={gbDraft.remote_domain} onChange={e=>setGbDraft({...gbDraft,remote_domain:e.target.value})}/></label><label>对端主机<input value={gbDraft.remote_host} onChange={e=>setGbDraft({...gbDraft,remote_host:e.target.value})} placeholder="IP或域名"/></label><label>对端端口<input type="number" value={gbDraft.remote_port} onChange={e=>setGbDraft({...gbDraft,remote_port:Number(e.target.value)})}/></label><label>传输协议<select value={gbDraft.transport} onChange={e=>setGbDraft({...gbDraft,transport:e.target.value})}><option>UDP</option><option>TCP</option><option>TLS</option></select></label><label>SIP用户名<input value={gbDraft.username} onChange={e=>setGbDraft({...gbDraft,username:e.target.value})} placeholder="按上级平台提供，可留空"/></label><label className="span-two">SIP密码<input type="password" autoComplete="new-password" value={gbDraft.sip_password} onChange={e=>setGbDraft({...gbDraft,sip_password:e.target.value,clear_sip_password:false})} placeholder={gbStoredCredentials.sip ? "已安全保存；留空表示不修改" : "填写上级平台提供的注册密码，可留空"}/><small>{gbStoredCredentials.sip && !gbDraft.clear_sip_password ? "当前已有加密密码，页面不会回显明文。" : "保存后由平台自动加密，不需要先去系统管理创建密钥。"}</small></label>{gbEditingId && gbStoredCredentials.sip ? <label className="span-two gb-checkbox"><input type="checkbox" checked={gbDraft.clear_sip_password} onChange={e=>setGbDraft({...gbDraft,clear_sip_password:e.target.checked,sip_password:e.target.checked?"":gbDraft.sip_password})}/>清除已保存的SIP密码</label> : null}</div> : null}
          {gbStep===3 ? <div className="modal-form two"><label>注册有效期（秒）<input type="number" value={gbDraft.register_expires} onChange={e=>setGbDraft({...gbDraft,register_expires:Number(e.target.value)})}/></label><label>心跳间隔（秒）<input type="number" value={gbDraft.heartbeat_interval} onChange={e=>setGbDraft({...gbDraft,heartbeat_interval:Number(e.target.value)})}/></label><label>媒体网关<select value={gbDraft.media_gateway_type} onChange={e=>setGbDraft({...gbDraft,media_gateway_type:e.target.value})}><option>WVP-Pro + ZLMediaKit</option><option>WVP-GB28181</option><option>ZLMediaKit</option><option>自定义网关</option></select></label><label>媒体IP<input value={gbDraft.media_ip} onChange={e=>setGbDraft({...gbDraft,media_ip:e.target.value})}/></label><label>RTP起始端口<input type="number" value={gbDraft.rtp_port_min} onChange={e=>setGbDraft({...gbDraft,rtp_port_min:Number(e.target.value)})}/></label><label>RTP结束端口<input type="number" value={gbDraft.rtp_port_max} onChange={e=>setGbDraft({...gbDraft,rtp_port_max:Number(e.target.value)})}/></label><label className="span-two gb-checkbox"><input type="checkbox" checked={gbDraft.catalog_subscribe} onChange={e=>setGbDraft({...gbDraft,catalog_subscribe:e.target.checked})}/>启用目录订阅与增量更新</label></div> : null}
          {gbStep===4 ? <div className="modal-form two"><label className="span-two">网关API地址<input value={gbDraft.gateway_base_url} onChange={e=>setGbDraft({...gbDraft,gateway_base_url:e.target.value})} placeholder="例如：http://192.168.1.20:18080"/></label><label>网关接口鉴权<select value={gbDraft.gateway_auth_mode} onChange={e=>setGbDraft({...gbDraft,gateway_auth_mode:e.target.value,clear_gateway_credential:e.target.value==='none'})}><option value="none">无需鉴权（常见内网部署）</option><option value="bearer">Bearer令牌</option><option value="basic">HTTP Basic</option><option value="query">URL参数</option></select></label>{gbDraft.gateway_auth_mode==='basic'?<label>网关用户名<input value={gbDraft.gateway_auth_username} onChange={e=>setGbDraft({...gbDraft,gateway_auth_username:e.target.value})} placeholder="WVP接口用户名"/></label>:null}{gbDraft.gateway_auth_mode==='query'?<label>参数名<input value={gbDraft.gateway_auth_param} onChange={e=>setGbDraft({...gbDraft,gateway_auth_param:e.target.value})} placeholder="access_token"/></label>:null}{gbDraft.gateway_auth_mode!=='none'?<label className="span-two">{gbDraft.gateway_auth_mode==='basic'?'网关密码':gbDraft.gateway_auth_mode==='query'?'接口凭据':'Bearer令牌'}<input type="password" autoComplete="new-password" value={gbDraft.gateway_credential} onChange={e=>setGbDraft({...gbDraft,gateway_credential:e.target.value,clear_gateway_credential:false})} placeholder={gbStoredCredentials.gateway&&!gbDraft.clear_gateway_credential?"已安全保存；留空表示不修改":"直接填写网关提供的凭据"}/><small>{gbStoredCredentials.gateway&&!gbDraft.clear_gateway_credential?"当前已有加密凭据，页面不会回显明文。":"保存后由平台自动加密，不需要手工填写secret://引用。"}</small></label>:<p className="gb-auth-note span-two"><ShieldCheck size={16}/><span><strong>当前不需要令牌</strong><small>国内常见的内网WVP/ZLMediaKit部署可直接使用；只有网关明确开启接口鉴权时才切换。</small></span></p>}<label className="span-two">健康检查URL<input value={gbDraft.health_url} onChange={e=>setGbDraft({...gbDraft,health_url:e.target.value})} placeholder="http://wvp.service:18080/api/health"/></label><label>注册适配路径<input value={gbDraft.register_path} onChange={e=>setGbDraft({...gbDraft,register_path:e.target.value})} placeholder="/adapter/platform/register"/></label><label>注销适配路径<input value={gbDraft.unregister_path} onChange={e=>setGbDraft({...gbDraft,unregister_path:e.target.value})} placeholder="/adapter/platform/unregister"/></label><label className="span-two">心跳检查路径<input value={gbDraft.heartbeat_path} onChange={e=>setGbDraft({...gbDraft,heartbeat_path:e.target.value})} placeholder="/adapter/platform/heartbeat"/></label><label className="span-two">目录同步路径<input value={gbDraft.catalog_path} onChange={e=>setGbDraft({...gbDraft,catalog_path:e.target.value})} placeholder="/adapter/platform/catalog"/></label><label>实时点播路径<input value={gbDraft.play_path} onChange={e=>setGbDraft({...gbDraft,play_path:e.target.value})} placeholder="/adapter/play/start"/></label><label>停止点播路径<input value={gbDraft.stop_play_path} onChange={e=>setGbDraft({...gbDraft,stop_play_path:e.target.value})} placeholder="/adapter/play/stop"/></label><label>无活动回收（秒）<input type="number" min="15" max="3600" value={gbDraft.play_session_ttl_seconds} onChange={e=>setGbDraft({...gbDraft,play_session_ttl_seconds:Number(e.target.value)})}/></label><p className="gb-adapter-note span-two">不同WVP版本API路径不一致，因此路径必须按实际网关版本配置。目录同步会写入真实设备/通道；点击播放会请求实时点播路径并使用网关返回的播放地址。</p></div> : null}
        </div>
      </Modal> : null}
    </div>
  );
}
