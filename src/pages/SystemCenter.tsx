import { useEffect, useRef, useState } from "react";
import {
  BellRing,
  CheckCircle2,
  ClipboardList,
  Database,
  DatabaseBackup,
  Eye,
  ExternalLink,
  FileBarChart,
  FileDown,
  FolderKanban,
  HardDrive,
  KeyRound,
  LockKeyhole,
  Network,
  Pencil,
  Power,
  RefreshCw,
  RotateCcw,
  Search,
  Send,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  UserCog,
  UserPlus,
  Users,
} from "lucide-react";
import { apiRequest, useApi } from "../api/client";
import { createLatestRequestGate } from "../api/requestState";
import type {
  AssetRecoveryRun,
  AssetRecoverySummary,
  DisasterRecoveryRun,
  DisasterRecoverySummary,
  ExportRequestListResponse,
  ExportRequestRecord,
  ListResponse,
  NotificationChannelListResponse,
  NotificationChannelRecord,
  NotificationDeliveryRecord,
  NotificationDeliveryStatus,
  NotificationProvider,
  WorkOrderConnectorListResponse,
  WorkOrderConnectorRecord,
  WorkOrderSyncRecord,
  WorkOrderSyncStatus,
  ProjectMemberRecord,
  ProjectRecord,
  SecretRecord,
  UserRecord,
  WorkspaceRecord,
} from "../api/types";
import { Donut } from "../components/Charts";
import {
  Button,
  InlineState,
  Modal,
  Notice,
  PageHeader,
  PrimaryCreate,
  Status,
  Toolbar,
} from "../components/Primitives";
import { useConfirmDialog } from "../components/ConfirmDialogProvider";
import { useAuth } from "../auth/AuthContext";

interface AuditRecord {
  id: number;
  project_id: string;
  actor: string;
  action: string;
  entity_type: string;
  entity_id: string;
  details: Record<string, unknown>;
  before: unknown;
  after: unknown;
  request_id: string;
  client_ip: string;
  user_agent: string;
  request_method: string;
  request_path: string;
  result: "success" | "failure";
  error_code: string;
  previous_hash: string;
  entry_hash: string;
  chain_version: number;
  created_at: string;
}
interface AuditIntegrity {
  status: "verified" | "broken" | "empty";
  checked_entries: number;
  first_id: number | null;
  last_id: number | null;
  head_hash: string;
  broken_at: number | null;
  reason: string;
  verified_at: string;
}
interface IntegrationRecord {
  id: string;
  name: string;
  kind: string;
  provider: string;
  endpoint: string;
  status: string;
  secret_ref: string;
  config: Record<string, unknown>;
  last_tested_at?: string;
  latency_ms?: number;
  last_error?: string;
  probe?: { network_probe: boolean; connected: boolean; note: string };
}
interface PlatformSettings {
  platform?: { name?: string; timezone?: string; retention_days?: number };
  security?: {
    mfa_required?: boolean;
    export_approval?: boolean;
    external_model_policy?: string;
  };
  oidc?: {
    enabled?: boolean;
    issuer?: string;
    client_id?: string;
    client_secret_ref?: string;
    scopes?: string[];
  };
}
interface OidcProbe {
  connected: boolean;
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  userinfo_endpoint: string;
  latency_ms: number;
}
const emptyUsers: ListResponse<UserRecord> = { items: [], total: 0 };
const emptyAudit: ListResponse<AuditRecord> = { items: [], total: 0 };
const emptyExportRequests: ExportRequestListResponse = { items: [], total: 0, approval_required: true, can_review: false };
const emptyAuditIntegrity: AuditIntegrity = {
  status: "empty",
  checked_entries: 0,
  first_id: null,
  last_id: null,
  head_hash: "",
  broken_at: null,
  reason: "no_entries",
  verified_at: "",
};
const emptyIntegrations: ListResponse<IntegrationRecord> = {
  items: [],
  total: 0,
};
const emptyWorkspaces: ListResponse<WorkspaceRecord> = { items: [], total: 0 };
const emptyProjects: ListResponse<ProjectRecord> = { items: [], total: 0 };
const emptyMembers: ListResponse<ProjectMemberRecord> = { items: [], total: 0 };
const emptySecrets: ListResponse<SecretRecord> = { items: [], total: 0 };
const emptyNotificationChannels: NotificationChannelListResponse = {
  items: [],
  total: 0,
  summary: { window_hours: 24, enabled_channels: 0, delivered: 0, failed: 0, pending: 0, retrying: 0, delivery_rate: null },
};
const emptyNotificationDeliveries: ListResponse<NotificationDeliveryRecord> = { items: [], total: 0 };
const emptyWorkOrderConnectors: WorkOrderConnectorListResponse = {
  items: [],
  total: 0,
  summary: { enabled_connectors: 0, pending: 0, retrying: 0, delivered: 0, failed: 0 },
};
const emptyWorkOrderSyncs: ListResponse<WorkOrderSyncRecord> = { items: [], total: 0 };
const notificationProviderLabels: Record<NotificationProvider, string> = {
  wecom: "企业微信",
  dingtalk: "钉钉",
  feishu: "飞书",
  webhook: "通用 Webhook",
};
const notificationTypeOptions = ["事件派单", "事件升级", "事件复核", "事件闭环", "审批"];
const deliveryTone = (status: NotificationDeliveryStatus): "green"|"amber"|"red"|"gray" =>
  status === "delivered" ? "green" : status === "failed" ? "red" : status === "pending" || status === "sending" || status === "retrying" ? "amber" : "gray";
const workOrderTone = (status: WorkOrderSyncStatus): "green"|"amber"|"red"|"gray" =>
  status === "delivered" ? "green" : status === "failed" ? "red" : status === "pending" || status === "sending" || status === "retrying" ? "amber" : "gray";
const emptyNotificationDraft = {
  name: "",
  provider: "wecom" as NotificationProvider,
  webhook_url: "",
  min_severity: "中" as "信息"|"低"|"中"|"高",
  notification_types: ["事件派单", "事件升级"] as string[],
  max_attempts: 3,
  timeout_seconds: 5,
  enabled: true,
};
const emptyWorkOrderDraft = {
  name: "",
  endpoint: "",
  auth_mode: "none" as "none"|"bearer"|"basic"|"header",
  credential: "",
  username: "",
  header_name: "X-API-Key",
  create_method: "POST" as "POST"|"PUT",
  update_method: "PATCH" as "POST"|"PUT"|"PATCH",
  update_url_template: "",
  ticket_id_field: "ticket_id",
  ticket_url_field: "ticket_url",
  max_attempts: 3,
  timeout_seconds: 5,
  enabled: true,
};
const emptyDisasterRecovery: DisasterRecoverySummary = {
  status: "attention",
  database: { filename: "cvops.db", size_bytes: 0 },
  policy: { rpo_target_hours: 24, rto_target_seconds: 300, drill_valid_days: 30 },
  backup: { current: false, age_hours: null, latest: null },
  restore_drill: { current: false, age_hours: null, latest: null },
  coverage: { database: true, artifacts: false, message: "" },
  items: [],
  total: 0,
};
const assetRecoveryCategories = [
  "model_artifacts",
  "dataset_artifacts",
  "training_runs",
  "workflow_artifacts",
  "evaluation_artifacts",
  "inference_artifacts",
  "captures",
  "external_model_files",
  "video_sources",
] as const;
const assetCategoryLabel: Record<string, string> = {
  model_artifacts: "模型文件",
  dataset_artifacts: "数据集与标注",
  training_runs: "训练产物",
  workflow_artifacts: "工作流证据",
  evaluation_artifacts: "评测结果",
  inference_artifacts: "推理结果",
  captures: "截帧图片",
  external_model_files: "外部本地模型",
  video_sources: "本地录像通道",
};
const emptyAssetRecovery: AssetRecoverySummary = {
  status: "attention",
  policy: { target_root: "", rpo_target_hours: 24, rto_target_seconds: 1800, drill_valid_days: 30, categories: [...assetRecoveryCategories] },
  target: { configured: false, path: "", separate_volume: false, exists: false, free_bytes: 0, total_bytes: 0, error: "" },
  backup: { current: false, age_hours: null, latest: null },
  restore_drill: { current: false, age_hours: null, latest: null },
  coverage: { assets: false, categories: [], message: "" },
  items: [],
  total: 0,
};
const platformRoles = ["平台管理员", "算法工程师", "运营研判员", "数据管理员", "业务访客"];
const emptyUserDraft = {
  name: "",
  email: "",
  password: "",
  org: "平台运营中心",
  role: "业务访客",
  mfa: false,
};
const disasterKindLabel: Record<DisasterRecoveryRun["kind"], string> = {
  backup: "数据库备份",
  verification: "完整性校验",
  restore_drill: "隔离恢复演练",
};
const assetKindLabel: Record<AssetRecoveryRun["kind"], string> = {
  asset_backup: "资产快照",
  asset_verification: "全量复验",
  asset_restore_drill: "隔离恢复演练",
};
const formatBytes = (value: number) => value >= 1024 * 1024 * 1024
  ? `${(value / 1024 / 1024 / 1024).toFixed(1)} GB`
  : value >= 1024 * 1024
    ? `${(value / 1024 / 1024).toFixed(1)} MB`
    : `${Math.max(0, value / 1024).toFixed(1)} KB`;
const formatAge = (hours: number|null) => hours == null
  ? "尚无证据"
  : hours < 1 ? `${Math.max(1, Math.round(hours * 60))} 分钟前` : `${hours.toFixed(1)} 小时前`;
const auditReasonLabel: Record<string, string> = {
  no_entries: "暂无审计记录",
  previous_hash_mismatch: "前序哈希不连续",
  entry_hash_mismatch: "记录内容与哈希不一致",
  head_mismatch: "链头与最后记录不一致",
};
const shortHash = (value: string) => value ? `${value.slice(0, 10)}…${value.slice(-8)}` : "—";
const exportTone = (status: ExportRequestRecord["status"]): "green"|"amber"|"red"|"gray" => status === "已批准" || status === "已下载" ? "green" : status === "待审批" ? "amber" : status === "已驳回" || status === "完整性异常" ? "red" : "gray";
const systemSectionKeys: Record<string, string> = {
  users: "用户与角色",
  spaces: "管理空间",
  access: "访问策略",
  secrets: "密钥管理",
  audit: "审计日志",
  exports: "导出审批",
  recovery: "灾备演练",
  integrations: "接入配置",
  notifications: "通知渠道",
  workorders: "工单系统",
  settings: "系统参数",
};
const readSystemSection = () => {
  const query = window.location.hash.split("?")[1] || "";
  return systemSectionKeys[new URLSearchParams(query).get("section") || ""] || "用户与角色";
};
const systemSectionPath = (name: string) => Object.entries(systemSectionKeys).find(([, label]) => label === name)?.[0] || "users";

export default function SystemCenter() {
  const confirm = useConfirmDialog();
  const { session } = useAuth();
  const [auditQueryDraft, setAuditQueryDraft] = useState("");
  const [auditQuery, setAuditQuery] = useState("");
  const [auditResult, setAuditResult] = useState("");
  const usersApi = useApi<ListResponse<UserRecord>>("/api/users", emptyUsers);
  const auditApi = useApi<ListResponse<AuditRecord>>(
    `/api/audit-logs?limit=100&result=${encodeURIComponent(auditResult)}&query=${encodeURIComponent(auditQuery)}`,
    emptyAudit,
  );
  const auditIntegrityApi = useApi<AuditIntegrity>(
    "/api/audit-logs/integrity",
    emptyAuditIntegrity,
  );
  const exportRequestsApi = useApi<ExportRequestListResponse>("/api/export-requests?limit=100", emptyExportRequests);
  const settingsApi = useApi<PlatformSettings>("/api/settings", {});
  const integrationApi = useApi<ListResponse<IntegrationRecord>>(
    "/api/integrations",
    emptyIntegrations,
  );
  const workspaceApi = useApi<ListResponse<WorkspaceRecord>>(
    "/api/workspaces",
    emptyWorkspaces,
  );
  const projectsApi = useApi<ListResponse<ProjectRecord>>(
    "/api/projects",
    emptyProjects,
  );
  const secretsApi = useApi<ListResponse<SecretRecord>>(
    "/api/secrets",
    emptySecrets,
  );
  const notificationChannelsApi = useApi<NotificationChannelListResponse>(
    "/api/notification-channels",
    emptyNotificationChannels,
  );
  const [deliveryStatusFilter, setDeliveryStatusFilter] = useState("");
  const notificationDeliveriesApi = useApi<ListResponse<NotificationDeliveryRecord>>(
    `/api/notification-deliveries?limit=100&status=${encodeURIComponent(deliveryStatusFilter)}`,
    emptyNotificationDeliveries,
  );
  const workOrderConnectorsApi = useApi<WorkOrderConnectorListResponse>(
    "/api/work-order-connectors",
    emptyWorkOrderConnectors,
  );
  const [workOrderStatusFilter, setWorkOrderStatusFilter] = useState("");
  const workOrderSyncsApi = useApi<ListResponse<WorkOrderSyncRecord>>(
    `/api/work-order-syncs?limit=100&status=${encodeURIComponent(workOrderStatusFilter)}`,
    emptyWorkOrderSyncs,
  );
  const disasterRecoveryApi = useApi<DisasterRecoverySummary>(
    "/api/disaster-recovery",
    emptyDisasterRecovery,
  );
  const assetRecoveryApi = useApi<AssetRecoverySummary>(
    "/api/asset-recovery",
    emptyAssetRecovery,
  );
  const [active, setActive] = useState(readSystemSection);
  const [selectedId, setSelectedId] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [showIntegrationCreate, setShowIntegrationCreate] = useState(false);
  const [showMemberCreate, setShowMemberCreate] = useState(false);
  const [showSecretCreate, setShowSecretCreate] = useState(false);
  const [showSecretRotate, setShowSecretRotate] = useState(false);
  const [showNotificationEditor, setShowNotificationEditor] = useState(false);
  const [editingNotificationChannel, setEditingNotificationChannel] = useState<NotificationChannelRecord|null>(null);
  const [notificationDraft, setNotificationDraft] = useState({ ...emptyNotificationDraft });
  const [notificationBusy, setNotificationBusy] = useState("");
  const [notificationDeliveryDetail, setNotificationDeliveryDetail] = useState<NotificationDeliveryRecord|null>(null);
  const [showWorkOrderEditor, setShowWorkOrderEditor] = useState(false);
  const [editingWorkOrderConnector, setEditingWorkOrderConnector] = useState<WorkOrderConnectorRecord|null>(null);
  const [workOrderDraft, setWorkOrderDraft] = useState({ ...emptyWorkOrderDraft });
  const [workOrderBusy, setWorkOrderBusy] = useState("");
  const [workOrderSyncDetail, setWorkOrderSyncDetail] = useState<WorkOrderSyncRecord|null>(null);
  const [disasterBusy, setDisasterBusy] = useState("");
  const [disasterDetail, setDisasterDetail] = useState<DisasterRecoveryRun|null>(null);
  const [assetBusy, setAssetBusy] = useState("");
  const [assetDetail, setAssetDetail] = useState<AssetRecoveryRun|null>(null);
  const [auditDetail, setAuditDetail] = useState<AuditRecord|null>(null);
  const [auditDetailBusy, setAuditDetailBusy] = useState(0);
  const [auditVerifying, setAuditVerifying] = useState(false);
  const [exportStatus, setExportStatus] = useState("");
  const [exportDetail, setExportDetail] = useState<ExportRequestRecord|null>(null);
  const [exportDecision, setExportDecision] = useState<{ item: ExportRequestRecord; decision: "approve"|"reject" }|null>(null);
  const [exportReviewNote, setExportReviewNote] = useState("");
  const [exportBusy, setExportBusy] = useState("");
  const auditDetailRequests = useRef(createLatestRequestGate()).current;
  const [assetPolicyDraft, setAssetPolicyDraft] = useState({
    target_root: "F:\\CVOPS-Asset-Backups",
    rpo_target_hours: 24,
    rto_target_seconds: 1800,
    drill_valid_days: 30,
    categories: [...assetRecoveryCategories] as string[],
  });
  const [selectedProjectId, setSelectedProjectId] = useState("PRJ-CVOPS");
  const membersApi = useApi<ListResponse<ProjectMemberRecord>>(
    `/api/projects/${selectedProjectId}/members`,
    emptyMembers,
  );
  const [notice, setNotice] = useState("");
  const [noticeTone, setNoticeTone] = useState<"success" | "error">("success");
  const [query, setQuery] = useState("");
  const [draft, setDraft] = useState({ ...emptyUserDraft });
  const [showUserDetail, setShowUserDetail] = useState(false);
  const [showUserEdit, setShowUserEdit] = useState(false);
  const [userDetail, setUserDetail] = useState<UserRecord | null>(null);
  const [userEditDraft, setUserEditDraft] = useState({ name: "", org: "", role: "业务访客", status: "启用" });
  const [userBusy, setUserBusy] = useState(false);
  const [retention, setRetention] = useState(30);
  const [savingAccess, setSavingAccess] = useState(false);
  const [testingOidc, setTestingOidc] = useState(false);
  const [oidcProbe, setOidcProbe] = useState<OidcProbe | null>(null);
  const [securityDraft, setSecurityDraft] = useState({
    mfa_required: false,
    export_approval: true,
    external_model_policy: "审批后允许",
  });
  const [oidcDraft, setOidcDraft] = useState({
    enabled: false,
    issuer: "",
    client_id: "",
    client_secret_ref: "",
    scopes: "openid profile email",
  });
  const [integrationDraft, setIntegrationDraft] = useState({
    name: "",
    kind: "推理服务",
    provider: "Triton",
    endpoint: "http://triton.service:8000",
    secret_ref: "",
    health_url: "",
    timeout_seconds: 3,
    public_base_url: "",
    source_url_template: "",
    auth_scheme: "Token",
    namespace: "cvops",
    pipeline_version_id: "",
  });
  const [memberDraft, setMemberDraft] = useState({
    user_id: "USR-002",
    role: "算法工程师",
    permissions: [] as string[],
    camera_scope: "",
  });
  const [selectedSecretId, setSelectedSecretId] = useState("");
  const [secretDraft, setSecretDraft] = useState({
    namespace: "integration",
    name: "",
    value: "",
    description: "",
    expires_at: "",
  });
  useEffect(() => {
    if (!selectedId && usersApi.data.items.length)
      setSelectedId(usersApi.data.items[0].id);
  }, [selectedId, usersApi.data.items]);
  useEffect(() => {
    if (settingsApi.data.platform?.retention_days)
      setRetention(settingsApi.data.platform.retention_days);
  }, [settingsApi.data.platform?.retention_days]);
  useEffect(() => {
    const policy = assetRecoveryApi.data.policy;
    setAssetPolicyDraft({
      target_root: policy.target_root || "F:\\CVOPS-Asset-Backups",
      rpo_target_hours: policy.rpo_target_hours,
      rto_target_seconds: policy.rto_target_seconds,
      drill_valid_days: policy.drill_valid_days,
      categories: policy.categories.length ? [...policy.categories] : [...assetRecoveryCategories],
    });
  }, [
    assetRecoveryApi.data.policy.target_root,
    assetRecoveryApi.data.policy.rpo_target_hours,
    assetRecoveryApi.data.policy.rto_target_seconds,
    assetRecoveryApi.data.policy.drill_valid_days,
    assetRecoveryApi.data.policy.categories,
  ]);
  useEffect(() => {
    setSecurityDraft({
      mfa_required: settingsApi.data.security?.mfa_required ?? false,
      export_approval: settingsApi.data.security?.export_approval ?? true,
      external_model_policy:
        settingsApi.data.security?.external_model_policy ?? "审批后允许",
    });
  }, [
    settingsApi.data.security?.mfa_required,
    settingsApi.data.security?.export_approval,
    settingsApi.data.security?.external_model_policy,
  ]);
  useEffect(() => {
    setOidcDraft({
      enabled: settingsApi.data.oidc?.enabled ?? false,
      issuer: settingsApi.data.oidc?.issuer ?? "",
      client_id: settingsApi.data.oidc?.client_id ?? "",
      client_secret_ref: settingsApi.data.oidc?.client_secret_ref ?? "",
      scopes: (settingsApi.data.oidc?.scopes ?? [
        "openid",
        "profile",
        "email",
      ]).join(" "),
    });
    setOidcProbe(null);
  }, [
    settingsApi.data.oidc?.enabled,
    settingsApi.data.oidc?.issuer,
    settingsApi.data.oidc?.client_id,
    settingsApi.data.oidc?.client_secret_ref,
    settingsApi.data.oidc?.scopes,
  ]);
  useEffect(() => {
    if (
      projectsApi.data.items.length &&
      !projectsApi.data.items.some((item) => item.id === selectedProjectId)
    )
      setSelectedProjectId(projectsApi.data.items[0].id);
  }, [projectsApi.data.items, selectedProjectId]);
  const selected =
    usersApi.data.items.find((item) => item.id === selectedId) ??
    usersApi.data.items[0];
  const visibleUsers = query.trim()
    ? usersApi.data.items.filter((item) =>
        `${item.name} ${item.email} ${item.org}`
          .toLowerCase()
          .includes(query.toLowerCase()),
      )
    : usersApi.data.items;
  const flash = (message: string, tone: "success" | "error" = "success") => {
    setNotice(message);
    setNoticeTone(tone);
    window.setTimeout(() => setNotice(""), 2400);
  };
  const verifyAuditIntegrity = async () => {
    setAuditVerifying(true);
    try {
      const result = await auditIntegrityApi.reload({ silent: true });
      if (!result) return flash("审计链校验失败", "error");
      flash(
        result.status === "verified"
          ? `审计链完整，已复算 ${result.checked_entries} 条记录`
          : result.status === "empty"
            ? "当前没有审计记录"
            : `审计链在 #${result.broken_at ?? "未知"} 处异常`,
        result.status === "broken" ? "error" : "success",
      );
    } finally {
      setAuditVerifying(false);
    }
  };
  const openAuditDetail = async (record: AuditRecord) => {
    const requestId = auditDetailRequests.begin();
    setAuditDetailBusy(record.id);
    try {
      const detail = await apiRequest<AuditRecord>(`/api/audit-logs/${record.id}`);
      if (auditDetailRequests.isCurrent(requestId)) setAuditDetail(detail);
    } catch (reason) {
      if (auditDetailRequests.isCurrent(requestId)) flash(reason instanceof Error ? reason.message : "读取审计详情失败", "error");
    } finally {
      if (auditDetailRequests.isCurrent(requestId)) setAuditDetailBusy(0);
    }
  };
  const openExportDetail = async (record: ExportRequestRecord) => {
    setExportBusy(`${record.id}:detail`);
    try {
      setExportDetail(await apiRequest<ExportRequestRecord>(`/api/export-requests/${record.id}`));
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "读取导出申请失败", "error");
    } finally {
      setExportBusy("");
    }
  };
  const reviewExport = async () => {
    if (!exportDecision) return;
    if (exportDecision.decision === "reject" && !exportReviewNote.trim()) {
      return flash("驳回时必须填写原因", "error");
    }
    setExportBusy(`${exportDecision.item.id}:review`);
    try {
      await apiRequest(`/api/export-requests/${exportDecision.item.id}/decision`, {
        method: "POST",
        body: JSON.stringify({ decision: exportDecision.decision, note: exportReviewNote.trim() }),
      });
      await Promise.all([exportRequestsApi.reload(), auditApi.reload(), auditIntegrityApi.reload()]);
      flash(exportDecision.decision === "approve" ? "导出申请已批准，申请人可在7天内下载一次" : "导出申请已驳回，内容副本已清除");
      setExportDecision(null);
      setExportReviewNote("");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "导出审批失败", "error");
    } finally {
      setExportBusy("");
    }
  };
  const createUser = async () => {
    if (!draft.name || !draft.email || draft.password.length < 10)
      return flash("姓名、邮箱和至少10位的临时密码为必填项", "error");
    try {
      await apiRequest<UserRecord>("/api/users", {
        method: "POST",
        body: JSON.stringify(draft),
      });
      await Promise.all([usersApi.reload(), auditApi.reload()]);
      setShowCreate(false);
      setDraft({ ...emptyUserDraft });
      flash("用户已创建");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "创建失败", "error");
    }
  };
  const openUserDetail = async (user: UserRecord) => {
    setSelectedId(user.id);
    try {
      const detail = await apiRequest<UserRecord>(`/api/users/${user.id}`);
      setUserDetail(detail);
      setShowUserDetail(true);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "读取用户详情失败", "error");
    }
  };
  const openUserEdit = (user: UserRecord) => {
    setSelectedId(user.id);
    setUserEditDraft({ name: user.name, org: user.org, role: user.role, status: user.status });
    setShowUserEdit(true);
  };
  const saveUserEdit = async () => {
    if (!selected || !userEditDraft.name.trim() || !userEditDraft.org.trim())
      return flash("姓名和组织为必填项", "error");
    setUserBusy(true);
    try {
      await apiRequest<UserRecord>(`/api/users/${selected.id}`, {
        method: "PATCH",
        body: JSON.stringify(userEditDraft),
      });
      await Promise.all([usersApi.reload(), auditApi.reload()]);
      setShowUserEdit(false);
      flash("用户资料和角色已更新；角色变化会撤销旧会话");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "保存用户失败", "error");
    } finally {
      setUserBusy(false);
    }
  };
  const toggleUser = async (user: UserRecord | undefined = selected) => {
    if (!user) return;
    const disabling = user.status === "启用";
    if (disabling && !await confirm({ title: "停用用户账号", message: `将停用“${user.name}”，该账号的登录会话会被撤销，历史审计记录继续保留。`, confirmLabel: "确认停用", tone: "warning" })) return;
    setSelectedId(user.id);
    setUserBusy(true);
    try {
      await apiRequest<UserRecord>(`/api/users/${user.id}`, {
        method: "PATCH",
        body: JSON.stringify({ status: disabling ? "已停用" : "启用" }),
      });
      await Promise.all([usersApi.reload(), auditApi.reload()]);
      flash(`用户已${disabling ? "停用，旧会话已撤销" : "启用"}`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "操作失败", "error");
    } finally {
      setUserBusy(false);
    }
  };
  const saveSettings = async () => {
    try {
      await apiRequest("/api/settings/platform", {
        method: "PUT",
        body: JSON.stringify({
          value: {
            ...(settingsApi.data.platform ?? {}),
            retention_days: retention,
          },
        }),
      });
      await Promise.all([settingsApi.reload(), auditApi.reload()]);
      flash("平台参数已保存");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "保存失败", "error");
    }
  };
  const saveAccessSettings = async (testAfterSave = false) => {
    if (oidcDraft.enabled && (!oidcDraft.issuer.trim() || !oidcDraft.client_id.trim()))
      return flash("启用OIDC前必须填写Issuer和Client ID", "error");
    setSavingAccess(true);
    setOidcProbe(null);
    try {
      await Promise.all([
        apiRequest("/api/settings/security", {
          method: "PUT",
          body: JSON.stringify({ value: securityDraft }),
        }),
        apiRequest("/api/settings/oidc", {
          method: "PUT",
          body: JSON.stringify({
            value: {
              ...oidcDraft,
              issuer: oidcDraft.issuer.trim(),
              client_id: oidcDraft.client_id.trim(),
              client_secret_ref: oidcDraft.client_secret_ref.trim(),
              scopes: oidcDraft.scopes.split(/[\s,]+/).filter(Boolean),
            },
          }),
        }),
      ]);
      await Promise.all([settingsApi.reload(), auditApi.reload()]);
      flash("访问策略已保存");
      if (testAfterSave) {
        setTestingOidc(true);
        const probe = await apiRequest<OidcProbe>("/api/settings/oidc/test", {
          method: "POST",
        });
        setOidcProbe(probe);
        flash(`OIDC连接正常，发现耗时 ${probe.latency_ms} ms`);
      }
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "访问策略保存失败", "error");
    } finally {
      setSavingAccess(false);
      setTestingOidc(false);
    }
  };
  const createIntegration = async () => {
    if (!integrationDraft.name.trim()) return flash("请输入接入名称", "error");
    try {
      const { health_url, timeout_seconds, public_base_url, source_url_template, auth_scheme, namespace, pipeline_version_id, ...base } = integrationDraft;
      await apiRequest<IntegrationRecord>("/api/integrations", {
        method: "POST",
        body: JSON.stringify({
          ...base,
          config: { health_url, timeout_seconds, public_base_url, source_url_template, auth_scheme, namespace, pipeline_version_id },
        }),
      });
      await Promise.all([integrationApi.reload(), auditApi.reload()]);
      setShowIntegrationCreate(false);
      flash("接入配置已创建");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "创建失败", "error");
    }
  };
  const testIntegration = async (id: string) => {
    try {
      const tested = await apiRequest<
        IntegrationRecord & { test_note: string }
      >(`/api/integrations/${id}/test`, { method: "POST" });
      await Promise.all([integrationApi.reload(), auditApi.reload()]);
      flash(tested.test_note);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "配置测试失败", "error");
    }
  };
  const upsertMember = async () => {
    if (!memberDraft.user_id) return flash("请选择用户", "error");
    try {
      await apiRequest(
        `/api/projects/${selectedProjectId}/members/${memberDraft.user_id}`,
        {
          method: "PUT",
          body: JSON.stringify({
            ...memberDraft,
            camera_scope: memberDraft.camera_scope
              .split(",")
              .map((item) => item.trim())
              .filter(Boolean),
          }),
        },
      );
      await Promise.all([
        membersApi.reload(),
        projectsApi.reload(),
        auditApi.reload(),
      ]);
      setShowMemberCreate(false);
      flash("管理空间成员已保存");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "保存成员失败", "error");
    }
  };
  const selectedSecret =
    secretsApi.data.items.find((item) => item.id === selectedSecretId) ??
    secretsApi.data.items[0];
  const createSecret = async () => {
    if (!secretDraft.name.trim() || !secretDraft.value)
      return flash("密钥名称和值为必填项", "error");
    try {
      const created = await apiRequest<SecretRecord>("/api/secrets", {
        method: "POST",
        body: JSON.stringify({
          ...secretDraft,
          expires_at: secretDraft.expires_at || null,
        }),
      });
      await Promise.all([secretsApi.reload(), auditApi.reload()]);
      setSelectedSecretId(created.id);
      setShowSecretCreate(false);
      setSecretDraft({ ...secretDraft, name: "", value: "", description: "" });
      flash(`密钥 ${created.ref} 已创建`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "创建密钥失败", "error");
    }
  };
  const rotateSecret = async () => {
    if (!selectedSecret || !secretDraft.value)
      return flash("请输入新的密钥值", "error");
    try {
      await apiRequest<SecretRecord>(
        `/api/secrets/${selectedSecret.id}/rotate`,
        {
          method: "POST",
          body: JSON.stringify({
            value: secretDraft.value,
            expires_at: secretDraft.expires_at || null,
          }),
        },
      );
      await Promise.all([secretsApi.reload(), auditApi.reload()]);
      setShowSecretRotate(false);
      setSecretDraft({ ...secretDraft, value: "" });
      flash("密钥已轮换，新版本已生效");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "轮换失败", "error");
    }
  };
  const disableSecret = async () => {
    if (!selectedSecret) return;
    try {
      await apiRequest(`/api/secrets/${selectedSecret.id}/disable`, {
        method: "POST",
      });
      await Promise.all([secretsApi.reload(), auditApi.reload()]);
      flash("密钥已停用");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "停用失败", "error");
    }
  };
  const reloadNotificationCenter = async () => {
    await Promise.all([
      notificationChannelsApi.reload({ silent: true }),
      notificationDeliveriesApi.reload({ silent: true }),
      auditApi.reload({ silent: true }),
    ]);
  };
  const openNotificationCreate = () => {
    setEditingNotificationChannel(null);
    setNotificationDraft({ ...emptyNotificationDraft, notification_types: [...emptyNotificationDraft.notification_types] });
    setShowNotificationEditor(true);
  };
  const openNotificationEdit = (channel: NotificationChannelRecord) => {
    setEditingNotificationChannel(channel);
    setNotificationDraft({
      name: channel.name,
      provider: channel.provider,
      webhook_url: "",
      min_severity: channel.min_severity,
      notification_types: [...channel.notification_types],
      max_attempts: channel.max_attempts,
      timeout_seconds: channel.timeout_seconds,
      enabled: channel.enabled,
    });
    setShowNotificationEditor(true);
  };
  const toggleNotificationType = (type: string) => {
    setNotificationDraft((current) => ({
      ...current,
      notification_types: current.notification_types.includes(type)
        ? current.notification_types.filter((item) => item !== type)
        : [...current.notification_types, type],
    }));
  };
  const saveNotificationChannel = async () => {
    if (!notificationDraft.name.trim()) return flash("请输入通知渠道名称", "error");
    if (!editingNotificationChannel && !notificationDraft.webhook_url.trim()) return flash("请粘贴机器人 Webhook 地址", "error");
    setNotificationBusy(editingNotificationChannel ? `${editingNotificationChannel.id}:save` : "create");
    try {
      const webhook = notificationDraft.webhook_url.trim();
      const body = {
        name: notificationDraft.name.trim(),
        provider: notificationDraft.provider,
        min_severity: notificationDraft.min_severity,
        notification_types: notificationDraft.notification_types,
        max_attempts: notificationDraft.max_attempts,
        timeout_seconds: notificationDraft.timeout_seconds,
        enabled: notificationDraft.enabled,
        ...(webhook ? { webhook_url: webhook } : {}),
      };
      await apiRequest<NotificationChannelRecord>(
        editingNotificationChannel ? `/api/notification-channels/${editingNotificationChannel.id}` : "/api/notification-channels",
        { method: editingNotificationChannel ? "PUT" : "POST", body: JSON.stringify(body) },
      );
      await reloadNotificationCenter();
      setShowNotificationEditor(false);
      flash(editingNotificationChannel ? "通知渠道已更新" : "通知渠道已创建，请发送测试确认链路");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "通知渠道保存失败", "error");
    } finally {
      setNotificationBusy("");
    }
  };
  const testNotificationChannel = async (channel: NotificationChannelRecord) => {
    setNotificationBusy(`${channel.id}:test`);
    try {
      const result = await apiRequest<NotificationDeliveryRecord>(`/api/notification-channels/${channel.id}/test`, { method: "POST" });
      await reloadNotificationCenter();
      setNotificationDeliveryDetail(result);
      flash(result.status === "delivered" ? `${channel.provider_label}测试消息已送达` : `测试未送达：${result.error || result.status_label}`, result.status === "delivered" ? "success" : "error");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "通知渠道测试失败", "error");
    } finally {
      setNotificationBusy("");
    }
  };
  const toggleNotificationChannel = async (channel: NotificationChannelRecord) => {
    setNotificationBusy(`${channel.id}:toggle`);
    try {
      await apiRequest(`/api/notification-channels/${channel.id}`, {
        method: "PUT",
        body: JSON.stringify({ enabled: !channel.enabled }),
      });
      await reloadNotificationCenter();
      flash(channel.enabled ? "通知渠道已停用，待投递记录已取消" : "通知渠道已启用");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "通知渠道状态修改失败", "error");
    } finally {
      setNotificationBusy("");
    }
  };
  const deleteNotificationChannel = async (channel: NotificationChannelRecord) => {
    const accepted = await confirm({
      title: "删除通知渠道",
      message: `将删除“${channel.name}”并停用托管的机器人地址。历史投递和审计记录会继续保留。`,
      confirmLabel: "确认删除",
      tone: "danger",
    });
    if (!accepted) return;
    setNotificationBusy(`${channel.id}:delete`);
    try {
      await apiRequest(`/api/notification-channels/${channel.id}`, { method: "DELETE" });
      await reloadNotificationCenter();
      flash("通知渠道已删除，历史投递证据继续保留");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "通知渠道删除失败", "error");
    } finally {
      setNotificationBusy("");
    }
  };
  const openNotificationDelivery = async (delivery: NotificationDeliveryRecord) => {
    setNotificationBusy(`${delivery.id}:detail`);
    try {
      setNotificationDeliveryDetail(await apiRequest<NotificationDeliveryRecord>(`/api/notification-deliveries/${delivery.id}`));
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "投递详情读取失败", "error");
    } finally {
      setNotificationBusy("");
    }
  };
  const retryNotificationDelivery = async (delivery: NotificationDeliveryRecord) => {
    setNotificationBusy(`${delivery.id}:retry`);
    try {
      const result = await apiRequest<NotificationDeliveryRecord>(`/api/notification-deliveries/${delivery.id}/retry`, { method: "POST" });
      await reloadNotificationCenter();
      setNotificationDeliveryDetail(result);
      flash(result.status === "delivered" ? "通知已重新送达" : `重试未送达：${result.error || result.status_label}`, result.status === "delivered" ? "success" : "error");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "通知重试失败", "error");
    } finally {
      setNotificationBusy("");
    }
  };
  const reloadWorkOrderCenter = async () => {
    await Promise.all([
      workOrderConnectorsApi.reload({ silent: true }),
      workOrderSyncsApi.reload({ silent: true }),
      auditApi.reload({ silent: true }),
    ]);
  };
  const openWorkOrderCreate = () => {
    setEditingWorkOrderConnector(null);
    setWorkOrderDraft({ ...emptyWorkOrderDraft });
    setShowWorkOrderEditor(true);
  };
  const openWorkOrderEdit = (connector: WorkOrderConnectorRecord) => {
    setEditingWorkOrderConnector(connector);
    setWorkOrderDraft({
      name: connector.name,
      endpoint: connector.endpoint,
      auth_mode: connector.auth_mode,
      credential: "",
      username: connector.username,
      header_name: connector.header_name,
      create_method: connector.create_method,
      update_method: connector.update_method,
      update_url_template: connector.update_url_template,
      ticket_id_field: connector.ticket_id_field,
      ticket_url_field: connector.ticket_url_field,
      max_attempts: connector.max_attempts,
      timeout_seconds: connector.timeout_seconds,
      enabled: connector.enabled,
    });
    setShowWorkOrderEditor(true);
  };
  const saveWorkOrderConnector = async () => {
    if (!workOrderDraft.name.trim()) return flash("请输入工单系统名称", "error");
    if (!workOrderDraft.endpoint.trim()) return flash("请输入建单接口地址", "error");
    if (workOrderDraft.auth_mode !== "none" && !editingWorkOrderConnector?.has_credential && !workOrderDraft.credential.trim()) return flash("所选鉴权方式必须填写凭据", "error");
    if (workOrderDraft.auth_mode === "basic" && !workOrderDraft.username.trim()) return flash("Basic 鉴权必须填写用户名", "error");
    setWorkOrderBusy(editingWorkOrderConnector ? `${editingWorkOrderConnector.id}:save` : "create");
    try {
      const credential = workOrderDraft.credential.trim();
      const body = {
        name: workOrderDraft.name.trim(),
        provider: "generic_rest",
        endpoint: workOrderDraft.endpoint.trim(),
        auth_mode: workOrderDraft.auth_mode,
        username: workOrderDraft.username.trim(),
        header_name: workOrderDraft.header_name.trim() || "X-API-Key",
        create_method: workOrderDraft.create_method,
        update_method: workOrderDraft.update_method,
        update_url_template: workOrderDraft.update_url_template.trim(),
        ticket_id_field: workOrderDraft.ticket_id_field.trim() || "ticket_id",
        ticket_url_field: workOrderDraft.ticket_url_field.trim() || "ticket_url",
        max_attempts: workOrderDraft.max_attempts,
        timeout_seconds: workOrderDraft.timeout_seconds,
        enabled: workOrderDraft.enabled,
        ...(credential ? { credential } : {}),
      };
      await apiRequest<WorkOrderConnectorRecord>(
        editingWorkOrderConnector ? `/api/work-order-connectors/${editingWorkOrderConnector.id}` : "/api/work-order-connectors",
        { method: editingWorkOrderConnector ? "PUT" : "POST", body: JSON.stringify(body) },
      );
      await reloadWorkOrderCenter();
      setShowWorkOrderEditor(false);
      flash(editingWorkOrderConnector ? "工单连接器已更新" : "工单连接器已创建，请发送测试工单确认返回字段");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "工单连接器保存失败", "error");
    } finally {
      setWorkOrderBusy("");
    }
  };
  const testWorkOrderConnector = async (connector: WorkOrderConnectorRecord) => {
    setWorkOrderBusy(`${connector.id}:test`);
    try {
      const result = await apiRequest<WorkOrderSyncRecord>(`/api/work-order-connectors/${connector.id}/test`, { method: "POST" });
      await reloadWorkOrderCenter();
      setWorkOrderSyncDetail(result);
      flash(result.status === "delivered" ? `测试工单已创建：${result.remote_ticket_id}` : `测试失败：${result.error || result.status_label}`, result.status === "delivered" ? "success" : "error");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "工单连接测试失败", "error");
    } finally {
      setWorkOrderBusy("");
    }
  };
  const toggleWorkOrderConnector = async (connector: WorkOrderConnectorRecord) => {
    setWorkOrderBusy(`${connector.id}:toggle`);
    try {
      await apiRequest(`/api/work-order-connectors/${connector.id}`, {
        method: "PUT",
        body: JSON.stringify({ enabled: !connector.enabled }),
      });
      await reloadWorkOrderCenter();
      flash(connector.enabled ? "工单连接器已停用，等待中的同步已取消" : "工单连接器已启用");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "工单连接器状态修改失败", "error");
    } finally {
      setWorkOrderBusy("");
    }
  };
  const deleteWorkOrderConnector = async (connector: WorkOrderConnectorRecord) => {
    const accepted = await confirm({
      title: "删除工单连接器",
      message: `将删除“${connector.name}”并停用托管凭据。已同步的外部单号、请求快照和回执继续保留。`,
      confirmLabel: "确认删除",
      tone: "danger",
    });
    if (!accepted) return;
    setWorkOrderBusy(`${connector.id}:delete`);
    try {
      await apiRequest(`/api/work-order-connectors/${connector.id}`, { method: "DELETE" });
      await reloadWorkOrderCenter();
      flash("工单连接器已删除，历史同步证据继续保留");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "工单连接器删除失败", "error");
    } finally {
      setWorkOrderBusy("");
    }
  };
  const openWorkOrderSync = async (sync: WorkOrderSyncRecord) => {
    setWorkOrderBusy(`${sync.id}:detail`);
    try {
      setWorkOrderSyncDetail(await apiRequest<WorkOrderSyncRecord>(`/api/work-order-syncs/${sync.id}`));
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "工单同步详情读取失败", "error");
    } finally {
      setWorkOrderBusy("");
    }
  };
  const retryWorkOrderSync = async (sync: WorkOrderSyncRecord) => {
    setWorkOrderBusy(`${sync.id}:retry`);
    try {
      const result = await apiRequest<WorkOrderSyncRecord>(`/api/work-order-syncs/${sync.id}/retry`, { method: "POST" });
      await reloadWorkOrderCenter();
      setWorkOrderSyncDetail(result);
      flash(result.status === "delivered" ? "外部工单状态已同步" : `同步未完成：${result.error || result.status_label}`, result.status === "delivered" ? "success" : "error");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "工单同步重试失败", "error");
    } finally {
      setWorkOrderBusy("");
    }
  };
  const reloadDisasterRecovery = async () => {
    await Promise.all([disasterRecoveryApi.reload(), assetRecoveryApi.reload(), auditApi.reload()]);
  };
  const createDatabaseBackup = async () => {
    setDisasterBusy("backup");
    try {
      const result = await apiRequest<DisasterRecoveryRun>("/api/disaster-recovery/backups", { method: "POST" });
      await reloadDisasterRecovery();
      setDisasterDetail(result);
      flash(`数据库备份完成，SHA-256 ${result.sha256.slice(0, 12)}…`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "数据库备份失败", "error");
    } finally {
      setDisasterBusy("");
    }
  };
  const verifyDatabaseBackup = async (backup: DisasterRecoveryRun) => {
    setDisasterBusy(`${backup.id}:verify`);
    try {
      const result = await apiRequest<DisasterRecoveryRun>(`/api/disaster-recovery/backups/${backup.id}/verify`, { method: "POST" });
      await reloadDisasterRecovery();
      setDisasterDetail(result);
      flash("备份哈希、Schema和SQLite完整性校验通过");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "备份校验失败", "error");
    } finally {
      setDisasterBusy("");
    }
  };
  const runRestoreDrill = async (backup: DisasterRecoveryRun) => {
    setDisasterBusy(`${backup.id}:drill`);
    try {
      const result = await apiRequest<DisasterRecoveryRun>(`/api/disaster-recovery/backups/${backup.id}/restore-drill`, { method: "POST" });
      await reloadDisasterRecovery();
      setDisasterDetail(result);
      flash(`隔离恢复演练通过，RTO ${(result.duration_ms / 1000).toFixed(2)} 秒`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "恢复演练失败", "error");
    } finally {
      setDisasterBusy("");
    }
  };
  const deleteDatabaseBackup = async (backup: DisasterRecoveryRun) => {
    const accepted = await confirm({
      title: "删除数据库备份文件",
      message: `将删除“${backup.filename}”文件，释放 ${formatBytes(backup.size_bytes)}。运行记录、哈希和审计证据会继续保留，但该备份不能再次恢复。`,
      confirmLabel: "确认删除备份",
      tone: "warning",
    });
    if (!accepted) return;
    setDisasterBusy(`${backup.id}:delete`);
    try {
      await apiRequest(`/api/disaster-recovery/backups/${backup.id}`, { method: "DELETE" });
      await reloadDisasterRecovery();
      flash("备份文件已删除，审计证据继续保留");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "删除备份失败", "error");
    } finally {
      setDisasterBusy("");
    }
  };
  const saveAssetRecoveryPolicy = async () => {
    if (!assetPolicyDraft.target_root.trim()) return flash("请填写异盘备份目标目录", "error");
    if (!assetPolicyDraft.categories.length) return flash("至少选择一个受保护资产类别", "error");
    setAssetBusy("policy");
    try {
      await apiRequest("/api/asset-recovery/policy", {
        method: "PUT",
        body: JSON.stringify(assetPolicyDraft),
      });
      await Promise.all([assetRecoveryApi.reload(), auditApi.reload()]);
      flash("业务资产异盘备份策略已保存");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "资产灾备策略保存失败", "error");
    } finally {
      setAssetBusy("");
    }
  };
  const createAssetRecoveryBackup = async () => {
    setAssetBusy("backup");
    try {
      const result = await apiRequest<AssetRecoveryRun>("/api/asset-recovery/backups", { method: "POST" });
      await Promise.all([assetRecoveryApi.reload(), auditApi.reload()]);
      setAssetDetail(result);
      flash(`业务资产快照完成，本次新增 ${formatBytes(result.new_bytes)}`);
    } catch (reason) {
      await assetRecoveryApi.reload();
      flash(reason instanceof Error ? reason.message : "业务资产备份失败", "error");
    } finally {
      setAssetBusy("");
    }
  };
  const verifyAssetRecoveryBackup = async (backup: AssetRecoveryRun) => {
    setAssetBusy(`${backup.id}:verify`);
    try {
      const result = await apiRequest<AssetRecoveryRun>(`/api/asset-recovery/backups/${backup.id}/verify`, { method: "POST" });
      await Promise.all([assetRecoveryApi.reload(), auditApi.reload()]);
      setAssetDetail(result);
      flash("资产Manifest、对象大小和SHA-256全量复验通过");
    } catch (reason) {
      await assetRecoveryApi.reload();
      flash(reason instanceof Error ? reason.message : "业务资产复验失败", "error");
    } finally {
      setAssetBusy("");
    }
  };
  const runAssetRecoveryDrill = async (backup: AssetRecoveryRun) => {
    setAssetBusy(`${backup.id}:drill`);
    try {
      const result = await apiRequest<AssetRecoveryRun>(`/api/asset-recovery/backups/${backup.id}/restore-drill`, { method: "POST" });
      await Promise.all([assetRecoveryApi.reload(), auditApi.reload()]);
      setAssetDetail(result);
      flash(`业务资产隔离恢复通过，RTO ${(result.duration_ms / 1000).toFixed(2)} 秒`);
    } catch (reason) {
      await assetRecoveryApi.reload();
      flash(reason instanceof Error ? reason.message : "业务资产恢复演练失败", "error");
    } finally {
      setAssetBusy("");
    }
  };
  const deleteAssetRecoveryBackup = async (backup: AssetRecoveryRun) => {
    const accepted = await confirm({
      title: "删除资产快照清单",
      message: `将删除“${backup.manifest_path}”快照清单。内容对象和运行审计继续保留，不会释放仍可能被其他快照复用的数据。`,
      confirmLabel: "确认删除快照",
      tone: "warning",
    });
    if (!accepted) return;
    setAssetBusy(`${backup.id}:delete`);
    try {
      await apiRequest(`/api/asset-recovery/backups/${backup.id}`, { method: "DELETE" });
      await Promise.all([assetRecoveryApi.reload(), auditApi.reload()]);
      flash("资产快照清单已删除，内容对象和审计证据继续保留");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "删除资产快照失败", "error");
    } finally {
      setAssetBusy("");
    }
  };
  const items = [
    ["用户与角色", Users],
    ["管理空间", FolderKanban],
    ["访问策略", ShieldCheck],
    ["密钥管理", KeyRound],
    ["审计日志", FileBarChart],
    ["导出审批", FileDown],
    ["灾备演练", DatabaseBackup],
    ["接入配置", Network],
    ["通知渠道", BellRing],
    ["工单系统", ClipboardList],
    ["系统参数", SlidersHorizontal],
  ] as const;
  useEffect(() => {
    const syncSection = () => setActive(readSystemSection());
    window.addEventListener("hashchange", syncSection);
    return () => window.removeEventListener("hashchange", syncSection);
  }, []);
  const selectSection = (name: string) => {
    setActive(name);
    window.location.hash = `/system?section=${systemSectionPath(name)}`;
  };
  const userContent = (
    <section className="panel user-admin">
      <div className="admin-head">
        <div>
          <h2>用户与角色</h2>
          <p>
            共 {usersApi.data.total} 位用户，来自{" "}
            {new Set(usersApi.data.items.map((item) => item.org)).size} 个组织
          </p>
        </div>
        <div className="page-actions">
          <Button icon={<Eye size={15}/>} disabled={!selected} onClick={() => selected && void openUserDetail(selected)}>查看详情</Button>
          <Button icon={<Pencil size={15}/>} disabled={!selected} onClick={() => selected && openUserEdit(selected)}>编辑用户</Button>
          <Button icon={<Power size={15}/>} disabled={!selected || userBusy} onClick={() => void toggleUser()}>
            {selected?.status === "启用" ? "停用选中用户" : "启用选中用户"}
          </Button>
          <PrimaryCreate onClick={() => setShowCreate(true)}>
            添加用户
          </PrimaryCreate>
        </div>
      </div>
      <Toolbar>
        <div className="inner-search wide">
          <Search size={15} />
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索姓名、账号或组织"
          />
        </div>
      </Toolbar>
      {usersApi.loading ? (
        <InlineState loading />
      ) : (
        <table>
          <thead>
            <tr>
              <th>用户</th>
              <th>所属组织</th>
              <th>角色</th>
              <th>最近登录</th>
              <th>MFA</th>
              <th>状态</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {visibleUsers.map((row, i) => (
              <tr
                key={row.id}
                onClick={() => setSelectedId(row.id)}
                className={`clickable-row ${row.id === selected?.id ? "selected-row" : ""}`}
              >
                <td>
                  <div className="name-cell">
                    <span className={`user-avatar ua-${i % 5}`}>
                      {row.name[0]}
                    </span>
                    <p>
                      <strong>{row.name}</strong>
                      <small>{row.email}</small>
                    </p>
                  </div>
                </td>
                <td>{row.org}</td>
                <td>
                  <span className="role-text">
                    <UserCog size={14} />
                    {row.role}
                  </span>
                </td>
                <td>{row.last_login}</td>
                <td>
                  <Status tone={row.mfa ? "green" : "amber"}>
                    {row.mfa ? "已启用" : "未启用"}
                  </Status>
                </td>
                <td>
                  <Status tone={row.status === "启用" ? "green" : "gray"}>
                    {row.status}
                  </Status>
                </td>
                <td onClick={(event) => event.stopPropagation()}>
                  <div className="row-actions">
                    <Button variant="ghost" icon={<Eye size={14}/>} title="查看用户详情" aria-label={`查看 ${row.name}`} onClick={() => void openUserDetail(row)}/>
                    <Button variant="ghost" icon={<Pencil size={14}/>} title="编辑用户" aria-label={`编辑 ${row.name}`} onClick={() => openUserEdit(row)}/>
                    <Button variant="ghost" icon={<Power size={14}/>} title={row.status === "启用" ? "停用账号并撤销会话" : "启用账号"} aria-label={`${row.status === "启用" ? "停用" : "启用"} ${row.name}`} disabled={userBusy} onClick={() => void toggleUser(row)}/>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="security-strip">
        <div>
          <span>
            <LockKeyhole size={20} />
          </span>
          <p>
            <strong>安全基线检查</strong>
            <small>
              MFA覆盖率{" "}
              {usersApi.data.total
                ? Math.round(
                    (usersApi.data.items.filter((item) => item.mfa).length /
                      usersApi.data.total) *
                      100,
                  )
                : 0}
              % · 高权限账号{" "}
              {
                usersApi.data.items.filter((item) => item.role === "平台管理员")
                  .length
              }{" "}
              个
            </small>
          </p>
        </div>
        <Button icon={<ShieldCheck size={15} />} onClick={() => setActive("访问策略")}>查看安全中心</Button>
      </div>
    </section>
  );
  const selectedProject =
    projectsApi.data.items.find((item) => item.id === selectedProjectId) ??
    projectsApi.data.items[0];
  const managementWorkspace = workspaceApi.data.items[0];
  const managementSpaceContent = (
    <section className="panel user-admin project-admin">
      <div className="admin-head">
        <div>
          <h2>管理空间</h2>
          <p>视频、数据、模型、工作流、任务与事件统一在一个空间管理</p>
        </div>
        <div className="page-actions">
          <Button
            icon={<UserPlus size={14} />}
            onClick={() => setShowMemberCreate(true)}
            disabled={!selectedProject}
          >
            添加空间成员
          </Button>
        </div>
      </div>
      {projectsApi.loading || workspaceApi.loading ? (
        <InlineState loading />
      ) : (
        <>
          <div className="security-strip">
            <div>
              <span><FolderKanban size={20} /></span>
              <p>
                <strong>{managementWorkspace?.name ?? "CV运营管理空间"}</strong>
                <small>统一空间标识 {managementWorkspace?.code ?? "CV-OPERATIONS"} · 不再按项目切换或隔离数据</small>
              </p>
            </div>
            <Status tone={managementWorkspace?.status === "启用" ? "green" : "gray"}>
              {managementWorkspace?.status ?? "启用"}
            </Status>
          </div>
          <div className="project-members-head">
            <div>
              <strong>空间成员与点位范围</strong>
              <small>点位范围为空表示可以访问平台内全部视频点位</small>
            </div>
            <Status tone="blue">{membersApi.data.total} 位成员</Status>
          </div>
          {membersApi.loading ? (
            <InlineState loading />
          ) : (
            <table className="members-table">
              <thead>
                <tr>
                  <th>成员</th>
                  <th>平台角色</th>
                  <th>组织</th>
                  <th>点位范围</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                {membersApi.data.items.map((member) => (
                  <tr key={member.user_id}>
                    <td>
                      <strong>{member.name}</strong>
                      <small className="block">{member.email}</small>
                    </td>
                    <td>{member.role}</td>
                    <td>{member.org}</td>
                    <td>
                      {member.camera_scope.length
                        ? member.camera_scope.join("、")
                        : "全部点位"}
                    </td>
                    <td>
                      <Status
                        tone={member.status === "启用" ? "green" : "gray"}
                      >
                        {member.status}
                      </Status>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </section>
  );
  const auditContent = (
    <section className="panel user-admin audit-log-content">
      <div className="admin-head">
        <div>
          <h2>审计日志</h2>
          <p>业务操作、请求来源与防篡改证据链</p>
        </div>
        <div className="page-actions">
          <Button icon={<ShieldCheck size={14}/>} disabled={auditVerifying} onClick={() => void verifyAuditIntegrity()}>
            {auditVerifying ? "校验中…" : "验证完整性"}
          </Button>
          <Button icon={<RefreshCw size={14}/>} onClick={() => void Promise.all([auditApi.reload(), auditIntegrityApi.reload()])}>刷新</Button>
        </div>
      </div>
      <div className={`audit-integrity-strip ${auditIntegrityApi.data.status}`}>
        <span><ShieldCheck size={19}/></span>
        <div>
          <strong>{auditIntegrityApi.data.status === "verified" ? "审计链完整" : auditIntegrityApi.data.status === "broken" ? "审计链异常" : "尚无审计证据"}</strong>
          <small>
            {auditIntegrityApi.data.status === "broken"
              ? `记录 #${auditIntegrityApi.data.broken_at ?? "未知"} · ${auditReasonLabel[auditIntegrityApi.data.reason] ?? auditIntegrityApi.data.reason}`
              : `${auditIntegrityApi.data.checked_entries.toLocaleString("zh-CN")} 条已复算 · 链头 ${shortHash(auditIntegrityApi.data.head_hash)}`}
          </small>
        </div>
        <time>{auditIntegrityApi.data.verified_at ? new Date(auditIntegrityApi.data.verified_at).toLocaleString("zh-CN", { hour12: false }) : "等待校验"}</time>
      </div>
      <form className="audit-filter" onSubmit={(event) => { event.preventDefault(); setAuditQuery(auditQueryDraft.trim()); }}>
        <label><Search size={14}/><input value={auditQueryDraft} onChange={(event) => setAuditQueryDraft(event.target.value)} placeholder="操作者、动作、对象ID或请求ID"/></label>
        <select aria-label="执行结果" value={auditResult} onChange={(event) => setAuditResult(event.target.value)}>
          <option value="">全部结果</option>
          <option value="success">成功</option>
          <option value="failure">失败</option>
        </select>
        <Button type="submit">查询</Button>
        {auditQuery || auditResult ? <Button type="button" variant="ghost" onClick={() => { setAuditQueryDraft(""); setAuditQuery(""); setAuditResult(""); }}>清除</Button> : null}
        <span>共 {auditApi.data.total.toLocaleString("zh-CN")} 条</span>
      </form>
      {auditApi.loading ? (
        <InlineState loading />
      ) : auditApi.error ? (
        <InlineState error={auditApi.error} problem={auditApi.problem} onRetry={() => void auditApi.reload()}/>
      ) : !auditApi.data.items.length ? (
        <div className="audit-empty">当前筛选条件下没有审计记录</div>
      ) : (
        <div className="table-scroll audit-table-scroll"><table>
            <thead>
              <tr>
                <th>时间</th>
                <th>操作者</th>
                <th>动作 / 对象</th>
                <th>请求来源</th>
                <th>结果</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {auditApi.data.items.map((row) => (
                <tr key={row.id}>
                  <td><time>{new Date(row.created_at).toLocaleString("zh-CN", { hour12: false })}</time><small>#{row.id}</small></td>
                  <td>{row.actor}</td>
                  <td><Status tone="blue">{row.action}</Status><small>{row.entity_type} · {row.entity_id}</small></td>
                  <td><code title={row.request_id}>{row.request_method || "SYSTEM"} · {row.client_ip || "unknown"}</code><small title={row.request_path}>{row.request_path || row.request_id}</small></td>
                  <td><Status tone={row.result === "success" ? "green" : "red"}>{row.result === "success" ? "成功" : "失败"}</Status>{row.error_code ? <small>{row.error_code}</small> : null}</td>
                  <td><Button variant="ghost" icon={<Eye size={14}/>} disabled={auditDetailBusy === row.id} onClick={() => void openAuditDetail(row)}>{auditDetailBusy === row.id ? "读取中" : "查看"}</Button></td>
                </tr>
              ))}
            </tbody>
          </table></div>
      )}
    </section>
  );
  const visibleExportRequests = exportStatus
    ? exportRequestsApi.data.items.filter((item) => item.status === exportStatus)
    : exportRequestsApi.data.items;
  const exportApprovalContent = (
    <section className="panel user-admin export-approval-content">
      <div className="admin-head">
        <div><h2>导出审批</h2><p>按内容哈希核对字段、用途和数据量，批准后只允许申请人下载一次</p></div>
        <div className="page-actions"><Button icon={<RefreshCw size={14}/>} onClick={() => void exportRequestsApi.reload()}>刷新</Button></div>
      </div>
      <div className={`export-policy-strip ${exportRequestsApi.data.approval_required ? "enabled" : "disabled"}`}>
        <ShieldCheck size={19}/><div><strong>{exportRequestsApi.data.approval_required ? "导出审批已启用" : "导出审批已关闭"}</strong><span>{exportRequestsApi.data.approval_required ? "新申请必须由另一位管理员审批，不能自审。" : "用户仍需提交用途，服务端会按查看权限留痕并生成一次性下载。"}</span></div>
        <Button variant="ghost" onClick={() => setActive("访问策略")}>调整策略</Button>
      </div>
      <div className="export-approval-stats">
        <article><span>待审批</span><strong>{exportRequestsApi.data.items.filter((item) => item.status === "待审批").length}</strong></article>
        <article><span>可下载</span><strong>{exportRequestsApi.data.items.filter((item) => item.download_ready).length}</strong></article>
        <article><span>已下载</span><strong>{exportRequestsApi.data.items.filter((item) => item.status === "已下载").length}</strong></article>
        <article><span>异常/驳回</span><strong>{exportRequestsApi.data.items.filter((item) => ["完整性异常", "已驳回"].includes(item.status)).length}</strong></article>
      </div>
      <div className="export-approval-filter">
        <select aria-label="导出申请状态" value={exportStatus} onChange={(event) => setExportStatus(event.target.value)}>
          <option value="">全部状态</option><option>待审批</option><option>已批准</option><option>已下载</option><option>已驳回</option><option>已过期</option><option>完整性异常</option>
        </select>
        <span>当前 {visibleExportRequests.length} 条 · 审批与下载记录作为安全证据不可删除</span>
      </div>
      {exportRequestsApi.loading ? <InlineState loading/> : exportRequestsApi.error ? <InlineState error={exportRequestsApi.error} problem={exportRequestsApi.problem} onRetry={() => void exportRequestsApi.reload()}/> : visibleExportRequests.length ? <div className="table-scroll export-approval-table"><table>
        <thead><tr><th>申请</th><th>申请人 / 用途</th><th>内容范围</th><th>内容哈希</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>{visibleExportRequests.map((item) => <tr key={item.id}>
          <td><strong>{item.resource_label}</strong><small>{item.id} · {new Date(item.requested_at).toLocaleString("zh-CN", { hour12: false })}</small></td>
          <td>{item.requested_by_name}<small title={item.reason}>{item.reason}</small></td>
          <td>{item.row_count.toLocaleString("zh-CN")} 行 / {item.fields.length} 字段<small>{formatBytes(item.byte_size)} · {item.filename}</small></td>
          <td><code title={item.content_sha256}>{shortHash(item.content_sha256)}</code></td>
          <td><Status tone={exportTone(item.status)}>{item.status}</Status>{item.reviewer_name ? <small>{item.reviewer_name} · {item.review_note || "已核对"}</small> : null}</td>
          <td><div className="row-actions">
            <Button variant="ghost" icon={<Eye size={14}/>} disabled={!!exportBusy} onClick={() => void openExportDetail(item)}>查看</Button>
            {item.status === "待审批" ? <><Button variant="ghost" title={item.requested_by_id === session?.user.id ? "申请人不能审批自己的申请" : "批准导出"} disabled={!!exportBusy || item.requested_by_id === session?.user.id} onClick={() => { setExportReviewNote(""); setExportDecision({ item, decision: "approve" }); }}>批准</Button><Button variant="danger" title={item.requested_by_id === session?.user.id ? "申请人不能审批自己的申请" : "驳回导出"} disabled={!!exportBusy || item.requested_by_id === session?.user.id} onClick={() => { setExportReviewNote(""); setExportDecision({ item, decision: "reject" }); }}>驳回</Button></> : null}
          </div></td>
        </tr>)}</tbody>
      </table></div> : <div className="audit-empty">当前筛选条件下没有导出申请</div>}
    </section>
  );
  const disasterRecoveryContent = (
    <section className="panel user-admin disaster-recovery-content">
      <div className="admin-head">
        <div>
          <h2>灾备演练</h2>
          <p>数据库与业务资产分别备份、验证和恢复，不用一个状态掩盖另一类缺口</p>
        </div>
        <div className="page-actions">
          <Button icon={<RefreshCw size={14}/>} disabled={!!disasterBusy || !!assetBusy} onClick={() => void reloadDisasterRecovery()}>刷新</Button>
          <Button variant="primary" icon={<DatabaseBackup size={15}/>} disabled={!!disasterBusy} onClick={() => void createDatabaseBackup()}>{disasterBusy === "backup" ? "正在备份…" : "创建数据库备份"}</Button>
        </div>
      </div>
      {disasterRecoveryApi.loading && !disasterRecoveryApi.data.total ? <InlineState loading/> : disasterRecoveryApi.error ? <InlineState error={disasterRecoveryApi.error} problem={disasterRecoveryApi.problem} onRetry={() => void disasterRecoveryApi.reload()}/> : <>
        <div className="recovery-domain-head">
          <div><span><Database size={17}/></span><div><h3>平台数据库灾备</h3><p>SQLite在线备份、完整性校验和隔离恢复演练</p></div></div>
          <Status tone={disasterRecoveryApi.data.status === "verified" ? "green" : "amber"}>{disasterRecoveryApi.data.status === "verified" ? "已验证" : "待闭环"}</Status>
        </div>
        <div className="disaster-summary-grid">
          <article className={disasterRecoveryApi.data.status === "verified" ? "passed" : "attention"}>
            <span><ShieldCheck size={18}/></span><div><small>灾备状态</small><strong>{disasterRecoveryApi.data.status === "verified" ? "数据库灾备已验证" : "数据库灾备待闭环"}</strong><em>{disasterRecoveryApi.data.status === "verified" ? "RPO与RTO证据均在有效期" : "需要新备份和隔离恢复演练"}</em></div>
          </article>
          <article>
            <span><Database size={18}/></span><div><small>数据库快照</small><strong>{formatBytes(disasterRecoveryApi.data.database.size_bytes)}</strong><em>{disasterRecoveryApi.data.database.filename} · RPO ≤ {disasterRecoveryApi.data.policy.rpo_target_hours}小时</em></div>
          </article>
          <article className={disasterRecoveryApi.data.backup.current ? "passed" : "attention"}>
            <span><CheckCircle2 size={18}/></span><div><small>最近有效备份</small><strong>{formatAge(disasterRecoveryApi.data.backup.age_hours)}</strong><em>{disasterRecoveryApi.data.backup.current ? "仍在RPO窗口内" : "缺失或已经超过24小时"}</em></div>
          </article>
          <article className={disasterRecoveryApi.data.restore_drill.current ? "passed" : "attention"}>
            <span><RotateCcw size={18}/></span><div><small>最近恢复演练</small><strong>{formatAge(disasterRecoveryApi.data.restore_drill.age_hours)}</strong><em>{disasterRecoveryApi.data.restore_drill.latest ? `RTO ${(disasterRecoveryApi.data.restore_drill.latest.duration_ms / 1000).toFixed(2)}秒 / 目标${disasterRecoveryApi.data.policy.rto_target_seconds}秒` : `有效期${disasterRecoveryApi.data.policy.drill_valid_days}天`}</em></div>
          </article>
        </div>
        <div className="disaster-coverage-note"><DatabaseBackup size={19}/><div><strong>当前覆盖边界：仅平台数据库</strong><span>{disasterRecoveryApi.data.coverage.message}</span></div></div>
        <div className="table-scroll disaster-run-table">
          <table>
            <thead><tr><th>运行</th><th>来源备份</th><th>数据规模</th><th>完整性</th><th>耗时</th><th>执行时间</th><th>状态</th><th>操作</th></tr></thead>
            <tbody>
              {disasterRecoveryApi.data.items.map((run) => <tr key={run.id} className="clickable-row" onClick={() => setDisasterDetail(run)}>
                <td><strong>{disasterKindLabel[run.kind]}</strong><small className="block">{run.id}</small></td>
                <td>{run.kind === "backup" ? run.filename || "—" : run.backup_id || "—"}<small className="block">{run.initiated_by}</small></td>
                <td>{run.table_count ? `${run.table_count}张表 / ${run.row_count}行` : "—"}<small className="block">{run.size_bytes ? formatBytes(run.size_bytes) : ""}</small></td>
                <td>{run.integrity_check || "—"}{run.sha256 ? <small className="block code-inline">{run.sha256.slice(0, 12)}…</small> : null}</td>
                <td>{run.duration_ms ? `${(run.duration_ms / 1000).toFixed(2)}秒` : "—"}</td>
                <td>{new Date(run.started_at).toLocaleString("zh-CN", { hour12: false })}</td>
                <td><Status tone={run.status === "成功" ? "green" : run.status === "失败" ? "red" : run.status === "执行中" ? "blue" : "gray"}>{run.status}</Status>{run.error ? <small className="block disaster-run-error">{run.error}</small> : null}</td>
                <td onClick={(event) => event.stopPropagation()}><div className="row-actions">
                  <Button variant="ghost" icon={<Eye size={14}/>} title="查看运行详情" aria-label={`查看 ${run.id}`} onClick={() => setDisasterDetail(run)}/>
                  {run.kind === "backup" && run.status === "成功" ? <><Button variant="ghost" icon={<CheckCircle2 size={14}/>} title="重新校验备份" aria-label={`校验 ${run.id}`} disabled={!!disasterBusy} onClick={() => void verifyDatabaseBackup(run)}/><Button variant="ghost" icon={<RotateCcw size={14}/>} title="执行隔离恢复演练" aria-label={`演练 ${run.id}`} disabled={!!disasterBusy} onClick={() => void runRestoreDrill(run)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title="删除备份文件" aria-label={`删除 ${run.id}`} disabled={!!disasterBusy} onClick={() => void deleteDatabaseBackup(run)}/></> : null}
                </div></td>
              </tr>)}
              {!disasterRecoveryApi.data.items.length ? <tr><td colSpan={8}><div className="disaster-empty"><DatabaseBackup size={24}/><strong>还没有灾备证据</strong><span>先创建数据库备份，再使用该备份执行隔离恢复演练。</span></div></td></tr> : null}
            </tbody>
          </table>
        </div>
        <div className="recovery-domain asset-recovery-domain">
          <div className="recovery-domain-head">
            <div><span><HardDrive size={17}/></span><div><h3>业务资产异盘灾备</h3><p>内容寻址去重快照，覆盖模型、数据、图片、证据和本地录像</p></div></div>
            <Status tone={assetRecoveryApi.data.status === "verified" ? "green" : "amber"}>{assetRecoveryApi.data.status === "verified" ? "已验证" : "待闭环"}</Status>
          </div>
          {assetRecoveryApi.error ? <InlineState error={assetRecoveryApi.error} problem={assetRecoveryApi.problem} onRetry={() => void assetRecoveryApi.reload()}/> : <>
            <div className="asset-policy-grid">
              <label className="asset-target-field">异盘备份目标
                <input value={assetPolicyDraft.target_root} onChange={(event) => setAssetPolicyDraft({...assetPolicyDraft, target_root: event.target.value})} placeholder="F:\CVOPS-Asset-Backups"/>
                <small>生产环境必须与平台数据位于不同磁盘或网络卷</small>
              </label>
              <label>备份时效目标（小时）<input type="number" min="1" max="720" value={assetPolicyDraft.rpo_target_hours} onChange={(event) => setAssetPolicyDraft({...assetPolicyDraft, rpo_target_hours: Number(event.target.value)})}/></label>
              <label>恢复时效目标（秒）<input type="number" min="30" max="86400" value={assetPolicyDraft.rto_target_seconds} onChange={(event) => setAssetPolicyDraft({...assetPolicyDraft, rto_target_seconds: Number(event.target.value)})}/></label>
              <label>演练有效期（天）<input type="number" min="1" max="365" value={assetPolicyDraft.drill_valid_days} onChange={(event) => setAssetPolicyDraft({...assetPolicyDraft, drill_valid_days: Number(event.target.value)})}/></label>
              <fieldset>
                <legend>受保护资产</legend>
                <div className="asset-category-options">
                  {assetRecoveryCategories.map((category) => <label key={category}><input type="checkbox" checked={assetPolicyDraft.categories.includes(category)} onChange={(event) => setAssetPolicyDraft({...assetPolicyDraft, categories: event.target.checked ? [...assetPolicyDraft.categories, category] : assetPolicyDraft.categories.filter((item) => item !== category)})}/><span>{assetCategoryLabel[category]}</span></label>)}
                </div>
              </fieldset>
              <div className="asset-policy-actions">
                <Button icon={<CheckCircle2 size={14}/>} disabled={!!assetBusy || !!disasterBusy} onClick={() => void saveAssetRecoveryPolicy()}>{assetBusy === "policy" ? "正在保存…" : "保存目标与策略"}</Button>
                <Button variant="primary" icon={<DatabaseBackup size={15}/>} disabled={!!assetBusy || !!disasterBusy || !assetRecoveryApi.data.target.exists} onClick={() => void createAssetRecoveryBackup()}>{assetBusy === "backup" ? "正在创建快照…" : "创建业务资产快照"}</Button>
              </div>
            </div>
            <div className="disaster-summary-grid asset-summary-grid">
              <article className={assetRecoveryApi.data.status === "verified" ? "passed" : "attention"}>
                <span><ShieldCheck size={18}/></span><div><small>资产灾备状态</small><strong>{assetRecoveryApi.data.status === "verified" ? "备份与恢复均已验证" : "仍有灾备证据缺口"}</strong><em>{assetRecoveryApi.data.status === "verified" ? "RPO与RTO证据均在有效期" : "需要有效快照和隔离恢复演练"}</em></div>
              </article>
              <article className={assetRecoveryApi.data.target.exists && !assetRecoveryApi.data.target.error ? "passed" : "attention"}>
                <span><HardDrive size={18}/></span><div><small>目标存储</small><strong>{assetRecoveryApi.data.target.path || "尚未配置"}</strong><em>{assetRecoveryApi.data.target.error || (assetRecoveryApi.data.target.exists ? `剩余 ${formatBytes(assetRecoveryApi.data.target.free_bytes)} · ${assetRecoveryApi.data.target.target_volume || "目标卷"}` : "保存策略后检查目标可用性")}</em></div>
              </article>
              <article className={assetRecoveryApi.data.backup.current ? "passed" : "attention"}>
                <span><CheckCircle2 size={18}/></span><div><small>最近资产快照</small><strong>{formatAge(assetRecoveryApi.data.backup.age_hours)}</strong><em>{assetRecoveryApi.data.backup.latest ? `${assetRecoveryApi.data.backup.latest.file_count.toLocaleString("zh-CN")} 个文件 · 逻辑 ${formatBytes(assetRecoveryApi.data.backup.latest.logical_bytes)} · 新增 ${formatBytes(assetRecoveryApi.data.backup.latest.new_bytes)}` : "尚无资产快照"}</em></div>
              </article>
              <article className={assetRecoveryApi.data.restore_drill.current ? "passed" : "attention"}>
                <span><RotateCcw size={18}/></span><div><small>最近资产恢复演练</small><strong>{formatAge(assetRecoveryApi.data.restore_drill.age_hours)}</strong><em>{assetRecoveryApi.data.restore_drill.latest ? `RTO ${(assetRecoveryApi.data.restore_drill.latest.duration_ms / 1000).toFixed(2)}秒 / 目标${assetRecoveryApi.data.policy.rto_target_seconds}秒` : `有效期${assetRecoveryApi.data.policy.drill_valid_days}天`}</em></div>
              </article>
            </div>
            <div className="disaster-coverage-note asset-coverage-note"><HardDrive size={19}/><div><strong>覆盖边界：业务资产，不含程序与远端服务</strong><span>{assetRecoveryApi.data.coverage.message}</span><em>{assetRecoveryApi.data.coverage.categories.length ? `当前快照：${assetRecoveryApi.data.coverage.categories.map((item) => assetCategoryLabel[item] || item).join("、")}` : "完成首个快照后显示实际覆盖类别"}</em></div></div>
            <div className="table-scroll disaster-run-table asset-run-table">
              <table>
                <thead><tr><th>运行</th><th>目标与快照</th><th>资产规模</th><th>存储增量</th><th>耗时</th><th>执行时间</th><th>状态</th><th>操作</th></tr></thead>
                <tbody>
                  {assetRecoveryApi.data.items.map((run) => <tr key={run.id} className="clickable-row" onClick={() => setAssetDetail(run)}>
                    <td><strong>{assetKindLabel[run.kind]}</strong><small className="block">{run.id}</small></td>
                    <td>{run.kind === "asset_backup" ? run.manifest_path || "—" : run.backup_id || "—"}<small className="block code-inline">{run.target_root}</small></td>
                    <td>{run.file_count ? `${run.file_count.toLocaleString("zh-CN")}个文件` : "—"}<small className="block">{run.logical_bytes ? `逻辑 ${formatBytes(run.logical_bytes)} · ${run.unique_objects.toLocaleString("zh-CN")} 对象` : ""}</small></td>
                    <td>{run.stored_bytes ? formatBytes(run.stored_bytes) : "—"}<small className="block">{run.kind === "asset_backup" ? `本次新增 ${formatBytes(run.new_bytes)}` : ""}</small></td>
                    <td>{run.duration_ms ? `${(run.duration_ms / 1000).toFixed(2)}秒` : "—"}</td>
                    <td>{new Date(run.started_at).toLocaleString("zh-CN", { hour12: false })}</td>
                    <td><Status tone={run.status === "成功" ? "green" : run.status === "失败" ? "red" : run.status === "执行中" ? "blue" : "gray"}>{run.status}</Status>{run.error ? <small className="block disaster-run-error">{run.error}</small> : null}</td>
                    <td onClick={(event) => event.stopPropagation()}><div className="row-actions">
                      <Button variant="ghost" icon={<Eye size={14}/>} title="查看运行详情" aria-label={`查看 ${run.id}`} onClick={() => setAssetDetail(run)}/>
                      {run.kind === "asset_backup" && run.status === "成功" ? <><Button variant="ghost" icon={<CheckCircle2 size={14}/>} title="全量复验资产快照" aria-label={`复验 ${run.id}`} disabled={!!assetBusy} onClick={() => void verifyAssetRecoveryBackup(run)}/><Button variant="ghost" icon={<RotateCcw size={14}/>} title="执行资产隔离恢复" aria-label={`演练 ${run.id}`} disabled={!!assetBusy} onClick={() => void runAssetRecoveryDrill(run)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title="删除快照清单" aria-label={`删除 ${run.id}`} disabled={!!assetBusy} onClick={() => void deleteAssetRecoveryBackup(run)}/></> : null}
                    </div></td>
                  </tr>)}
                  {assetRecoveryApi.data.items.length === 0 ? <tr><td colSpan={8}><div className="disaster-empty"><HardDrive size={24}/><strong>还没有业务资产灾备证据</strong><span>保存异盘目标后创建资产快照，再执行全量复验和隔离恢复演练。</span></div></td></tr> : null}
                </tbody>
              </table>
            </div>
          </>}
        </div>
      </>}
    </section>
  );
  const secretContent = (
    <section className="panel user-admin">
      <div className="admin-head">
        <div>
          <h2>密钥管理</h2>
          <p>{secretsApi.data.total} 个平台密钥 · 明文值不可回显</p>
        </div>
        <div className="page-actions">
          <Button
            icon={<RefreshCw size={14} />}
            onClick={() => {
              if (selectedSecret) {
                setSecretDraft({
                  ...secretDraft,
                  value: "",
                  expires_at: selectedSecret.expires_at ?? "",
                });
                setShowSecretRotate(true);
              }
            }}
            disabled={!selectedSecret}
          >
            轮换
          </Button>
          <Button
            variant="danger"
            onClick={() => void disableSecret()}
            disabled={!selectedSecret || selectedSecret.status !== "启用"}
          >
            停用
          </Button>
          <PrimaryCreate onClick={() => setShowSecretCreate(true)}>
            新建密钥
          </PrimaryCreate>
        </div>
      </div>
      {secretsApi.loading ? (
        <InlineState loading />
      ) : secretsApi.data.items.length ? (
        <table>
          <thead>
            <tr>
              <th>密钥引用</th>
              <th>命名空间</th>
              <th>版本</th>
              <th>使用方</th>
              <th>最近使用</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            {secretsApi.data.items.map((row) => (
              <tr
                key={row.id}
                onClick={() => setSelectedSecretId(row.id)}
                className={`clickable-row ${row.id === selectedSecret?.id ? "selected-row" : ""}`}
              >
                <td>
                  <div className="name-cell">
                    <span className="project-icon">
                      <KeyRound size={15} />
                    </span>
                    <p>
                      <strong>{row.name}</strong>
                      <small>{row.ref}</small>
                    </p>
                  </div>
                </td>
                <td>{row.namespace}</td>
                <td>v{row.version}</td>
                <td>{row.usage_count ?? 0} 个接入</td>
                <td>
                  {row.last_used_at
                    ? new Date(row.last_used_at).toLocaleString("zh-CN")
                    : "从未使用"}
                </td>
                <td>
                  <Status tone={row.status === "启用" ? "green" : "gray"}>
                    {row.status}
                  </Status>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <InlineState error="当前平台尚未创建密钥" />
      )}
    </section>
  );
  const accessContent = (
    <section className="panel user-admin access-policy-content">
      <div className="admin-head">
        <div>
          <h2>访问策略</h2>
          <p>统一管理安全基线、生产操作约束与OIDC单点登录</p>
        </div>
        <div className="page-actions">
          <Button
            icon={<Network size={14} />}
            onClick={() => void saveAccessSettings(true)}
            disabled={!oidcDraft.enabled || savingAccess || testingOidc}
          >
            {testingOidc ? "测试中" : "保存并测试OIDC"}
          </Button>
          <Button
            variant="primary"
            onClick={() => void saveAccessSettings()}
            disabled={savingAccess || testingOidc}
          >
            {savingAccess ? "保存中" : "保存策略"}
          </Button>
        </div>
      </div>
      <div className="access-policy-body">
        <section className="policy-section">
          <header>
            <span><ShieldCheck size={18} /></span>
            <div>
              <h3>安全基线</h3>
              <p>约束账号登录、证据导出和外部模型进入生产环境</p>
            </div>
          </header>
          <div className="policy-list">
            <label>
              <span>
                <strong>管理员登录二次验证（可选）</strong>
                <small>默认关闭；仅在有合规要求时，才强制管理员绑定动态验证码</small>
              </span>
              <input
                type="checkbox"
                checked={securityDraft.mfa_required}
                onChange={(event) =>
                  setSecurityDraft({
                    ...securityDraft,
                    mfa_required: event.target.checked,
                  })
                }
              />
            </label>
            <label>
              <span>
                <strong>证据与数据集导出审批</strong>
                <small>敏感视频、截图和标注数据导出前进入审批流</small>
              </span>
              <input
                type="checkbox"
                checked={securityDraft.export_approval}
                onChange={(event) =>
                  setSecurityDraft({
                    ...securityDraft,
                    export_approval: event.target.checked,
                  })
                }
              />
            </label>
            <label className="policy-select-row">
              <span>
                <strong>外部模型准入</strong>
                <small>控制第三方大模型和多模态服务的生产使用方式</small>
              </span>
              <select
                value={securityDraft.external_model_policy}
                onChange={(event) =>
                  setSecurityDraft({
                    ...securityDraft,
                    external_model_policy: event.target.value,
                  })
                }
              >
                <option>审批后允许</option>
                <option>仅测试环境</option>
                <option>禁止接入</option>
              </select>
            </label>
          </div>
        </section>
        <section className="policy-section oidc-section">
          <header>
            <span><KeyRound size={18} /></span>
            <div>
              <h3>OIDC身份提供方</h3>
              <p>支持Authorization Code + PKCE，登录页会按启用状态显示单点登录入口</p>
            </div>
            <Status tone={oidcDraft.enabled ? "green" : "gray"}>
              {oidcDraft.enabled ? "已启用" : "未启用"}
            </Status>
          </header>
          <label className="oidc-enable-row">
            <span>
              <strong>启用企业单点登录</strong>
              <small>启用前建议先保存并完成发现文档测试</small>
            </span>
            <input
              type="checkbox"
              checked={oidcDraft.enabled}
              onChange={(event) =>
                setOidcDraft({ ...oidcDraft, enabled: event.target.checked })
              }
            />
          </label>
          <div className="modal-form two oidc-form">
            <label className="span-two">
              Issuer URL
              <input
                value={oidcDraft.issuer}
                onChange={(event) =>
                  setOidcDraft({ ...oidcDraft, issuer: event.target.value })
                }
                placeholder="https://id.example.com/realms/cvops"
              />
            </label>
            <label>
              Client ID
              <input
                value={oidcDraft.client_id}
                onChange={(event) =>
                  setOidcDraft({ ...oidcDraft, client_id: event.target.value })
                }
                placeholder="cvops-console"
              />
            </label>
            <label>
              客户端密钥引用
              <select
                value={oidcDraft.client_secret_ref}
                onChange={(event) =>
                  setOidcDraft({
                    ...oidcDraft,
                    client_secret_ref: event.target.value,
                  })
                }
              >
                <option value="">无密钥（Public Client）</option>
                {secretsApi.data.items
                  .filter((item) => item.status === "启用")
                  .map((item) => (
                    <option key={item.id} value={item.ref}>
                      {item.ref}
                    </option>
                  ))}
              </select>
            </label>
            <label className="span-two">
              Scopes
              <input
                value={oidcDraft.scopes}
                onChange={(event) =>
                  setOidcDraft({ ...oidcDraft, scopes: event.target.value })
                }
                placeholder="openid profile email"
              />
            </label>
          </div>
          <div className={`oidc-probe ${oidcProbe ? "success" : ""}`}>
            <Network size={16} />
            {oidcProbe ? (
              <p>
                <strong>发现文档连接正常 · {oidcProbe.latency_ms} ms</strong>
                <small title={oidcProbe.authorization_endpoint}>
                  授权端点 {oidcProbe.authorization_endpoint}
                </small>
              </p>
            ) : (
              <p>
                <strong>等待连通性测试</strong>
                <small>测试只读取公开发现文档，不会发起用户登录</small>
              </p>
            )}
          </div>
        </section>
      </div>
    </section>
  );
  const settingsContent = (
    <section className="panel user-admin">
      <div className="admin-head">
        <div>
          <h2>{active}</h2>
          <p>平台级配置修改会写入审计日志</p>
        </div>
        <Button variant="primary" onClick={() => void saveSettings()}>
          保存配置
        </Button>
      </div>
      <div className="modal-body">
        <div className="modal-form two">
          <label>
            平台名称
            <input
              value={settingsApi.data.platform?.name ?? "CV运营管理平台"}
              readOnly
            />
          </label>
          <label>
            默认时区
            <input
              value={settingsApi.data.platform?.timezone ?? "Asia/Shanghai"}
              readOnly
            />
          </label>
          <label>
            证据保留天数
            <input
              type="number"
              value={retention}
              onChange={(event) => setRetention(Number(event.target.value))}
            />
          </label>
          <label>
            外部模型策略
            <input
              value={
                settingsApi.data.security?.external_model_policy ?? "审批后允许"
              }
              readOnly
            />
          </label>
          <label className="span-two">
            说明
            <textarea
              value="本地开发环境保存到SQLite；生产环境迁移至PostgreSQL与Secret Manager。"
              readOnly
            />
          </label>
        </div>
      </div>
    </section>
  );
  const notificationContent = (
    <section className="panel user-admin notification-center-content">
      <div className="admin-head">
        <div>
          <h2>通知渠道</h2>
          <p>企业微信、钉钉、飞书和通用 Webhook · 机器人地址由平台加密托管</p>
        </div>
        <PrimaryCreate onClick={openNotificationCreate}>新增渠道</PrimaryCreate>
      </div>
      <div className="notification-summary-band">
        <article><span>启用渠道</span><strong>{notificationChannelsApi.data.summary.enabled_channels}</strong><small>{notificationChannelsApi.data.total ? `共 ${notificationChannelsApi.data.total} 个` : "仅站内通知"}</small></article>
        <article><span>24小时送达</span><strong>{notificationChannelsApi.data.summary.delivered}</strong><small>{notificationChannelsApi.data.summary.delivery_rate == null ? "暂无外部投递" : `送达率 ${notificationChannelsApi.data.summary.delivery_rate}%`}</small></article>
        <article><span>等待处理</span><strong>{notificationChannelsApi.data.summary.pending + notificationChannelsApi.data.summary.retrying}</strong><small>{notificationChannelsApi.data.summary.retrying} 条等待重试</small></article>
        <article className={notificationChannelsApi.data.summary.failed ? "attention" : ""}><span>24小时失败</span><strong>{notificationChannelsApi.data.summary.failed}</strong><small>{notificationChannelsApi.data.summary.failed ? "可在投递记录中人工重试" : "当前无终态失败"}</small></article>
      </div>
      {!notificationChannelsApi.data.total && !notificationChannelsApi.loading ? (
        <div className="notification-channel-empty">
          <BellRing size={20}/><div><strong>尚未配置外部通知渠道</strong><span>事件派单、复核和审批仍会保留在平台顶部的站内通知中。</span></div>
        </div>
      ) : null}
      {notificationChannelsApi.loading ? <InlineState loading /> : notificationChannelsApi.error ? (
        <InlineState error={notificationChannelsApi.error} problem={notificationChannelsApi.problem} onRetry={() => void notificationChannelsApi.reload()} />
      ) : notificationChannelsApi.data.total ? (
        <div className="notification-table-scroll notification-channel-table">
          <table>
            <thead><tr><th>渠道</th><th>机器人地址</th><th>外发规则</th><th>24小时结果</th><th>最近测试</th><th>状态</th><th>操作</th></tr></thead>
            <tbody>{notificationChannelsApi.data.items.map((channel) => (
              <tr key={channel.id}>
                <td><strong>{channel.name}</strong><small className="block">{channel.provider_label} · {channel.id}</small></td>
                <td><code className="notification-endpoint">{channel.endpoint_masked}</code><small className="block">{channel.has_webhook ? "凭据已托管" : "未配置凭据"}</small></td>
                <td><strong>{channel.min_severity}及以上</strong><small className="block">{channel.notification_types.length ? channel.notification_types.join("、") : "全部通知类型"}</small></td>
                <td><strong>{channel.delivery_stats.delivered} 送达 / {channel.delivery_stats.failed} 失败</strong><small className="block">{channel.delivery_stats.delivery_rate == null ? "暂无结果" : `送达率 ${channel.delivery_stats.delivery_rate}%`}</small></td>
                <td>{channel.last_tested_at ? new Date(channel.last_tested_at).toLocaleString("zh-CN", { hour12: false }) : "未测试"}<small className={`block notification-test-state ${channel.last_test_status}`}>{channel.last_test_status ? channel.last_test_status === "delivered" ? "测试送达" : channel.last_error || "测试未送达" : "—"}</small></td>
                <td><Status tone={channel.enabled ? "green" : "gray"}>{channel.status}</Status></td>
                <td><div className="notification-row-actions">
                  <Button variant="ghost" icon={<Send size={14}/>} disabled={!channel.enabled || Boolean(notificationBusy)} onClick={() => void testNotificationChannel(channel)}>测试</Button>
                  <Button variant="ghost" icon={<Pencil size={14}/>} disabled={Boolean(notificationBusy)} onClick={() => openNotificationEdit(channel)}>编辑</Button>
                  <Button variant="ghost" icon={<Power size={14}/>} disabled={Boolean(notificationBusy)} onClick={() => void toggleNotificationChannel(channel)}>{channel.enabled ? "停用" : "启用"}</Button>
                  <Button variant="ghost" icon={<Trash2 size={14}/>} disabled={Boolean(notificationBusy)} onClick={() => void deleteNotificationChannel(channel)}>删除</Button>
                </div></td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : null}
      <div className="notification-delivery-head">
        <div><h3>投递记录</h3><p>按消息查看请求次数、回执、失败原因和下一次重试时间</p></div>
        <div>
          <select aria-label="投递状态" value={deliveryStatusFilter} onChange={(event) => setDeliveryStatusFilter(event.target.value)}>
            <option value="">全部状态</option><option value="pending">待投递</option><option value="sending">投递中</option><option value="retrying">等待重试</option><option value="delivered">已送达</option><option value="failed">投递失败</option><option value="cancelled">已取消</option>
          </select>
          <Button icon={<RefreshCw size={14}/>} disabled={notificationDeliveriesApi.loading} onClick={() => void notificationDeliveriesApi.reload({ silent: true })}>刷新记录</Button>
        </div>
      </div>
      {notificationDeliveriesApi.loading && !notificationDeliveriesApi.data.items.length ? <InlineState loading /> : notificationDeliveriesApi.error ? (
        <InlineState error={notificationDeliveriesApi.error} problem={notificationDeliveriesApi.problem} onRetry={() => void notificationDeliveriesApi.reload()} />
      ) : notificationDeliveriesApi.data.items.length ? (
        <div className="notification-table-scroll notification-delivery-table">
          <table>
            <thead><tr><th>消息</th><th>渠道</th><th>状态</th><th>尝试</th><th>HTTP</th><th>最后处理</th><th>操作</th></tr></thead>
            <tbody>{notificationDeliveriesApi.data.items.map((delivery) => (
              <tr key={delivery.id}>
                <td><strong>{delivery.title}</strong><small className="block" title={delivery.message}>{delivery.notification_type} · {delivery.severity} · {delivery.entity_id || "通道测试"}</small></td>
                <td>{delivery.channel_name}<small className="block">{delivery.provider_label}</small></td>
                <td><Status tone={deliveryTone(delivery.status)}>{delivery.status_label}</Status>{delivery.error ? <small className="block notification-delivery-error" title={delivery.error}>{delivery.error}</small> : null}</td>
                <td>{delivery.attempt_count} / {delivery.max_attempts}<small className="block">{delivery.next_attempt_at ? `${new Date(delivery.next_attempt_at).toLocaleString("zh-CN", { hour12: false })} 重试` : "无待执行重试"}</small></td>
                <td>{delivery.http_status ?? "—"}</td>
                <td>{new Date(delivery.last_attempt_at || delivery.created_at).toLocaleString("zh-CN", { hour12: false })}</td>
                <td><div className="notification-row-actions compact"><Button variant="ghost" icon={<Eye size={14}/>} disabled={Boolean(notificationBusy)} onClick={() => void openNotificationDelivery(delivery)}>详情</Button>{delivery.status === "failed" || delivery.status === "retrying" || delivery.status === "cancelled" ? <Button variant="ghost" icon={<RefreshCw size={14}/>} disabled={Boolean(notificationBusy)} onClick={() => void retryNotificationDelivery(delivery)}>重试</Button> : null}</div></td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : <div className="notification-delivery-empty">当前筛选条件下没有外部投递记录</div>}
    </section>
  );
  const workOrderContent = (
    <section className="panel user-admin notification-center-content work-order-center-content">
      <div className="admin-head">
        <div>
          <h2>工单系统</h2>
          <p>事件派单、处置、复核和 SLA 升级自动同步到第三方工单平台</p>
        </div>
        <PrimaryCreate onClick={openWorkOrderCreate}>新增连接器</PrimaryCreate>
      </div>
      <div className="notification-summary-band">
        <article><span>启用连接器</span><strong>{workOrderConnectorsApi.data.summary.enabled_connectors}</strong><small>共 {workOrderConnectorsApi.data.total} 个</small></article>
        <article><span>已同步</span><strong>{workOrderConnectorsApi.data.summary.delivered}</strong><small>包含建单和状态更新</small></article>
        <article><span>等待处理</span><strong>{workOrderConnectorsApi.data.summary.pending + workOrderConnectorsApi.data.summary.retrying}</strong><small>{workOrderConnectorsApi.data.summary.retrying} 条等待重试</small></article>
        <article className={workOrderConnectorsApi.data.summary.failed ? "attention" : ""}><span>同步失败</span><strong>{workOrderConnectorsApi.data.summary.failed}</strong><small>{workOrderConnectorsApi.data.summary.failed ? "可在下方查看原因并重试" : "当前无终态失败"}</small></article>
      </div>
      {!workOrderConnectorsApi.data.total && !workOrderConnectorsApi.loading ? (
        <div className="notification-channel-empty">
          <ClipboardList size={20}/><div><strong>尚未连接第三方工单系统</strong><span>平台内部派单和闭环不受影响；配置连接器后，新流转动作会异步外发。</span></div>
        </div>
      ) : null}
      {workOrderConnectorsApi.loading ? <InlineState loading /> : workOrderConnectorsApi.error ? (
        <InlineState error={workOrderConnectorsApi.error} problem={workOrderConnectorsApi.problem} onRetry={() => void workOrderConnectorsApi.reload()} />
      ) : workOrderConnectorsApi.data.total ? (
        <div className="notification-table-scroll work-order-connector-table">
          <table>
            <thead><tr><th>工单系统</th><th>建单接口</th><th>鉴权</th><th>方法</th><th>同步结果</th><th>最近测试</th><th>操作</th></tr></thead>
            <tbody>{workOrderConnectorsApi.data.items.map((connector) => (
              <tr key={connector.id}>
                <td><strong>{connector.name}</strong><small className="block">{connector.provider_label} · {connector.id}</small><Status tone={connector.enabled ? "green" : "gray"}>{connector.status}</Status></td>
                <td><code className="work-order-endpoint" title={connector.endpoint}>{connector.endpoint}</code><small className="block">{connector.has_credential ? "鉴权凭据已加密托管" : "无需鉴权"}</small></td>
                <td><strong>{connector.auth_mode === "none" ? "无鉴权" : connector.auth_mode === "bearer" ? "Bearer Token" : connector.auth_mode === "basic" ? "Basic" : connector.header_name}</strong><small className="block">{connector.auth_mode === "basic" ? connector.username : connector.ticket_id_field}</small></td>
                <td><strong>{connector.create_method} 建单</strong><small className="block">{connector.update_method} 更新</small></td>
                <td><strong>{connector.stats?.delivered ?? 0} 成功 / {connector.stats?.failed ?? 0} 失败</strong><small className="block">等待 {(connector.stats?.pending ?? 0) + (connector.stats?.retrying ?? 0)}</small></td>
                <td>{connector.last_tested_at ? new Date(connector.last_tested_at).toLocaleString("zh-CN", { hour12: false }) : "未测试"}<small className={`block notification-test-state ${connector.last_test_status}`}>{connector.last_test_status ? connector.last_test_status === "delivered" ? "返回字段有效" : connector.last_error || "测试未通过" : "—"}</small></td>
                <td><div className="notification-row-actions">
                  <Button variant="ghost" icon={<Send size={14}/>} disabled={!connector.enabled || Boolean(workOrderBusy)} onClick={() => void testWorkOrderConnector(connector)}>测试建单</Button>
                  <Button variant="ghost" icon={<Pencil size={14}/>} disabled={Boolean(workOrderBusy)} onClick={() => openWorkOrderEdit(connector)}>编辑</Button>
                  <Button variant="ghost" icon={<Power size={14}/>} disabled={Boolean(workOrderBusy)} onClick={() => void toggleWorkOrderConnector(connector)}>{connector.enabled ? "停用" : "启用"}</Button>
                  <Button variant="ghost" icon={<Trash2 size={14}/>} disabled={Boolean(workOrderBusy)} onClick={() => void deleteWorkOrderConnector(connector)}>删除</Button>
                </div></td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : null}
      <div className="notification-delivery-head">
        <div><h3>同步记录</h3><p>请求快照、外部单号、HTTP 回执和失败重试集中留痕</p></div>
        <div>
          <select aria-label="工单同步状态" value={workOrderStatusFilter} onChange={(event) => setWorkOrderStatusFilter(event.target.value)}>
            <option value="">全部状态</option><option value="pending">待同步</option><option value="sending">同步中</option><option value="retrying">等待重试</option><option value="delivered">已同步</option><option value="failed">同步失败</option><option value="cancelled">已取消</option>
          </select>
          <Button icon={<RefreshCw size={14}/>} disabled={workOrderSyncsApi.loading} onClick={() => void workOrderSyncsApi.reload({ silent: true })}>刷新记录</Button>
        </div>
      </div>
      {workOrderSyncsApi.loading && !workOrderSyncsApi.data.items.length ? <InlineState loading /> : workOrderSyncsApi.error ? (
        <InlineState error={workOrderSyncsApi.error} problem={workOrderSyncsApi.problem} onRetry={() => void workOrderSyncsApi.reload()} />
      ) : workOrderSyncsApi.data.items.length ? (
        <div className="notification-table-scroll work-order-sync-table">
          <table>
            <thead><tr><th>事件 / 内部工单</th><th>外部系统</th><th>同步动作</th><th>外部单号</th><th>状态</th><th>尝试</th><th>操作</th></tr></thead>
            <tbody>{workOrderSyncsApi.data.items.map((sync) => (
              <tr key={sync.id}>
                <td><strong>{sync.event_id || "连接测试"}</strong><small className="block">{sync.internal_work_order_id || sync.id}</small></td>
                <td>{sync.connector_name}<small className="block">{sync.provider_label}</small></td>
                <td>{sync.operation_label}<small className="block">{new Date(sync.created_at).toLocaleString("zh-CN", { hour12: false })}</small></td>
                <td>{sync.remote_ticket_id || "—"}{sync.remote_ticket_url ? <a className="work-order-external-link" href={sync.remote_ticket_url} target="_blank" rel="noreferrer" title="打开外部工单"><ExternalLink size={13}/></a> : null}</td>
                <td><Status tone={workOrderTone(sync.status)}>{sync.status_label}</Status>{sync.error ? <small className="block notification-delivery-error" title={sync.error}>{sync.error}</small> : null}</td>
                <td>{sync.attempt_count} / {sync.max_attempts}<small className="block">HTTP {sync.http_status ?? "—"}</small></td>
                <td><div className="notification-row-actions compact"><Button variant="ghost" icon={<Eye size={14}/>} disabled={Boolean(workOrderBusy)} onClick={() => void openWorkOrderSync(sync)}>详情</Button>{sync.status !== "delivered" && sync.status !== "sending" ? <Button variant="ghost" icon={<RefreshCw size={14}/>} disabled={Boolean(workOrderBusy)} onClick={() => void retryWorkOrderSync(sync)}>{sync.status === "pending" ? "立即同步" : "重试"}</Button> : null}</div></td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : <div className="notification-delivery-empty">尚无外部工单同步记录</div>}
    </section>
  );
  const integrationContent = (
    <section className="panel user-admin">
      <div className="admin-head">
        <div>
          <h2>接入配置</h2>
          <p>视频、模型、存储、消息和标注平台连接器 · 支持真实网络探测</p>
        </div>
        <PrimaryCreate onClick={() => setShowIntegrationCreate(true)}>
          新增接入
        </PrimaryCreate>
      </div>
      {integrationApi.loading ? (
        <InlineState loading />
      ) : (
        <table>
          <thead>
            <tr>
              <th>名称</th>
              <th>类型/提供方</th>
              <th>接入地址</th>
              <th>密钥引用</th>
              <th>状态</th>
              <th>最近探测</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {integrationApi.data.items.map((row) => (
              <tr key={row.id}>
                <td>
                  <strong>{row.name}</strong>
                  <small className="block">{row.id}</small>
                </td>
                <td>
                  {row.kind}
                  <small className="block">{row.provider}</small>
                </td>
                <td>{row.endpoint}</td>
                <td>{row.secret_ref || "无需密钥"}</td>
                <td>
                  <Status
                    tone={
                      row.status === "配置有效" || row.status === "已连接"
                        ? "green"
                        : row.status === "连接失败"
                          ? "red"
                          : "amber"
                    }
                  >
                    {row.status}
                  </Status>
                  {row.last_error ? (
                    <small
                      className="block integration-error"
                      title={row.last_error}
                    >
                      {row.last_error}
                    </small>
                  ) : null}
                </td>
                <td>
                  {row.last_tested_at
                    ? new Date(row.last_tested_at).toLocaleString("zh-CN")
                    : "未测试"}
                  <small className="block">
                    {row.latency_ms != null ? `${row.latency_ms} ms` : "—"}
                  </small>
                </td>
                <td>
                  <Button
                    variant="ghost"
                    onClick={() => void testIntegration(row.id)}
                  >
                    连通性测试
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
  return (
    <div className="page system-page">
      <Notice message={notice} tone={noticeTone} />
      <PageHeader
        title="系统管理"
        description="管理组织、权限、密钥、审计和平台级配置"
      />
      {usersApi.error ? (
        <InlineState
          error={usersApi.error}
          onRetry={() => void usersApi.reload()}
        />
      ) : null}
      <div className={`system-layout ${active === "用户与角色" ? "" : "system-layout-wide"}`}>
        <aside className="panel settings-nav">
          {items.map(([name, Icon]) => (
            <button
              key={name}
              className={active === name ? "active" : ""}
              onClick={() => selectSection(name)}
            >
              <Icon size={17} />
              {name}
            </button>
          ))}
        </aside>
        {active === "用户与角色"
          ? userContent
          : active === "管理空间"
            ? managementSpaceContent
            : active === "访问策略"
              ? accessContent
            : active === "密钥管理"
              ? secretContent
              : active === "审计日志"
                ? auditContent
                : active === "导出审批"
                  ? exportApprovalContent
                  : active === "灾备演练"
                    ? disasterRecoveryContent
                    : active === "接入配置"
                      ? integrationContent
                      : active === "通知渠道"
                        ? notificationContent
                        : active === "工单系统"
                          ? workOrderContent
                      : settingsContent}
        {active === "用户与角色" ? <aside className="panel role-panel">
          <div className="panel-header">
            <div>
              <h2>角色分布</h2>
              <p>按当前启用用户</p>
            </div>
          </div>
          <div className="role-chart">
            <Donut
              value={
                usersApi.data.total
                  ? Math.round(
                      (usersApi.data.items.filter(
                        (item) => item.status === "启用",
                      ).length /
                        usersApi.data.total) *
                        100,
                    )
                  : 0
              }
              color="#7b61d1"
              label="启用用户"
            />
          </div>
          {platformRoles.map((role, i) => (
            <div className="role-row" key={role}>
              <i className={`r-${i}`} />
              <span>{role}</span>
              <strong>
                {
                  usersApi.data.items.filter((item) => item.role === role)
                    .length
                }
              </strong>
            </div>
          ))}
        </aside> : null}
      </div>
      {showUserDetail && userDetail ? (
        <Modal
          title="用户详情"
          description={`${userDetail.name} · ${userDetail.id}`}
          onClose={() => setShowUserDetail(false)}
          footer={<><Button onClick={() => setShowUserDetail(false)}>关闭</Button><Button variant="primary" icon={<Pencil size={14}/>} onClick={() => { setShowUserDetail(false); openUserEdit(userDetail) }}>编辑用户</Button></>}
        >
          <div className="user-detail-grid">
            <dl>
              <div><dt>姓名</dt><dd>{userDetail.name}</dd></div>
              <div><dt>登录账号</dt><dd>{userDetail.email}</dd></div>
              <div><dt>所属组织</dt><dd>{userDetail.org}</dd></div>
              <div><dt>平台角色</dt><dd>{userDetail.role}</dd></div>
              <div><dt>账号状态</dt><dd>{userDetail.status}</dd></div>
              <div><dt>动态验证码</dt><dd>{userDetail.mfa ? "已启用" : "未启用"}</dd></div>
              <div><dt>认证方式</dt><dd>{userDetail.auth_provider === "local" ? "账号密码" : userDetail.auth_provider || "未记录"}</dd></div>
              <div><dt>最近登录</dt><dd>{userDetail.last_login || "从未登录"}</dd></div>
              <div><dt>创建时间</dt><dd>{userDetail.created_at ? new Date(userDetail.created_at).toLocaleString("zh-CN", {hour12:false}) : "未记录"}</dd></div>
              <div><dt>最近更新</dt><dd>{userDetail.updated_at ? new Date(userDetail.updated_at).toLocaleString("zh-CN", {hour12:false}) : "未记录"}</dd></div>
            </dl>
            <div className="user-retention-note"><ShieldCheck size={18}/><span><strong>账号采用停用，不物理删除</strong><small>停用会撤销登录会话，但保留操作审计、派单责任和历史记录；系统始终保留至少一个启用的平台管理员。</small></span></div>
          </div>
        </Modal>
      ) : null}
      {showUserEdit && selected ? (
        <Modal
          title="编辑平台用户"
          description={`${selected.email} · 修改角色或停用状态后会撤销旧登录会话`}
          onClose={() => !userBusy && setShowUserEdit(false)}
          footer={<><Button disabled={userBusy} onClick={() => setShowUserEdit(false)}>取消</Button><Button variant="primary" disabled={userBusy} onClick={() => void saveUserEdit()}>{userBusy ? "保存中…" : "保存修改"}</Button></>}
        >
          <div className="modal-form two user-edit-form">
            <label>姓名<input value={userEditDraft.name} onChange={(event) => setUserEditDraft({...userEditDraft,name:event.target.value})}/></label>
            <label>登录账号<input value={selected.email} disabled/><small>登录账号创建后不可修改</small></label>
            <label>所属组织<input value={userEditDraft.org} onChange={(event) => setUserEditDraft({...userEditDraft,org:event.target.value})}/></label>
            <label>平台角色<select value={userEditDraft.role} onChange={(event) => setUserEditDraft({...userEditDraft,role:event.target.value})}>{platformRoles.map((role)=><option key={role}>{role}</option>)}</select></label>
            <label>账号状态<select value={userEditDraft.status} onChange={(event) => setUserEditDraft({...userEditDraft,status:event.target.value})}><option>启用</option><option>已停用</option></select><small>停用会撤销该账号的全部登录会话</small></label>
            <div className="user-edit-safety"><LockKeyhole size={17}/><span>不能停用当前登录账号，也不能停用或降级最后一个平台管理员。</span></div>
          </div>
        </Modal>
      ) : null}
      {showCreate ? (
        <Modal
          title="添加平台用户"
          description="创建后可按角色限制操作权限和视频点位范围"
          onClose={() => setShowCreate(false)}
          footer={
            <>
              <Button onClick={() => setShowCreate(false)}>取消</Button>
              <Button variant="primary" onClick={() => void createUser()}>
                添加用户
              </Button>
            </>
          }
        >
          <div className="modal-form two">
            <label>
              姓名
              <input
                value={draft.name}
                onChange={(event) =>
                  setDraft({ ...draft, name: event.target.value })
                }
              />
            </label>
            <label>
              邮箱
              <input
                type="email"
                value={draft.email}
                onChange={(event) =>
                  setDraft({ ...draft, email: event.target.value })
                }
              />
            </label>
            <label className="span-two">
              临时密码
              <input
                type="password"
                autoComplete="new-password"
                value={draft.password}
                onChange={(event) =>
                  setDraft({ ...draft, password: event.target.value })
                }
                placeholder="至少10位"
              />
            </label>
            <label>
              所属组织
              <input
                value={draft.org}
                onChange={(event) =>
                  setDraft({ ...draft, org: event.target.value })
                }
              />
            </label>
            <label>
              角色
              <select
                value={draft.role}
                onChange={(event) =>
                  setDraft({ ...draft, role: event.target.value })
                }
              >
                {platformRoles.map((role) => <option key={role}>{role}</option>)}
              </select>
            </label>
            <label className="span-two">
              <input
                type="checkbox"
                checked={draft.mfa}
                onChange={(event) =>
                  setDraft({ ...draft, mfa: event.target.checked })
                }
              />{" "}
              要求该账号首次登录后绑定动态验证码
            </label>
          </div>
        </Modal>
      ) : null}
      {exportDecision ? <Modal
        title={`${exportDecision.decision === "approve" ? "批准" : "驳回"}导出申请`}
        description={`${exportDecision.item.id} · ${exportDecision.item.requested_by_name} · ${exportDecision.item.row_count}行`}
        onClose={() => !exportBusy && setExportDecision(null)}
        footer={<><Button disabled={!!exportBusy} onClick={() => setExportDecision(null)}>取消</Button><Button variant={exportDecision.decision === "approve" ? "primary" : "danger"} disabled={!!exportBusy || (exportDecision.decision === "reject" && !exportReviewNote.trim())} onClick={() => void reviewExport()}>{exportBusy ? "处理中…" : exportDecision.decision === "approve" ? "确认批准" : "确认驳回"}</Button></>}
      >
        <div className="export-review-dialog">
          <div className="export-review-facts"><div><span>导出模块</span><strong>{exportDecision.item.resource_label}</strong></div><div><span>文件</span><strong>{exportDecision.item.filename}</strong></div><div><span>数据范围</span><strong>{exportDecision.item.row_count}行 / {exportDecision.item.fields.length}字段</strong></div><div><span>内容哈希</span><code>{shortHash(exportDecision.item.content_sha256)}</code></div></div>
          <label>审批意见<textarea value={exportReviewNote} onChange={(event) => setExportReviewNote(event.target.value)} maxLength={1000} placeholder={exportDecision.decision === "approve" ? "可选：记录数据范围与用途核对结论" : "必填：说明驳回原因"}/></label>
          <p>{exportDecision.decision === "approve" ? "批准后只有申请人能在7天内获取一次性令牌并下载；管理员不能代下载。" : "驳回后服务端立即清除待导出内容，只保留字段、行数和SHA-256审计证据。"}</p>
        </div>
      </Modal> : null}
      {exportDetail ? <Modal
        title={`导出申请 ${exportDetail.id}`}
        description={`${exportDetail.resource_label} · ${exportDetail.requested_by_name}`}
        onClose={() => setExportDetail(null)}
        footer={<Button onClick={() => setExportDetail(null)}>关闭</Button>}
      >
        <div className="export-detail-grid">
          <div className="export-detail-status"><Status tone={exportTone(exportDetail.status)}>{exportDetail.status}</Status><span>{exportDetail.download_ready ? "等待申请人一次性下载" : "当前不可下载"}</span></div>
          <dl><div><dt>申请时间</dt><dd>{new Date(exportDetail.requested_at).toLocaleString("zh-CN", { hour12: false })}</dd></div><div><dt>申请人</dt><dd>{exportDetail.requested_by_name}</dd></div><div><dt>文件</dt><dd>{exportDetail.filename}</dd></div><div><dt>数据范围</dt><dd>{exportDetail.row_count} 行 / {exportDetail.fields.length} 字段 / {formatBytes(exportDetail.byte_size)}</dd></div><div className="span-two"><dt>用途</dt><dd>{exportDetail.reason}</dd></div><div><dt>审批人</dt><dd>{exportDetail.reviewer_name || "尚未审批"}</dd></div><div><dt>审批时间</dt><dd>{exportDetail.reviewed_at ? new Date(exportDetail.reviewed_at).toLocaleString("zh-CN", { hour12: false }) : "—"}</dd></div><div className="span-two"><dt>审批意见</dt><dd>{exportDetail.review_note || "—"}</dd></div></dl>
          <section><h3>导出字段</h3><div className="export-field-list">{exportDetail.fields.map((field) => <span key={field}>{field}</span>)}</div></section>
          <section><h3>内容 SHA-256</h3><code className="export-full-hash">{exportDetail.content_sha256}</code></section>
        </div>
      </Modal> : null}
      {disasterDetail ? (
        <Modal
          title={`${disasterKindLabel[disasterDetail.kind]} · ${disasterDetail.id}`}
          description="运行证据不可编辑；删除备份文件也会保留本记录与审计日志"
          onClose={() => setDisasterDetail(null)}
          footer={<Button onClick={() => setDisasterDetail(null)}>关闭</Button>}
        >
          <div className="disaster-run-detail">
            <dl>
              <div><dt>状态</dt><dd><Status tone={disasterDetail.status === "成功" ? "green" : disasterDetail.status === "失败" ? "red" : "gray"}>{disasterDetail.status}</Status></dd></div>
              <div><dt>来源备份</dt><dd>{disasterDetail.backup_id || "本次创建"}</dd></div>
              <div><dt>文件</dt><dd>{disasterDetail.filename || "无持久文件"}</dd></div>
              <div><dt>数据规模</dt><dd>{disasterDetail.table_count} 张表 / {disasterDetail.row_count} 行</dd></div>
              <div><dt>文件大小</dt><dd>{disasterDetail.size_bytes ? formatBytes(disasterDetail.size_bytes) : "—"}</dd></div>
              <div><dt>完整性</dt><dd>{disasterDetail.integrity_check || "—"}</dd></div>
              <div><dt>耗时</dt><dd>{disasterDetail.duration_ms ? `${(disasterDetail.duration_ms / 1000).toFixed(2)} 秒` : "—"}</dd></div>
              <div><dt>执行人</dt><dd>{disasterDetail.initiated_by}</dd></div>
              <div className="span-two"><dt>SHA-256</dt><dd className="code-value">{disasterDetail.sha256 || "—"}</dd></div>
              <div className="span-two"><dt>错误</dt><dd>{disasterDetail.error || "无"}</dd></div>
            </dl>
            <section><h3>校验明细 JSON</h3><pre>{JSON.stringify(disasterDetail.details, null, 2)}</pre></section>
          </div>
        </Modal>
      ) : null}
      {assetDetail ? (
        <Modal
          title={`${assetKindLabel[assetDetail.kind]} · ${assetDetail.id}`}
          description="Manifest、SHA-256、文件计数和恢复结果均作为只读运行证据保留"
          onClose={() => setAssetDetail(null)}
          footer={<Button onClick={() => setAssetDetail(null)}>关闭</Button>}
        >
          <div className="disaster-run-detail">
            <dl>
              <div><dt>状态</dt><dd><Status tone={assetDetail.status === "成功" ? "green" : assetDetail.status === "失败" ? "red" : "gray"}>{assetDetail.status}</Status></dd></div>
              <div><dt>来源快照</dt><dd>{assetDetail.backup_id || "本次创建"}</dd></div>
              <div className="span-two"><dt>目标目录</dt><dd className="code-value">{assetDetail.target_root || "—"}</dd></div>
              <div className="span-two"><dt>Manifest</dt><dd className="code-value">{assetDetail.manifest_path || "无持久清单"}</dd></div>
              <div><dt>文件规模</dt><dd>{assetDetail.file_count.toLocaleString("zh-CN")} 个 / 逻辑 {formatBytes(assetDetail.logical_bytes)}</dd></div>
              <div><dt>内容对象</dt><dd>{assetDetail.unique_objects.toLocaleString("zh-CN")} 个 / 实际 {formatBytes(assetDetail.stored_bytes)}</dd></div>
              <div><dt>本次新增</dt><dd>{assetDetail.new_objects.toLocaleString("zh-CN")} 个 / {formatBytes(assetDetail.new_bytes)}</dd></div>
              <div><dt>耗时</dt><dd>{assetDetail.duration_ms ? `${(assetDetail.duration_ms / 1000).toFixed(2)} 秒` : "—"}</dd></div>
              <div><dt>执行人</dt><dd>{assetDetail.initiated_by}</dd></div>
              <div><dt>完成时间</dt><dd>{assetDetail.completed_at ? new Date(assetDetail.completed_at).toLocaleString("zh-CN", { hour12: false }) : "—"}</dd></div>
              <div className="span-two"><dt>Manifest SHA-256</dt><dd className="code-value">{assetDetail.manifest_sha256 || "—"}</dd></div>
              <div className="span-two"><dt>错误</dt><dd>{assetDetail.error || "无"}</dd></div>
            </dl>
            <section><h3>运行明细 JSON</h3><pre>{JSON.stringify(assetDetail.details, null, 2)}</pre></section>
          </div>
        </Modal>
      ) : null}
      {auditDetail ? (
        <Modal
          title={`审计记录 #${auditDetail.id}`}
          description={`${auditDetail.actor} · ${auditDetail.request_id}`}
          onClose={() => setAuditDetail(null)}
          footer={<Button onClick={() => setAuditDetail(null)}>关闭</Button>}
        >
          <div className="audit-detail-grid">
            <div className={`audit-detail-integrity ${auditIntegrityApi.data.status}`}>
              <ShieldCheck size={18}/>
              <span><strong>{auditIntegrityApi.data.status === "verified" ? "当前全链校验通过" : auditIntegrityApi.data.status === "broken" ? "当前全链存在异常" : "尚无完整性结论"}</strong><small>SHA-256 链版本 v{auditDetail.chain_version} · {shortHash(auditDetail.entry_hash)}</small></span>
            </div>
            <dl>
              <div><dt>记录时间</dt><dd>{new Date(auditDetail.created_at).toLocaleString("zh-CN", { hour12: false })}</dd></div>
              <div><dt>执行结果</dt><dd><Status tone={auditDetail.result === "success" ? "green" : "red"}>{auditDetail.result === "success" ? "成功" : "失败"}</Status></dd></div>
              <div><dt>操作者</dt><dd>{auditDetail.actor}</dd></div>
              <div><dt>业务对象</dt><dd>{auditDetail.entity_type} · {auditDetail.entity_id}</dd></div>
              <div><dt>请求方法</dt><dd>{auditDetail.request_method || "SYSTEM"}</dd></div>
              <div><dt>来源地址</dt><dd>{auditDetail.client_ip || "unknown"}</dd></div>
              <div className="span-two"><dt>请求路径</dt><dd className="code-value">{auditDetail.request_path || "后台任务"}</dd></div>
              <div className="span-two"><dt>请求 ID</dt><dd className="code-value">{auditDetail.request_id}</dd></div>
              <div className="span-two"><dt>User-Agent</dt><dd>{auditDetail.user_agent || "后台任务未提供"}</dd></div>
              <div className="span-two"><dt>错误码</dt><dd>{auditDetail.error_code || "无"}</dd></div>
            </dl>
            <section className="audit-hash-chain">
              <h3>哈希链</h3>
              <label>前序哈希<code>{auditDetail.previous_hash || "GENESIS"}</code></label>
              <label>记录哈希<code>{auditDetail.entry_hash}</code></label>
            </section>
            <div className="audit-change-grid">
              <section><h3>变更前</h3><pre>{JSON.stringify(auditDetail.before, null, 2)}</pre></section>
              <section><h3>变更后</h3><pre>{JSON.stringify(auditDetail.after, null, 2)}</pre></section>
            </div>
            <section><h3>操作详情 JSON</h3><pre>{JSON.stringify(auditDetail.details, null, 2)}</pre></section>
          </div>
        </Modal>
      ) : null}
      {showNotificationEditor ? (
        <Modal
          title={editingNotificationChannel ? "编辑通知渠道" : "新增通知渠道"}
          description={editingNotificationChannel ? `${editingNotificationChannel.provider_label} · ${editingNotificationChannel.endpoint_masked}` : "直接粘贴群机器人的完整 Webhook 地址"}
          onClose={() => !notificationBusy && setShowNotificationEditor(false)}
          footer={<><Button disabled={Boolean(notificationBusy)} onClick={() => setShowNotificationEditor(false)}>取消</Button><Button variant="primary" disabled={Boolean(notificationBusy)} onClick={() => void saveNotificationChannel()}>{notificationBusy ? "保存中…" : editingNotificationChannel ? "保存修改" : "创建渠道"}</Button></>}
        >
          <div className="modal-form two notification-channel-form">
            <label>渠道名称<input value={notificationDraft.name} onChange={(event) => setNotificationDraft({ ...notificationDraft, name: event.target.value })} placeholder="例如：企业微信火情处置群" /></label>
            <label>平台<select value={notificationDraft.provider} onChange={(event) => setNotificationDraft({ ...notificationDraft, provider: event.target.value as NotificationProvider })}>{Object.entries(notificationProviderLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
            <label className="span-two">机器人 Webhook<input type="password" autoComplete="new-password" value={notificationDraft.webhook_url} onChange={(event) => setNotificationDraft({ ...notificationDraft, webhook_url: event.target.value })} placeholder={editingNotificationChannel ? "留空保留当前地址，填写新地址会自动轮换" : "https://..."}/><small>完整地址仅加密保存，列表和审计不会显示机器人令牌。</small></label>
            <label>最低严重级别<select value={notificationDraft.min_severity} onChange={(event) => setNotificationDraft({ ...notificationDraft, min_severity: event.target.value as typeof notificationDraft.min_severity })}><option value="信息">信息及以上</option><option value="低">低及以上</option><option value="中">中及以上</option><option value="高">仅高</option></select></label>
            <label>失败重试次数<select value={notificationDraft.max_attempts} onChange={(event) => setNotificationDraft({ ...notificationDraft, max_attempts: Number(event.target.value) })}><option value={1}>不自动重试</option><option value={2}>最多2次</option><option value={3}>最多3次</option><option value={4}>最多4次</option><option value={5}>最多5次</option></select></label>
            <label>单次超时（秒）<input type="number" min={1} max={15} value={notificationDraft.timeout_seconds} onChange={(event) => setNotificationDraft({ ...notificationDraft, timeout_seconds: Number(event.target.value) })}/></label>
            <label className="notification-enabled-toggle"><input type="checkbox" checked={notificationDraft.enabled} onChange={(event) => setNotificationDraft({ ...notificationDraft, enabled: event.target.checked })}/><span>创建后立即启用</span></label>
            <fieldset className="span-two notification-type-options"><legend>外发通知类型</legend><small>不选择表示所有站内通知都外发。</small><div>{notificationTypeOptions.map((type) => <label key={type}><input type="checkbox" checked={notificationDraft.notification_types.includes(type)} onChange={() => toggleNotificationType(type)}/><span>{type}</span></label>)}</div></fieldset>
          </div>
        </Modal>
      ) : null}
      {notificationDeliveryDetail ? (
        <Modal
          title="通知投递详情"
          description={`${notificationDeliveryDetail.channel_name} · ${notificationDeliveryDetail.id}`}
          onClose={() => setNotificationDeliveryDetail(null)}
          footer={<><Button onClick={() => setNotificationDeliveryDetail(null)}>关闭</Button>{notificationDeliveryDetail.status === "failed" || notificationDeliveryDetail.status === "retrying" || notificationDeliveryDetail.status === "cancelled" ? <Button variant="primary" icon={<RefreshCw size={14}/>} disabled={Boolean(notificationBusy)} onClick={() => void retryNotificationDelivery(notificationDeliveryDetail)}>立即重试</Button> : null}</>}
        >
          <div className="notification-delivery-detail">
            <div className="notification-delivery-state"><Status tone={deliveryTone(notificationDeliveryDetail.status)}>{notificationDeliveryDetail.status_label}</Status><span>{notificationDeliveryDetail.provider_label} · {notificationDeliveryDetail.endpoint_masked}</span></div>
            <dl>
              <div><dt>通知类型</dt><dd>{notificationDeliveryDetail.notification_type}</dd></div>
              <div><dt>严重级别</dt><dd>{notificationDeliveryDetail.severity}</dd></div>
              <div><dt>尝试次数</dt><dd>{notificationDeliveryDetail.attempt_count} / {notificationDeliveryDetail.max_attempts}</dd></div>
              <div><dt>HTTP 状态</dt><dd>{notificationDeliveryDetail.http_status ?? "未收到响应"}</dd></div>
              <div><dt>业务对象</dt><dd>{notificationDeliveryDetail.entity_type || "—"} · {notificationDeliveryDetail.entity_id || "—"}</dd></div>
              <div><dt>送达时间</dt><dd>{notificationDeliveryDetail.sent_at ? new Date(notificationDeliveryDetail.sent_at).toLocaleString("zh-CN", { hour12: false }) : "未送达"}</dd></div>
              <div className="span-two"><dt>下一次重试</dt><dd>{notificationDeliveryDetail.next_attempt_at ? new Date(notificationDeliveryDetail.next_attempt_at).toLocaleString("zh-CN", { hour12: false }) : "无计划中的重试"}</dd></div>
            </dl>
            <section><h3>{notificationDeliveryDetail.title}</h3><p>{notificationDeliveryDetail.message}</p></section>
            {notificationDeliveryDetail.error ? <section className="delivery-error-block"><h3>失败原因</h3><p>{notificationDeliveryDetail.error}</p></section> : null}
            <section><h3>Webhook 回执</h3><pre>{notificationDeliveryDetail.response_excerpt || "未返回响应正文"}</pre></section>
          </div>
        </Modal>
      ) : null}
      {showWorkOrderEditor ? (
        <Modal
          title={editingWorkOrderConnector ? "编辑工单连接器" : "新增工单连接器"}
          description={editingWorkOrderConnector ? `${editingWorkOrderConnector.provider_label} · ${editingWorkOrderConnector.id}` : "直接填写第三方 REST 工单接口，凭据由平台加密托管"}
          onClose={() => !workOrderBusy && setShowWorkOrderEditor(false)}
          footer={<><Button disabled={Boolean(workOrderBusy)} onClick={() => setShowWorkOrderEditor(false)}>取消</Button><Button variant="primary" disabled={Boolean(workOrderBusy)} onClick={() => void saveWorkOrderConnector()}>{workOrderBusy ? "保存中…" : editingWorkOrderConnector ? "保存修改" : "创建连接器"}</Button></>}
        >
          <div className="modal-form two work-order-connector-form">
            <label>系统名称<input value={workOrderDraft.name} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, name: event.target.value })} placeholder="例如：消防处置工单平台"/></label>
            <label>鉴权方式<select value={workOrderDraft.auth_mode} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, auth_mode: event.target.value as typeof workOrderDraft.auth_mode })}><option value="none">无鉴权</option><option value="bearer">Bearer Token</option><option value="basic">Basic 用户名密码</option><option value="header">自定义请求头</option></select></label>
            <label className="span-two">建单接口地址<input value={workOrderDraft.endpoint} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, endpoint: event.target.value })} placeholder="https://work-order.example.com/api/tickets"/></label>
            {workOrderDraft.auth_mode === "basic" ? <label>用户名<input value={workOrderDraft.username} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, username: event.target.value })}/></label> : null}
            {workOrderDraft.auth_mode === "header" ? <label>请求头名称<input value={workOrderDraft.header_name} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, header_name: event.target.value })} placeholder="X-API-Key"/></label> : null}
            {workOrderDraft.auth_mode !== "none" ? <label className={workOrderDraft.auth_mode === "bearer" ? "span-two" : ""}>{workOrderDraft.auth_mode === "basic" ? "密码" : workOrderDraft.auth_mode === "bearer" ? "Token" : "请求头值"}<input type="password" autoComplete="new-password" value={workOrderDraft.credential} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, credential: event.target.value })} placeholder={editingWorkOrderConnector ? "留空保留当前凭据" : "输入后由平台加密保存"}/></label> : null}
            <label>建单方法<select value={workOrderDraft.create_method} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, create_method: event.target.value as typeof workOrderDraft.create_method })}><option value="POST">POST</option><option value="PUT">PUT</option></select></label>
            <label>更新方法<select value={workOrderDraft.update_method} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, update_method: event.target.value as typeof workOrderDraft.update_method })}><option value="PATCH">PATCH</option><option value="PUT">PUT</option><option value="POST">POST</option></select></label>
            <label className="span-two">更新接口模板<input value={workOrderDraft.update_url_template} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, update_url_template: event.target.value })} placeholder="https://work-order.example.com/api/tickets/{ticket_id}"/><small>留空时默认使用“建单接口地址/外部单号”；填写时必须包含 {"{ticket_id}"}。</small></label>
            <label>外部单号字段<input value={workOrderDraft.ticket_id_field} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, ticket_id_field: event.target.value })} placeholder="data.ticket_id"/></label>
            <label>外部链接字段<input value={workOrderDraft.ticket_url_field} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, ticket_url_field: event.target.value })} placeholder="data.ticket_url"/></label>
            <label>最多尝试次数<select value={workOrderDraft.max_attempts} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, max_attempts: Number(event.target.value) })}><option value={1}>1 次</option><option value={2}>2 次</option><option value={3}>3 次</option><option value={4}>4 次</option><option value={5}>5 次</option></select></label>
            <label>单次超时（秒）<input type="number" min={1} max={20} value={workOrderDraft.timeout_seconds} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, timeout_seconds: Number(event.target.value) })}/></label>
            <label className="notification-enabled-toggle"><input type="checkbox" checked={workOrderDraft.enabled} onChange={(event) => setWorkOrderDraft({ ...workOrderDraft, enabled: event.target.checked })}/><span>保存后立即启用</span></label>
            <section className="span-two work-order-contract-note"><strong>建单响应字段</strong><code>{`{"${workOrderDraft.ticket_id_field || "ticket_id"}":"EXT-1001","${workOrderDraft.ticket_url_field || "ticket_url"}":"https://..."}`}</code><small>字段支持点号路径，例如 data.id。测试建单会同时验证鉴权、HTTP 状态和外部单号字段。</small></section>
          </div>
        </Modal>
      ) : null}
      {workOrderSyncDetail ? (
        <Modal
          title="外部工单同步详情"
          description={`${workOrderSyncDetail.connector_name} · ${workOrderSyncDetail.id}`}
          onClose={() => setWorkOrderSyncDetail(null)}
          footer={<><Button onClick={() => setWorkOrderSyncDetail(null)}>关闭</Button>{workOrderSyncDetail.status !== "delivered" && workOrderSyncDetail.status !== "sending" ? <Button variant="primary" icon={<RefreshCw size={14}/>} disabled={Boolean(workOrderBusy)} onClick={() => void retryWorkOrderSync(workOrderSyncDetail)}>立即重试</Button> : null}</>}
        >
          <div className="notification-delivery-detail work-order-sync-detail">
            <div className="notification-delivery-state"><Status tone={workOrderTone(workOrderSyncDetail.status)}>{workOrderSyncDetail.status_label}</Status><span>{workOrderSyncDetail.operation_label} · {workOrderSyncDetail.event_id || "连接测试"}</span></div>
            <dl>
              <div><dt>内部工单</dt><dd>{workOrderSyncDetail.internal_work_order_id || "—"}</dd></div>
              <div><dt>外部单号</dt><dd>{workOrderSyncDetail.remote_ticket_id || "尚未返回"}{workOrderSyncDetail.remote_ticket_url ? <a className="work-order-external-link" href={workOrderSyncDetail.remote_ticket_url} target="_blank" rel="noreferrer"><ExternalLink size={13}/>打开</a> : null}</dd></div>
              <div><dt>尝试次数</dt><dd>{workOrderSyncDetail.attempt_count} / {workOrderSyncDetail.max_attempts}</dd></div>
              <div><dt>HTTP 状态</dt><dd>{workOrderSyncDetail.http_status ?? "未收到响应"}</dd></div>
              <div><dt>最后尝试</dt><dd>{workOrderSyncDetail.last_attempt_at ? new Date(workOrderSyncDetail.last_attempt_at).toLocaleString("zh-CN", { hour12: false }) : "尚未发送"}</dd></div>
              <div><dt>下一次重试</dt><dd>{workOrderSyncDetail.next_attempt_at ? new Date(workOrderSyncDetail.next_attempt_at).toLocaleString("zh-CN", { hour12: false }) : "无计划中的重试"}</dd></div>
            </dl>
            {workOrderSyncDetail.error ? <section className="delivery-error-block"><h3>失败原因</h3><p>{workOrderSyncDetail.error}</p></section> : null}
            <section><h3>请求快照</h3><pre>{JSON.stringify(workOrderSyncDetail.payload, null, 2)}</pre></section>
            <section><h3>外部接口回执</h3><pre>{workOrderSyncDetail.response_excerpt || "未返回响应正文"}</pre></section>
          </div>
        </Modal>
      ) : null}
      {showIntegrationCreate ? (
        <Modal
          title="新增接入配置"
          description="密钥只保存 secret:// 引用，不保存明文凭据"
          onClose={() => setShowIntegrationCreate(false)}
          footer={
            <>
              <Button onClick={() => setShowIntegrationCreate(false)}>
                取消
              </Button>
              <Button
                variant="primary"
                onClick={() => void createIntegration()}
              >
                创建接入
              </Button>
            </>
          }
        >
          <div className="modal-form two">
            <label className="span-two">
              接入名称
              <input
                value={integrationDraft.name}
                onChange={(event) =>
                  setIntegrationDraft({
                    ...integrationDraft,
                    name: event.target.value,
                  })
                }
              />
            </label>
            <label>
              类型
              <select
                value={integrationDraft.kind}
                onChange={(event) =>
                  setIntegrationDraft({
                    ...integrationDraft,
                    kind: event.target.value,
                  })
                }
              >
                <option>视频平台</option>
                <option>推理服务</option>
                <option>大模型</option>
                <option>对象存储</option>
                <option>消息队列</option>
                <option>标注服务</option>
                <option>训练编排</option>
                <option>部署编排</option>
              </select>
            </label>
            <label>
              提供方
              <input
                value={integrationDraft.provider}
                onChange={(event) =>
                  setIntegrationDraft({
                    ...integrationDraft,
                    provider: event.target.value,
                  })
                }
              />
            </label>
            <label className="span-two">
              接入地址
              <input
                value={integrationDraft.endpoint}
                onChange={(event) =>
                  setIntegrationDraft({
                    ...integrationDraft,
                    endpoint: event.target.value,
                  })
                }
              />
            </label>
            <label className="span-two">
              密钥引用
              <input
                value={integrationDraft.secret_ref}
                onChange={(event) =>
                  setIntegrationDraft({
                    ...integrationDraft,
                    secret_ref: event.target.value,
                  })
                }
                placeholder="secret://namespace/name"
              />
            </label>
            {integrationDraft.kind === "标注服务" ? (
              <>
                <label>
                  鉴权方案
                  <select
                    value={integrationDraft.auth_scheme}
                    onChange={(event) =>
                      setIntegrationDraft({
                        ...integrationDraft,
                        auth_scheme: event.target.value,
                      })
                    }
                  >
                    <option>Token</option>
                    <option>Bearer</option>
                  </select>
                </label>
                <label>
                  平台公开地址
                  <input
                    value={integrationDraft.public_base_url}
                    onChange={(event) =>
                      setIntegrationDraft({
                        ...integrationDraft,
                        public_base_url: event.target.value,
                      })
                    }
                    placeholder="https://cvops.example.com"
                  />
                </label>
                <label className="span-two">
                  样本 URL 模板（可选）
                  <input
                    value={integrationDraft.source_url_template}
                    onChange={(event) =>
                      setIntegrationDraft({
                        ...integrationDraft,
                        source_url_template: event.target.value,
                      })
                    }
                    placeholder="https://storage.example.com/{dataset_id}/{uri}"
                  />
                </label>
              </>
            ) : null}
            {integrationDraft.kind === "训练编排" || integrationDraft.kind === "部署编排" ? (
              <>
                <label>
                  命名空间
                  <input
                    value={integrationDraft.namespace}
                    onChange={(event) =>
                      setIntegrationDraft({
                        ...integrationDraft,
                        namespace: event.target.value,
                      })
                    }
                    placeholder="cvops"
                  />
                </label>
                <label>
                  鉴权方案
                  <select
                    value={integrationDraft.auth_scheme}
                    onChange={(event) =>
                      setIntegrationDraft({
                        ...integrationDraft,
                        auth_scheme: event.target.value,
                      })
                    }
                  >
                    <option>Bearer</option>
                    <option>Token</option>
                  </select>
                </label>
                {integrationDraft.kind === "训练编排" ? <label className="span-two">
                  Kubeflow Pipeline Version ID（仅 Kubeflow）
                  <input
                    value={integrationDraft.pipeline_version_id}
                    onChange={(event) =>
                      setIntegrationDraft({
                        ...integrationDraft,
                        pipeline_version_id: event.target.value,
                      })
                    }
                    placeholder="仅 Kubeflow Pipelines 接入需要填写"
                  />
                </label> : <div className="span-two annotation-service-warning">提供方填写 Kubernetes、Triton 或 vLLM。部署中心会通过 Kubernetes API 创建 Deployment、Service，并执行健康同步、扩缩容与灰度。</div>}
              </>
            ) : null}
          </div>
        </Modal>
      ) : null}
      {showMemberCreate ? (
        <Modal
          title="添加管理空间成员"
          description="配置成员在统一管理空间内的角色与视频点位范围"
          onClose={() => setShowMemberCreate(false)}
          footer={
            <>
              <Button onClick={() => setShowMemberCreate(false)}>取消</Button>
              <Button variant="primary" onClick={() => void upsertMember()}>
                保存成员
              </Button>
            </>
          }
        >
          <div className="modal-form">
            <label>
              平台用户
              <select
                value={memberDraft.user_id}
                onChange={(event) => {
                  const user = usersApi.data.items.find(
                    (item) => item.id === event.target.value,
                  );
                  setMemberDraft({
                    ...memberDraft,
                    user_id: event.target.value,
                    role: user?.role ?? memberDraft.role,
                  });
                }}
              >
                {usersApi.data.items
                  .filter((user) => user.status === "启用")
                  .map((user) => (
                    <option key={user.id} value={user.id}>
                      {user.name} · {user.org}
                    </option>
                  ))}
              </select>
            </label>
            <label>
              平台角色
              <select
                value={memberDraft.role}
                onChange={(event) =>
                  setMemberDraft({ ...memberDraft, role: event.target.value })
                }
              >
                <option>平台管理员</option>
                <option>算法工程师</option>
                <option>运营研判员</option>
                <option>数据管理员</option>
                <option>业务访客</option>
              </select>
            </label>
            <label>
              点位范围
              <textarea
                value={memberDraft.camera_scope}
                onChange={(event) =>
                  setMemberDraft({
                    ...memberDraft,
                    camera_scope: event.target.value,
                  })
                }
                placeholder="留空表示全部点位；多个点位ID用英文逗号分隔"
              />
            </label>
          </div>
        </Modal>
      ) : null}
      {showSecretCreate ? (
        <Modal
          title="新建平台密钥"
          description="明文值仅在提交时用于加密，创建后不可回显"
          onClose={() => setShowSecretCreate(false)}
          footer={
            <>
              <Button onClick={() => setShowSecretCreate(false)}>取消</Button>
              <Button variant="primary" onClick={() => void createSecret()}>
                加密保存
              </Button>
            </>
          }
        >
          <div className="modal-form two">
            <label>
              命名空间
              <input
                value={secretDraft.namespace}
                onChange={(event) =>
                  setSecretDraft({
                    ...secretDraft,
                    namespace: event.target.value,
                  })
                }
                placeholder="integration"
              />
            </label>
            <label>
              名称
              <input
                value={secretDraft.name}
                onChange={(event) =>
                  setSecretDraft({ ...secretDraft, name: event.target.value })
                }
                placeholder="vllm-main"
              />
            </label>
            <label className="span-two">
              密钥值
              <textarea
                value={secretDraft.value}
                onChange={(event) =>
                  setSecretDraft({ ...secretDraft, value: event.target.value })
                }
                autoComplete="off"
              />
            </label>
            <label>
              失效时间
              <input
                value={secretDraft.expires_at}
                onChange={(event) =>
                  setSecretDraft({
                    ...secretDraft,
                    expires_at: event.target.value,
                  })
                }
                placeholder="留空表示长期有效"
              />
            </label>
            <label>
              用途说明
              <input
                value={secretDraft.description}
                onChange={(event) =>
                  setSecretDraft({
                    ...secretDraft,
                    description: event.target.value,
                  })
                }
              />
            </label>
          </div>
        </Modal>
      ) : null}
      {showSecretRotate && selectedSecret ? (
        <Modal
          title={`轮换 ${selectedSecret.name}`}
          description={`${selectedSecret.ref} · 当前 v${selectedSecret.version}`}
          onClose={() => setShowSecretRotate(false)}
          footer={
            <>
              <Button onClick={() => setShowSecretRotate(false)}>取消</Button>
              <Button variant="primary" onClick={() => void rotateSecret()}>
                生成新版本
              </Button>
            </>
          }
        >
          <div className="modal-form">
            <label>
              新密钥值
              <textarea
                value={secretDraft.value}
                onChange={(event) =>
                  setSecretDraft({ ...secretDraft, value: event.target.value })
                }
                autoComplete="off"
              />
            </label>
            <label>
              新失效时间
              <input
                value={secretDraft.expires_at}
                onChange={(event) =>
                  setSecretDraft({
                    ...secretDraft,
                    expires_at: event.target.value,
                  })
                }
                placeholder="留空表示长期有效"
              />
            </label>
          </div>
        </Modal>
      ) : null}
    </div>
  );
}
