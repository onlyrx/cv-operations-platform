import { useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  Controls,
  Handle,
  MiniMap,
  Position,
  ReactFlow,
  ReactFlowProvider,
  addEdge,
  useEdgesState,
  useNodesState,
  useReactFlow,
} from "@xyflow/react";
import type { Connection, Edge, EdgeChange, Node, NodeChange, NodeProps } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import {
  Activity,
  AlertTriangle,
  Box,
  Braces,
  Camera,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CircleStop,
  Copy,
  Database,
  Eye,
  Frame,
  GitFork,
  History,
  Layers3,
  LayoutGrid,
  Maximize2,
  MessageSquareText,
  Minimize2,
  MousePointer2,
  Play,
  RotateCcw,
  Save,
  Search,
  Settings2,
  Share2,
  Sparkles,
  Trash2,
  Undo2,
  XCircle,
  Plus,
  GitBranch,
  ArrowLeft,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { apiRequest, useApi } from "../api/client";
import type {
  CameraRecord,
  ListResponse,
  ModelRecord,
  WorkflowRecord,
  WorkflowRunNodeRecord,
  WorkflowRunRecord,
  WorkflowTestCaseRecord,
  WorkflowValidation,
  WorkflowVersionRecord,
} from "../api/types";
import { Button, InlineState, Modal, Notice, PageHeader, PrimaryCreate, Segmented, Status } from "../components/Primitives";
import { AuthenticatedImage } from "../components/AuthenticatedImage";
import { useConfirmDialog } from "../components/ConfirmDialogProvider";

type NodeKind = "source" | "process" | "model" | "ai" | "logic" | "output";
interface NodeConfig extends Record<string, unknown> {
  operation?: string;
  camera_id?: string;
  model_id?: string;
  every_n_frames?: number;
  capture_interval_seconds?: number;
  images_per_interval?: number;
  max_inference_frames?: number;
  confidence?: number;
  operator?: string;
  min_hits?: number;
  roi?: number[];
  min_sharpness?: number;
  min_brightness?: number;
  max_brightness?: number;
  prompt?: string;
  endpoint?: string;
  timeout_seconds?: number;
  retries?: number;
  cpu_cores?: number;
  memory_gb?: number;
  gpu_count?: number;
  max_concurrency?: number;
}
interface PlatformNodeData extends Record<string, unknown> {
  title: string;
  meta: string;
  kind: NodeKind;
  iconKey: string;
  inputType?: string;
  outputType?: string;
  config?: NodeConfig;
  runtime?: {
    status: string;
    inputRecords: number;
    outputRecords: number;
    matched?: number;
    unmatched?: number;
    durationMs: number;
  };
}
interface WorkflowNodeArtifact { uri:string; frame_index:number; timestamp_ms:number; width:number; height:number; detections:Array<Record<string,unknown>> }
interface WorkflowEdgeTransfer { source:string; target:string; source_handle:string; target_handle:string; data_type:string; records:number; simulated:boolean }
type PlatformNode = Node<PlatformNodeData, "platform">;
type DrawerKind = "validation" | "trace" | "versions" | "run" | "runs" | "";
type InspectorTab = "配置" | "输入输出" | "运行资源";

const iconMap: Record<string, LucideIcon> = {
  camera: Camera,
  play: Play,
  share: Share2,
  frame: Frame,
  roi: MousePointer2,
  eye: Eye,
  box: Box,
  sparkles: Sparkles,
  message: MessageSquareText,
  fork: GitFork,
  layers: Layers3,
  database: Database,
};
const paletteGroups = [
  {
    title: "输入与触发",
    nodes: [
      ["GB28181/RTSP视频源", "camera", "source", "", "VideoStream"],
      ["视频文件", "play", "source", "", "VideoStream"],
      ["定时触发", "play", "source", "", "JSON"],
      ["消息队列", "share", "source", "", "JSON"],
    ],
  },
  {
    title: "视频处理",
    nodes: [
      ["解码", "play", "process", "VideoStream", "VideoStream"],
      ["抽帧采样", "frame", "process", "VideoStream", "Frame"],
      ["ROI裁剪", "roi", "process", "Frame", "Frame"],
      ["质量检测", "eye", "process", "Frame", "Frame"],
      ["证据生成", "frame", "process", "Event", "Event"],
    ],
  },
  {
    title: "CV与AI模型",
    nodes: [
      ["目标检测", "box", "model", "Frame", "Detection[]"],
      ["多目标跟踪", "roi", "model", "Detection[]", "Track[]"],
      ["多模态理解", "sparkles", "ai", "Frame", "JSON"],
      ["LLM结构化", "message", "ai", "JSON", "JSON"],
    ],
  },
  {
    title: "逻辑与事件",
    nodes: [
      ["阈值判断", "fork", "logic", "Detection[]", "Detection[]"],
      ["时间窗口", "layers", "logic", "Detection[]", "Detection[]"],
      ["去重", "layers", "logic", "Event", "Event"],
      ["事件标准化", "database", "output", "Detection[]", "Event"],
    ],
  },
  {
    title: "输出与观测",
    nodes: [
      ["Webhook输出", "share", "output", "Event", "JSON"],
      ["低置信度留样", "database", "output", "Detection[]", "JSON"],
      ["日志/Trace", "database", "output", "Any", "JSON"],
    ],
  },
] as const;

const emptyWorkflow: WorkflowRecord = {
  id: "",
  name: "",
  draft_version: 1,
  published_version: 0,
  status: "草稿",
  definition: {},
};
const emptyVersions: ListResponse<WorkflowVersionRecord> = {
  items: [],
  total: 0,
};
interface WorkflowRunPage extends ListResponse<WorkflowRunRecord> {
  page: number;
  page_size: number;
  pages: number;
}
const WORKFLOW_RUN_PAGE_SIZE = 50;
const WORKFLOW_DATA_TYPES = ["", "Any", "VideoStream", "Frame", "Detection[]", "Track[]", "JSON", "Event"] as const;
const emptyRuns: WorkflowRunPage = { items: [], total: 0, page: 1, page_size: WORKFLOW_RUN_PAGE_SIZE, pages: 0 };
const emptyTestCases: ListResponse<WorkflowTestCaseRecord> = { items: [], total: 0 };
const emptyCameras: ListResponse<CameraRecord> = { items: [], total: 0 };
const emptyModels: ListResponse<ModelRecord> = { items: [], total: 0 };

function isWorkflowPortCompatible(outputType: string, inputType: string) {
  if (!outputType || !inputType) return false;
  return outputType === "Any" || inputType === "Any" || outputType === inputType;
}

function workflowConnectionIssue(nodes: PlatformNode[], sourceId?: string | null, targetId?: string | null) {
  if (!sourceId || !targetId) return "请选择完整的输入和输出端口";
  if (sourceId === targetId) return "节点不能连接自身";
  const source = nodes.find((node) => node.id === sourceId);
  const target = nodes.find((node) => node.id === targetId);
  if (!source || !target) return "连线端点不存在，请刷新工作流后重试";
  const outputType = source.data.outputType ?? "";
  const inputType = target.data.inputType ?? "";
  if (!outputType) return `“${source.data.title}”没有输出端口`;
  if (!inputType) return `“${target.data.title}”没有输入端口`;
  if (!isWorkflowPortCompatible(outputType, inputType)) {
    return `${source.data.title} 输出 ${outputType}，不能连接到需要 ${inputType} 的节点`;
  }
  return "";
}

function workflowBranchExpression(config: NodeConfig | undefined, handle: string) {
  const operator = String(config?.operator ?? ">=");
  const inverse = { ">": "<=", ">=": "<", "<": ">=", "<=": ">" }[operator] ?? "不满足";
  const threshold = Number(config?.confidence ?? 0.5);
  return `置信度 ${handle === "false" ? inverse : operator} ${Number.isFinite(threshold) ? threshold : 0.5}`;
}

function PlatformNodeCard({ data, selected }: NodeProps<PlatformNode>) {
  const Icon = iconMap[data.iconKey] ?? Box;
  const isThreshold = data.config?.operation === "threshold" || data.title.includes("阈值");
  const runtime = data.runtime;
  return (
    <div
      className={`workflow-node-card node-${data.kind} ${isThreshold ? "is-threshold" : ""} ${selected ? "selected" : ""}`}
    >
      {data.inputType ? <Handle type="target" position={Position.Left} /> : null}
      <div className="workflow-node-head">
        <span className="workflow-node-icon">
          <Icon size={17} />
        </span>
        <Status
          tone={
            data.kind === "model" || data.kind === "ai"
              ? "purple"
              : data.kind === "output"
                ? "green"
                : "blue"
          }
        >
          {data.kind === "output"
            ? "输出"
            : data.kind === "model" || data.kind === "ai"
              ? "AI"
              : "节点"}
        </Status>
      </div>
      <div className="workflow-node-copy">
        <strong>{data.title}</strong>
        <small>{data.meta}</small>
      </div>
      <div className="workflow-node-io">
        <code>{data.inputType || "触发"}</code>
        <span aria-hidden="true">→</span>
        <code>{data.outputType || "结束"}</code>
      </div>
      {isThreshold && data.outputType ? <>
        <Handle id="true" className="workflow-branch-handle branch-true" type="source" position={Position.Right} style={{ top: "38%" }} />
        <span className="workflow-branch-label branch-true-label">满足</span>
        <Handle id="false" className="workflow-branch-handle branch-false" type="source" position={Position.Right} style={{ top: "72%" }} />
        <span className="workflow-branch-label branch-false-label">不满足</span>
      </> : data.outputType ? <Handle type="source" position={Position.Right} /> : null}
      {isThreshold ? <div className="workflow-node-condition-summary">
        <span className="true"><b>{workflowBranchExpression(data.config, "true")}</b><small>{runtime ? `${runtime.matched ?? 0} 条` : "待运行"}</small></span>
        <span className="false"><b>{workflowBranchExpression(data.config, "false")}</b><small>{runtime ? `${runtime.unmatched ?? 0} 条` : "待运行"}</small></span>
      </div> : null}
      {runtime ? <div className={`workflow-node-runtime ${runtime.status === "已完成" ? "passed" : "failed"}`}><span>{runtime.status}</span><b>输入 {runtime.inputRecords} · 输出 {runtime.outputRecords}</b><small>{runtime.durationMs} ms</small></div> : null}
    </div>
  );
}
const nodeTypes = { platform: PlatformNodeCard };

function inferNodeTypes(title: string, kind: NodeKind) {
  if (kind === "source") return { inputType: "", outputType: "VideoStream" };
  if (title.includes("解码"))
    return { inputType: "VideoStream", outputType: "VideoStream" };
  if (title.includes("抽帧"))
    return { inputType: "VideoStream", outputType: "Frame" };
  if (title.includes("跟踪"))
    return { inputType: "Detection[]", outputType: "Detection[]" };
  if (kind === "model")
    return { inputType: "Frame", outputType: "Detection[]" };
  if (kind === "ai") return { inputType: "Detection[]", outputType: "JSON" };
  if (kind === "logic")
    return { inputType: "Detection[]", outputType: "Detection[]" };
  if (kind === "output") return { inputType: "JSON", outputType: "Event" };
  return { inputType: "Frame", outputType: "Frame" };
}

function defaultNodeConfig(title: string, kind: NodeKind): NodeConfig {
  if (title.includes("抽帧")) return { operation: "sample", capture_interval_seconds: 1, images_per_interval: 1 };
  if (title.includes("ROI")) return { operation: "roi", roi: [0, 0, 1, 1] };
  if (title.includes("质量"))
    return {
      operation: "quality",
      min_sharpness: 20,
      min_brightness: 10,
      max_brightness: 245,
    };
  if (title.includes("跟踪")) return { operation: "track" };
  if (title.includes("阈值"))
    return { operation: "threshold", operator: ">=", confidence: 0.5 };
  if (title.includes("窗口")) return { operation: "window", min_hits: 3 };
  if (title.includes("去重")) return { operation: "dedup" };
  if (title.includes("Webhook")) return { operation: "webhook", endpoint: "" };
  if (title.includes("留样") || title.includes("日志/Trace")) return { operation: "trace", trace_action: "record", trace_label: title };
  if (kind === "output") return { operation: "event" };
  return {};
}

const WORKFLOW_NODE_COLUMN_GAP = 360;
const WORKFLOW_NODE_COLUMN_TOLERANCE = 56;
const legacyNodeSpecs: Record<string, { title:string; kind:NodeKind; iconKey:string; inputType:string; outputType:string }> = {
  source: { title:"GB28181视频源", kind:"source", iconKey:"camera", inputType:"", outputType:"VideoStream" },
  sample: { title:"抽帧采样", kind:"process", iconKey:"frame", inputType:"VideoStream", outputType:"Frame" },
  detect: { title:"烟火目标检测", kind:"model", iconKey:"box", inputType:"Frame", outputType:"Detection[]" },
  track: { title:"多目标跟踪", kind:"model", iconKey:"roi", inputType:"Detection[]", outputType:"Detection[]" },
  window: { title:"连续命中窗口", kind:"logic", iconKey:"layers", inputType:"Detection[]", outputType:"Detection[]" },
  vlm: { title:"VLM二次复核", kind:"ai", iconKey:"sparkles", inputType:"Detection[]", outputType:"JSON" },
  event: { title:"生成标准事件", kind:"output", iconKey:"database", inputType:"JSON", outputType:"Event" },
};

function spreadCompactNodeColumns(nodes: PlatformNode[]): PlatformNode[] {
  if (nodes.length < 2) return nodes;
  const sorted = [...nodes].sort((left, right) => left.position.x - right.position.x);
  const columns: Array<{ minX: number; maxX: number; nodeIds: string[] }> = [];

  sorted.forEach((node) => {
    const current = columns[columns.length - 1];
    if (!current || node.position.x - current.maxX > WORKFLOW_NODE_COLUMN_TOLERANCE) {
      columns.push({ minX: node.position.x, maxX: node.position.x, nodeIds: [node.id] });
      return;
    }
    current.maxX = Math.max(current.maxX, node.position.x);
    current.nodeIds.push(node.id);
  });

  const offsets = new Map<string, number>();
  let previousTargetX: number | null = null;
  columns.forEach((column) => {
    const targetX = previousTargetX === null
      ? column.minX
      : Math.max(column.minX, previousTargetX + WORKFLOW_NODE_COLUMN_GAP);
    column.nodeIds.forEach((nodeId) => offsets.set(nodeId, targetX - column.minX));
    previousTargetX = targetX;
  });

  return nodes.map((node) => ({
    ...node,
    position: {
      ...node.position,
      x: node.position.x + (offsets.get(node.id) ?? 0),
    },
  }));
}

function normalizeDefinition(definition: WorkflowRecord["definition"]): {
  nodes: PlatformNode[];
  edges: Edge[];
} {
  const rawNodes = definition.nodes;
  const rawEdges = definition.edges;
  if (!Array.isArray(rawNodes) || !rawNodes.length)
    return { nodes: [], edges: [] };
  if (typeof rawNodes[0] === "string") {
    const nodeIds = (rawNodes as string[]).map(String);
    const nodes = nodeIds.map((id, index) => {
      const fallbackKind: NodeKind = index === 0 ? "source" : index === nodeIds.length - 1 ? "output" : "process";
      const fallbackTypes = inferNodeTypes(id, fallbackKind);
      const spec = legacyNodeSpecs[id] ?? { title:id, kind:fallbackKind, iconKey:fallbackKind === "source" ? "camera" : fallbackKind === "output" ? "database" : "box", ...fallbackTypes };
      return { id, type: "platform" as const, position: { x: 70 + index * WORKFLOW_NODE_COLUMN_GAP, y: 90 }, data: { ...spec, meta: "待配置", config: defaultNodeConfig(spec.title, spec.kind) } };
    });
    const edges = (Array.isArray(rawEdges) ? rawEdges : []).flatMap((edge, index) => Array.isArray(edge) && edge.length >= 2 ? [{ id: `legacy-${index}`, source: String(edge[0]), target: String(edge[1]), type: "smoothstep" }] : []);
    return { nodes, edges };
  }
  const nodes = (rawNodes as Array<Record<string, unknown>>).map(
    (raw, index) => {
      const rawData = (raw.data as PlatformNodeData) ?? {
        title: String(raw.title ?? "未命名节点"),
        meta: String(raw.meta ?? ""),
        kind: (raw.kind as NodeKind) ?? "process",
        iconKey: String(raw.iconKey ?? "box"),
      };
      const defaults = inferNodeTypes(rawData.title, rawData.kind);
      return {
        id: String(raw.id ?? `node-${index}`),
        type: "platform" as const,
        position: (raw.position as { x: number; y: number }) ?? {
          x: 80 + index * 40,
          y: 80 + index * 40,
        },
        data: {
          ...defaults,
          ...rawData,
          config: {
            ...defaultNodeConfig(rawData.title, rawData.kind),
            ...(rawData.config ?? {}),
          },
        },
      };
    },
  );
  const edges = Array.isArray(rawEdges)
    ? (rawEdges as Array<Record<string, unknown> | string[]>).map(
        (raw, index) =>
          Array.isArray(raw)
            ? {
                id: `edge-${index}`,
                source: String(raw[0]),
                target: String(raw[1]),
                type: "smoothstep",
              }
            : {
                id: String(raw.id ?? `edge-${index}`),
                source: String(raw.source),
                target: String(raw.target),
                sourceHandle: raw.sourceHandle ? String(raw.sourceHandle) : undefined,
                targetHandle: raw.targetHandle ? String(raw.targetHandle) : undefined,
                type: "smoothstep",
                data: (raw.data as Record<string, unknown> | undefined) ?? undefined,
              },
      )
    : [];
  return { nodes: spreadCompactNodeColumns(nodes), edges };
}

interface WorkflowVersionDiff {
  addedNodes: string[];
  removedNodes: string[];
  changedNodes: string[];
  addedEdges: string[];
  removedEdges: string[];
}

function workflowVersionDiff(
  current: WorkflowRecord["definition"],
  baseline?: WorkflowRecord["definition"],
): WorkflowVersionDiff {
  const nodeEntries = (definition?: WorkflowRecord["definition"]) =>
    new Map(
      (Array.isArray(definition?.nodes) ? definition.nodes : []).map((raw, index) => {
        const node = typeof raw === "object" && raw !== null ? raw as Record<string, unknown> : { id: String(raw) };
        const data = typeof node.data === "object" && node.data !== null ? node.data as Record<string, unknown> : node;
        const id = String(node.id ?? `node-${index}`);
        return [id, { label: String(data.title ?? id), signature: JSON.stringify({ type: node.type, data }) }] as const;
      }),
    );
  const edgeEntries = (definition?: WorkflowRecord["definition"]) =>
    new Map(
      (Array.isArray(definition?.edges) ? definition.edges : []).map((raw, index) => {
        if (Array.isArray(raw)) {
          const key = `${String(raw[0])} -> ${String(raw[1])}`;
          return [key, key] as const;
        }
        const edge = typeof raw === "object" && raw !== null ? raw as Record<string, unknown> : {};
        const source = String(edge.source ?? "?");
        const target = String(edge.target ?? "?");
        const handle = String(edge.sourceHandle ?? edge.source_handle ?? "");
        const label = `${source}${handle ? ` [${handle === "true" ? "满足" : handle === "false" ? "不满足" : handle}]` : ""} -> ${target}`;
        return [`${source}:${handle}->${target}:${String(edge.targetHandle ?? "")}`, label] as const;
      }),
    );
  const currentNodes = nodeEntries(current);
  const baselineNodes = nodeEntries(baseline);
  const currentEdges = edgeEntries(current);
  const baselineEdges = edgeEntries(baseline);
  return {
    addedNodes: [...currentNodes].filter(([id]) => !baselineNodes.has(id)).map(([, node]) => node.label),
    removedNodes: [...baselineNodes].filter(([id]) => !currentNodes.has(id)).map(([, node]) => node.label),
    changedNodes: [...currentNodes].filter(([id, node]) => baselineNodes.has(id) && baselineNodes.get(id)?.signature !== node.signature).map(([, node]) => node.label),
    addedEdges: [...currentEdges].filter(([id]) => !baselineEdges.has(id)).map(([, label]) => label),
    removedEdges: [...baselineEdges].filter(([id]) => !currentEdges.has(id)).map(([, label]) => label),
  };
}

function WorkflowEditor({ workflowId, onBack }: { workflowId: string; onBack: () => void }) {
  const confirm = useConfirmDialog();
  const {
    data: workflow,
    loading,
    reload,
  } = useApi<WorkflowRecord>(`/api/workflows/${workflowId}`, emptyWorkflow);
  const versionsApi = useApi<ListResponse<WorkflowVersionRecord>>(
    `/api/workflows/${workflowId}/versions`,
    emptyVersions,
  );
  const [runPage, setRunPage] = useState(1);
  const runsApi = useApi<WorkflowRunPage>(
    `/api/workflows/${workflowId}/runs?page=${runPage}&page_size=${WORKFLOW_RUN_PAGE_SIZE}`,
    emptyRuns,
  );
  const testCasesApi = useApi<ListResponse<WorkflowTestCaseRecord>>(
    `/api/workflows/${workflowId}/test-cases`,
    emptyTestCases,
  );
  const camerasApi = useApi<ListResponse<CameraRecord>>(
    "/api/cameras",
    emptyCameras,
  );
  const modelsApi = useApi<ListResponse<ModelRecord>>(
    "/api/models",
    emptyModels,
  );
  const [nodes, setNodes, onNodesChange] =
    useNodesState<PlatformNode>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [selectedId, setSelectedId] = useState("");
  const { screenToFlowPosition, fitView } = useReactFlow<PlatformNode, Edge>();
  const [running, setRunning] = useState(false);
  const [runResult, setRunResult] = useState<WorkflowRunRecord | null>(null);
  const [runNodes, setRunNodes] = useState<WorkflowRunNodeRecord[]>([]);
  const [selectedRunNodeId, setSelectedRunNodeId] = useState("");
  const [validation, setValidation] = useState<WorkflowValidation | null>(null);
  const [drawer, setDrawer] = useState<DrawerKind>("");
  const [paletteQuery, setPaletteQuery] = useState("");
  const [collapsedGroups, setCollapsedGroups] = useState<string[]>([]);
  const [contextQuery, setContextQuery] = useState("");
  const [contextMenu, setContextMenu] = useState<{ x: number; y: number; flowX: number; flowY: number; sourceNodeId?: string; sourceHandle?: string | null } | null>(null);
  const [savedAt, setSavedAt] = useState("");
  const [isDirty, setIsDirty] = useState(false);
  const [notice, setNotice] = useState("");
  const [noticeTone, setNoticeTone] = useState<"success" | "error">("success");
  const [runMode, setRunMode] = useState<"replay" | "dry_run">("replay");
  const [runCameraId, setRunCameraId] = useState("");
  const [runObservationSeconds, setRunObservationSeconds] = useState(10);
  const [dryRunFrameCount, setDryRunFrameCount] = useState(300);
  const [dryRunCandidateEvents, setDryRunCandidateEvents] = useState(3);
  const [persistEvents, setPersistEvents] = useState(false);
  const [selectedTestCaseId, setSelectedTestCaseId] = useState("");
  const [showTestCaseModal, setShowTestCaseModal] = useState(false);
  const [testCaseName, setTestCaseName] = useState("");
  const [expectedMinEvents, setExpectedMinEvents] = useState(0);
  const [savingTestCase, setSavingTestCase] = useState(false);
  const [runAssertion, setRunAssertion] = useState<{ passed: boolean; message: string } | null>(null);
  const [diffVersion, setDiffVersion] = useState<number | null>(null);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("配置");
  const [canvasFocus, setCanvasFocus] = useState(() => window.innerWidth > 980);
  const hydrated = useRef(false);
  const undoStack = useRef<Array<{ nodes: PlatformNode[]; edges: Edge[] }>>([]);
  const redoStack = useRef<Array<{ nodes: PlatformNode[]; edges: Edge[] }>>([]);

  useEffect(() => {
    hydrated.current = false;
    setSelectedId("");
    setSelectedTestCaseId("");
    setRunAssertion(null);
    setDiffVersion(null);
  }, [workflowId]);

  useEffect(() => {
    if (loading || hydrated.current) return;
    const normalized = normalizeDefinition(workflow.definition);
    setNodes(normalized.nodes);
    setEdges(normalized.edges);
    undoStack.current = [];
    redoStack.current = [];
    setSavedAt(workflow.updated_at ? new Date(workflow.updated_at).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" }) : "");
    setIsDirty(false);
    hydrated.current = true;
    const focusTimer = window.setTimeout(() => {
      void fitView({
        nodes: canvasFocus && window.innerWidth > 760
          ? normalized.nodes
          : normalized.nodes.slice(0, window.innerWidth <= 760 ? 1 : 2),
        padding: window.innerWidth <= 760 ? 0.12 : 0.14,
        minZoom: window.innerWidth <= 760 ? 0.56 : canvasFocus ? 0.34 : 0.72,
        maxZoom: 0.95,
        duration: 0,
      });
    }, 80);
    return () => window.clearTimeout(focusTimer);
  }, [canvasFocus, fitView, loading, workflow.definition, workflow.updated_at, setEdges, setNodes]);

  useEffect(() => {
    if (runCameraId || !camerasApi.data.items.length) return;
    const configured = nodes.find((node) => node.data.kind === "source")?.data
      .config?.camera_id;
    const selected =
      camerasApi.data.items.find(
        (camera) => camera.id === configured,
      ) || camerasApi.data.items[0];
    if (selected) setRunCameraId(selected.id);
  }, [camerasApi.data.items, nodes, runCameraId]);

  const selectedNode = useMemo(
    () => nodes.find((node) => node.id === selectedId),
    [nodes, selectedId],
  );
  const selectedIssues = useMemo(
    () =>
      validation?.errors.filter((issue) => issue.node_id === selectedId) ?? [],
    [validation, selectedId],
  );
  const visiblePalette = useMemo(
    () =>
      paletteGroups
        .map((group) => ({
          ...group,
          nodes: group.nodes.filter(([label]) =>
            label.toLowerCase().includes(paletteQuery.trim().toLowerCase()),
          ),
        }))
        .filter((group) => group.nodes.length),
    [paletteQuery],
  );
  const contextNodeOptions = useMemo(() => {
    const query = contextQuery.trim().toLowerCase();
    const source = contextMenu?.sourceNodeId
      ? nodes.find((node) => node.id === contextMenu.sourceNodeId)
      : undefined;
    const outputType = source?.data.outputType ?? "";
    return paletteGroups
      .flatMap((group) => group.nodes.map((node) => ({ group: group.title, node })))
      .filter(({ node }) => !query || node[0].toLowerCase().includes(query))
      .filter(({ node }) => !source || isWorkflowPortCompatible(outputType, node[3]));
  }, [contextMenu?.sourceNodeId, contextQuery, nodes]);
  const selectableModels = useMemo(
    () =>
      modelsApi.data.items.filter((model) =>
        selectedNode?.data.kind === "ai"
          ? model.type.includes("多模态") || model.type.includes("语言")
          : !model.type.includes("语言"),
      ),
    [modelsApi.data.items, selectedNode?.data.kind],
  );
  const replayCameras = useMemo(
    () => camerasApi.data.items,
    [camerasApi.data.items],
  );
  const modelBindings = useMemo(
    () =>
      Object.fromEntries(
        nodes
          .filter(
            (node) =>
              (node.data.kind === "model" || node.data.kind === "ai") &&
              !node.data.title.includes("跟踪"),
          )
          .map((node) => [node.id, String(node.data.config?.model_id ?? "")])
          .filter(([, modelId]) => Boolean(modelId)),
      ),
    [nodes],
  );
  const selectedTestCase = useMemo(
    () => testCasesApi.data.items.find((item) => item.id === selectedTestCaseId),
    [selectedTestCaseId, testCasesApi.data.items],
  );
  const readiness = useMemo(() => {
    const sourceNodes = nodes.filter((node) => node.data.kind === "source");
    const modelNodes = nodes.filter((node) => node.data.kind === "model" || node.data.kind === "ai");
    const outputNodes = nodes.filter((node) => node.data.kind === "output");
    const checks = [
      { label: "已添加节点", passed: nodes.length > 0 },
      { label: "输入源已绑定", passed: sourceNodes.length > 0 && sourceNodes.every((node) => node.data.title === "视频文件" || Boolean(node.data.config?.camera_id)) },
      { label: "模型已绑定", passed: modelNodes.every((node) => Boolean(node.data.config?.model_id)) },
      { label: "存在事件输出", passed: outputNodes.length > 0 },
      { label: "节点已连线", passed: nodes.length > 1 && edges.length >= nodes.length - 1 },
      {
        label: "条件分支已闭合",
        passed: nodes
          .filter((node) => node.data.config?.operation === "threshold" || node.data.title.includes("阈值"))
          .every((node) => {
            const handles = new Set(edges.filter((edge) => edge.source === node.id).map((edge) => edge.sourceHandle));
            return handles.has("true") && handles.has("false");
          }),
      },
    ];
    return { checks, passed: checks.filter((item) => item.passed).length, ready: checks.every((item) => item.passed) };
  }, [edges.length, nodes]);

  const flash = (message: string, tone: "success" | "error" = "success") => {
    setNotice(message);
    setNoticeTone(tone);
    window.setTimeout(() => setNotice(""), 2600);
  };
  const checkpoint = () => {
    undoStack.current.push({
      nodes: structuredClone(nodes),
      edges: structuredClone(edges),
    });
    if (undoStack.current.length > 50) undoStack.current.shift();
    redoStack.current = [];
  };
  const undo = () => {
    const previous = undoStack.current.pop();
    if (!previous) return flash("没有可撤销的操作", "error");
    redoStack.current.push({
      nodes: structuredClone(nodes),
      edges: structuredClone(edges),
    });
    setNodes(previous.nodes);
    setEdges(previous.edges);
    setIsDirty(true);
  };
  const redo = () => {
    const next = redoStack.current.pop();
    if (!next) return flash("没有可重做的操作", "error");
    undoStack.current.push({
      nodes: structuredClone(nodes),
      edges: structuredClone(edges),
    });
    setNodes(next.nodes);
    setEdges(next.edges);
    setIsDirty(true);
  };
  const serializedDefinition = () => ({
    nodes: nodes.map(({ id, type, position, data }) => ({
      id,
      type,
      position,
      data,
    })),
    edges: edges.map(
      ({ id, source, target, sourceHandle, targetHandle, data }) => ({
        id,
        source,
        target,
        sourceHandle,
        targetHandle,
        data: data ?? {
          dataType:
            nodes.find((node) => node.id === source)?.data.outputType ?? "",
        },
      }),
    ),
  });
  const save = async (showNotice = true) => {
    if (!isDirty) {
      if (showNotice) flash("工作流已保存，无新增变更");
      return true;
    }
    try {
      const result = await apiRequest<WorkflowRecord>(
        `/api/workflows/${workflowId}`,
        {
          method: "PUT",
          body: JSON.stringify({
            name: workflow.name,
            definition: serializedDefinition(),
          }),
        },
      );
      setValidation(result.validation ?? null);
      setSavedAt(new Date(result.updated_at || Date.now()).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" }));
      setIsDirty(false);
      await reload();
      if (showNotice) flash("工作流草稿已保存");
      return true;
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "保存失败", "error");
      return false;
    }
  };
  const validate = async () => {
    if (!(await save(false))) return;
    try {
      const result = await apiRequest<WorkflowValidation>(
        `/api/workflows/${workflowId}/validate`,
        { method: "POST" },
      );
      setValidation(result);
      setDrawer("validation");
      flash(
        result.valid
          ? "工作流校验通过"
          : `发现 ${result.errors.length} 个阻断问题`,
        result.valid ? "success" : "error",
      );
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "校验失败", "error");
    }
  };
  const publish = async () => {
    if (!(await save(false))) return;
    try {
      const result = await apiRequest<WorkflowRecord>(
        `/api/workflows/${workflowId}/publish`,
        { method: "POST" },
      );
      await Promise.all([reload(), versionsApi.reload()]);
      flash(`工作流 v${result.published_version} 已发布`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "发布失败", "error");
      void validate();
    }
  };
  const rollback = async (version: number) => {
    try {
      const result = await apiRequest<
        WorkflowRecord & { rolled_back_from: number }
      >(`/api/workflows/${workflowId}/rollback`, {
        method: "POST",
        body: JSON.stringify({ version }),
      });
      hydrated.current = false;
      await Promise.all([reload(), versionsApi.reload()]);
      flash(`已从 v${version} 恢复并发布为 v${result.published_version}`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "回滚失败", "error");
    }
  };
  const openRunConfig = () => {
    setDrawer("run");
    setRunResult(null);
    setRunNodes([]);
  };
  const autoLayout = () => {
    if (!nodes.length) return flash("当前画布没有可排布的节点", "error");
    checkpoint();
    const incoming = new Map(nodes.map((node) => [node.id, 0]));
    const outgoing = new Map(nodes.map((node) => [node.id, [] as string[]]));
    edges.forEach((edge) => {
      incoming.set(edge.target, (incoming.get(edge.target) ?? 0) + 1);
      outgoing.get(edge.source)?.push(edge.target);
    });
    const ranks = new Map<string, number>();
    const queue = nodes.filter((node) => (incoming.get(node.id) ?? 0) === 0).map((node) => node.id);
    queue.forEach((id) => ranks.set(id, 0));
    while (queue.length) {
      const id = queue.shift() as string;
      for (const target of outgoing.get(id) ?? []) {
        ranks.set(target, Math.max(ranks.get(target) ?? 0, (ranks.get(id) ?? 0) + 1));
        incoming.set(target, (incoming.get(target) ?? 1) - 1);
        if (incoming.get(target) === 0) queue.push(target);
      }
    }
    nodes.forEach((node) => { if (!ranks.has(node.id)) ranks.set(node.id, 0); });
    const layerCounts = new Map<number, number>();
    const arranged = nodes.map((node) => {
      const rank = ranks.get(node.id) ?? 0;
      const row = layerCounts.get(rank) ?? 0;
      layerCounts.set(rank, row + 1);
      return { ...node, position: { x: 54 + rank * WORKFLOW_NODE_COLUMN_GAP, y: 54 + row * 156 } };
    });
    setNodes(arranged);
    setIsDirty(true);
    window.setTimeout(() => void fitView({ nodes: canvasFocus && window.innerWidth > 760 ? arranged : arranged.slice(0, window.innerWidth <= 760 ? 1 : 2), padding: canvasFocus ? 0.14 : 0.18, minZoom: window.innerWidth <= 760 ? 0.56 : canvasFocus ? 0.34 : 0.72, maxZoom: 0.95, duration: 350 }), 0);
    flash("已按数据流方向自动排布");
  };
  const effectiveModelBindings = useMemo(() => {
    const saved = selectedTestCase?.input.model_bindings;
    return saved && typeof saved === "object" && !Array.isArray(saved)
      ? saved as Record<string, string>
      : modelBindings;
  }, [modelBindings, selectedTestCase]);
  const currentReusableInput = () => runMode === "replay"
    ? {
        camera_id: runCameraId,
        observation_seconds: runObservationSeconds,
        model_bindings: effectiveModelBindings,
        persist_events: persistEvents,
      }
    : {
        frame_count: dryRunFrameCount,
        candidate_events: dryRunCandidateEvents,
      };
  const applyTestCase = (caseId: string) => {
    setSelectedTestCaseId(caseId);
    setRunAssertion(null);
    const item = testCasesApi.data.items.find((testCase) => testCase.id === caseId);
    if (!item) return;
    setRunMode(item.mode);
    if (item.mode === "replay") {
      setRunCameraId(String(item.input.camera_id ?? ""));
      setRunObservationSeconds(Number(item.input.observation_seconds ?? 10));
      setPersistEvents(Boolean(item.input.persist_events));
    } else {
      setDryRunFrameCount(Number(item.input.frame_count ?? 300));
      setDryRunCandidateEvents(Number(item.input.candidate_events ?? 0));
    }
    flash(`已载入测试用例：${item.name}`);
  };
  const saveTestCase = async (updateExisting = false) => {
    const name = updateExisting ? selectedTestCase?.name ?? "" : testCaseName.trim();
    if (name.length < 2) return flash("测试用例名称至少需要 2 个字符", "error");
    if (runMode === "replay" && !runCameraId) return flash("请先选择回放视频点位", "error");
    setSavingTestCase(true);
    try {
      const target = updateExisting && selectedTestCase
        ? `/api/workflows/${workflowId}/test-cases/${selectedTestCase.id}`
        : `/api/workflows/${workflowId}/test-cases`;
      const result = await apiRequest<WorkflowTestCaseRecord>(target, {
        method: updateExisting ? "PUT" : "POST",
        body: JSON.stringify({
          name,
          mode: runMode,
          input: currentReusableInput(),
          expected: {
            require_success: true,
            min_candidate_events: updateExisting
              ? Number(selectedTestCase?.expected.min_candidate_events ?? 0)
              : expectedMinEvents,
          },
        }),
      });
      await testCasesApi.reload();
      setSelectedTestCaseId(result.id);
      setShowTestCaseModal(false);
      setTestCaseName("");
      flash(updateExisting ? "测试用例已更新" : "测试用例已保存，可重复执行");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "保存测试用例失败", "error");
    } finally {
      setSavingTestCase(false);
    }
  };
  const deleteSelectedTestCase = async () => {
    if (!selectedTestCase || !await confirm({ title: "删除工作流测试用例", message: `将删除“${selectedTestCase.name}”，此操作不可恢复。`, confirmLabel: "确认删除", tone: "danger" })) return;
    try {
      await apiRequest(`/api/workflows/${workflowId}/test-cases/${selectedTestCase.id}`, { method: "DELETE" });
      setSelectedTestCaseId("");
      await testCasesApi.reload();
      flash("测试用例已删除");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "删除测试用例失败", "error");
    }
  };
  const loadRunTrace = async (run: WorkflowRunRecord) => {
    try {
      const trace = await apiRequest<ListResponse<WorkflowRunNodeRecord>>(
        `/api/workflows/${workflowId}/runs/${run.id}/nodes`,
      );
      setRunResult(run);
      setRunNodes(trace.items);
      setSelectedRunNodeId(trace.items[0]?.node_id ?? "");
      setRunAssertion(null);
      setDrawer("trace");
    } catch (reason) {
      flash(
        reason instanceof Error ? reason.message : "读取 Trace 失败",
        "error",
      );
    }
  };
  const runWorkflow = async () => {
    if (running) return;
    if (!(await save(false))) return;
    const checked = await apiRequest<WorkflowValidation>(`/api/workflows/${workflowId}/validate`, { method: "POST" }).catch((reason) => {
      flash(reason instanceof Error ? reason.message : "运行前校验失败", "error");
      return null;
    });
    if (!checked) return;
    setValidation(checked);
    if (!checked.valid) {
      setDrawer("validation");
      return flash(`运行前检查发现 ${checked.errors.length} 个阻断问题`, "error");
    }
    if (runMode === "replay" && !runCameraId)
      return flash("请选择要回放的视频通道", "error");
    setRunning(true);
    setRunNodes([]);
    setRunAssertion(null);
    const input = {
      ...currentReusableInput(),
      test_case_id: selectedTestCase?.id ?? "",
      test_case_name: selectedTestCase?.name ?? "",
      use_draft: true,
    };
    try {
      const result = await apiRequest<WorkflowRunRecord>(
        `/api/workflows/${workflowId}/runs`,
        { method: "POST", body: JSON.stringify({ mode: runMode, input }) },
      );
      const trace = await apiRequest<ListResponse<WorkflowRunNodeRecord>>(
        `/api/workflows/${workflowId}/runs/${result.id}/nodes`,
      );
      setRunResult(result);
      setRunNodes(trace.items);
      setSelectedRunNodeId(trace.items[0]?.node_id ?? "");
      if (selectedTestCase) {
        const requireSuccess = selectedTestCase.expected.require_success !== false;
        const minimumEvents = Number(selectedTestCase.expected.min_candidate_events ?? 0);
        const passed = (!requireSuccess || result.status === "已完成") && result.candidate_events >= minimumEvents;
        setRunAssertion({
          passed,
          message: passed
            ? `测试用例“${selectedTestCase.name}”通过：输出 ${result.candidate_events} 个候选事件，要求至少 ${minimumEvents} 个`
            : `测试用例“${selectedTestCase.name}”未通过：状态 ${result.status}，输出 ${result.candidate_events} 个候选事件，要求至少 ${minimumEvents} 个`,
        });
      }
      setDrawer("trace");
      await runsApi.reload();
      flash(
        result.status === "已完成"
          ? runMode === "replay"
            ? "真实视频回放完成"
            : "控制面模拟完成"
          : result.error || "工作流运行失败",
        result.status === "已完成" ? "success" : "error",
      );
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "运行失败", "error");
    } finally {
      setRunning(false);
    }
  };
  const onConnect = (connection: Connection) => {
    const issue = workflowConnectionIssue(nodes, connection.source, connection.target);
    if (issue) return flash(issue, "error");
    const source = nodes.find((node) => node.id === connection.source);
    const outputType = source?.data.outputType ?? "";
    checkpoint();
    setIsDirty(true);
    setEdges((current) =>
      addEdge(
        { ...connection, type: "smoothstep", data: { dataType: outputType } },
        current,
      ),
    );
  };
  const isValidConnection = (connection: Connection | Edge) => !workflowConnectionIssue(nodes, connection.source, connection.target);
  const onConnectEnd = (event: MouseEvent | TouchEvent, connectionState: { isValid: boolean | null; fromNode: { id: string } | null; fromHandle: { id?: string | null; type?: string } | null; toNode?: { id: string } | null }) => {
    if (connectionState.isValid || !connectionState.fromNode || connectionState.fromHandle?.type === "target") return;
    if (connectionState.toNode) {
      const issue = workflowConnectionIssue(nodes, connectionState.fromNode.id, connectionState.toNode.id);
      if (issue) flash(issue, "error");
      return;
    }
    const client = "changedTouches" in event ? event.changedTouches[0] : event;
    if (!client) return;
    const point = screenToFlowPosition({ x: client.clientX, y: client.clientY });
    const canvas = document.querySelector<HTMLElement>(".flow-canvas");
    const bounds = canvas?.getBoundingClientRect();
    if (!bounds) return;
    setContextMenu({
      x: Math.max(8, Math.min(client.clientX - bounds.left, bounds.width - 288)),
      y: Math.max(8, Math.min(client.clientY - bounds.top, bounds.height - 360)),
      flowX: point.x,
      flowY: point.y,
      sourceNodeId: connectionState.fromNode.id,
      sourceHandle: connectionState.fromHandle?.id,
    });
    setContextQuery("");
  };
  const addPaletteNode = (
    title: string,
    iconKey: string,
    kind: NodeKind,
    inputType: string,
    outputType: string,
    position?: { x: number; y: number },
  ) => {
    if (contextMenu?.sourceNodeId) {
      const source = nodes.find((node) => node.id === contextMenu.sourceNodeId);
      if (source && !isWorkflowPortCompatible(source.data.outputType ?? "", inputType)) {
        flash(`${source.data.title} 输出 ${source.data.outputType || "未声明"}，不能连接到需要 ${inputType || "无输入"} 的节点`, "error");
        return;
      }
    }
    checkpoint();
    setIsDirty(true);
    const id = `node-${Date.now()}`;
    const newNode: PlatformNode = {
      id,
      type: "platform",
      position: position ?? {
        x: 80 + (nodes.length % 3) * WORKFLOW_NODE_COLUMN_GAP,
        y: 80 + Math.floor(nodes.length / 3) * 156,
      },
      data: {
        title,
        meta: "待配置",
        kind,
        iconKey,
        inputType,
        outputType,
        config: defaultNodeConfig(title, kind),
      },
    };
    setNodes((current) => [...current, newNode]);
    if (contextMenu?.sourceNodeId) {
      const source = nodes.find((node) => node.id === contextMenu.sourceNodeId);
      setEdges((current) => addEdge({
        id: `edge-${contextMenu.sourceNodeId}-${id}-${Date.now()}`,
        source: contextMenu.sourceNodeId as string,
        sourceHandle: contextMenu.sourceHandle ?? undefined,
        target: id,
        type: "smoothstep",
        data: { dataType: source?.data.outputType ?? "" },
      }, current));
    }
    setSelectedId(id);
    setContextMenu(null);
    setContextQuery("");
    flash(`已添加“${title}”节点`);
  };
  const applyFireTemplate = async () => {
    if (nodes.length && !await confirm({ title: "替换当前工作流画布", message: "将使用标准火情识别骨架替换当前画布，未保存的节点和连线会被覆盖。", confirmLabel: "确认替换", tone: "warning" })) return;
    checkpoint();
    const stamp = Date.now();
    const camera = camerasApi.data.items[0];
    const detectionModel = modelsApi.data.items.find((model) => /检测|YOLO/.test(`${model.type} ${model.name}`));
    const specs: Array<[string,string,NodeKind,string,string,string,NodeConfig,{x:number;y:number}]> = [
      ["source","GB28181/RTSP视频源","source","camera","","VideoStream",{camera_id:camera?.id},{x:50,y:110}],
      ["sample","抽帧采样","process","frame","VideoStream","Frame",{operation:"sample",capture_interval_seconds:2,images_per_interval:1},{x:410,y:110}],
      ["detect","目标检测","model","box","Frame","Detection[]",{model_id:detectionModel?.id,confidence:0.45,max_inference_frames:30},{x:770,y:110}],
      ["threshold","阈值判断","logic","fork","Detection[]","Detection[]",{operation:"threshold",operator:">",confidence:0.4},{x:1130,y:110}],
      ["window","连续命中窗口","logic","layers","Detection[]","Detection[]",{operation:"window",min_hits:3},{x:1490,y:50}],
      ["event","事件标准化","output","database","Detection[]","Event",{operation:"event"},{x:1850,y:50}],
      ["trace","低置信度留样","output","database","Detection[]","JSON",{operation:"trace",trace_action:"review_sample",trace_label:"置信度不高于 0.4"},{x:1490,y:300}],
    ];
    const templateNodes: PlatformNode[] = specs.map(([suffix,title,kind,iconKey,inputType,outputType,config,position])=>({id:`fire-${suffix}-${stamp}`,type:"platform",position,data:{title,kind,iconKey,inputType,outputType,meta:suffix==="source"?(camera?.name??"待绑定视频点位"):suffix==="detect"?(detectionModel?`${detectionModel.name} ${detectionModel.version}`:"待绑定检测模型"):suffix==="threshold"?"置信度 > 0.4":suffix==="trace"?"不告警，只留样复核":"火情默认配置",config}}));
    const nodeBySuffix = Object.fromEntries(specs.map(([suffix], index) => [suffix, templateNodes[index]]));
    const connect = (source: string, target: string, sourceHandle?: string): Edge => ({
      id: `edge-${nodeBySuffix[source].id}-${nodeBySuffix[target].id}`,
      source: nodeBySuffix[source].id,
      target: nodeBySuffix[target].id,
      sourceHandle,
      type: "smoothstep",
      data: { dataType: nodeBySuffix[source].data.outputType },
    });
    const templateEdges: Edge[] = [
      connect("source", "sample"),
      connect("sample", "detect"),
      connect("detect", "threshold"),
      connect("threshold", "window", "true"),
      connect("window", "event"),
      connect("threshold", "trace", "false"),
    ];
    setNodes(templateNodes); setEdges(templateEdges); setSelectedId(templateNodes[0].id); setIsDirty(true);
    window.setTimeout(()=>void fitView({nodes:canvasFocus&&window.innerWidth>760?templateNodes:templateNodes.slice(0,window.innerWidth<=760?1:2),padding:canvasFocus?0.14:0.18,minZoom:window.innerWidth<=760?0.56:canvasFocus?0.34:0.72,maxZoom:0.95,duration:350}),0);
    flash(camera && detectionModel ? "火情流程已生成并自动绑定首个视频点位和检测模型" : "火情流程已生成，请补齐视频点位和检测模型");
  };
  useEffect(() => {
    const onSaveShortcut = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault(); void save();
      }
      if (event.key === "Escape") setContextMenu(null);
    };
    window.addEventListener("keydown", onSaveShortcut);
    return () => window.removeEventListener("keydown", onSaveShortcut);
  });
  const updateSelected = (changes: Partial<PlatformNodeData>) => {
    checkpoint();
    setIsDirty(true);
    setNodes((current) =>
      current.map((node) =>
        node.id === selectedId
          ? { ...node, data: { ...node.data, ...changes } }
          : node,
      ),
    );
  };
  const updateSelectedConfig = (changes: Partial<NodeConfig>) => {
    if (!selectedNode) return;
    updateSelected({
      config: { ...(selectedNode.data.config ?? {}), ...changes },
    });
  };
  const updateSelectedPort = (direction: "input" | "output", nextType: string) => {
    if (!selectedNode) return;
    if (direction === "input") {
      const incompatible = edges
        .filter((edge) => edge.target === selectedNode.id)
        .map((edge) => nodes.find((node) => node.id === edge.source))
        .find((source) => source && !isWorkflowPortCompatible(source.data.outputType ?? "", nextType));
      if (incompatible) {
        flash(`${incompatible.data.title} 已输出 ${incompatible.data.outputType || "未声明"}，请先删除该连线再修改输入类型`, "error");
        return;
      }
      updateSelected({ inputType: nextType });
      return;
    }
    const incompatible = edges
      .filter((edge) => edge.source === selectedNode.id)
      .map((edge) => nodes.find((node) => node.id === edge.target))
      .find((target) => target && !isWorkflowPortCompatible(nextType, target.data.inputType ?? ""));
    if (incompatible) {
      flash(`${incompatible.data.title} 需要 ${incompatible.data.inputType || "未声明"}，请先删除该连线再修改输出类型`, "error");
      return;
    }
    updateSelected({ outputType: nextType });
    setEdges((current) => current.map((edge) => edge.source === selectedNode.id
      ? { ...edge, data: { ...(edge.data ?? {}), dataType: nextType } }
      : edge));
  };
  const bindCamera = (cameraId: string) => {
    const camera = camerasApi.data.items.find((item) => item.id === cameraId);
    if (!camera) return;
    setRunCameraId(camera.id);
    updateSelected({
      meta: camera.id,
      config: { ...(selectedNode?.data.config ?? {}), camera_id: camera.id },
    });
  };
  const bindModel = (modelId: string) => {
    const model = modelsApi.data.items.find((item) => item.id === modelId);
    if (!model) return;
    updateSelected({
      meta: `${model.name} ${model.version}`,
      config: { ...(selectedNode?.data.config ?? {}), model_id: model.id },
    });
  };
  const updateRoi = (index: number, value: number) => {
    const roi = Array.isArray(selectedNode?.data.config?.roi)
      ? [...(selectedNode?.data.config?.roi as number[])]
      : [0, 0, 1, 1];
    roi[index] = value;
    updateSelectedConfig({ roi });
  };
  const deleteSelected = () => {
    if (!selectedNode) return;
    checkpoint();
    setIsDirty(true);
    setNodes((current) => current.filter((node) => node.id !== selectedId));
    setEdges((current) =>
      current.filter(
        (edge) => edge.source !== selectedId && edge.target !== selectedId,
      ),
    );
    setSelectedId("");
    flash("节点已删除");
  };

  const selectedConfig = selectedNode?.data.config ?? {};
  const handleNodesChange = (changes: NodeChange<PlatformNode>[]) => {
    onNodesChange(changes);
    if (hydrated.current && changes.some((change) => ["add", "remove", "replace", "position"].includes(change.type))) {
      setIsDirty(true);
    }
  };
  const handleEdgesChange = (changes: EdgeChange<Edge>[]) => {
    onEdgesChange(changes);
    if (hydrated.current && changes.some((change) => ["add", "remove", "replace"].includes(change.type))) {
      setIsDirty(true);
    }
  };
  const isTrackingNode = Boolean(
    selectedNode?.data.title.includes("跟踪") ||
      selectedConfig.operation === "track",
  );
  const inboundEdges = edges.filter((edge) => edge.target === selectedId);
  const outboundEdges = edges.filter((edge) => edge.source === selectedId);
  const selectedRunNode = runNodes.find((node) => node.node_id === selectedRunNodeId) ?? runNodes[0];
  const selectedRunArtifacts = (Array.isArray(selectedRunNode?.output_summary.artifacts) ? selectedRunNode.output_summary.artifacts : []) as unknown as WorkflowNodeArtifact[];
  const versionDiffState = useMemo(() => {
    if (diffVersion === null) return null;
    const current = versionsApi.data.items.find((item) => item.version === diffVersion);
    if (!current) return null;
    const baseline = [...versionsApi.data.items]
      .filter((item) => item.version < current.version)
      .sort((left, right) => right.version - left.version)[0];
    return {
      current,
      baseline,
      diff: workflowVersionDiff(current.definition, baseline?.definition),
    };
  }, [diffVersion, versionsApi.data.items]);
  const runSampledImages = Number(runResult?.summary.sampled_images ?? runNodes.find((node) => node.node_title.includes("抽帧") || node.node_title.includes("采样"))?.output_summary.records ?? 0);
  const runInferenceImages = Number(runResult?.summary.inference_images ?? runNodes.find((node) => String(node.output_summary.executor ?? ""))?.output_summary.records ?? 0);
  const runArtifactMode = String(runResult?.summary.artifact_retention_mode ?? "");
  const runArtifactCount = Number(runResult?.summary.artifact_count ?? 0);
  const runArtifactUniqueCount = Number(runResult?.summary.artifact_unique_count ?? runArtifactCount);
  const runEdgeTransfers = useMemo<WorkflowEdgeTransfer[]>(() => {
    const raw = runResult?.summary.edge_transfers;
    if (!Array.isArray(raw)) return [];
    return raw.flatMap((item) => {
      if (!item || typeof item !== "object") return [];
      const transfer = item as Record<string, unknown>;
      return [{
        source: String(transfer.source ?? ""),
        target: String(transfer.target ?? ""),
        source_handle: String(transfer.source_handle ?? ""),
        target_handle: String(transfer.target_handle ?? ""),
        data_type: String(transfer.data_type ?? ""),
        records: Number(transfer.records ?? 0),
        simulated: Boolean(transfer.simulated),
      }];
    });
  }, [runResult]);
  const displayNodes = useMemo<PlatformNode[]>(() => {
    const traces = new Map(runNodes.map((trace) => [trace.node_id, trace]));
    return nodes.map((node) => {
      const trace = traces.get(node.id);
      if (!trace) return node;
      return {
        ...node,
        data: {
          ...node.data,
          runtime: {
            status: trace.status,
            inputRecords: Number(trace.input_summary.records ?? 0),
            outputRecords: Number(trace.output_summary.records ?? 0),
            matched: trace.output_summary.matched === undefined ? undefined : Number(trace.output_summary.matched),
            unmatched: trace.output_summary.unmatched === undefined ? undefined : Number(trace.output_summary.unmatched),
            durationMs: Number(trace.duration_ms ?? 0),
          },
        },
      };
    });
  }, [nodes, runNodes]);
  const displayEdges = useMemo<Edge[]>(() => edges.map((edge) => {
    const sourceNode = nodes.find((node) => node.id === edge.source);
    const sourceTrace = runNodes.find((trace) => trace.node_id === edge.source);
    const sourceHandle = String(edge.sourceHandle ?? "");
    const transfer = runEdgeTransfers.find((item) => item.source === edge.source && item.target === edge.target && item.source_handle === sourceHandle);
    const threshold = sourceNode?.data.config?.operation === "threshold" || sourceNode?.data.title.includes("阈值");
    const fallbackRecords = threshold
      ? Number(sourceHandle === "false" ? sourceTrace?.output_summary.unmatched ?? 0 : sourceTrace?.output_summary.matched ?? 0)
      : Number(sourceTrace?.output_summary.records ?? 0);
    const records = transfer?.records ?? fallbackRecords;
    const hasRuntime = Boolean(transfer || sourceTrace);
    const dataType = transfer?.data_type || String(edge.data?.dataType ?? sourceNode?.data.outputType ?? "数据");
    const label = threshold
      ? `${workflowBranchExpression(sourceNode?.data.config, sourceHandle)}${hasRuntime ? ` · ${records} 条` : ""}`
      : `${dataType}${hasRuntime ? ` · ${records} 条` : ""}`;
    const branchColor = sourceHandle === "true" ? "#168663" : sourceHandle === "false" ? "#7b8798" : "#61728b";
    return {
      ...edge,
      label,
      animated: running,
      interactionWidth: 28,
      style: { ...(edge.style ?? {}), stroke: branchColor, strokeWidth: hasRuntime && records > 0 ? 2.4 : 1.6 },
      labelStyle: { fill: branchColor, fontSize: 11, fontWeight: 600 },
      labelBgStyle: { fill: "#ffffff", fillOpacity: 0.96, stroke: "#d9e1eb", strokeWidth: 1 },
      labelBgPadding: [7, 4] as [number, number],
      labelBgBorderRadius: 5,
    };
  }), [edges, nodes, runEdgeTransfers, runNodes, running]);
  const drawerTitle =
    drawer === "validation"
      ? "发布前校验"
      : drawer === "trace"
        ? "工作流运行结果"
        : drawer === "versions"
          ? "不可变版本历史"
          : drawer === "runs"
            ? "工作流运行记录"
            : "运行配置";
  const drawerSubtitle =
    drawer === "validation"
      ? "DAG、端口、必填配置和连通性"
      : drawer === "trace"
        ? `${runResult?.id ?? "—"} · ${runResult?.execution_mode === "replay" ? "真实视频回放" : "控制面模拟"} · ${runResult?.status ?? "—"}`
        : drawer === "versions"
          ? "回滚会把历史快照恢复为新的发布版本"
          : drawer === "runs"
            ? "真实回放和控制面模拟均保留完整 Trace"
            : `运行已发布 v${workflow.published_version || "—"}，模型绑定可作为本次覆盖参数`;

  return (
    <div className="workflow-editor">
      <Notice message={notice} tone={noticeTone} />
      <div className="editor-topbar">
        <div className="workflow-title">
          <button
            className="back-button"
            title="返回工作流列表"
            onClick={onBack}
          >
            <ArrowLeft size={17}/>
          </button>
          <div>
            <strong>{workflow.name}</strong>
            <span>工作流 / 可视化编排</span>
          </div>
          <Status tone={workflow.status === "已发布" ? "green" : "amber"}>
            {workflow.status === "已发布"
              ? `已发布 v${workflow.published_version}`
              : `草稿 v${workflow.draft_version}`}
          </Status>
          <span className={`workflow-save-state ${isDirty ? "dirty" : ""}`}>{isDirty ? "有未保存更改" : savedAt ? `已保存 ${savedAt}` : "尚未保存"}</span>
          <Status tone={readiness.ready ? "green" : "amber"}>运行就绪 {readiness.passed}/{readiness.checks.length}</Status>
        </div>
        <div className="editor-actions">
          <button title="撤销" onClick={undo}>
            <Undo2 size={15} />
          </button>
          <button title="重做" onClick={redo}>
            <RotateCcw size={15} />
          </button>
          <i />
          <Button
            className="editor-action-secondary"
            title={canvasFocus ? "退出画布专注模式" : "进入画布专注模式"}
            icon={canvasFocus ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
            onClick={() => {
              const nextFocus = !canvasFocus;
              setCanvasFocus(nextFocus);
              window.setTimeout(() => void fitView({ nodes: nextFocus && window.innerWidth > 760 ? nodes : nodes.slice(0, window.innerWidth <= 760 ? 1 : 2), padding: nextFocus ? 0.14 : 0.18, minZoom: window.innerWidth <= 760 ? 0.56 : nextFocus ? 0.34 : 0.72, maxZoom: 0.95, duration: 350 }), 100);
            }}
          >
            <span className="editor-action-label">{canvasFocus ? "退出专注" : "专注画布"}</span>
          </Button>
          <Button className="editor-action-secondary" title="自动布局" icon={<LayoutGrid size={15} />} onClick={autoLayout}>
            <span className="editor-action-label">自动布局</span>
          </Button>
          <Button
            className="editor-action-secondary"
            title="版本历史"
            icon={<History size={15} />}
            onClick={() => setDrawer("versions")}
          >
            <span className="editor-action-label">版本</span>
          </Button>
          <Button
            className="editor-action-secondary"
            title="运行记录"
            icon={<Activity size={15} />}
            onClick={() => { setRunPage(1); setDrawer("runs"); }}
          >
            <span className="editor-action-label">运行记录</span>
          </Button>
          <Button
            icon={<CheckCircle2 size={15} />}
            onClick={() => void validate()}
          >
            校验
          </Button>
          <Button icon={<Save size={15} />} onClick={() => void save()}>
            保存
          </Button>
          <Button
            onClick={openRunConfig}
            icon={running ? <CircleStop size={15} /> : <Play size={15} />}
            disabled={running}
          >
            {running ? "运行中" : "试运行"}
          </Button>
          <Button variant="primary" onClick={() => void publish()}>
            发布
          </Button>
        </div>
      </div>
      <div className={`editor-body ${canvasFocus ? "focus-canvas" : ""}`}>
        <aside className="node-palette">
          <Button className="workflow-template-button" icon={<Sparkles size={15}/>} onClick={applyFireTemplate}>火情识别流程</Button>
          <div className="palette-search">
            <Search size={15} />
            <input
              value={paletteQuery}
              onChange={(event) => setPaletteQuery(event.target.value)}
              placeholder="搜索节点"
            />
          </div>
          {visiblePalette.map((group) => (
            <div className="node-group" key={group.title}>
              <button className="node-group-title" onClick={()=>setCollapsedGroups(current=>current.includes(group.title)?current.filter(item=>item!==group.title):[...current,group.title])}>
                <strong>{group.title}</strong>
                <ChevronDown size={14} className={collapsedGroups.includes(group.title)?"collapsed":""}/>
              </button>
              {!collapsedGroups.includes(group.title) ? group.nodes.map(
                ([label, iconKey, kind, inputType, outputType]) => {
                  const Icon = iconMap[iconKey];
                  return (
                    <button
                      key={label}
                      onClick={() =>
                        addPaletteNode(
                          label,
                          iconKey,
                          kind,
                          inputType,
                          outputType,
                        )
                      }
                    >
                      <span>
                        <Icon size={16} />
                      </span>
                      {label}
                    </button>
                  );
                },
              ) : null}
            </div>
          ))}
        </aside>
        <section className="flow-canvas">
          <ReactFlow
            nodes={displayNodes}
            edges={displayEdges}
            nodeTypes={nodeTypes}
            onNodesChange={handleNodesChange}
            onEdgesChange={handleEdgesChange}
            onConnect={onConnect}
            onConnectEnd={onConnectEnd}
            isValidConnection={isValidConnection}
            onNodeClick={(_, node) => setSelectedId(node.id)}
            onPaneClick={() => setContextMenu(null)}
            onPaneContextMenu={(event) => {
              event.preventDefault();
              const point = screenToFlowPosition({ x: event.clientX, y: event.clientY });
              const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect();
              setContextMenu({ x: event.clientX - bounds.left, y: event.clientY - bounds.top, flowX: point.x, flowY: point.y });
              setContextQuery("");
            }}
            minZoom={0.32}
            maxZoom={1.6}
            deleteKeyCode={["Backspace", "Delete"]}
            connectionRadius={28}
          >
            <Background gap={18} size={1} />
            <Controls position="bottom-left" />
            <MiniMap
              position="bottom-right"
              pannable
              zoomable
              nodeColor={(node) =>
                node.data.kind === "output"
                  ? "#13a67a"
                  : node.data.kind === "model" || node.data.kind === "ai"
                    ? "#7b61d1"
                    : "#315ef5"
              }
            />
          </ReactFlow>
          {contextMenu ? <div className="workflow-context-menu" style={{ left: contextMenu.x, top: contextMenu.y }} onContextMenu={event => event.preventDefault()}>
            <header><strong>{contextMenu.sourceNodeId ? "连接到新节点" : "添加节点"}</strong><small>{contextMenu.sourceNodeId ? `只显示可接收 ${nodes.find((node) => node.id === contextMenu.sourceNodeId)?.data.outputType || "当前输出"} 的节点` : "输入名称筛选"}</small></header>
            <div className="context-search"><Search size={15}/><input autoFocus value={contextQuery} onChange={event=>setContextQuery(event.target.value)} placeholder="搜索节点"/></div>
            <div className="context-node-list">{contextNodeOptions.map(({group,node:[label,iconKey,kind,inputType,outputType]})=>{const Icon=iconMap[iconKey];return <button key={`${group}-${label}`} onClick={()=>addPaletteNode(label,iconKey,kind,inputType,outputType,{x:contextMenu.flowX,y:contextMenu.flowY})}><span><Icon size={16}/></span><p><strong>{label}</strong><small>{group} · {inputType || "触发"} → {outputType || "结束"}</small></p><Plus size={15}/></button>})}{!contextNodeOptions.length?<p className="context-node-empty">没有与当前输出类型兼容的节点</p>:null}</div>
          </div> : null}
          {running || runResult ? (
            <div
              className={`run-banner ${runResult?.status === "失败" ? "failed" : ""}`}
            >
              <span className="pulse-dot" />
              <strong>
                {running
                  ? "工作流运行中"
                  : runResult?.status === "失败"
                    ? "运行失败"
                    : "运行完成"}
              </strong>
              <span>
                截取 {runSampledImages} 张 · 识别 {runInferenceImages} 张 · 发现{" "}
                {runResult?.candidate_events ?? 0} 个候选事件
              </span>
              {runResult ? (
                <button onClick={() => setDrawer("trace")}>查看节点输出</button>
              ) : null}
            </div>
          ) : null}
        </section>
        <aside className={`node-inspector ${selectedNode ? "has-selection" : ""}`}>
          <div className="inspector-head">
            <div>
              <Settings2 size={17} />
              <strong>节点配置</strong>
            </div>
            <button onClick={() => setSelectedId("")}>×</button>
          </div>
          {selectedNode ? (
            <>
              <div className="selected-node-title">
                <span className="model-node-icon">
                  {(() => {
                    const Icon = iconMap[selectedNode.data.iconKey] ?? Box;
                    return <Icon size={19} />;
                  })()}
                </span>
                <div>
                  <strong>{selectedNode.data.title}</strong>
                  <small>{selectedNode.id}</small>
                </div>
                <button
                  title="复制节点配置"
                  onClick={() => {
                    void navigator.clipboard?.writeText(
                      JSON.stringify(selectedNode, null, 2),
                    );
                    flash("节点 JSON 已复制");
                  }}
                >
                  <Copy size={14} />
                </button>
              </div>
              <div className="inspector-tabs">
                {(["配置", "输入输出", "运行资源"] as InspectorTab[]).map(
                  (tab) => (
                    <button
                      key={tab}
                      className={inspectorTab === tab ? "active" : ""}
                      onClick={() => setInspectorTab(tab)}
                    >
                      {tab}
                    </button>
                  ),
                )}
              </div>
              {inspectorTab === "配置" ? (
                <div className="config-form">
                <label>
                  节点名称
                  <input
                    value={selectedNode.data.title}
                    onChange={(event) =>
                      updateSelected({ title: event.target.value })
                    }
                  />
                </label>
                <label>
                  节点参数/模型版本
                  <input
                    value={selectedNode.data.meta}
                    onChange={(event) =>
                      updateSelected({ meta: event.target.value })
                    }
                  />
                </label>
                {selectedNode.data.kind === "source" ? (
                  <label>
                    视频点位
                    <select
                      value={String(selectedConfig.camera_id ?? "")}
                      onChange={(event) => bindCamera(event.target.value)}
                    >
                      <option value="">请选择视频点位</option>
                      {replayCameras.map((camera) => (
                        <option key={camera.id} value={camera.id}>
                          {camera.name} · {camera.device_code || camera.id} / {camera.channel_code || camera.id}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : null}
                {(selectedNode.data.kind === "model" ||
                  selectedNode.data.kind === "ai") &&
                !isTrackingNode ? (
                  <>
                    <label>
                      可执行模型版本
                      <select
                        value={String(selectedConfig.model_id ?? "")}
                        onChange={(event) => bindModel(event.target.value)}
                      >
                        <option value="">请选择模型版本</option>
                        {selectableModels.map((model) => (
                          <option key={model.id} value={model.id}>
                            {model.name} {model.version} ·{" "}
                            {model.runtime.executor
                              ? String(model.runtime.executor)
                              : "未配置执行器"}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label>
                      单次最多识别图片数
                      <input
                        type="number"
                        min={1}
                        max={100}
                        value={Number(
                          selectedConfig.max_inference_frames ?? 10,
                        )}
                        onChange={(event) =>
                          updateSelectedConfig({
                            max_inference_frames: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    {selectedNode.data.kind === "ai" ? (
                      <label>
                        提示词
                        <textarea
                          value={String(selectedConfig.prompt ?? "")}
                          onChange={(event) =>
                            updateSelectedConfig({ prompt: event.target.value })
                          }
                        />
                      </label>
                    ) : null}
                  </>
                ) : null}
                {selectedNode.data.title.includes("抽帧") ? (
                  <div className="workflow-sampling-config">
                    <strong>截帧频率</strong>
                    <div><label>每<input type="number" min={0.1} max={3600} step={0.1} value={Number(selectedConfig.capture_interval_seconds ?? 1)} onChange={(event) => updateSelectedConfig({ capture_interval_seconds: Number(event.target.value), every_n_frames: undefined })}/><span>秒</span></label><label>截<input type="number" min={1} max={60} value={Number(selectedConfig.images_per_interval ?? 1)} onChange={(event) => updateSelectedConfig({ images_per_interval: Number(event.target.value), every_n_frames: undefined })}/><span>张</span></label></div>
                    <small>系统按视频时间均匀取图，不需要换算原视频帧数。</small>
                  </div>
                ) : null}
                {selectedNode.data.title.toUpperCase().includes("ROI") ? (
                  <div className="form-grid two">
                    {["X", "Y", "宽度", "高度"].map((label, index) => (
                      <label key={label}>
                        {label}
                        <input
                          type="number"
                          min={0}
                          max={1}
                          step={0.01}
                          value={Number(
                            (selectedConfig.roi as number[] | undefined)?.[
                              index
                            ] ?? [0, 0, 1, 1][index],
                          )}
                          onChange={(event) =>
                            updateRoi(index, Number(event.target.value))
                          }
                        />
                      </label>
                    ))}
                  </div>
                ) : null}
                {selectedNode.data.title.includes("质量") ? (
                  <div className="form-grid two">
                    <label>
                      最小清晰度
                      <input
                        type="number"
                        min={0}
                        value={Number(selectedConfig.min_sharpness ?? 20)}
                        onChange={(event) =>
                          updateSelectedConfig({
                            min_sharpness: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    <label>
                      亮度范围
                      <input
                        value={`${Number(selectedConfig.min_brightness ?? 10)} - ${Number(selectedConfig.max_brightness ?? 245)}`}
                        readOnly
                      />
                    </label>
                  </div>
                ) : null}
                {selectedConfig.operation === "threshold" || selectedNode.data.title.includes("阈值") ? (
                  <div className="workflow-condition-config">
                    <label>判断条件<div className="condition-input"><span>识别置信度</span><select aria-label="阈值比较方式" value={String(selectedConfig.operator ?? ">=")} onChange={(event) => updateSelectedConfig({ operator: event.target.value })}><option value=">">大于</option><option value=">=">大于等于</option><option value="<">小于</option><option value="<=">小于等于</option></select><input aria-label="置信度阈值" type="number" min={0} max={1} step={0.01} value={Number(selectedConfig.confidence ?? 0.5)} onChange={(event) => updateSelectedConfig({ confidence: Number(event.target.value) })}/></div></label>
                    <div className="condition-branches"><span className="true">满足条件</span><small>从绿色出口继续告警或复核流程</small><span className="false">不满足条件</span><small>从灰色出口连接“低置信度留样”，不生成告警</small></div>
                  </div>
                ) : null}
                {selectedNode.data.title.includes("窗口") ? (
                  <label>
                    最少连续命中数
                    <input
                      type="number"
                      min={1}
                      value={Number(selectedConfig.min_hits ?? 3)}
                      onChange={(event) =>
                        updateSelectedConfig({
                          min_hits: Number(event.target.value),
                        })
                      }
                    />
                  </label>
                ) : null}
                {selectedNode.data.title.includes("Webhook") ? (
                  <label>
                    Webhook 地址
                    <input
                      value={String(selectedConfig.endpoint ?? "")}
                      onChange={(event) =>
                        updateSelectedConfig({ endpoint: event.target.value })
                      }
                      placeholder="https://..."
                    />
                  </label>
                ) : null}
                <label>
                  节点类型
                  <div className="select-control">
                    {selectedNode.data.kind}
                    <ChevronDown size={14} />
                  </div>
                </label>
                <div
                  className={`config-check ${selectedIssues.length ? "has-error" : ""}`}
                >
                  {selectedIssues.length ? (
                    <XCircle size={16} />
                  ) : (
                    <CheckCircle2 size={16} />
                  )}
                  <div>
                    <strong>
                      {selectedIssues.length
                        ? "配置存在阻断项"
                        : "配置检查通过"}
                    </strong>
                    <small>
                      {selectedIssues[0]?.message ?? "节点端口可继续连接上下游"}
                    </small>
                  </div>
                </div>
                <Button
                  className="full-width"
                  variant="danger"
                  icon={<Trash2 size={15} />}
                  onClick={deleteSelected}
                >
                  删除节点
                </Button>
                </div>
              ) : null}
              {inspectorTab === "输入输出" ? (
                <div className="config-form io-config-form">
                  <div className="port-summary">
                    <div>
                      <span>上游连接</span>
                      <strong>{inboundEdges.length}</strong>
                    </div>
                    <div>
                      <span>下游连接</span>
                      <strong>{outboundEdges.length}</strong>
                    </div>
                  </div>
                  <label>
                    输入数据类型
                    <select
                      aria-label="输入数据类型"
                      value={selectedNode.data.inputType ?? ""}
                      onChange={(event) =>
                        updateSelectedPort("input", event.target.value)
                      }
                    >
                      {WORKFLOW_DATA_TYPES.map((type) => <option key={type || "none-input"} value={type}>{type || "无输入端口"}</option>)}
                    </select>
                  </label>
                  <label>
                    输出数据类型
                    <select
                      aria-label="输出数据类型"
                      value={selectedNode.data.outputType ?? ""}
                      onChange={(event) =>
                        updateSelectedPort("output", event.target.value)
                      }
                    >
                      {WORKFLOW_DATA_TYPES.map((type) => <option key={type || "none-output"} value={type}>{type || "无输出端口"}</option>)}
                    </select>
                  </label>
                  <section className="connection-list">
                    <h3>连接关系</h3>
                    {inboundEdges.map((edge) => (
                      <div key={edge.id}>
                        <span>输入</span>
                        <strong>
                          {nodes.find((node) => node.id === edge.source)?.data
                            .title ?? edge.source}
                        </strong>
                        <small>
                          {String(
                            edge.data?.dataType ??
                              selectedNode.data.inputType ??
                              "未声明",
                          )}
                        </small>
                      </div>
                    ))}
                    {outboundEdges.map((edge) => (
                      <div key={edge.id}>
                        <span>输出</span>
                        <strong>
                          {nodes.find((node) => node.id === edge.target)?.data
                            .title ?? edge.target}
                        </strong>
                        <small>
                          {String(
                            edge.data?.dataType ??
                              selectedNode.data.outputType ??
                              "未声明",
                          )}
                        </small>
                      </div>
                    ))}
                    {!inboundEdges.length && !outboundEdges.length ? (
                      <p>该节点尚未连接上下游。</p>
                    ) : null}
                  </section>
                  <div
                    className={`config-check ${selectedIssues.length ? "has-error" : ""}`}
                  >
                    {selectedIssues.length ? (
                      <XCircle size={16} />
                    ) : (
                      <CheckCircle2 size={16} />
                    )}
                    <div>
                      <strong>
                        {selectedIssues.length
                          ? "端口配置存在阻断项"
                          : "端口检查通过"}
                      </strong>
                      <small>
                        {selectedIssues[0]?.message ??
                          "输入输出类型可用于连线校验"}
                      </small>
                    </div>
                  </div>
                </div>
              ) : null}
              {inspectorTab === "运行资源" ? (
                <div className="config-form runtime-config-form">
                  <div className="runtime-resource-note">
                    <Settings2 size={16} />
                    <div>
                      <strong>节点级运行配额</strong>
                      <span>
                        随工作流草稿保存，发布后成为不可变版本的一部分。
                      </span>
                    </div>
                  </div>
                  <div className="form-grid two">
                    <label>
                      CPU 核数
                      <input
                        type="number"
                        min={0.1}
                        step={0.1}
                        value={Number(selectedConfig.cpu_cores ?? 1)}
                        onChange={(event) =>
                          updateSelectedConfig({
                            cpu_cores: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    <label>
                      内存 GB
                      <input
                        type="number"
                        min={0.25}
                        step={0.25}
                        value={Number(selectedConfig.memory_gb ?? 2)}
                        onChange={(event) =>
                          updateSelectedConfig({
                            memory_gb: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    <label>
                      GPU 数量
                      <input
                        type="number"
                        min={0}
                        step={1}
                        value={Number(
                          selectedConfig.gpu_count ??
                            (selectedNode.data.kind === "model" ||
                            selectedNode.data.kind === "ai"
                              ? 1
                              : 0),
                        )}
                        onChange={(event) =>
                          updateSelectedConfig({
                            gpu_count: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    <label>
                      最大并发
                      <input
                        type="number"
                        min={1}
                        step={1}
                        value={Number(selectedConfig.max_concurrency ?? 1)}
                        onChange={(event) =>
                          updateSelectedConfig({
                            max_concurrency: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    <label>
                      超时时间（秒）
                      <input
                        type="number"
                        min={1}
                        step={1}
                        value={Number(selectedConfig.timeout_seconds ?? 30)}
                        onChange={(event) =>
                          updateSelectedConfig({
                            timeout_seconds: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                    <label>
                      失败重试次数
                      <input
                        type="number"
                        min={0}
                        max={10}
                        step={1}
                        value={Number(selectedConfig.retries ?? 1)}
                        onChange={(event) =>
                          updateSelectedConfig({
                            retries: Number(event.target.value),
                          })
                        }
                      />
                    </label>
                  </div>
                  <div className="resource-footprint">
                    <span>资源配置摘要</span>
                    <strong>
                      {Number(selectedConfig.cpu_cores ?? 1)} CPU ·{" "}
                      {Number(selectedConfig.memory_gb ?? 2)} GB ·{" "}
                      {Number(
                        selectedConfig.gpu_count ??
                          (selectedNode.data.kind === "model" ||
                          selectedNode.data.kind === "ai"
                            ? 1
                            : 0),
                      )}{" "}
                      GPU
                    </strong>
                  </div>
                </div>
              ) : null}
              <div className="inspector-footer">
                <Button
                  className="full-width"
                  icon={<Braces size={15} />}
                  onClick={() => {
                    void navigator.clipboard?.writeText(
                      JSON.stringify(selectedNode, null, 2),
                    );
                    flash("节点 JSON 已复制");
                  }}
                >
                  复制节点JSON
                </Button>
              </div>
            </>
          ) : (
            <div className="preview-empty">
              <Settings2 size={25} />
              <strong>选择一个节点</strong>
              <p>可编辑名称、参数并连接上下游</p>
            </div>
          )}
        </aside>
      </div>
      {drawer ? (
        <section className={`workflow-drawer drawer-${drawer}`}>
          <div className="workflow-drawer-head">
            <div>
              <strong>{drawerTitle}</strong>
              <small>{drawerSubtitle}</small>
            </div>
            <button onClick={() => setDrawer("")}>×</button>
          </div>
          {drawer === "validation" ? (
            <div className="validation-results">
              <div
                className={
                  validation?.valid
                    ? "validation-summary success"
                    : "validation-summary error"
                }
              >
                {validation?.valid ? (
                  <CheckCircle2 size={22} />
                ) : (
                  <XCircle size={22} />
                )}
                <p>
                  <strong>
                    {validation?.valid ? "校验通过" : "存在阻断问题"}
                  </strong>
                  <small>
                    {validation
                      ? `${validation.errors.length} 个错误 · ${validation.warnings.length} 个警告 · ${validation.node_count} 个节点 · 条件分支 ${validation.branch_coverage?.connected_branches ?? 0}/${validation.branch_coverage?.required_branches ?? 0}`
                      : "尚未执行校验"}
                  </small>
                </p>
              </div>
              <div className="issue-list">
                {[
                  ...(validation?.errors ?? []),
                  ...(validation?.warnings ?? []),
                ].map((issue, index) => (
                  <button
                    key={`${issue.code}-${index}`}
                    onClick={() =>
                      issue.node_id && setSelectedId(issue.node_id)
                    }
                  >
                    <Status
                      tone={
                        (validation?.errors ?? []).includes(issue)
                          ? "red"
                          : "amber"
                      }
                    >
                      {issue.code}
                    </Status>
                    <span>{issue.message}</span>
                    {issue.node_id ? <small>{issue.node_id}</small> : null}
                  </button>
                ))}
                {validation?.valid && !validation.warnings.length ? (
                  <p>所有发布门禁均已通过，可以发布不可变版本。</p>
                ) : null}
              </div>
            </div>
          ) : drawer === "trace" ? (
            <div className="workflow-result-view">
              <aside>{runNodes.map((node,index)=><button key={node.node_id} className={selectedRunNode?.node_id===node.node_id?'active':''} onClick={()=>setSelectedRunNodeId(node.node_id)}><span>{index+1}</span><p><strong>{node.node_title}</strong><small>{String(node.output_summary.media_type??'JSON')} · {String(node.output_summary.records??0)} 条 · {node.duration_ms} ms</small></p><Status tone={node.status==='已完成'?'green':'red'}>{node.status}</Status></button>)}</aside>
              <main>{runArtifactMode==='space_saving'?<div className="workflow-storage-note"><AlertTriangle size={15}/><span><strong>证据省空间模式</strong><small>本次保留 {runArtifactCount} 张节点图片，其中 {runArtifactUniqueCount} 份唯一内容；节点JSON和告警结果完整保留。</small></span></div>:null}{runAssertion?<div className={`workflow-test-assertion ${runAssertion.passed?'passed':'failed'}`}>{runAssertion.passed?<CheckCircle2 size={17}/>:<XCircle size={17}/>}<span>{runAssertion.message}</span></div>:null}{selectedRunNode?<><header><div><h3>{selectedRunNode.node_title}</h3><p>{selectedRunNode.node_id} · 输出 {String(selectedRunNode.output_summary.media_type??'JSON')}</p></div><div><span>耗时<strong>{selectedRunNode.duration_ms} ms</strong></span><span>记录<strong>{String(selectedRunNode.output_summary.records??0)}</strong></span><span>检测框<strong>{String(selectedRunNode.output_summary.detections??0)}</strong></span></div></header>{selectedRunNode.error?<div className="workflow-result-error"><XCircle size={16}/>{selectedRunNode.error}</div>:null}{selectedRunArtifacts.length?<section className="workflow-result-images"><h4>图片输出与告警画框</h4><div>{selectedRunArtifacts.map((artifact,index)=><figure key={`${artifact.uri}-${index}`}><AuthenticatedImage src={artifact.uri} alt={`${selectedRunNode.node_title} 第${artifact.frame_index}帧`}/><figcaption><span>帧 #{artifact.frame_index} · {(artifact.timestamp_ms/1000).toFixed(2)}s</span><b>{artifact.detections?.length??0} 个框</b></figcaption></figure>)}</div></section>:<div className="workflow-result-no-image"><Eye size={20}/><span>{runResult?.execution_mode==='dry_run'?'控制面模拟不生成图片；请选择真实视频回放。':'当前节点没有图片输出'}</span></div>}<section className="workflow-result-json"><div><h4>输出内容</h4><span>完整结构化结果</span></div><pre>{JSON.stringify(selectedRunNode.output_summary,null,2)}</pre></section><section className="workflow-result-json input"><div><h4>输入摘要</h4></div><pre>{JSON.stringify(selectedRunNode.input_summary,null,2)}</pre></section></>:<div className="workflow-result-no-image"><Eye size={20}/><span>没有可查看的节点结果</span></div>}</main>
            </div>
          ) : drawer === "versions" ? (
            <div className="version-list">
              {versionsApi.data.items.map((version) => (
                <div className="workflow-version-entry" key={version.version}>
                  <div className="workflow-version-row">
                    <span className="version-number">v{version.version}</span>
                    <p>
                      <strong>
                        {version.source_version
                          ? `从 v${version.source_version} 回滚恢复`
                          : "正式发布版本"}
                      </strong>
                      <small>
                        {version.created_by} ·{" "}
                        {new Date(version.published_at).toLocaleString("zh-CN")} ·{" "}
                        {version.validation.node_count ?? version.definition.nodes?.length ?? 0} 个节点
                      </small>
                    </p>
                    <Status tone={version.version === workflow.published_version ? "green" : "gray"}>
                      {version.version === workflow.published_version ? "当前生产" : "历史版本"}
                    </Status>
                    <Button variant="ghost" onClick={() => setDiffVersion(diffVersion === version.version ? null : version.version)}>
                      {diffVersion === version.version ? "收起差异" : "查看差异"}
                    </Button>
                    {version.version !== workflow.published_version ? (
                      <Button variant="ghost" onClick={() => void rollback(version.version)}>回滚到此版本</Button>
                    ) : null}
                  </div>
                  {versionDiffState?.current.version === version.version ? (
                    <div className="workflow-version-diff">
                      <header>
                        <strong>v{version.version} 对比 {versionDiffState.baseline ? `v${versionDiffState.baseline.version}` : "空白版本"}</strong>
                        <span>节点与连线参数均纳入比较</span>
                      </header>
                      <div className="workflow-version-diff-grid">
                        {([
                          ["新增节点", versionDiffState.diff.addedNodes, "added"],
                          ["删除节点", versionDiffState.diff.removedNodes, "removed"],
                          ["配置变化", versionDiffState.diff.changedNodes, "changed"],
                          ["新增连线", versionDiffState.diff.addedEdges, "added"],
                          ["删除连线", versionDiffState.diff.removedEdges, "removed"],
                        ] as const).map(([label, items, tone]) => (
                          <section className={tone} key={label}>
                            <strong>{label}<b>{items.length}</b></strong>
                            {items.length ? items.map((item) => <span key={item}>{item}</span>) : <small>无变化</small>}
                          </section>
                        ))}
                      </div>
                    </div>
                  ) : null}
                </div>
              ))}
            </div>
          ) : drawer === "runs" ? (
            <div className="workflow-run-history">
              {runsApi.loading && !runsApi.data.items.length ? <InlineState loading /> : runsApi.error ? <InlineState error={runsApi.error} problem={runsApi.problem} onRetry={() => void runsApi.reload()} /> : <div className="version-list run-history-list">
                {runsApi.data.items.map((run) => (
                  <div key={run.id}>
                  <span
                    className={`run-history-icon ${run.status === "已完成" ? "success" : "failed"}`}
                  >
                    <Activity size={14} />
                  </span>
                  <p>
                    <strong>
                      {run.execution_mode === "replay"
                        ? "真实视频回放"
                        : "控制面模拟"}{" "}
                      · {run.id}
                    </strong>
                    <small>
                      {new Date(run.started_at).toLocaleString("zh-CN")} ·{" "}
                      {run.processed_frames} 帧 · {run.candidate_events} 个事件
                    </small>
                  </p>
                  <Status
                    tone={
                      run.status === "已完成"
                        ? "green"
                        : run.status === "运行中"
                          ? "blue"
                          : "red"
                    }
                  >
                    {run.status}
                  </Status>
                  <Button
                    variant="ghost"
                    onClick={() => void loadRunTrace(run)}
                  >
                    查看 Trace
                  </Button>
                  </div>
                ))}
              </div>}
              <footer className="workflow-run-pagination">
                <span>第 {runsApi.data.page || runPage} / {Math.max(1, runsApi.data.pages)} 页 · 共 {runsApi.data.total.toLocaleString()} 条 · 每页 {WORKFLOW_RUN_PAGE_SIZE} 条</span>
                <div>
                  <Button icon={<ChevronLeft size={14}/>} disabled={runPage <= 1 || runsApi.loading} onClick={() => setRunPage((current) => Math.max(1, current - 1))}>上一页</Button>
                  <Button icon={<ChevronRight size={14}/>} disabled={runPage >= Math.max(1, runsApi.data.pages) || runsApi.loading} onClick={() => setRunPage((current) => current + 1)}>下一页</Button>
                </div>
              </footer>
            </div>
          ) : (
            <div className="workflow-run-config">
              <div className="workflow-run-main">
                <Segmented
                  items={["真实视频回放", "控制面模拟"]}
                  active={runMode === "replay" ? "真实视频回放" : "控制面模拟"}
                  onChange={(value) =>
                    setRunMode(value === "真实视频回放" ? "replay" : "dry_run")
                  }
                />
                <div className="workflow-test-case-bar">
                  <label>
                    固定测试用例
                    <select value={selectedTestCaseId} onChange={(event) => applyTestCase(event.target.value)}>
                      <option value="">临时参数（本次运行）</option>
                      {testCasesApi.data.items.map((item) => (
                        <option key={item.id} value={item.id}>{item.name} · {item.mode === "replay" ? "真实回放" : "控制面"}</option>
                      ))}
                    </select>
                  </label>
                  <Button icon={<Save size={14}/>} onClick={() => {
                    setTestCaseName("");
                    setExpectedMinEvents(runMode === "replay" ? 1 : 0);
                    setShowTestCaseModal(true);
                  }}>保存为新用例</Button>
                  {selectedTestCase ? <>
                    <Button variant="ghost" onClick={() => void saveTestCase(true)}>更新当前用例</Button>
                    <Button variant="ghost" icon={<Trash2 size={14}/>} aria-label="删除当前测试用例" title="删除当前测试用例" onClick={() => void deleteSelectedTestCase()} />
                  </> : null}
                </div>
                {runMode === "replay" ? (
                  <div className="workflow-run-fields">
                    <label>
                      回放视频点位
                      <select
                        value={runCameraId}
                        onChange={(event) => setRunCameraId(event.target.value)}
                      >
                        <option value="">请选择点位</option>
                        {replayCameras.map((camera) => (
                          <option key={camera.id} value={camera.id}>
                            {camera.name} · {camera.id} · {camera.protocol}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label>
                      连续检查时长（秒）
                      <input
                        type="number"
                        min={1}
                        max={300}
                        value={runObservationSeconds}
                        onChange={(event) =>
                          setRunObservationSeconds(Math.max(1, Number(event.target.value) || 1))
                        }
                      />
                    </label>
                    <div className="workflow-run-sampling-note"><Frame size={16}/><span>截帧数量由画布中的“抽帧采样”节点决定；例如每 1 秒截 1 张，检查 10 秒会得到约 10 张。</span></div>
                    <div className="switch-list">
                      <label>
                        <div>
                          <strong>写入事件中心</strong>
                          <small>仅在回放结果确认后创建待研判事件</small>
                        </div>
                        <input
                          type="checkbox"
                          checked={persistEvents}
                          onChange={(event) =>
                            setPersistEvents(event.target.checked)
                          }
                        />
                      </label>
                    </div>
                  </div>
                ) : (
                  <div className="workflow-run-fields dry-run-fields">
                    <label>
                      模拟输入帧数
                      <input type="number" min={1} max={100000} value={dryRunFrameCount} onChange={(event) => setDryRunFrameCount(Math.max(1, Number(event.target.value) || 1))}/>
                    </label>
                    <label>
                      模拟候选事件数
                      <input type="number" min={0} max={10000} value={dryRunCandidateEvents} onChange={(event) => setDryRunCandidateEvents(Math.max(0, Number(event.target.value) || 0))}/>
                    </label>
                    <div className="workflow-run-sampling-note"><Activity size={16}/><span>只验证 DAG、分支、端口和 Trace 写入，不读取视频，也不调用真实模型；模型效果请使用真实视频回放。</span></div>
                  </div>
                )}
              </div>
              <aside className="run-binding-summary">
                <strong>本次资源绑定</strong>
                <div>
                  <span>视频源</span>
                  <b>
                    {runMode === "replay"
                      ? (replayCameras.find(
                          (camera) => camera.id === runCameraId,
                        )?.name ?? "未选择")
                      : "模拟输入"}
                  </b>
                </div>
                {nodes
                  .filter(
                    (node) =>
                      (node.data.kind === "model" || node.data.kind === "ai") &&
                      !node.data.title.includes("跟踪"),
                  )
                  .map((node) => {
                    const effectiveModelId = effectiveModelBindings[node.id] ?? String(node.data.config?.model_id ?? "");
                    const model = modelsApi.data.items.find(
                      (item) => item.id === effectiveModelId,
                    );
                    return (
                      <div key={node.id}>
                        <span>{node.data.title}</span>
                        <b
                          className={!model?.runtime.executor ? "unready" : ""}
                        >
                          {model
                            ? `${model.name} ${model.version}`
                            : "未绑定模型"}
                        </b>
                      </div>
                    );
                  })}
              </aside>
              <div className="workflow-run-footer">
                <span>
                  {persistEvents && runMode === "replay"
                    ? "结果会进入事件中心"
                    : "运行结果仅保存为 Trace"}
                </span>
                <Button
                  variant="primary"
                  icon={running ? <CircleStop size={15} /> : <Play size={15} />}
                  onClick={() => void runWorkflow()}
                  disabled={running}
                >
                  {running ? "正在执行" : "开始运行"}
                </Button>
              </div>
            </div>
          )}
        </section>
      ) : null}
      {showTestCaseModal ? (
        <Modal
          title="保存固定测试用例"
          description="保存视频点位、观察时长、模型绑定和结果断言，后续可一键复现同一组输入。"
          onClose={() => setShowTestCaseModal(false)}
          footer={<><Button onClick={() => setShowTestCaseModal(false)}>取消</Button><Button variant="primary" disabled={savingTestCase} onClick={() => void saveTestCase(false)}>{savingTestCase ? "保存中…" : "保存测试用例"}</Button></>}
        >
          <div className="modal-form workflow-test-case-form">
            <label>用例名称<input autoFocus value={testCaseName} onChange={(event) => setTestCaseName(event.target.value)} placeholder="例如：火情录像 10 秒正样本回归" /></label>
            <label>最少应输出候选事件数<input type="number" min={0} max={10000} value={expectedMinEvents} onChange={(event) => setExpectedMinEvents(Math.max(0, Number(event.target.value) || 0))}/></label>
            <div className="workflow-test-case-preview">
              <span>运行模式</span><strong>{runMode === "replay" ? "真实视频回放" : "控制面模拟"}</strong>
              <span>输入参数</span><code>{JSON.stringify(currentReusableInput())}</code>
            </div>
          </div>
        </Modal>
      ) : null}
      <div className="editor-statusbar">
        <span>
          <i className="green-dot" />
          数据已连接后端
        </span>
        <span>
          {nodes.length} 个节点 · {edges.length} 条连线
        </span>
        <span>
          发布版本 {workflow.published_version || "无"} · 草稿版本{" "}
          {workflow.draft_version}
        </span>
      </div>
    </div>
  );
}

function workflowUsage(item: WorkflowRecord) {
  const nodeCount = Array.isArray(item.definition.nodes) ? item.definition.nodes.length : 0;
  if (item.published_version > 0) return { label: `生产版本 v${item.published_version}`, tone: "green" as const, detail: "可绑定持续告警任务" };
  if (nodeCount === 0) return { label: "空白草稿", tone: "gray" as const, detail: "尚未配置节点，不能执行" };
  return { label: `开发草稿 v${item.draft_version}`, tone: "amber" as const, detail: "校验并发布后才能绑定持续任务" };
}

export default function Workflow() {
  const confirm = useConfirmDialog();
  const workflowsApi = useApi<ListResponse<WorkflowRecord>>("/api/workflows", { items: [], total: 0 });
  const [activeWorkflowId, setActiveWorkflowId] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [newName, setNewName] = useState("");
  const [creating, setCreating] = useState(false);
  const [homeNotice, setHomeNotice] = useState("");
  const publishedCount = workflowsApi.data.items.filter((item) => item.published_version > 0).length;
  const createWorkflow = async () => {
    if (newName.trim().length < 2) return setHomeNotice("工作流名称至少需要2个字符");
    setCreating(true); setHomeNotice("");
    try {
      const created = await apiRequest<WorkflowRecord>("/api/workflows", { method: "POST", body: JSON.stringify({ name: newName.trim(), definition: { nodes: [], edges: [] } }) });
      await workflowsApi.reload(); setShowCreate(false); setNewName(""); setActiveWorkflowId(created.id);
    } catch (reason) { setHomeNotice(reason instanceof Error ? reason.message : "工作流创建失败"); }
    finally { setCreating(false); }
  };
  const deleteWorkflow = async (item: WorkflowRecord) => {
    if (!await confirm({ title: "删除工作流", message: `将删除“${item.name}”；已被告警任务引用的工作流仍会被服务端阻止删除。`, confirmLabel: "确认删除", tone: "danger" })) return;
    try {
      await apiRequest(`/api/workflows/${item.id}`, { method:"DELETE" });
      await workflowsApi.reload();
      setHomeNotice("");
    } catch (reason) { setHomeNotice(reason instanceof Error ? reason.message : "删除工作流失败"); }
  };
  if (activeWorkflowId) return <ReactFlowProvider><WorkflowEditor workflowId={activeWorkflowId} onBack={() => { setActiveWorkflowId(""); void workflowsApi.reload(); }}/></ReactFlowProvider>;
  return (
    <div className="page workflow-home">
      <Notice message={homeNotice} tone="error"/>
      <PageHeader title="工作流" description="用可视化DAG编排视频、抽帧、CV模型、LLM/VLM、逻辑与事件输出" actions={<PrimaryCreate onClick={() => setShowCreate(true)}>新建工作流</PrimaryCreate>}/>
      {!workflowsApi.loading && workflowsApi.data.items.length > 0 && publishedCount === 0 ? <section className="workflow-readiness-note"><AlertTriangle size={18}/><div><strong>当前没有可供生产任务绑定的工作流</strong><span>现有工作流均为草稿。请先完成节点配置、校验和发布；草稿仍可在编辑器中进行隔离试运行。</span></div></section> : null}
      {workflowsApi.loading ? <InlineState loading/> : workflowsApi.error ? <InlineState error={workflowsApi.error} problem={workflowsApi.problem} onRetry={() => void workflowsApi.reload()}/> : workflowsApi.data.items.length ? <section className="workflow-list-grid">
        {workflowsApi.data.items.map(item => {
          const usage = workflowUsage(item);
          return <article className="workflow-list-card" key={item.id}><button className="workflow-card-main" onClick={() => setActiveWorkflowId(item.id)}><span><GitBranch size={21}/></span><div className="workflow-card-copy"><div className="workflow-card-title-row"><h2>{item.name}</h2><Status tone={usage.tone}>{usage.label}</Status></div><p>{item.id} · 更新于 {item.updated_at ? new Date(item.updated_at).toLocaleString("zh-CN", {hour12:false}) : "刚刚"}</p><small>{Array.isArray(item.definition.nodes) ? item.definition.nodes.length : 0} 个节点 · {usage.detail}</small></div></button><div className="workflow-card-actions"><Button variant="ghost" onClick={()=>setActiveWorkflowId(item.id)}>查看/编辑</Button><Button variant="ghost" icon={<Trash2 size={14}/>} aria-label={`删除 ${item.name}`} onClick={()=>void deleteWorkflow(item)}/></div></article>;
        })}
      </section> : <section className="production-empty workflow-empty"><GitBranch size={38}/><h2>从空白工作流开始</h2><p>右键画布添加视频源、抽帧采样、YOLO检测、时序逻辑、LLM/VLM复核和事件输出节点。</p><Button variant="primary" icon={<Plus size={16}/>} onClick={() => setShowCreate(true)}>新建工作流</Button></section>}
      <section className="workflow-capabilities"><div><strong>视频与截帧</strong><span>GB28181/RTSP、解码、按帧率/时间间隔采样、ROI与质量过滤</span></div><div><strong>模型与推理</strong><span>YOLO、ONNX、Triton、LLM与多模态模型，版本固定并可追溯</span></div><div><strong>逻辑与输出</strong><span>阈值、时间窗口、去重、标准事件、Webhook和逐节点Trace</span></div></section>
      {showCreate ? <Modal title="新建工作流" description="创建空白流程后，在画布空白处右键添加第一个节点" onClose={() => setShowCreate(false)} footer={<><Button onClick={() => setShowCreate(false)}>取消</Button><Button variant="primary" disabled={creating} onClick={() => void createWorkflow()}>{creating ? "创建中…" : "创建并打开"}</Button></>}><div className="modal-form"><label>工作流名称<input autoFocus value={newName} onChange={event=>setNewName(event.target.value)} onKeyDown={event=>{if(event.key==="Enter") void createWorkflow()}} placeholder="例如：园区火情识别与告警"/></label></div></Modal> : null}
    </div>
  );
}
