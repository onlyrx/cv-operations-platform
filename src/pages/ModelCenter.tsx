import { useEffect, useMemo, useState } from "react";
import {
  BookOpen,
  Box,
  BrainCircuit,
  CheckCircle2,
  Cloud,
  Clock3,
  Cpu,
  ExternalLink,
  GitCompareArrows,
  GitFork,
  Image as ImageIcon,
  Play,
  RefreshCw,
  Search,
  ScanSearch,
  ShieldCheck,
  Upload,
  Link2,
  Server,
  Trash2,
  XCircle,
} from "lucide-react";
import { apiRequest, getActiveProjectId, useApi } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import type {
  ListResponse,
  ModelFamilyRecord,
  ModelOperationsRecord,
  ModelRecord,
  ReleaseApprovalRecord,
} from "../api/types";
import {
  Button,
  InlineState,
  Metric,
  Modal,
  Notice,
  PageHeader,
  PrimaryCreate,
  Progress,
  Segmented,
  Status,
  Toolbar,
} from "../components/Primitives";
import { AuthenticatedImage } from "../components/AuthenticatedImage";
import { useConfirmDialog } from "../components/ConfirmDialogProvider";
import {
  hasEvaluationEvidence,
  modelLatencyLabel,
  modelScoreLabel,
  modelUsage,
  summarizeEvaluatedScores,
} from "../modelPresentation";

const emptyModels: ListResponse<ModelRecord> = { items: [], total: 0 };
const emptyFamilies: ListResponse<ModelFamilyRecord> = { items: [], total: 0 };
interface InferenceRunRecord {
  id: string;
  model_id: string;
  status: string;
  executor: string;
  latency_ms: number;
  input_image_uri?: string;
  annotated_image_uri?: string;
  detection_count?: number;
  result?: Record<string, unknown>;
  output?: Record<string, unknown>;
  error?: string;
  schema_state?: "valid" | "invalid" | "unknown";
  schema_errors?: string[];
  created_at: string;
}
interface DetectionRecord {
  class_id?: number;
  label?: string;
  confidence?: number;
  bbox?: number[];
}
const emptyInferenceRuns: ListResponse<InferenceRunRecord> = { items: [], total: 0 };
const emptyApprovals: ListResponse<ReleaseApprovalRecord> = { items: [], total: 0 };
const cardDefaults = {
  name: "",
  type: "",
  version: "",
  format: "",
  artifact_uri: "",
  owner: "",
  intended_use: "",
  limitations: "",
  license: "企业内部使用",
  risk_level: "中",
  input_schema: "{}",
  output_schema: "{}",
  runtime: "{}",
};

function inferenceArtifactUrl(uri: string) {
  const projectId = getActiveProjectId();
  if (!projectId) return uri;
  return `${uri}${uri.includes("?") ? "&" : "?"}project_id=${encodeURIComponent(projectId)}`;
}

function formatOperationsRate(value: number | null) {
  return value === null ? "—" : `${value.toFixed(1)}%`;
}

function formatOperationsDelta(value: number | null, suffix = "个百分点") {
  if (value === null) return "无可比基线";
  if (value === 0) return "与基线持平";
  return `较基线${value > 0 ? "上升" : "下降"}${Math.abs(value).toFixed(1)}${suffix}`;
}

function statusTone(
  status: string,
): "green" | "amber" | "blue" | "gray" | "red" {
  if (["生产中", "已发布"].includes(status)) return "green";
  if (["灰度中", "待审批", "待评测"].includes(status)) return "amber";
  if (["已通过", "评测通过"].includes(status)) return "blue";
  if (["已弃用", "已归档"].includes(status)) return "red";
  return "gray";
}

function lifecycle(status: string) {
  if (["草稿", "已注册"].includes(status))
    return { action: "prepare_evaluation", label: "创建评测任务" };
  if (status === "待评测")
    return { action: "open_evaluation", label: "进入测评中心" };
  if (["评测通过", "已通过", "灰度中"].includes(status))
    return { action: "open_evaluation", label: "选择报告提交审批" };
  return null;
}

export default function ModelCenter() {
  const confirm = useConfirmDialog();
  const { session } = useAuth();
  const modelsApi = useApi<ListResponse<ModelRecord>>(
    "/api/models",
    emptyModels,
  );
  const familiesApi = useApi<ListResponse<ModelFamilyRecord>>(
    "/api/model-families",
    emptyFamilies,
  );
  const approvalsApi = useApi<ListResponse<ReleaseApprovalRecord>>("/api/release-approvals", emptyApprovals);
  const [tab, setTab] = useState("全部模型");
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [importStep, setImportStep] = useState(1);
  const [modelSource, setModelSource] = useState<"local" | "uri" | "triton" | "openai">("local");
  const [showDetail, setShowDetail] = useState(false);
  const [showCompare, setShowCompare] = useState(false);
  const [showInfer, setShowInfer] = useState(false);
  const [showConversion, setShowConversion] = useState(false);
  const [converting, setConverting] = useState(false);
  const [conversionInputSize, setConversionInputSize] = useState(640);
  const [conversionOpset, setConversionOpset] = useState(17);
  const [conversionDynamic, setConversionDynamic] = useState(false);
  const [decision, setDecision] = useState<{approval: ReleaseApprovalRecord; action:'approve'|'reject'} | null>(null);
  const [decisionNote, setDecisionNote] = useState('');
  const [decisionBusy, setDecisionBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [noticeTone, setNoticeTone] = useState<"success" | "error">("success");
  const [draft, setDraft] = useState({
    name: "",
    type: "目标检测",
    version: "v1.0.0",
    format: "ONNX",
    artifact_uri: "",
    intended_use: "",
    limitations: "",
  });
  const [modelFile, setModelFile] = useState<File | null>(null);
  const [runtimeDraft, setRuntimeDraft] = useState({
    endpoint: "", model: "", secret_ref: "", input_size: "640,640", class_names: "fire,smoke",
    confidence_threshold: 0.25, nms_threshold: 0.45, input_name: "images", output_parser: "yolo",
  });
  const [cardDraft, setCardDraft] = useState(cardDefaults);
  const [compareIds, setCompareIds] = useState<[string, string]>(["", ""]);
  const [inferFile, setInferFile] = useState<File | null>(null);
  const [inferPreviewUrl, setInferPreviewUrl] = useState("");
  const [inferPrompt, setInferPrompt] = useState("请分析图片并输出结构化结果");
  const [inferParameters, setInferParameters] = useState("{}");
  const [inferring, setInferring] = useState(false);
  const [inferResult, setInferResult] = useState<InferenceRunRecord | null>(null);
  const selected =
    modelsApi.data.items.find((item) => item.id === selectedId) ??
    modelsApi.data.items[0];
  const selectedIsPt = Boolean(selected) && ["PT", "PYTORCH"].includes(selected.format.toUpperCase());
  const selectedRunnable = Boolean(selected) && selected.runtime?.conversion_required !== true && selected.runtime?.deployment_required !== true && selected.runtime?.runnable !== false;
  const selectedConvertible = selectedIsPt && selected.runtime?.conversion_available !== false;
  const selectedHealth = selected?.health;
  const modelHealthStages = selectedHealth ? [
    {label:"已登记",state:selectedHealth.registered ? "done" : "error",detail:selected.id},
    {label:"调用稳定",state:selectedHealth.reliability_ready ? "done" : selectedHealth.callable_verified ? "error" : selectedHealth.configured_callable ? "pending" : "error",detail:selectedHealth.reliability_ready ? selectedHealth.evaluation_passed && !selectedHealth.inference_window ? "生产评测已提供稳定性证据" : `${selectedHealth.inference_window}次调用 · ${selectedHealth.success_rate.toFixed(1)}%` : selectedHealth.callable_verified ? `${selectedHealth.inference_window}次调用 · ${selectedHealth.success_rate.toFixed(1)}%，未达到99%` : selectedHealth.configured_callable ? "等待真实调用" : "运行时未就绪"},
    {label:"契约有效",state:selectedHealth.schema_state === "valid" ? "done" : selectedHealth.schema_state === "invalid" ? "error" : "pending",detail:selectedHealth.schema_state === "valid" ? "最近返回通过Schema校验" : selectedHealth.schema_errors.join("；") || "等待返回Schema校验"},
    {label:"评测通过",state:selectedHealth.evaluation_passed ? "done" : "pending",detail:selectedHealth.evaluation?.id ?? "无生产门禁报告"},
    {label:"生产批准",state:selectedHealth.production_approved ? "done" : "pending",detail:selectedHealth.approval?.id ?? "无审批记录"},
  ] : [];
  const inferencePayload = inferResult?.result ?? {};
  const inferenceDetections = (Array.isArray(inferencePayload.detections) ? inferencePayload.detections : []) as DetectionRecord[];
  const inferencePredictions = (Array.isArray(inferencePayload.predictions) ? inferencePayload.predictions : []) as Array<{class_id?:number;label?:string;score?:number;confidence?:number}>;
  const inferenceText = typeof inferencePayload.text === "string" ? inferencePayload.text.trim() : "";
  const inferenceStructured = inferencePayload.structured && typeof inferencePayload.structured === "object" && !Array.isArray(inferencePayload.structured)
    ? inferencePayload.structured as Record<string, unknown>
    : Object.fromEntries(Object.entries(inferencePayload).filter(([key]) => !["text", "usage", "raw_id", "detections", "predictions"].includes(key)));
  const inferenceStructuredEntries = Object.entries(inferenceStructured);
  const versionsApi = useApi<ListResponse<ModelRecord>>(
    selected?.family_id
      ? `/api/model-families/${selected.family_id}/versions`
      : null,
    emptyModels,
  );
  const inferenceRunsApi = useApi<ListResponse<InferenceRunRecord>>(
    selected ? `/api/models/${selected.id}/inference-runs?limit=10` : null,
    emptyInferenceRuns,
  );
  const operationsApi = useApi<ModelOperationsRecord | null>(
    selected ? `/api/models/${selected.id}/operations` : null,
    null,
  );
  const selectedOperations = operationsApi.data?.model_id === selected?.id ? operationsApi.data : null;

  useEffect(() => {
    if (!modelsApi.data.items.length) {
      setSelectedId("");
      return;
    }
    if (
      !selectedId ||
      !modelsApi.data.items.some((item) => item.id === selectedId)
    )
      setSelectedId(
        (
          modelsApi.data.items.find((item) => item.name === "Urban-VLM-7B") ??
          modelsApi.data.items[0]
        ).id,
      );
  }, [modelsApi.data.items, selectedId]);
  useEffect(() => {
    if (!selected) return;
    setInferResult(null);
    setInferFile(null);
    setCardDraft({
      name: selected.name,
      type: selected.type,
      version: selected.version,
      format: selected.format,
      artifact_uri: selected.artifact_uri,
      owner: selected.owner,
      intended_use: String(selected.model_card.intended_use ?? ""),
      limitations: String(selected.model_card.limitations ?? ""),
      license: String(selected.model_card.license ?? "企业内部使用"),
      risk_level: String(selected.model_card.risk_level ?? "中"),
      input_schema: JSON.stringify(selected.input_schema ?? {}, null, 2),
      output_schema: JSON.stringify(selected.output_schema ?? {}, null, 2),
      runtime: JSON.stringify(selected.runtime ?? {}, null, 2),
    });
  }, [selected?.id]);
  useEffect(() => {
    if (!inferFile) {
      setInferPreviewUrl("");
      return;
    }
    const objectUrl = URL.createObjectURL(inferFile);
    setInferPreviewUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [inferFile]);
  useEffect(() => {
    if (modelsApi.data.items.length >= 2 && !compareIds[0])
      setCompareIds([modelsApi.data.items[0].id, modelsApi.data.items[1].id]);
  }, [compareIds, modelsApi.data.items]);

  const visible = useMemo(() => {
    let rows = modelsApi.data.items;
    if (tab !== "全部模型") {
      const predicates: Record<string, (item: ModelRecord) => boolean> = {
        CV模型: (item) =>
          ["目标检测", "密度估计", "图像分类", "分割", "OCR"].includes(
            item.type,
          ),
        大语言模型: (item) => item.type === "语言模型",
        多模态模型: (item) => item.type.includes("多模态"),
        Embedding: (item) => item.type.includes("Embedding"),
      };
      rows = rows.filter(predicates[tab] ?? (() => true));
    }
    const value = query.trim().toLowerCase();
    return value
      ? rows.filter((item) =>
          `${item.name} ${item.id} ${item.family_id} ${item.type}`
            .toLowerCase()
            .includes(value),
        )
      : rows;
  }, [modelsApi.data.items, query, tab]);
  const productionCount = modelsApi.data.items.filter((item) =>
    ["生产中", "已发布"].includes(item.status),
  ).length;
  const evaluatedScores = summarizeEvaluatedScores(modelsApi.data.items);
  const compareRows = compareIds
    .map((id) => modelsApi.data.items.find((item) => item.id === id))
    .filter(Boolean) as ModelRecord[];
  const flash = (message: string, tone: "success" | "error" = "success") => {
    setNotice(message);
    setNoticeTone(tone);
    window.setTimeout(() => setNotice(""), 2400);
  };

  const createModel = async () => {
    if (!draft.name.trim()) return flash("请输入模型名称", "error");
    if (modelSource === "local" && !modelFile) return flash("请选择本地模型文件", "error");
    if (modelSource === "uri" && !draft.artifact_uri.trim()) return flash("请填写模型产物URI", "error");
    if (["triton", "openai"].includes(modelSource) && (!runtimeDraft.endpoint.trim() || !runtimeDraft.model.trim())) return flash("请填写服务端点和服务模型名", "error");
    const modelCard = {
      intended_use: draft.intended_use,
      limitations: draft.limitations,
      license: "企业内部使用",
      risk_level: "中",
      source: modelSource,
    };
    const inputSize = runtimeDraft.input_size.split(/[,，xX]/).map(value => Number(value.trim())).filter(value => Number.isFinite(value));
    const classNames = runtimeDraft.class_names.split(/[,，\n]/).map(value => value.trim()).filter(Boolean);
    const executor = modelSource === "triton" ? "triton" : modelSource === "openai" ? "openai" : draft.format === "ONNX" ? "onnx" : draft.format === "TorchScript" ? "torchscript" : draft.format === "TensorRT" ? "tensorrt" : ["PT","PyTorch"].includes(draft.format) ? "ultralytics" : "http_json";
    const tensorRtDeploymentRequired = ["local", "uri"].includes(modelSource) && draft.format === "TensorRT";
    const runtime = {
      executor,
      endpoint: runtimeDraft.endpoint,
      model: runtimeDraft.model || draft.name,
      secret_ref: runtimeDraft.secret_ref,
      input_size: inputSize.length === 2 ? inputSize : [640, 640],
      class_names: classNames,
      confidence_threshold: runtimeDraft.confidence_threshold,
      nms_threshold: runtimeDraft.nms_threshold,
      input_name: runtimeDraft.input_name,
      output_parser: draft.type === "目标检测" ? runtimeDraft.output_parser : "raw",
      multimodal: draft.type.includes("多模态"),
      conversion_required: false,
      conversion_available: ["PT","PyTorch"].includes(draft.format),
      deployment_required: tensorRtDeploymentRequired,
      deployment_target: tensorRtDeploymentRequired ? "Triton" : undefined,
      runnable: !tensorRtDeploymentRequired,
      runtime_note: tensorRtDeploymentRequired ? "TensorRT Engine 需要部署到 Triton 或已安装 TensorRT 的运行适配器后才能在线推理" : ["PT","PyTorch"].includes(draft.format) ? "本机PyTorch与Ultralytics环境可直接推理；ONNX导出仅用于跨平台部署或性能优化" : undefined,
    };
    const inputSchema = draft.type.includes("语言") ? { prompt: "string" } : { media: "image/*", shape: runtime.input_size };
    const outputSchema = draft.type === "目标检测" ? { detections: [{ label: "string", confidence: "number", bbox: "number[4]" }] } : { result: "object" };
    try {
      let created: ModelRecord;
      if (modelFile) {
        const form = new FormData();
        form.append("file", modelFile);
        form.append("name", draft.name);
        form.append("type", draft.type);
        form.append("version", draft.version);
        form.append("format", draft.format);
        form.append("runtime_json", JSON.stringify(runtime));
        form.append("model_card_json", JSON.stringify(modelCard));
        form.append("input_schema_json", JSON.stringify(inputSchema));
        form.append("output_schema_json", JSON.stringify(outputSchema));
        created = await apiRequest<ModelRecord>("/api/models/upload", {
          method: "POST",
          body: form,
        });
      } else {
        created = await apiRequest<ModelRecord>("/api/models", {
          method: "POST",
          body: JSON.stringify({ ...draft, model_card: modelCard, runtime, input_schema: inputSchema, output_schema: outputSchema }),
        });
      }
      await Promise.all([modelsApi.reload(), familiesApi.reload()]);
      setSelectedId(created.id);
      setShowCreate(false);
      setImportStep(1); setModelSource("local");
      setModelFile(null);
      setDraft({
        name: "",
        type: "目标检测",
        version: "v1.0.0",
        format: "ONNX",
        artifact_uri: "",
        intended_use: "",
        limitations: "",
      });
      setRuntimeDraft({ endpoint: "", model: "", secret_ref: "", input_size: "640,640", class_names: "fire,smoke", confidence_threshold: 0.25, nms_threshold: 0.45, input_name: "images", output_parser: "yolo" });
      flash(`模型 ${created.name} ${created.version} 已注册`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "注册失败", "error");
    }
  };

  const saveCard = async () => {
    if (!selected) return;
    try {
      const inputSchema = JSON.parse(cardDraft.input_schema || "{}");
      const outputSchema = JSON.parse(cardDraft.output_schema || "{}");
      const runtime = JSON.parse(cardDraft.runtime || "{}");
      await apiRequest<ModelRecord>(`/api/models/${selected.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: cardDraft.name,
          type: cardDraft.type,
          version: cardDraft.version,
          format: cardDraft.format,
          artifact_uri: cardDraft.artifact_uri,
          owner: cardDraft.owner,
          model_card: {
            intended_use: cardDraft.intended_use,
            limitations: cardDraft.limitations,
            license: cardDraft.license,
            risk_level: cardDraft.risk_level,
          },
          input_schema: inputSchema,
          output_schema: outputSchema,
          runtime,
        }),
      });
      await modelsApi.reload();
      flash("模型详情与输入输出契约已保存");
    } catch (reason) {
      flash(
        reason instanceof SyntaxError
          ? "Schema或运行要求不是有效JSON"
          : reason instanceof Error
            ? reason.message
            : "保存失败",
        "error",
      );
    }
  };

  const deleteModel = async (model: ModelRecord) => {
    if (!await confirm({ title: "删除模型版本", message: `将删除“${model.name} ${model.version}”；生产中或被工作流引用的模型仍会被服务端阻止删除。`, confirmLabel: "确认删除", tone: "danger" })) return;
    try {
      await apiRequest(`/api/models/${model.id}`, { method: "DELETE" });
      if (selectedId === model.id) setSelectedId("");
      await modelsApi.reload();
      flash("模型版本已删除");
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "删除模型失败", "error");
    }
  };

  const advanceLifecycle = async () => {
    if (!selected) return;
    const next = lifecycle(selected.status);
    if (!next) return flash("当前状态没有可执行的推进动作", "error");
    try {
      if (next.action === "open_evaluation") {
        window.location.hash = "/evaluation";
        return;
      }
      if (next.action === "prepare_evaluation") {
        await apiRequest<ModelRecord>(`/api/models/${selected.id}/actions`, {
          method: "POST", body: JSON.stringify({ action: "submit_evaluation" }),
        });
        await modelsApi.reload();
        window.location.hash = "/evaluation";
        return;
      }
      const changed = await apiRequest<ModelRecord>(
        `/api/models/${selected.id}/actions`,
        { method: "POST", body: JSON.stringify({ action: next.action }) },
      );
      await Promise.all([modelsApi.reload(), approvalsApi.reload()]);
      flash(`${changed.name} 已进入“${changed.status}”`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "状态推进失败", "error");
    }
  };

  const decideApproval = async () => {
    if (!decision) return;
    if (decision.action === 'reject' && !decisionNote.trim()) return flash('驳回必须填写审批意见', 'error');
    setDecisionBusy(true);
    try {
      const result = await apiRequest<ReleaseApprovalRecord>(`/api/release-approvals/${decision.approval.id}/decision`, {
        method:'POST', body:JSON.stringify({decision:decision.action,note:decisionNote.trim()}),
      });
      await Promise.all([modelsApi.reload(), approvalsApi.reload()]);
      setDecision(null); setDecisionNote('');
      flash(result.status === '已通过' ? `${result.entity_name} ${result.entity_version} 已批准发布` : '发布申请已驳回');
    } catch (reason) { flash(reason instanceof Error ? reason.message : '审批失败', 'error'); }
    finally { setDecisionBusy(false); }
  };

  const runInference = async () => {
    if (!selected || !inferFile) return flash("请选择测试图片", "error");
    try {
      JSON.parse(inferParameters || "{}");
    } catch {
      return flash("推理参数不是有效JSON", "error");
    }
    setInferring(true);
    setInferResult(null);
    try {
      const form = new FormData();
      form.append("file", inferFile);
      form.append("prompt", inferPrompt);
      form.append("parameters_json", inferParameters || "{}");
      const result = await apiRequest<InferenceRunRecord>(`/api/models/${selected.id}/infer`, { method: "POST", body: form });
      setInferResult(result);
      await Promise.all([inferenceRunsApi.reload(), modelsApi.reload()]);
      flash(`真实推理完成 · ${result.executor} · ${result.latency_ms} ms`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "推理失败", "error");
    } finally {
      setInferring(false);
    }
  };

  const convertSelectedModel = async () => {
    if (!selected || !selectedConvertible) return;
    setConverting(true);
    try {
      const converted = await apiRequest<ModelRecord>(`/api/models/${selected.id}/convert`, {
        method: "POST",
        body: JSON.stringify({
          target_format: "ONNX",
          input_size: conversionInputSize,
          opset: conversionOpset,
          dynamic: conversionDynamic,
        }),
      });
      await Promise.all([modelsApi.reload(), familiesApi.reload()]);
      setSelectedId(converted.id);
      setShowConversion(false);
      flash(`已生成 ${converted.version}，ONNX 结构和运行时加载校验均通过`);
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : "模型转换失败", "error");
    } finally {
      setConverting(false);
    }
  };

  return (
    <div className="page model-page">
      <Notice message={notice} tone={noticeTone} />
      <PageHeader
        title="模型中心"
        description="统一注册、评测、发布和治理CV、小模型、LLM与多模态模型"
        actions={
          <>
            <Button
              icon={<GitCompareArrows size={16} />}
              onClick={() => setShowCompare(true)}
            >
              模型对比
            </Button>
            <PrimaryCreate onClick={() => setShowCreate(true)}>
              注册模型
            </PrimaryCreate>
          </>
        }
      />
      {modelsApi.error ? (
        <InlineState
          error={modelsApi.error}
          problem={modelsApi.problem}
          onRetry={() => void modelsApi.reload()}
        />
      ) : null}
      <section className="metrics-grid four">
        <Metric
          label="模型家族"
          value={String(familiesApi.data.total)}
          delta={`${modelsApi.data.total} 个不可变版本`}
          detail="家族与版本分离"
        />
        <Metric
          label="生产版本"
          value={String(productionCount)}
          delta={`引用 ${modelsApi.data.items.reduce((sum, item) => sum + item.references_count, 0)} 次`}
          detail="均可追溯"
          tone="green"
        />
        <Metric
          label="待评测/审批"
          value={String(
            modelsApi.data.items.filter((item) =>
              ["已注册", "待评测", "待审批"].includes(item.status),
            ).length,
          )}
          delta="发布门禁"
          detail="统一治理"
          tone="amber"
        />
        <Metric
          label="已评测平均分"
          value={evaluatedScores.average === null ? "—" : `${evaluatedScores.average.toFixed(1)}%`}
          delta={`${evaluatedScores.count}/${modelsApi.data.total} 个版本有真实报告`}
          detail="未评测版本不按0分计入"
          tone="purple"
        />
      </section>
      <section className="panel release-approval-panel">
        <div className="approval-head"><div><span><ShieldCheck size={18}/></span><div><h2>生产发布审批</h2><p>申请人与审批人分离，决策和模型状态联动</p></div></div><div><Status tone="amber">待审批 {approvalsApi.data.items.filter((item)=>item.status==='待审批').length}</Status><Button icon={<RefreshCw size={14}/>} onClick={()=>void approvalsApi.reload()}>刷新</Button></div></div>
        {approvalsApi.loading ? <InlineState loading/> : approvalsApi.data.items.length ? <div className="approval-list">{approvalsApi.data.items.slice(0,5).map((approval)=><div key={approval.id} className={approval.status==='待审批'?'pending':''}><span className={`approval-state ${approval.status==='已通过'?'approved':approval.status==='已驳回'?'rejected':'waiting'}`}>{approval.status==='已通过'?<CheckCircle2 size={17}/>:approval.status==='已驳回'?<XCircle size={17}/>:<Clock3 size={17}/>}</span><p><strong>{approval.entity_name} {approval.entity_version}</strong><small>{approval.id} · 申请人 {approval.requested_by_name}{approval.evaluation_id?` · ${approval.evaluation_id}`:''}</small></p><div className="approval-note"><span>{approval.request_note || '未填写申请说明'}</span><small>{approval.reviewed_at?`${approval.reviewer_name} · ${new Date(approval.reviewed_at).toLocaleString('zh-CN',{hour12:false})}`:new Date(approval.requested_at).toLocaleString('zh-CN',{hour12:false})}</small></div><Status tone={approval.status==='已通过'?'green':approval.status==='已驳回'?'red':'amber'}>{approval.status}</Status>{approval.status==='待审批' ? session?.user.role==='平台管理员' && approval.requested_by_id!==session.user.id ? <div className="approval-actions"><Button onClick={()=>{setDecision({approval,action:'reject'});setDecisionNote('')}}>驳回</Button><Button variant="primary" onClick={()=>{setDecision({approval,action:'approve'});setDecisionNote('')}}>批准发布</Button></div> : <small className="approval-wait">{approval.requested_by_id===session?.user.id?'等待其他审批人':'需平台管理员审批'}</small> : null}</div>)}</div> : <div className="approval-empty"><ShieldCheck size={23}/><strong>暂无发布审批记录</strong><span>模型通过评测门禁后可提交生产发布申请</span></div>}
      </section>
      <section className="panel models-table">
        <div className="models-tabs">
          <Segmented
            items={[
              "全部模型",
              "CV模型",
              "大语言模型",
              "多模态模型",
              "Embedding",
            ]}
            active={tab}
            onChange={setTab}
          />
          <div className="inner-search">
            <Search size={15} />
            <input
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="搜索模型"
            />
          </div>
        </div>
        <Toolbar>
          <Status tone="gray">共 {visible.length} 个版本</Status>
          <span className="filter-note">
            状态、格式、模型卡与血缘来自版本注册库
          </span>
        </Toolbar>
        {modelsApi.loading ? (
          <InlineState loading />
        ) : (
          <div className="table-scroll">
            <table>
            <thead>
              <tr>
                <th>模型名称</th>
                <th>任务类型</th>
                <th>版本</th>
                <th>部署格式</th>
                <th>当前用途</th>
                <th>综合得分</th>
                <th>推理延迟</th>
                <th>引用</th>
                <th>状态</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {visible.map((row, i) => {
                const usage = modelUsage(row);
                return <tr
                  key={row.id}
                  onClick={() => setSelectedId(row.id)}
                  className={`clickable-row ${row.id === selected?.id ? "selected-row" : ""}`}
                >
                  <td>
                    <div className="name-cell">
                      <span className={`model-icon mi-${i % 4}`}>
                        {row.type.includes("多模态") ? (
                          <BrainCircuit size={17} />
                        ) : row.type === "语言模型" ? (
                          <Cloud size={17} />
                        ) : (
                          <Box size={17} />
                        )}
                      </span>
                      <p>
                        <strong>{row.name}</strong>
                        <small>
                          {row.family_id} · {row.id}
                        </small>
                      </p>
                    </div>
                  </td>
                  <td>{row.type}</td>
                  <td>
                    <strong>{row.version}</strong>
                  </td>
                  <td>
                    <span className="format-text">
                      <Cpu size={14} />
                      {row.format}
                    </span>
                  </td>
                  <td>
                    <div className="model-usage-cell">
                      <Status tone={usage.tone}>{usage.label}</Status>
                      <small>{usage.detail}</small>
                    </div>
                  </td>
                  <td>{hasEvaluationEvidence(row) ? <div className="score-cell"><Progress value={row.score} tone={row.score >= 92 ? "green" : "blue"}/><b>{modelScoreLabel(row)}</b></div> : <Status tone="gray">未评测</Status>}</td>
                  <td>{modelLatencyLabel(row)}</td>
                  <td>{row.references_count} 个流程</td>
                  <td>
                    <Status tone={statusTone(row.status)}>{row.status}</Status>
                  </td>
                  <td><div className="row-actions"><Button variant="ghost" onClick={(event) => { event.stopPropagation(); setSelectedId(row.id); setShowDetail(true) }}>查看</Button><Button variant="ghost" icon={<Trash2 size={14}/>} aria-label={`删除 ${row.name}`} onClick={(event) => { event.stopPropagation(); void deleteModel(row) }}/></div></td>
                </tr>;
              })}
              {!visible.length ? <tr><td colSpan={10}><div className="table-empty-action"><Box size={28}/><strong>尚未导入模型</strong><span>可导入本地YOLO、ONNX、TorchScript、TensorRT，或连接Triton、OpenAI兼容的LLM/VLM服务。</span><Button variant="primary" icon={<Upload size={15}/>} onClick={() => setShowCreate(true)}>导入第一个模型</Button></div></td></tr> : null}
            </tbody>
            </table>
          </div>
        )}
      </section>
      {selected ? (
        <section className="model-detail-strip">
          <div>
            <span className="large-model-icon">
              <BrainCircuit size={24} />
            </span>
            <p>
              <small>当前选中版本</small>
              <strong>
                {selected.name} <em>{selected.version}</em>
              </strong>
              <span>
                {selected.type} · {selected.status} · {versionsApi.data.total}{" "}
                个版本
              </span>
            </p>
          </div>
          <div className="mini-evaluation">
            <span>
              综合得分<strong>{modelScoreLabel(selected)}</strong>
            </span>
            <span>
              模型格式<strong>{selected.format}</strong>
            </span>
            <span>
              平均延迟
              <strong>
                {modelLatencyLabel(selected).replace(" ", "")}
              </strong>
            </span>
            <span>
              工作流引用<strong>{selected.references_count}</strong>
            </span>
          </div>
          <div>
            {selectedIsPt && selectedRunnable ? <span className="model-runtime-direct">PT 可由本机 Ultralytics 直接推理</span> : !selectedRunnable ? <span className="model-runtime-blocked">{String(selected.runtime.runtime_note ?? "需先完成运行时部署")}</span> : null}
            {selectedConvertible ? <Button icon={<GitFork size={15}/>} onClick={() => setShowConversion(true)}>导出 ONNX</Button> : null}
            <Button
              icon={<Play size={15} />}
              disabled={!selected || !selectedRunnable}
              title={selectedRunnable ? "上传图片执行真实推理" : String(selected.runtime.runtime_note ?? "模型运行时未就绪")}
              onClick={() => setShowInfer(true)}
            >
              上传图片测试
            </Button>
            <Button
              icon={<BookOpen size={15} />}
              onClick={() => setShowDetail(true)}
            >
              模型详情
            </Button>
            <Button
              icon={<ShieldCheck size={15} />}
              onClick={() => {
                window.location.hash = "/evaluation";
              }}
            >
              查看评测
            </Button>
            {lifecycle(selected.status) ? (
              <Button
                variant="primary"
                icon={<ExternalLink size={15} />}
                onClick={() => void advanceLifecycle()}
              >
                {lifecycle(selected.status)?.label}
              </Button>
            ) : null}
          </div>
        </section>
      ) : null}
      {showCreate ? (
        <Modal
          title="导入模型"
          description="导入本地CV模型或连接Triton、OpenAI兼容的LLM/VLM推理服务"
          onClose={() => setShowCreate(false)}
          footer={
            <>
              <Button onClick={() => setShowCreate(false)}>取消</Button>
              {importStep > 1 ? <Button onClick={() => setImportStep(step => step - 1)}>上一步</Button> : null}
              {importStep < 3 ? <Button variant="primary" onClick={() => setImportStep(step => step + 1)}>下一步</Button> : <Button variant="primary" onClick={() => void createModel()}>确认导入</Button>}
            </>
          }
        >
          <div className="model-import-wizard">
            <ol>{["选择来源","模型信息","运行配置"].map((label,index)=><li key={label} className={importStep===index+1?"active":importStep>index+1?"done":""}><b>{index+1}</b><span>{label}</span></li>)}</ol>
            {importStep === 1 ? <div className="model-source-grid">
              <button className={modelSource==="local"?"active":""} onClick={() => setModelSource("local")}><Upload size={22}/><strong>本地模型文件</strong><span>YOLO .pt、ONNX、TorchScript、TensorRT等</span></button>
              <button className={modelSource==="uri"?"active":""} onClick={() => setModelSource("uri")}><Link2 size={22}/><strong>模型产物URI</strong><span>对象存储、共享存储或内部模型仓库</span></button>
              <button className={modelSource==="triton"?"active":""} onClick={() => {setModelSource("triton");setDraft({...draft,format:"Triton"})}}><Server size={22}/><strong>Triton服务</strong><span>TensorRT、ONNX等统一推理服务</span></button>
              <button className={modelSource==="openai"?"active":""} onClick={() => {setModelSource("openai");setDraft({...draft,format:"OpenAI API",type:"多模态理解"})}}><Cloud size={22}/><strong>OpenAI兼容API</strong><span>vLLM、TGI、LLM与多模态模型</span></button>
            </div> : null}
          {importStep === 2 ? <div className="modal-form two">
            <label>
              模型名称
              <input
                value={draft.name}
                onChange={(event) =>
                  setDraft({ ...draft, name: event.target.value })
                }
                placeholder="例如：RoadEvent-YOLO"
              />
            </label>
            <label>
              版本
              <input
                value={draft.version}
                onChange={(event) =>
                  setDraft({ ...draft, version: event.target.value })
                }
              />
            </label>
            <label>
              任务类型
              <select
                value={draft.type}
                onChange={(event) =>
                  setDraft({ ...draft, type: event.target.value })
                }
              >
                <option>目标检测</option>
                <option>图像分类</option>
                <option>实例分割</option>
                <option>姿态估计</option>
                <option>OCR</option>
                <option>多模态理解</option>
                <option>语言模型</option>
                <option>Embedding</option>
                <option>传统机器学习</option>
              </select>
            </label>
            <label>
              部署格式
              <select
                value={draft.format}
                onChange={(event) =>
                  setDraft({ ...draft, format: event.target.value })
                }
              >
                <option>PT</option>
                <option>TorchScript</option>
                <option>ONNX</option>
                <option>TensorRT</option>
                <option>OpenVINO</option>
                <option>TFLite</option>
                <option>vLLM</option>
                <option>Triton</option>
                <option>OpenAI API</option>
              </select>
            </label>
            {modelSource === "local" ? <label className="span-two">
              上传模型文件
              <input
                type="file"
                accept=".pt,.pth,.onnx,.engine,.xml,.bin,.tflite,.gguf,.safetensors,.zip"
                onChange={(event) => { const file=event.target.files?.[0] ?? null; setModelFile(file); if(file?.name.match(/\.onnx$/i)) setDraft({...draft,format:"ONNX"}); else if(file?.name.match(/\.(torchscript|jit)\.pt$/i)) setDraft({...draft,format:"TorchScript"}); else if(file?.name.match(/\.(pt|pth)$/i)) setDraft({...draft,format:"PT"}); else if(file?.name.match(/\.engine$/i)) setDraft({...draft,format:"TensorRT"}); }}
              />
              {modelFile?.name.match(/\.(pt|pth)$/i) && draft.format !== "TorchScript" ? <small className="model-import-success">本机已配置PyTorch与Ultralytics时可直接在线推理。导出ONNX或TensorRT只是跨平台部署和性能优化选项。</small> : null}
              {draft.format === "TensorRT" ? <small className="model-import-warning">本地 TensorRT Engine 仅登记产物，必须部署到 Triton 或已安装 TensorRT 的运行适配器后才能在线测试。</small> : null}
            </label> : null}
            {modelSource === "uri" ? <label className="span-two">
              模型产物URI
              <input
                value={draft.artifact_uri}
                onChange={(event) =>
                  setDraft({ ...draft, artifact_uri: event.target.value })
                }
                placeholder="models://bucket/model/version 或 api://provider/model"
              />
            </label> : null}
            <label>
              适用场景
              <input
                value={draft.intended_use}
                onChange={(event) =>
                  setDraft({ ...draft, intended_use: event.target.value })
                }
              />
            </label>
            <label>
              限制与风险
              <input
                value={draft.limitations}
                onChange={(event) =>
                  setDraft({ ...draft, limitations: event.target.value })
                }
              />
            </label>
          </div> : null}
          {importStep === 3 ? <div className="modal-form two model-runtime-form">
            {modelSource === "triton" || modelSource === "openai" ? <><label className="span-two">服务端点<input value={runtimeDraft.endpoint} onChange={event=>setRuntimeDraft({...runtimeDraft,endpoint:event.target.value})} placeholder={modelSource === "triton" ? "http://triton.service:8000" : "http://vllm.service:8000/v1"}/></label><label>服务模型名<input value={runtimeDraft.model} onChange={event=>setRuntimeDraft({...runtimeDraft,model:event.target.value})} placeholder={draft.name || "服务端模型标识"}/></label><label>密钥引用<input value={runtimeDraft.secret_ref} onChange={event=>setRuntimeDraft({...runtimeDraft,secret_ref:event.target.value})} placeholder="secret://inference/main"/></label></> : null}
            {draft.type === "目标检测" ? <><label>输入尺寸<input value={runtimeDraft.input_size} onChange={event=>setRuntimeDraft({...runtimeDraft,input_size:event.target.value})} placeholder="640,640"/></label><label>输入张量名<input value={runtimeDraft.input_name} onChange={event=>setRuntimeDraft({...runtimeDraft,input_name:event.target.value})}/></label><label className="span-two">类别名称<input value={runtimeDraft.class_names} onChange={event=>setRuntimeDraft({...runtimeDraft,class_names:event.target.value})} placeholder="fire,smoke"/></label><label>置信度阈值<input type="number" min="0" max="1" step="0.01" value={runtimeDraft.confidence_threshold} onChange={event=>setRuntimeDraft({...runtimeDraft,confidence_threshold:Number(event.target.value)})}/></label><label>NMS IoU阈值<input type="number" min="0" max="1" step="0.01" value={runtimeDraft.nms_threshold} onChange={event=>setRuntimeDraft({...runtimeDraft,nms_threshold:Number(event.target.value)})}/></label></> : null}
            <div className="model-runtime-review span-two"><strong>导入检查</strong><dl><div><dt>来源</dt><dd>{{local:"本地文件",uri:"产物URI",triton:"Triton服务",openai:"OpenAI兼容API"}[modelSource]}</dd></div><div><dt>执行器</dt><dd>{modelSource==="triton"?"triton":modelSource==="openai"?"openai":draft.format==="ONNX"?"onnx":draft.format==="TorchScript"?"torchscript":draft.format==="TensorRT"?"tensorrt":draft.format==="PT"?"ultralytics":"需配置执行器"}</dd></div><div><dt>当前节点可运行</dt><dd>{draft.format === "PT" ? "可以，直接加载PT" : draft.format === "TensorRT" && modelSource !== "triton" ? "否，需部署到Triton或运行适配器" : ["ONNX","TorchScript"].includes(draft.format) ? "可在当前节点真实评测" : modelSource === "local" ? "需补充运行时" : "配置完成后可评测"}</dd></div></dl></div>
          </div> : null}
          </div>
        </Modal>
      ) : null}
      {decision ? <Modal title={decision.action==='approve'?'批准生产发布':'驳回发布申请'} description={`${decision.approval.entity_name} ${decision.approval.entity_version} · 申请人 ${decision.approval.requested_by_name}`} onClose={()=>!decisionBusy&&setDecision(null)} footer={<><Button disabled={decisionBusy} onClick={()=>setDecision(null)}>取消</Button><Button variant={decision.action==='approve'?'primary':'danger'} disabled={decisionBusy} onClick={()=>void decideApproval()}>{decisionBusy?'正在处理…':decision.action==='approve'?'确认批准':'确认驳回'}</Button></>}><div className="approval-decision"><div><span>申请说明</span><strong>{decision.approval.request_note||'未填写'}</strong></div><label>审批意见{decision.action==='reject'?'（必填）':'（可选）'}<textarea value={decisionNote} onChange={(event)=>setDecisionNote(event.target.value)} placeholder={decision.action==='approve'?'记录发布前检查结论':'说明驳回原因和需要补齐的内容'}/></label></div></Modal> : null}
      {showConversion && selected ? <Modal
        title="导出 ONNX（可选）"
        description={`${selected.name} ${selected.version} · 本机可直接运行 PT，不导出也能在线测试`}
        onClose={() => { if (!converting) setShowConversion(false); }}
        footer={<><Button disabled={converting} onClick={() => setShowConversion(false)}>取消</Button><Button disabled={converting} variant="primary" icon={<GitFork size={15}/>} onClick={() => void convertSelectedModel()}>{converting ? "正在转换并校验…" : "生成 ONNX 新版本"}</Button></>}
      >
        <div className="model-conversion">
          <div className="model-direct-runtime"><CheckCircle2 size={18}/><span><strong>当前 PT 已可运行。</strong>只有需要脱离 Python/Ultralytics、接入 Triton，或比较部署性能时才需要导出 ONNX。</span></div>
          <div className="model-conversion-route"><span><small>当前版本</small><strong>PT / PTH</strong><em>本机直接运行</em></span><GitCompareArrows size={22}/><span><small>可选新版本</small><strong>ONNX</strong><em>跨平台部署图</em></span></div>
          <div className="model-conversion-explanation">
            <article><span>01</span><div><strong>读取训练权重</strong><p>PT/PTH 保存 PyTorch 或 Ultralytics 训练产物，平台保留原文件和原版本，不覆盖。</p></div></article>
            <article><span>02</span><div><strong>导出部署计算图</strong><p>把网络结构和权重导出为 ONNX，新建不可变版本，可交给 ONNX Runtime、Triton 等运行。</p></div></article>
            <article><span>03</span><div><strong>验证产物可加载</strong><p>转换后执行 ONNX 结构检查和 ONNX Runtime 加载检查，通过后状态进入“待评测”。</p></div></article>
          </div>
          <div className="model-conversion-settings">
            <label>输入尺寸<input type="number" min="32" max="4096" step="32" value={conversionInputSize} onChange={(event)=>setConversionInputSize(Math.max(32,Number(event.target.value)||640))}/><small>图像模型导出的方形输入边长</small></label>
            <label>ONNX Opset<select value={conversionOpset} onChange={(event)=>setConversionOpset(Number(event.target.value))}><option value={13}>13</option><option value={17}>17</option><option value={18}>18</option></select><small>17 兼顾当前算子和运行时兼容性</small></label>
            <label className="conversion-toggle"><span><strong>动态批次与尺寸</strong><small>输入尺寸会变化时启用；固定视频推理建议关闭</small></span><input type="checkbox" checked={conversionDynamic} onChange={(event)=>setConversionDynamic(event.target.checked)}/></label>
          </div>
          <div className="model-conversion-note"><ShieldCheck size={18}/><span><strong>转换不等于评测或发布。</strong>新 ONNX 版本仍需用真实数据完成精度与性能评测。TensorRT Engine 与 GPU 架构相关，应在目标 GPU 环境中基于 ONNX 构建。</span></div>
        </div>
      </Modal> : null}
      {showInfer && selected ? (
        <Modal
          title={`${selected.name} ${selected.version} · 在线测试`}
          description={`${selected.format} · 上传图片后执行真实识别并查看检测框、置信度与原始返回`}
          onClose={() => setShowInfer(false)}
          footer={
            <>
              <Button onClick={() => setShowInfer(false)}>关闭</Button>
              <Button
                variant="primary"
                icon={<Play size={15} />}
                onClick={() => void runInference()}
                disabled={inferring || !inferFile}
              >
                {inferring ? "推理中…" : "执行真实推理"}
              </Button>
            </>
          }
        >
          <div className="inference-workbench">
            <section className="inference-input-panel">
              <label className={`inference-upload${inferPreviewUrl ? " has-image" : ""}`}>
                <input
                  type="file"
                  accept="image/jpeg,image/png,image/webp,image/bmp"
                  onChange={(event) => setInferFile(event.target.files?.[0] ?? null)}
                />
                {inferPreviewUrl ? <AuthenticatedImage src={inferPreviewUrl} alt="待识别原图预览" /> : <span><Upload size={25}/><strong>选择待识别图片</strong><small>支持 JPG、PNG、WebP、BMP，单张不超过 20 MB</small></span>}
                {inferPreviewUrl ? <em><ImageIcon size={14}/>{inferFile?.name}</em> : null}
              </label>
              <div className="inference-settings">
                <label>
                  提示词
                  <textarea value={inferPrompt} onChange={(event) => setInferPrompt(event.target.value)} />
                </label>
                <details>
                  <summary>高级推理参数</summary>
                  <label>参数 JSON<textarea className="code-textarea" value={inferParameters} onChange={(event) => setInferParameters(event.target.value)} /></label>
                </details>
              </div>
            </section>

            {inferResult ? <section className="inference-output-panel">
              <div className="inference-result-head">
                <div><span><ScanSearch size={18}/></span><p><strong>识别完成</strong><small>{inferResult.id}</small></p></div>
                <dl><div><dt>执行器</dt><dd>{inferResult.executor}</dd></div><div><dt>耗时</dt><dd>{inferResult.latency_ms} ms</dd></div><div><dt>识别输出</dt><dd>{inferenceDetections.length ? `${inferResult.detection_count ?? inferenceDetections.length} 个目标` : inferenceText || inferenceStructuredEntries.length ? "已解析" : "无结果"}</dd></div></dl>
              </div>
              <div className="inference-image-compare">
                <figure><figcaption><ImageIcon size={14}/>输入原图</figcaption><div>{inferResult.input_image_uri ? <AuthenticatedImage src={inferenceArtifactUrl(inferResult.input_image_uri)} alt="模型测试输入原图" /> : inferPreviewUrl ? <AuthenticatedImage src={inferPreviewUrl} alt="模型测试输入原图" /> : null}</div></figure>
                <figure><figcaption><ScanSearch size={14}/>识别结果图 <span>{inferenceDetections.length ? `${inferenceDetections.length} 个检测框` : inferenceText || inferenceStructuredEntries.length ? "语义识别" : "无检测框"}</span></figcaption><div>{inferResult.annotated_image_uri ? <AuthenticatedImage src={inferenceArtifactUrl(inferResult.annotated_image_uri)} alt="模型识别结果图" /> : <span className="inference-image-missing">当前执行器未生成结果图</span>}</div></figure>
              </div>
              <div className="inference-structured-result">
                <div className="inference-result-title"><div><strong>{inferenceDetections.length ? "目标检测明细" : inferencePredictions.length ? "分类结果" : "多模态识别信息"}</strong><span>{inferenceDetections.length ? "坐标格式为 x、y、宽、高，原点位于图片左上角" : "展示模型解析后的字段与原始回答"}</span></div><Status tone={inferenceDetections.length || inferencePredictions.length || inferenceText || inferenceStructuredEntries.length ? "green" : "gray"}>{inferenceDetections.length || inferencePredictions.length ? `${inferenceDetections.length || inferencePredictions.length} 条结果` : inferenceText || inferenceStructuredEntries.length ? "识别完成" : "无有效输出"}</Status></div>
                {inferenceDetections.length ? <div className="detection-list">{inferenceDetections.map((detection,index)=>{
                  const confidence=Math.max(0,Math.min(1,Number(detection.confidence??0)))
                  const box=(detection.bbox??[]).map((value)=>Number(value).toFixed(1))
                  return <article key={`${detection.class_id??detection.label??"detection"}-${index}`}><span className="detection-index">{String(index+1).padStart(2,"0")}</span><p><strong>{detection.label || `类别 ${detection.class_id ?? "未知"}`}</strong><small>类别 ID：{detection.class_id ?? "—"}</small></p><div className="detection-confidence"><span><b>{(confidence*100).toFixed(1)}%</b> 置信度 / 匹配相似度</span><i><b style={{width:`${confidence*100}%`}}/></i></div><code>{box.length>=4?`x ${box[0]}  y ${box[1]}  w ${box[2]}  h ${box[3]}`:"未返回坐标"}</code></article>
                })}</div> : inferencePredictions.length ? <div className="prediction-list">{inferencePredictions.map((prediction,index)=>{const score=Math.max(0,Math.min(1,Number(prediction.score??prediction.confidence??0)));return <article key={`${prediction.class_id??prediction.label??"prediction"}-${index}`}><span>{index+1}</span><p><strong>{prediction.label || `类别 ${prediction.class_id ?? "未知"}`}</strong><small>类别 ID：{prediction.class_id ?? "—"}</small></p><b>{(score*100).toFixed(1)}%</b><i><em style={{width:`${score*100}%`}}/></i></article>})}</div> : inferenceText || inferenceStructuredEntries.length ? <div className="inference-semantic-result">{inferenceStructuredEntries.length ? <dl>{inferenceStructuredEntries.map(([key,value])=><div key={key}><dt>{key}</dt><dd>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</dd></div>)}</dl> : null}{inferenceText ? <p>{inferenceText}</p> : null}</div> : <div className="inference-empty-result"><ScanSearch size={24}/><strong>模型没有返回有效识别结果</strong><span>请检查提示词、服务端模型能力或查看下方原始响应。</span></div>}
              </div>
              <details className="inference-raw-result"><summary>查看原始识别返回</summary><pre>{JSON.stringify(inferResult.result ?? {}, null, 2)}</pre></details>
            </section> : <div className="inference-awaiting"><ScanSearch size={28}/><strong>{inferFile ? "图片已就绪" : "等待上传测试图片"}</strong><span>{inferFile ? "点击“执行真实推理”生成检测框和识别信息。" : "上传后会先显示原图，识别完成后展示原图与标注图对照。"}</span></div>}

            <section className="inference-history">
              <strong>最近运行</strong>
              {inferenceRunsApi.data.items.slice(0, 4).map((run) => <div key={run.id}><Status tone={run.status === "completed" ? "green" : "red"}>{run.status === "completed" ? "完成" : "失败"}</Status><span>{run.executor}</span><small>{run.latency_ms} ms · {new Date(run.created_at).toLocaleString("zh-CN")}</small></div>)}
              {!inferenceRunsApi.data.items.length ? <p>当前版本尚无推理记录</p> : null}
            </section>
          </div>
        </Modal>
      ) : null}
      {showDetail && selected ? (
        <Modal
          title={`${selected.name} ${selected.version} · 模型详情`}
          description={`${selected.family_id} / ${selected.id} · 配置、接口、地址、JSON 契约与血缘`}
          onClose={() => setShowDetail(false)}
          footer={
            <>
              <Button onClick={() => setShowDetail(false)}>关闭</Button>
              <Button variant="primary" onClick={() => void saveCard()}>
                保存修改
              </Button>
            </>
          }
        >
          <div className="model-card-tabs">
            <Status tone={statusTone(selected.status)}>
              {selected.status}
            </Status>
            <span>{versionsApi.data.total} 个版本</span>
            <span>
              SHA256 {String(selected.metadata.sha256 ?? "未记录").slice(0, 12)}
            </span>
          </div>
          <section className="model-endpoint-overview">
            <div><span>平台推理接口</span><code>POST /api/models/{selected.id}/infer</code></div>
            <div><span>执行器</span><code>{String(selected.runtime.executor ?? selected.runtime.provider ?? selected.format)}</code></div>
            <div><span>远程端点</span><code>{String(selected.runtime.endpoint ?? '本机运行，无远程端点')}</code></div>
            <div><span>模型产物地址</span><code>{selected.artifact_uri || '服务型模型，无本地产物'}</code></div>
          </section>
          {selectedHealth ? <section className="model-production-health">
            <header><div><h3>生产准入证据</h3><p>{selectedHealth.production_ready ? "当前满足生产运行条件" : "仍有准入条件未闭合"}</p></div><Status tone={selectedHealth.production_ready ? "green" : "amber"}>{selectedHealth.production_ready ? "生产就绪" : "未就绪"}</Status></header>
            <div className="model-health-chain">{modelHealthStages.map(stage=><div className={stage.state} key={stage.label} title={stage.detail}><i/><span>{stage.label}</span><small>{stage.detail}</small></div>)}</div>
            <dl><div><dt>近期开窗</dt><dd>{selectedHealth.inference_window} 次调用</dd></div><div><dt>成功率</dt><dd>{selectedHealth.success_rate.toFixed(1)}%</dd></div><div><dt>P95延迟</dt><dd>{selectedHealth.p95_latency_ms ? `${selectedHealth.p95_latency_ms} ms` : "—"}</dd></div><div><dt>返回契约</dt><dd className={selectedHealth.schema_state}>{selectedHealth.schema_state === "valid" ? "合法" : selectedHealth.schema_state === "invalid" ? "不合法" : "尚未验证"}</dd></div></dl>
            {selectedHealth.schema_errors.length ? <p className="model-schema-errors">{selectedHealth.schema_errors.join("；")}</p> : null}
          </section> : null}
          <section className="model-operations-monitor">
            <header>
              <div>
                <h3>线上效果与漂移监控</h3>
                <p>近24小时对比此前7天基线；只使用真实调用、精确模型血缘和人工研判结果。</p>
              </div>
              <div className="model-operations-actions">
                {selectedOperations ? <Status tone={selectedOperations.status.state === "critical" ? "red" : selectedOperations.status.state === "warning" ? "amber" : selectedOperations.status.state === "stable" ? "green" : "gray"}>{selectedOperations.status.label}</Status> : null}
                <Button onClick={() => void operationsApi.reload()} disabled={operationsApi.loading} title="重新读取线上调用与研判数据"><RefreshCw size={14}/>刷新监控</Button>
              </div>
            </header>
            {!selectedOperations ? <InlineState loading={operationsApi.loading} error={operationsApi.error} problem={operationsApi.problem} onRetry={() => void operationsApi.reload()} /> : <>
              <p className={`model-operations-verdict ${selectedOperations.status.state}`}>{selectedOperations.status.summary}</p>
              <div className="model-operations-metrics">
                <article>
                  <span>近24小时调用</span>
                  <strong>{selectedOperations.current.inference.terminal_calls} 次</strong>
                  <small>此前7天 {selectedOperations.baseline.inference.terminal_calls} 次有效调用</small>
                </article>
                <article>
                  <span>调用成功率</span>
                  <strong>{formatOperationsRate(selectedOperations.current.inference.success_rate)}</strong>
                  <small>{formatOperationsDelta(selectedOperations.comparison.success_rate_delta_pp)}</small>
                </article>
                <article>
                  <span>P95 延迟</span>
                  <strong>{selectedOperations.current.inference.p95_latency_ms === null ? "—" : `${selectedOperations.current.inference.p95_latency_ms.toFixed(0)} ms`}</strong>
                  <small>{selectedOperations.comparison.p95_latency_ratio === null ? "无可比基线" : `为基线的 ${selectedOperations.comparison.p95_latency_ratio.toFixed(2)} 倍`}</small>
                </article>
                <article>
                  <span>人工效果标签</span>
                  <strong>{selectedOperations.current.outcomes.labeled_occurrences} 条</strong>
                  <small>有效 {selectedOperations.current.outcomes.confirmed_occurrences} / 误报 {selectedOperations.current.outcomes.rejected_occurrences} / 待研判 {selectedOperations.current.outcomes.pending_occurrences}</small>
                </article>
              </div>
              <div className="model-operations-sufficiency">
                <div className={selectedOperations.data_sufficiency.service.sufficient ? "sufficient" : "insufficient"}>
                  <span>服务样本</span>
                  <strong>{selectedOperations.data_sufficiency.service.recent} / {selectedOperations.minimum_samples.service.recent_terminal_calls}（近24小时）</strong>
                  <small>基线 {selectedOperations.data_sufficiency.service.baseline} / {selectedOperations.minimum_samples.service.baseline_terminal_calls}</small>
                </div>
                <div className={selectedOperations.data_sufficiency.schema.sufficient ? "sufficient" : "insufficient"}>
                  <span>契约样本</span>
                  <strong>{selectedOperations.data_sufficiency.schema.recent} / {selectedOperations.minimum_samples.schema.recent_checked_calls}（近24小时）</strong>
                  <small>基线 {selectedOperations.data_sufficiency.schema.baseline} / {selectedOperations.minimum_samples.schema.baseline_checked_calls}</small>
                </div>
                <div className={selectedOperations.data_sufficiency.outcome.sufficient ? "sufficient" : "insufficient"}>
                  <span>人工效果样本</span>
                  <strong>{selectedOperations.data_sufficiency.outcome.recent} / {selectedOperations.minimum_samples.outcome.recent_labeled_occurrences}（近24小时）</strong>
                  <small>基线 {selectedOperations.data_sufficiency.outcome.baseline} / {selectedOperations.minimum_samples.outcome.baseline_labeled_occurrences}</small>
                </div>
              </div>
              {selectedOperations.status.issues.length ? <div className="model-operations-issues">{selectedOperations.status.issues.map(issue => <p className={issue.severity} key={issue.signal}><strong>{issue.severity === "critical" ? "严重" : "关注"}</strong><span>{issue.summary}</span><code>{issue.current} / 基线 {issue.baseline}</code></p>)}</div> : null}
              <details className="model-operations-evidence">
                <summary>查看调用与研判证据（{selectedOperations.evidence.inference_runs.length + selectedOperations.evidence.event_occurrences.length} 条）</summary>
                <div>
                  <section>
                    <h4>最近调用记录</h4>
                    {selectedOperations.evidence.inference_runs.length ? selectedOperations.evidence.inference_runs.map(run => <p key={run.id}><code>{run.id}</code><span>{run.status === "completed" ? "完成" : run.status === "failed" ? "失败" : run.status}</span><small>{run.executor} · {run.latency_ms.toFixed(0)} ms · {new Date(run.created_at).toLocaleString("zh-CN")}</small></p>) : <p className="empty">近24小时没有模型调用</p>}
                  </section>
                  <section>
                    <h4>最近事件研判</h4>
                    {selectedOperations.evidence.event_occurrences.length ? selectedOperations.evidence.event_occurrences.map(event => <p key={event.occurrence_id}><code>{event.event_id}</code><span>{event.state}</span><small>{event.type} · {(event.confidence * 100).toFixed(1)}% · {new Date(event.detected_at).toLocaleString("zh-CN")}</small></p>) : <p className="empty">近24小时没有可归因事件</p>}
                  </section>
                </div>
              </details>
              {selectedOperations.lineage.legacy_unattributed_project_occurrences ? <p className="model-operations-lineage">当前管理空间另有 {selectedOperations.lineage.legacy_unattributed_project_occurrences} 条历史事件缺少精确模型 ID，未纳入本模型统计。{selectedOperations.lineage.backfill_policy}</p> : null}
            </>}
          </section>
          <div className="modal-form two">
            <label>模型名称<input value={cardDraft.name} onChange={(event)=>setCardDraft({...cardDraft,name:event.target.value})}/></label>
            <label>版本<input value={cardDraft.version} onChange={(event)=>setCardDraft({...cardDraft,version:event.target.value})}/></label>
            <label>任务类型<input value={cardDraft.type} onChange={(event)=>setCardDraft({...cardDraft,type:event.target.value})}/></label>
            <label>模型格式<input value={cardDraft.format} onChange={(event)=>setCardDraft({...cardDraft,format:event.target.value})}/></label>
            <label className="span-two">模型产物地址<input value={cardDraft.artifact_uri} onChange={(event)=>setCardDraft({...cardDraft,artifact_uri:event.target.value})} placeholder="本地路径、对象存储 URI 或 hf:// 模型地址"/></label>
            <label className="span-two">负责人<input value={cardDraft.owner} onChange={(event)=>setCardDraft({...cardDraft,owner:event.target.value})}/></label>
            <label>
              适用场景
              <textarea
                value={cardDraft.intended_use}
                onChange={(event) =>
                  setCardDraft({
                    ...cardDraft,
                    intended_use: event.target.value,
                  })
                }
              />
            </label>
            <label>
              限制与禁用场景
              <textarea
                value={cardDraft.limitations}
                onChange={(event) =>
                  setCardDraft({
                    ...cardDraft,
                    limitations: event.target.value,
                  })
                }
              />
            </label>
            <label>
              许可证
              <input
                value={cardDraft.license}
                onChange={(event) =>
                  setCardDraft({ ...cardDraft, license: event.target.value })
                }
              />
            </label>
            <label>
              风险等级
              <select
                value={cardDraft.risk_level}
                onChange={(event) =>
                  setCardDraft({ ...cardDraft, risk_level: event.target.value })
                }
              >
                <option>低</option>
                <option>中</option>
                <option>高</option>
                <option>敏感</option>
              </select>
            </label>
            <label>
              输入 Schema
              <textarea
                className="code-textarea"
                value={cardDraft.input_schema}
                onChange={(event) =>
                  setCardDraft({
                    ...cardDraft,
                    input_schema: event.target.value,
                  })
                }
              />
            </label>
            <label>
              输出 Schema
              <textarea
                className="code-textarea"
                value={cardDraft.output_schema}
                onChange={(event) =>
                  setCardDraft({
                    ...cardDraft,
                    output_schema: event.target.value,
                  })
                }
              />
            </label>
            <label className="span-two">
              运行要求
              <textarea
                className="code-textarea"
                value={cardDraft.runtime}
                onChange={(event) =>
                  setCardDraft({ ...cardDraft, runtime: event.target.value })
                }
              />
            </label>
          </div>
          <div className="model-api-contract">
            <section><h3>请求示例</h3><pre>{JSON.stringify({ image: "multipart file", prompt: "请识别图片中的火焰和烟雾", parameters: {} }, null, 2)}</pre></section>
            <section><h3>标准返回</h3><pre>{JSON.stringify({ status: "completed", executor: String(selected.runtime.executor ?? selected.format), latency_ms: 86.4, result: selected.output_schema }, null, 2)}</pre></section>
            <section><h3>完整运行配置</h3><pre>{JSON.stringify(selected.runtime, null, 2)}</pre></section>
            <section><h3>模型血缘</h3><pre>{JSON.stringify(selected.lineage, null, 2)}</pre></section>
          </div>
          <div className="model-version-list">
            <strong>版本历史</strong>
            {versionsApi.data.items.map((version) => (
              <div key={version.id}>
                <span>{version.version}</span>
                <small>
                  {version.format} · {version.id}
                </small>
                <Status tone={statusTone(version.status)}>
                  {version.status}
                </Status>
              </div>
            ))}
          </div>
        </Modal>
      ) : null}
      {showCompare ? (
        <Modal
          title="模型版本对比"
          description="同时比较精度、性能、状态和运行格式"
          onClose={() => setShowCompare(false)}
          footer={<Button onClick={() => setShowCompare(false)}>关闭</Button>}
        >
          <div className="compare-selects">
            <select
              value={compareIds[0]}
              onChange={(event) =>
                setCompareIds([event.target.value, compareIds[1]])
              }
            >
              {modelsApi.data.items.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name} {item.version}
                </option>
              ))}
            </select>
            <GitCompareArrows size={18} />
            <select
              value={compareIds[1]}
              onChange={(event) =>
                setCompareIds([compareIds[0], event.target.value])
              }
            >
              {modelsApi.data.items.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name} {item.version}
                </option>
              ))}
            </select>
          </div>
          <table className="compare-table">
            <thead>
              <tr>
                <th>指标</th>
                {compareRows.map((item) => (
                  <th key={item.id}>{item.version}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {[
                ["模型", ...compareRows.map((item) => item.name)],
                ["任务", ...compareRows.map((item) => item.type)],
                [
                  "综合得分",
                  ...compareRows.map(modelScoreLabel),
                ],
                ["延迟", ...compareRows.map(modelLatencyLabel)],
                ["格式", ...compareRows.map((item) => item.format)],
                ["状态", ...compareRows.map((item) => item.status)],
              ].map((row) => (
                <tr key={row[0]}>
                  {row.map((cell, index) =>
                    index === 0 ? (
                      <th key={index}>{cell}</th>
                    ) : (
                      <td key={index}>{cell}</td>
                    ),
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </Modal>
      ) : null}
    </div>
  );
}
