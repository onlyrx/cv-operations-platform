import math
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


class StrictModel(BaseModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True, "protected_namespaces": ()}


class WorkspaceCreate(StrictModel):
    name: str = Field(min_length=2, max_length=100)
    code: str = Field(min_length=2, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    description: str = Field(default="", max_length=500)


class ProjectCreate(StrictModel):
    workspace_id: str
    name: str = Field(min_length=2, max_length=120)
    code: str = Field(min_length=2, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    description: str = Field(default="", max_length=500)
    environment: str = "测试"
    owner_id: str = ""


class ProjectUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    description: Optional[str] = Field(default=None, max_length=500)
    environment: Optional[str] = None
    status: Optional[str] = None
    owner_id: Optional[str] = None


class ProjectMemberUpsert(StrictModel):
    user_id: str
    role: str
    permissions: List[str] = []
    camera_scope: List[str] = []


class CameraCreate(StrictModel):
    device_id: str = ""
    gb_platform_id: str = ""
    device_code: str = Field(default="", max_length=64)
    channel_code: str = Field(default="", max_length=64)
    name: str = Field(min_length=2, max_length=100)
    group_name: str = Field(min_length=2, max_length=100)
    status: str = "在线"
    quality: str = "良好"
    stream: str = "1080P · H.265"
    fps: float = Field(default=25, ge=0, le=120)
    protocol: str = "GB28181"
    stream_uri: str = ""
    location: str = ""
    owner: str = ""
    sensitivity: str = "内部"
    algorithms: List[str] = []


class CameraUpdate(StrictModel):
    device_id: Optional[str] = None
    gb_platform_id: Optional[str] = None
    device_code: Optional[str] = Field(default=None, max_length=64)
    channel_code: Optional[str] = Field(default=None, max_length=64)
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    group_name: Optional[str] = None
    status: Optional[str] = None
    quality: Optional[str] = None
    stream: Optional[str] = None
    fps: Optional[float] = Field(default=None, ge=0, le=120)
    protocol: Optional[str] = None
    stream_uri: Optional[str] = None
    location: Optional[str] = None
    owner: Optional[str] = None
    sensitivity: Optional[str] = None
    algorithms: Optional[List[str]] = None


class VideoDeviceCreate(StrictModel):
    gb_platform_id: str = ""
    device_code: str = Field(min_length=4, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=2, max_length=120)
    device_type: str = "IPC"
    manufacturer: str = ""
    model: str = ""
    firmware: str = ""
    ip_address: str = ""
    port: int = Field(default=0, ge=0, le=65535)
    transport: str = "TCP"
    status: str = "未注册"
    config: Dict[str, Any] = {}


class VideoDeviceUpdate(StrictModel):
    gb_platform_id: Optional[str] = None
    device_code: Optional[str] = Field(default=None, min_length=4, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    device_type: Optional[str] = None
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    firmware: Optional[str] = None
    ip_address: Optional[str] = None
    port: Optional[int] = Field(default=None, ge=0, le=65535)
    transport: Optional[str] = None
    status: Optional[str] = None
    config: Optional[Dict[str, Any]] = None


class GbPlatformCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    direction: str = "downstream"
    local_sip_id: str = Field(min_length=10, max_length=32)
    local_domain: str = Field(min_length=4, max_length=32)
    local_ip: str = ""
    local_port: int = Field(default=5060, ge=1, le=65535)
    remote_sip_id: str = Field(min_length=10, max_length=32)
    remote_domain: str = Field(min_length=4, max_length=32)
    remote_host: str = Field(min_length=1, max_length=255)
    remote_port: int = Field(default=5060, ge=1, le=65535)
    transport: str = "UDP"
    username: str = ""
    secret_ref: str = ""
    sip_password: str = Field(default="", max_length=512)
    register_expires: int = Field(default=3600, ge=60, le=86400)
    heartbeat_interval: int = Field(default=60, ge=5, le=3600)
    catalog_subscribe: bool = True
    media_gateway_type: str = "WVP-GB28181"
    gateway_base_url: str = ""
    gateway_secret_ref: str = ""
    gateway_auth_mode: str = "auto"
    gateway_auth_username: str = Field(default="", max_length=200)
    gateway_auth_param: str = Field(default="access_token", min_length=1, max_length=100)
    gateway_credential: str = Field(default="", max_length=2048)
    media_ip: str = ""
    rtp_port_min: int = Field(default=30000, ge=1024, le=65535)
    rtp_port_max: int = Field(default=30500, ge=1024, le=65535)
    config: Dict[str, Any] = {}


class GbPlatformUpdate(StrictModel):
    name: Optional[str] = None
    direction: Optional[str] = None
    local_sip_id: Optional[str] = None
    local_domain: Optional[str] = None
    local_ip: Optional[str] = None
    local_port: Optional[int] = Field(default=None, ge=1, le=65535)
    remote_sip_id: Optional[str] = None
    remote_domain: Optional[str] = None
    remote_host: Optional[str] = None
    remote_port: Optional[int] = Field(default=None, ge=1, le=65535)
    transport: Optional[str] = None
    username: Optional[str] = None
    secret_ref: Optional[str] = None
    sip_password: Optional[str] = Field(default=None, max_length=512)
    clear_sip_password: bool = False
    register_expires: Optional[int] = Field(default=None, ge=60, le=86400)
    heartbeat_interval: Optional[int] = Field(default=None, ge=5, le=3600)
    catalog_subscribe: Optional[bool] = None
    media_gateway_type: Optional[str] = None
    gateway_base_url: Optional[str] = None
    gateway_secret_ref: Optional[str] = None
    gateway_auth_mode: Optional[str] = None
    gateway_auth_username: Optional[str] = Field(default=None, max_length=200)
    gateway_auth_param: Optional[str] = Field(default=None, min_length=1, max_length=100)
    gateway_credential: Optional[str] = Field(default=None, max_length=2048)
    clear_gateway_credential: bool = False
    media_ip: Optional[str] = None
    rtp_port_min: Optional[int] = Field(default=None, ge=1024, le=65535)
    rtp_port_max: Optional[int] = Field(default=None, ge=1024, le=65535)
    config: Optional[Dict[str, Any]] = None


class GbAcceptanceRunRequest(StrictModel):
    camera_id: str = ""
    timeout_seconds: int = Field(default=10, ge=3, le=30)


class GbAcceptanceConfirmation(StrictModel):
    external_operator: str = Field(min_length=2, max_length=120)
    external_ticket: str = Field(min_length=2, max_length=200)
    catalog_visible: bool
    playback_verified: bool
    note: str = Field(default="", max_length=1000)


class AlgorithmState(StrictModel):
    running: bool


class CapturePolicyCreate(StrictModel):
    name: str = Field(min_length=2, max_length=100)
    trigger_type: str
    scope: str
    scope_count: int = Field(default=0, ge=0)
    fps: float = Field(default=1, ge=0.1, le=60)
    confidence_min: float = Field(default=0.35, ge=0, le=1)
    confidence_max: float = Field(default=0.65, ge=0, le=1)
    representative_rule: str = "置信度最高的1帧"
    quality_filter: bool = True
    dedup: bool = True
    privacy_mask: bool = False
    output_target: str = "难例候选池"
    config: Dict[str, Any] = {}

    @field_validator("confidence_max")
    @classmethod
    def confidence_range(cls, value: float, info: Any) -> float:
        minimum = info.data.get("confidence_min", 0)
        if value < minimum:
            raise ValueError("confidence_max 不能小于 confidence_min")
        return value


class CapturePolicyUpdate(StrictModel):
    name: Optional[str] = None
    trigger_type: Optional[str] = None
    scope: Optional[str] = None
    scope_count: Optional[int] = Field(default=None, ge=0)
    fps: Optional[float] = Field(default=None, ge=0.1, le=60)
    confidence_min: Optional[float] = Field(default=None, ge=0, le=1)
    confidence_max: Optional[float] = Field(default=None, ge=0, le=1)
    representative_rule: Optional[str] = None
    quality_filter: Optional[bool] = None
    dedup: Optional[bool] = None
    privacy_mask: Optional[bool] = None
    output_target: Optional[str] = None
    config: Optional[Dict[str, Any]] = None


class CaptureRunRequest(StrictModel):
    source_id: str = ""
    seconds: int = Field(default=60, ge=5, le=3600)


class CapturePreviewRequest(StrictModel):
    source_id: str = Field(min_length=1)
    seconds: int = Field(default=10, ge=5, le=60)
    trigger_type: str
    fps: float = Field(default=1, ge=0.1, le=60)
    quality_filter: bool = True
    dedup: bool = True
    privacy_mask: bool = False
    config: Dict[str, Any] = {}


class CapturePolicyRollback(StrictModel):
    version: int = Field(ge=1)


class ModelConversionRequest(StrictModel):
    target_format: str = "ONNX"
    input_size: int = Field(default=640, ge=32, le=4096)
    opset: int = Field(default=17, ge=11, le=21)
    dynamic: bool = False

    @field_validator("target_format")
    @classmethod
    def supported_target(cls, value: str) -> str:
        normalized = value.upper()
        if normalized != "ONNX":
            raise ValueError("当前自动转换仅支持 ONNX；TensorRT 请基于 ONNX 在目标 GPU 环境构建")
        return normalized


class DatasetCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    task_type: str
    description: str = ""
    labels: Dict[str, int] = {}


class DatasetUpdate(StrictModel):
    name: Optional[str] = None
    status: Optional[str] = None
    description: Optional[str] = None
    labels: Optional[Dict[str, int]] = None


class DatasetVersionRequest(StrictModel):
    added_samples: int = Field(default=0, ge=0)
    source: str = "手工更新"

class DatasetArchiveImportConfirm(StrictModel):
    preview_token: str = Field(min_length=8, max_length=80)
    class_names: List[str] = []
    confirmed: bool = False



class DatasetAnnotationBox(StrictModel):
    class_id: int = Field(default=-1, ge=-1)
    label: str = Field(min_length=1, max_length=120)
    bbox: List[float]
    normalized: bool = False

    @field_validator("bbox")
    @classmethod
    def validate_bbox(cls, value: List[float]) -> List[float]:
        if len(value) != 4:
            raise ValueError("bbox 必须包含 x、y、width、height 四个值")
        if any(not math.isfinite(number) for number in value):
            raise ValueError("bbox 坐标必须是有限数字")
        if value[2] <= 0 or value[3] <= 0:
            raise ValueError("标注框宽高必须大于 0")
        return value


class DatasetSampleAnnotationUpdate(StrictModel):
    boxes: Optional[List[DatasetAnnotationBox]] = None
    image_width: int = Field(gt=0)
    image_height: int = Field(gt=0)
    prompt: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    response: Optional[Any] = None
    source_version: Optional[int] = Field(default=None, ge=1)


class DatasetSampleReviewRequest(StrictModel):
    sample_ids: List[str] = Field(min_length=1, max_length=200)
    decision: str = Field(pattern=r"^(approved|rejected)$")
    note: str = Field(default="", max_length=500)
    source_version: Optional[int] = Field(default=None, ge=1)


class DatasetCountReconcileRequest(StrictModel):
    source_version: int = Field(ge=1)
    expected_declared_samples: int = Field(ge=0)
    expected_analyzed_samples: int = Field(ge=1)
    note: str = Field(min_length=2, max_length=500)


class AnnotationTaskCreate(StrictModel):
    dataset_id: str
    integration_id: str
    name: str = Field(min_length=2, max_length=160)
    instructions: str = Field(default="", max_length=4000)
    labels: List[str] = []
    sample_limit: int = Field(default=100, ge=1, le=200)


class AnnotationTaskUpdate(StrictModel):
    name: str = Field(min_length=2, max_length=160)
    instructions: str = Field(default="", max_length=4000)


class AnnotationTaskSync(StrictModel):
    import_annotations: bool = True


class ModelCreate(StrictModel):
    family_id: str = ""
    name: str = Field(min_length=2, max_length=120)
    type: str
    version: str
    format: str
    score: float = Field(default=0, ge=0, le=100)
    latency_ms: float = Field(default=0, ge=0)
    status: str = "已注册"
    artifact_uri: str = ""
    owner: str = "城市治理事业部"
    metadata: Dict[str, Any] = {}
    model_card: Dict[str, Any] = {}
    input_schema: Dict[str, Any] = {}
    output_schema: Dict[str, Any] = {}
    runtime: Dict[str, Any] = {}
    lineage: Dict[str, Any] = {}


class ModelUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    type: Optional[str] = None
    version: Optional[str] = None
    format: Optional[str] = None
    owner: Optional[str] = None
    status: Optional[str] = None
    score: Optional[float] = Field(default=None, ge=0, le=100)
    latency_ms: Optional[float] = Field(default=None, ge=0)
    artifact_uri: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    model_card: Optional[Dict[str, Any]] = None
    input_schema: Optional[Dict[str, Any]] = None
    output_schema: Optional[Dict[str, Any]] = None
    runtime: Optional[Dict[str, Any]] = None
    lineage: Optional[Dict[str, Any]] = None


class ModelFamilyCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    type: str
    owner: str = "城市治理事业部"
    description: str = ""
    tags: List[str] = []


class ModelVersionCreate(StrictModel):
    version: str
    format: str
    artifact_uri: str = ""
    metadata: Dict[str, Any] = {}
    model_card: Dict[str, Any] = {}
    input_schema: Dict[str, Any] = {}
    output_schema: Dict[str, Any] = {}
    runtime: Dict[str, Any] = {}
    lineage: Dict[str, Any] = {}


class ModelAction(StrictModel):
    action: str
    note: str = ""
    evaluation_id: str = ""


class ApprovalDecision(StrictModel):
    decision: str
    note: str = ""


class TrainingJobCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    model: str = ""
    dataset: str = ""
    model_id: str = ""
    dataset_id: str = ""
    integration_id: str = ""
    environment_id: str = ""
    gpu: str = Field(min_length=2, max_length=80)
    config: Dict[str, Any] = {}


class JobAction(StrictModel):
    action: str


class WorkflowSave(StrictModel):
    name: Optional[str] = None
    definition: Dict[str, Any]


class WorkflowCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    definition: Dict[str, Any] = {"nodes": [], "edges": []}


class WorkflowRollback(StrictModel):
    version: int = Field(ge=1)


class WorkflowRunRequest(StrictModel):
    mode: str = "dry_run"
    input: Dict[str, Any] = {}


class WorkflowTestCasePayload(StrictModel):
    name: str = Field(min_length=2, max_length=80)
    mode: str = "replay"
    input: Dict[str, Any] = {}
    expected: Dict[str, Any] = {}


class AlarmTaskCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    camera_id: str
    workflow_id: str
    workflow_version: Optional[int] = Field(default=None, ge=1)
    severity: str = "中"
    status: str = "已停用"
    schedule_mode: str = "continuous"
    min_interval_seconds: int = Field(default=60, ge=5, le=86400)
    config: Dict[str, Any] = {}


class AlarmTaskUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    camera_id: Optional[str] = None
    workflow_id: Optional[str] = None
    workflow_version: Optional[int] = Field(default=None, ge=1)
    severity: Optional[str] = None
    status: Optional[str] = None
    schedule_mode: Optional[str] = None
    min_interval_seconds: Optional[int] = Field(default=None, ge=5, le=86400)
    config: Optional[Dict[str, Any]] = None


class AlarmTaskCapacityRequest(StrictModel):
    workflow_id: str
    workflow_version: Optional[int] = Field(default=None, ge=1)
    schedule_mode: str = "continuous"
    min_interval_seconds: int = Field(default=60, ge=5, le=86400)
    config: Dict[str, Any] = {}


class AlarmTaskAction(StrictModel):
    action: str
    duration_minutes: Optional[int] = Field(default=None, ge=1, le=10080)
    reason: str = Field(default="", max_length=240)


class AlarmTaskAcceptanceRequest(StrictModel):
    mode: str = "functional"
    expected_alarm: bool = True
    idempotency_key: str = Field(default="", max_length=120)


class DeploymentCreate(StrictModel):
    name: str
    version: str = ""
    target: str = "Kubernetes 集群"
    scale: str = ""
    latency: str = "—"
    status: str = "待部署"
    kind: str = "模型服务"
    model_id: str = ""
    workflow_id: str = ""
    integration_id: str = ""
    runtime: str = "auto"
    replicas: int = Field(default=1, ge=1, le=128)
    config: Dict[str, Any] = {}


class DeploymentUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    version: Optional[str] = Field(default=None, min_length=1, max_length=100)
    target: Optional[str] = Field(default=None, min_length=1, max_length=200)
    runtime: Optional[str] = Field(default=None, min_length=1, max_length=40)
    config: Optional[Dict[str, Any]] = None


class DeploymentAction(StrictModel):
    action: str
    version: Optional[str] = None
    image: Optional[str] = None
    replicas: Optional[int] = Field(default=None, ge=0, le=128)
    canary_percent: Optional[int] = Field(default=None, ge=1, le=90)


class EventTransition(StrictModel):
    action: str
    note: str = ""
    assignee_user_id: str = ""
    assignee: str = ""
    assignee_team: str = ""
    feedback_dataset_id: str = ""


class EventBatchTransition(StrictModel):
    event_ids: List[str] = Field(min_length=1, max_length=200)
    action: str = "confirm_and_dispatch"
    note: str = "批量研判"
    assignee_user_id: str = ""
    assignee: str = ""
    assignee_team: str = ""


class OnCallShiftCreate(StrictModel):
    team_name: str = Field(min_length=1, max_length=100)
    user_id: str = Field(min_length=1, max_length=100)
    backup_user_id: str = Field(default="", max_length=100)
    starts_at: str = Field(min_length=10, max_length=64)
    ends_at: str = Field(min_length=10, max_length=64)
    note: str = Field(default="", max_length=500)


class OnCallShiftUpdate(StrictModel):
    team_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    user_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    backup_user_id: Optional[str] = Field(default=None, max_length=100)
    starts_at: Optional[str] = Field(default=None, min_length=10, max_length=64)
    ends_at: Optional[str] = Field(default=None, min_length=10, max_length=64)
    status: Optional[str] = None
    note: Optional[str] = Field(default=None, max_length=500)


class EventMigrationPreviewRequest(StrictModel):
    window_seconds: int = Field(default=300, ge=30, le=86400)


class EventMigrationExecuteRequest(StrictModel):
    plan_hash: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")


class EvaluationCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    model_id: str = ""
    baseline_model_id: str = ""
    dataset_id: str = ""
    camera_id: str = ""
    model_version: str = ""
    type: str = "综合评测"
    data_size: str = ""
    max_samples: int = Field(default=100, ge=1, le=500)
    max_video_frames: int = Field(default=30, ge=1, le=300)
    prompt: str = Field(default="", max_length=4000)
    gate_profile: str = Field(default="production", pattern=r"^(production|exploratory)$")
    gates: Dict[str, Any] = {}
    task_mode: bool = False


class EvaluationSampleFeedbackRequest(StrictModel):
    sample_ids: List[str] = Field(min_length=1, max_length=200)
    dataset_id: str = Field(min_length=1, max_length=100)
    note: str = Field(default="测评失败样本回流", max_length=500)


class ResourceCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)
    type: str = Field(min_length=2, max_length=60)
    region: str = Field(min_length=1, max_length=120)
    gpu: str = Field(default="未配置", max_length=120)
    memory: str = Field(default="未采集", max_length=120)


class ResourceUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    type: Optional[str] = Field(default=None, min_length=2, max_length=60)
    region: Optional[str] = Field(default=None, min_length=1, max_length=120)
    gpu: Optional[str] = Field(default=None, max_length=120)
    memory: Optional[str] = Field(default=None, max_length=120)
    utilization: Optional[float] = Field(default=None, ge=0, le=100)
    workload: Optional[str] = None
    status: Optional[str] = None


class UserCreate(StrictModel):
    name: str
    email: str
    org: str
    role: str
    mfa: bool = False
    password: Optional[str] = Field(default=None, min_length=10, max_length=128)


class UserUpdate(StrictModel):
    name: Optional[str] = None
    org: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None
    mfa: Optional[bool] = None


class SettingUpdate(StrictModel):
    value: Dict[str, Any]


class ExportRequestCreate(StrictModel):
    resource_key: str = Field(min_length=2, max_length=40, pattern=r"^[a-z][a-z0-9_-]+$")
    filename: str = Field(min_length=5, max_length=180)
    reason: str = Field(min_length=3, max_length=500)
    content: str = Field(min_length=1, max_length=2_000_000)


class ExportReviewDecision(StrictModel):
    decision: str = Field(pattern=r"^(approve|reject)$")
    note: str = Field(default="", max_length=1000)


class ExportDownloadRequest(StrictModel):
    token: str = Field(min_length=32, max_length=256)


class AssetRecoveryPolicyUpdate(StrictModel):
    target_root: str = Field(min_length=3, max_length=500)
    rpo_target_hours: int = Field(default=24, ge=1, le=720)
    rto_target_seconds: int = Field(default=1800, ge=30, le=86400)
    drill_valid_days: int = Field(default=30, ge=1, le=365)
    categories: List[str] = Field(default_factory=list)


class IntegrationCreate(StrictModel):
    name: str
    kind: str
    provider: str
    endpoint: str
    secret_ref: str = ""
    config: Dict[str, Any] = {}


class IntegrationUpdate(StrictModel):
    name: Optional[str] = None
    endpoint: Optional[str] = None
    secret_ref: Optional[str] = None
    config: Optional[Dict[str, Any]] = None


class NotificationChannelCreate(StrictModel):
    name: str = Field(min_length=2, max_length=100)
    provider: str = Field(pattern=r"^(wecom|dingtalk|feishu|webhook)$")
    webhook_url: str = Field(min_length=8, max_length=4096)
    min_severity: str = Field(default="信息", pattern=r"^(信息|低|中|高)$")
    notification_types: List[str] = Field(default_factory=list, max_length=30)
    max_attempts: int = Field(default=3, ge=1, le=5)
    timeout_seconds: float = Field(default=5, ge=1, le=15)
    enabled: bool = True


class NotificationChannelUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    provider: Optional[str] = Field(default=None, pattern=r"^(wecom|dingtalk|feishu|webhook)$")
    webhook_url: Optional[str] = Field(default=None, min_length=8, max_length=4096)
    min_severity: Optional[str] = Field(default=None, pattern=r"^(信息|低|中|高)$")
    notification_types: Optional[List[str]] = Field(default=None, max_length=30)
    max_attempts: Optional[int] = Field(default=None, ge=1, le=5)
    timeout_seconds: Optional[float] = Field(default=None, ge=1, le=15)
    enabled: Optional[bool] = None


class WorkOrderConnectorCreate(StrictModel):
    name: str = Field(min_length=2, max_length=100)
    provider: str = Field(default="generic_rest", pattern=r"^generic_rest$")
    endpoint: str = Field(min_length=8, max_length=2048)
    auth_mode: str = Field(default="none", pattern=r"^(none|bearer|basic|header)$")
    credential: str = Field(default="", max_length=4096)
    username: str = Field(default="", max_length=200)
    header_name: str = Field(default="X-API-Key", pattern=r"^[A-Za-z0-9-]{1,100}$")
    create_method: str = Field(default="POST", pattern=r"^(POST|PUT)$")
    update_method: str = Field(default="PATCH", pattern=r"^(POST|PUT|PATCH)$")
    update_url_template: str = Field(default="", max_length=2048)
    ticket_id_field: str = Field(default="ticket_id", pattern=r"^[A-Za-z0-9_.-]{1,120}$")
    ticket_url_field: str = Field(default="ticket_url", pattern=r"^[A-Za-z0-9_.-]{1,120}$")
    max_attempts: int = Field(default=3, ge=1, le=5)
    timeout_seconds: float = Field(default=5, ge=1, le=20)
    enabled: bool = True


class WorkOrderConnectorUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    endpoint: Optional[str] = Field(default=None, min_length=8, max_length=2048)
    auth_mode: Optional[str] = Field(default=None, pattern=r"^(none|bearer|basic|header)$")
    credential: Optional[str] = Field(default=None, max_length=4096)
    clear_credential: bool = False
    username: Optional[str] = Field(default=None, max_length=200)
    header_name: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,100}$")
    create_method: Optional[str] = Field(default=None, pattern=r"^(POST|PUT)$")
    update_method: Optional[str] = Field(default=None, pattern=r"^(POST|PUT|PATCH)$")
    update_url_template: Optional[str] = Field(default=None, max_length=2048)
    ticket_id_field: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,120}$")
    ticket_url_field: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,120}$")
    max_attempts: Optional[int] = Field(default=None, ge=1, le=5)
    timeout_seconds: Optional[float] = Field(default=None, ge=1, le=20)
    enabled: Optional[bool] = None


class LoginRequest(StrictModel):
    email: str
    password: str = Field(min_length=1, max_length=256)


class PasswordChangeRequest(StrictModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=10, max_length=256)


class MfaVerifyRequest(StrictModel):
    challenge_id: str
    code: str = Field(min_length=6, max_length=6)


class MfaConfirmRequest(StrictModel):
    code: str = Field(min_length=6, max_length=6)


class MfaDisableRequest(StrictModel):
    password: str = Field(min_length=1, max_length=256)


class SecretCreate(StrictModel):
    namespace: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=65536)
    description: str = Field(default="", max_length=500)
    expires_at: Optional[str] = None


class SecretRotate(StrictModel):
    value: str = Field(min_length=1, max_length=65536)
    expires_at: Optional[str] = None


class OidcStartRequest(StrictModel):
    redirect_uri: str


class OidcCallbackRequest(StrictModel):
    code: str
    state: str
    redirect_uri: str


class StorageCleanupPreviewRequest(StrictModel):
    retention_days: int = Field(default=30, ge=1, le=3650)
    orphan_grace_hours: int = Field(default=24, ge=1, le=720)
    categories: List[str] = Field(default_factory=list, max_length=8)


class StorageCleanupExecuteRequest(StrictModel):
    plan_hash: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")


class StorageDedupPreviewRequest(StrictModel):
    minimum_size_bytes: int = Field(default=1024, ge=1, le=104857600)
