import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, Boxes, CheckCircle2, ChevronLeft, ChevronRight, CircleX, ClipboardCheck, Database, ExternalLink, Eye, EyeOff, FileCheck2, FileJson, Image, Images, MoreHorizontal, Pencil, RefreshCw, Save, Search, Tags, Trash2, UploadCloud, Video } from 'lucide-react'
import { apiRequest, useApi } from '../api/client'
import type { AnnotationServiceRecord, AnnotationTaskRecord, DatasetPreflightReport, DatasetRecord, DatasetSampleRecord, DatasetVersionRecord, ListResponse } from '../api/types'
import { Button, InlineState, Metric, Modal, Notice, PageHeader, PrimaryCreate, Progress, Segmented, Status, Toolbar } from '../components/Primitives'
import { AuthenticatedImage } from '../components/AuthenticatedImage'
import { useConfirmDialog } from '../components/ConfirmDialogProvider'

const emptyDatasets: ListResponse<DatasetRecord> = { items: [], total: 0 }
const emptyVersions:ListResponse<DatasetVersionRecord>={items:[],total:0}
type ReviewFilter='all'|'pending'|'approved'|'rejected'
type ReviewCounts=Record<ReviewFilter,number>
type DatasetSamplesResponse=ListResponse<DatasetSampleRecord>&{page?:number;page_size?:number;version?:number;split_counts?:Record<string,number>;review_filter?:ReviewFilter;review_counts?:ReviewCounts}
const emptyReviewCounts:ReviewCounts={all:0,pending:0,approved:0,rejected:0}
const emptySamples:DatasetSamplesResponse={items:[],total:0,split_counts:{},review_filter:'all',review_counts:emptyReviewCounts}
const emptyAnnotationServices:ListResponse<AnnotationServiceRecord>={items:[],total:0}
const emptyAnnotationTasks:ListResponse<AnnotationTaskRecord>={items:[],total:0}
const emptyDatasetPreflight:DatasetPreflightReport={
  dataset_id:'',version:0,generated_at:'',detail_available:false,declared_samples:0,analyzed_samples:0,split_counts:{},
  duplicate_count:0,duplicate_group_count:0,duplicate_rate:0,leakage_count:0,leakage_sample_count:0,leakage_rate:0,
  missing_hash_count:0,missing_label_count:0,missing_label_rate:0,invalid_label_count:0,labeled_count:0,multimodal_contract_count:0,
  approved_review_count:0,rejected_review_count:0,pending_review_count:0,review_rate:0,production_evaluation_eligible_count:0,
  low_quality_count:0,low_quality_rate:0,corrupt_count:0,image_quality_analyzed_samples:0,blocking_issues:[],warnings:[],can_train:false,
  production_evaluation_blocking_issues:[],can_production_evaluate:false,
}
const SAMPLE_PAGE_SIZE=24
const annotationTaskCanCancel=(task:AnnotationTaskRecord)=>!['已回流','已取消'].includes(task.status)
const annotationTaskCanDelete=(task:AnnotationTaskRecord)=>task.status==='已取消'||(task.status==='失败'&&!task.external_id)
const annotationTaskCanEdit=(task:AnnotationTaskRecord)=>task.status!=='已取消'
const annotationTaskCanSync=(task:AnnotationTaskRecord)=>!['已回流','已取消'].includes(task.status)
const annotationTaskTone=(task:AnnotationTaskRecord)=>task.status==='已回流'?'green':task.status==='已取消'?'gray':task.status.includes('失败')?'red':'amber'
const formatAnnotationTime=(value?:string|null)=>value?new Date(value).toLocaleString('zh-CN',{hour12:false}):'尚未同步'

type DatasetImportMode='图片与标注'|'ZIP压缩包'
type ImportPairPreview={matched:number;unmatchedImages:string[];orphanAnnotations:string[];formats:string[];errors:string[]}
type PixelAnnotationBox={class_id:number;label:string;bbox:[number,number,number,number];normalized:false}
type ArchiveImportPreview={
  preview_token:string
  expires_at:string
  summary:{images:number;videos:number;labels:number;unmatched_images:number}
  class_map_source:string
  class_names:string[]
  class_counts:Record<string,number>
  requires_class_confirmation:boolean
  issues:string[]
  can_confirm:boolean
  preview:Array<{filename:string;box_count:number;content_uri:string}>
}

const emptyImportPreview:ImportPairPreview={matched:0,unmatchedImages:[],orphanAnnotations:[],formats:[],errors:[]}
const fileStem=(name:string)=>name.replace(/\\/g,'/').split('/').pop()?.replace(/\.[^.]+$/,'').toLowerCase()??''

async function inspectImportPairs(images:File[],annotations:File[]):Promise<ImportPairPreview>{
  const imageStems=new Set(images.map((file)=>fileStem(file.name)))
  const annotatedStems=new Set<string>()
  const annotationSources=new Map<string,string>()
  const formats=new Set<string>()
  const errors:string[]=[]
  for(const file of annotations){
    const suffix=file.name.split('.').pop()?.toLowerCase()??''
    const register=(name:string)=>{const stem=fileStem(name);if(stem){annotatedStems.add(stem);annotationSources.set(stem,file.name)}}
    try{
      if(suffix==='txt'){formats.add('YOLO');register(file.name);continue}
      if(suffix==='xml'){formats.add('VOC');register(file.name);continue}
      const text=await file.text()
      if(suffix==='jsonl'){
        formats.add('图文 JSONL')
        text.split(/\r?\n/).filter(Boolean).forEach((line)=>{const row=JSON.parse(line) as Record<string,unknown>;const media=String(row.image??row.image_path??row.file_name??row.filename??'');if(media)register(media)})
        continue
      }
      const payload=JSON.parse(text) as Record<string,unknown>
      if(Array.isArray(payload.images)&&Array.isArray(payload.annotations)){
        formats.add('COCO')
        payload.images.forEach((item)=>{if(item&&typeof item==='object'){const media=String((item as Record<string,unknown>).file_name??'');if(media)register(media)}})
      }else{
        formats.add(Array.isArray(payload.shapes)?'LabelMe':('prompt' in payload||'response' in payload||'question' in payload||'answer' in payload)?'图文 JSON':'JSON')
        const media=String(payload.imagePath??payload.image??payload.file_name??payload.filename??file.name)
        register(media)
      }
    }catch{errors.push(`${file.name} 无法解析`)}
  }
  const unmatchedImages=images.filter((file)=>!annotatedStems.has(fileStem(file.name))).map((file)=>file.name)
  const orphanAnnotations=[...annotatedStems].filter((stem)=>!imageStems.has(stem)).map((stem)=>annotationSources.get(stem)??stem)
  return{matched:images.length-unmatchedImages.length,unmatchedImages,orphanAnnotations,formats:[...formats],errors}
}

export default function DataCenter() {
  const confirm = useConfirmDialog()
  const { data, loading, error, problem, reload } = useApi<ListResponse<DatasetRecord>>('/api/datasets', emptyDatasets)
  const annotationServicesApi=useApi<ListResponse<AnnotationServiceRecord>>('/api/annotation-services',emptyAnnotationServices)
  const [selectedId, setSelectedId] = useState('')
  const [query, setQuery] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [showImport, setShowImport] = useState(false)
  const [showDetail,setShowDetail]=useState(false)
  const [showEdit,setShowEdit]=useState(false)
  const [showAnnotationCreate,setShowAnnotationCreate]=useState(false)
  const [annotationDetail,setAnnotationDetail]=useState<AnnotationTaskRecord|null>(null)
  const [annotationEditTask,setAnnotationEditTask]=useState<AnnotationTaskRecord|null>(null)
  const [annotationConfirm,setAnnotationConfirm]=useState<{task:AnnotationTaskRecord;action:'cancel'|'delete'}|null>(null)
  const [selectedSampleId,setSelectedSampleId]=useState('')
  const [samplePage,setSamplePage]=useState(1)
  const [reviewFilter,setReviewFilter]=useState<ReviewFilter>('all')
  const [selectedVersion,setSelectedVersion]=useState<number|null>(null)
  const [showBoxes,setShowBoxes]=useState(true)
  const [imageSize,setImageSize]=useState({width:0,height:0})
  const [isAnnotating,setIsAnnotating]=useState(false)
  const [isEditingVlm,setIsEditingVlm]=useState(false)
  const [annotationBoxes,setAnnotationBoxes]=useState<PixelAnnotationBox[]>([])
  const [initialAnnotationBoxes,setInitialAnnotationBoxes]=useState<PixelAnnotationBox[]>([])
  const [vlmPrompt,setVlmPrompt]=useState('')
  const [vlmResponse,setVlmResponse]=useState('')
  const [initialVlmPrompt,setInitialVlmPrompt]=useState('')
  const [initialVlmResponse,setInitialVlmResponse]=useState('')
  const [activeAnnotationLabel,setActiveAnnotationLabel]=useState('')
  const [selectedBoxIndex,setSelectedBoxIndex]=useState<number|null>(null)
  const [draftAnnotationBox,setDraftAnnotationBox]=useState<[number,number,number,number]|null>(null)
  const [annotationSaving,setAnnotationSaving]=useState(false)
  const [reviewBusy,setReviewBusy]=useState(false)
  const [reconcileBusy,setReconcileBusy]=useState(false)
  const requestedDatasetHandled=useRef(false)
  const annotationSvgRef=useRef<SVGSVGElement>(null)
  const annotationPointerStart=useRef<{x:number;y:number}|null>(null)
  const [importMode,setImportMode]=useState<DatasetImportMode>('图片与标注')
  const [imageFiles,setImageFiles]=useState<File[]>([])
  const [annotationFiles,setAnnotationFiles]=useState<File[]>([])
  const [importSplit,setImportSplit]=useState('train')
  const [importClassNames,setImportClassNames]=useState('')
  const [allowUnlabeled,setAllowUnlabeled]=useState(false)
  const [importPreview,setImportPreview]=useState<ImportPairPreview>(emptyImportPreview)
  const [importPreviewBusy,setImportPreviewBusy]=useState(false)
  const [importBusy,setImportBusy]=useState(false)
  const [archiveFile, setArchiveFile] = useState<File | null>(null)
  const [archivePreview,setArchivePreview]=useState<ArchiveImportPreview|null>(null)
  const [archiveClassNames,setArchiveClassNames]=useState('')
  const [draft, setDraft] = useState({ name: '', task_type: '目标检测', description: '' })
  const [editDraft,setEditDraft]=useState({name:'',description:'',status:'',labels:'{}'})
  const [notice, setNotice] = useState('')
  const [noticeTone, setNoticeTone] = useState<'success' | 'error'>('success')
  const [qualityReport,setQualityReport]=useState<Record<string,unknown>|null>(null)
  const [annotationBusy,setAnnotationBusy]=useState('')
  const [annotationDraft,setAnnotationDraft]=useState({name:'',integration_id:'',labels:'',instructions:'',sample_limit:100})
  const [annotationEditDraft,setAnnotationEditDraft]=useState({name:'',instructions:''})

  useEffect(() => {
    if (!selectedId && data.items.length) setSelectedId(data.items[0].id)
  }, [data.items, selectedId])
  useEffect(()=>{
    if(requestedDatasetHandled.current||!data.items.length)return
    requestedDatasetHandled.current=true
    const requestedId=window.sessionStorage.getItem('cvops.data.openDataset')
    if(!requestedId)return
    window.sessionStorage.removeItem('cvops.data.openDataset')
    if(data.items.some((item)=>item.id===requestedId)){
      setSelectedId(requestedId)
      setShowDetail(true)
    }
  },[data.items])

  const selected = data.items.find((item) => item.id === selectedId) ?? data.items[0]
  const versionsApi=useApi<ListResponse<DatasetVersionRecord>>(selected?`/api/datasets/${selected.id}/versions`:null,emptyVersions)
  const activeVersion=selectedVersion??selected?.version
  const reviewFilterQuery=reviewFilter==='all'?'':`&review_status=${reviewFilter}`
  const samplesApi=useApi<DatasetSamplesResponse>(selected?`/api/datasets/${selected.id}/samples?version=${activeVersion}&page=${samplePage}&page_size=${SAMPLE_PAGE_SIZE}${reviewFilterQuery}`:null,emptySamples)
  const preflightApi=useApi<DatasetPreflightReport>(selected?`/api/datasets/${selected.id}/preflight`:null,emptyDatasetPreflight)
  const annotationTasksApi=useApi<ListResponse<AnnotationTaskRecord>>(selected?`/api/annotation-tasks?dataset_id=${encodeURIComponent(selected.id)}`:null,emptyAnnotationTasks)
  useEffect(()=>{setQualityReport(null);setSamplePage(1);setReviewFilter('all');setSelectedVersion(null);setSelectedSampleId('')},[selectedId])
  const pageSamples=useMemo(()=>selected?samplesApi.data.items.filter((item)=>item.dataset_id===selected.id):[],[samplesApi.data.items,selected])
  useEffect(()=>{
    if(!pageSamples.length){if(selectedSampleId)setSelectedSampleId('');return}
    if(!pageSamples.some((item)=>item.id===selectedSampleId))setSelectedSampleId(pageSamples[0].id)
  },[pageSamples,selectedSampleId])
  const visibleRows = useMemo(() => {
    const value = query.trim().toLowerCase()
    return value ? data.items.filter((item) => `${item.name} ${item.id} ${item.task_type}`.toLowerCase().includes(value)) : data.items
  }, [data.items, query])
  const totalSamples = data.items.reduce((sum, item) => sum + item.sample_count, 0)
  const averageQuality = data.items.length ? data.items.reduce((sum, item) => sum + item.quality_score, 0) / data.items.length : 0
  const splitCounts=samplesApi.data.split_counts??samplesApi.data.items.reduce<Record<string,number>>((counts,item)=>{counts[item.split]=(counts[item.split]??0)+1;return counts},{})
  const reviewCounts=samplesApi.data.review_counts??emptyReviewCounts
  const detailedSamples=reviewCounts.all||samplesApi.data.total
  const reviewedSamples=reviewCounts.approved+reviewCounts.rejected
  const reviewProgress=reviewCounts.all?reviewedSamples/reviewCounts.all*100:0
  const activeReport=qualityReport??versionsApi.data.items[0]?.quality_report??{}
  const percent=(count:number)=>detailedSamples?Math.round(count/detailedSamples*100):0
  const selectedSample=pageSamples.find((item)=>item.id===selectedSampleId)??pageSamples[0]
  const isCurrentVersion=Boolean(selected&&activeVersion===selected.version)
  const countMismatch=preflightApi.data.detail_available&&preflightApi.data.declared_samples!==preflightApi.data.analyzed_samples
  const selectedSampleIndex=selectedSample?pageSamples.findIndex((item)=>item.id===selectedSample.id):-1
  const samplePageCount=Math.max(1,Math.ceil(samplesApi.data.total/SAMPLE_PAGE_SIZE))
  const sampleOrdinal=selectedSampleIndex<0?0:(samplePage-1)*SAMPLE_PAGE_SIZE+selectedSampleIndex+1
  const selectedBoxes=selectedSample?.annotation?.boxes??[]
  const selectedHasVlm=Boolean(selectedSample?.annotation?.prompt||selectedSample?.annotation?.response)
  const selectedHasAnnotation=Boolean(selectedBoxes.length||selectedHasVlm||selectedSample?.label_uri)
  const annotationKind=selectedBoxes.length?`${selectedSample?.annotation?.format??'unknown'} · ${selectedBoxes.length} 个框`:selectedHasVlm?'图文标注':selectedSample?.label_uri?'已标注 · 无目标':'未标注'
  const needsYoloClassNames=importPreview.formats.includes('YOLO')&&!importClassNames.trim()
  const annotationLabelNames=useMemo(()=>Array.from(new Set([...Object.keys(selected?.labels??{}),...annotationBoxes.map((box)=>box.label)].filter(Boolean))),[selected?.labels,annotationBoxes])
  const archiveRequiredClassCount=archivePreview?Math.max(-1,...Object.keys(archivePreview.class_counts).map(Number))+1:0
  const archiveResolvedClassNames=archiveClassNames.replace(/，/g,',').split(',').map((value)=>value.trim()).filter(Boolean)
  const archiveBlockingIssues=archivePreview?.issues.filter((issue)=>!issue.startsWith('YOLO标注使用类别ID'))??[]
  const archiveClassMapReady=archiveRequiredClassCount===0||(archiveResolvedClassNames.length>=archiveRequiredClassCount&&archiveResolvedClassNames.slice(0,archiveRequiredClassCount).every(Boolean))
  const archiveCanConfirm=Boolean(archivePreview&&archiveClassMapReady&&!archiveBlockingIssues.length)
  const renderedBoxes:PixelAnnotationBox[]=isAnnotating?annotationBoxes:selectedBoxes.map((box)=>({
    class_id:box.class_id,
    label:box.label,
    bbox:[
      box.normalized?box.bbox[0]*imageSize.width:box.bbox[0],
      box.normalized?box.bbox[1]*imageSize.height:box.bbox[1],
      box.normalized?box.bbox[2]*imageSize.width:box.bbox[2],
      box.normalized?box.bbox[3]*imageSize.height:box.bbox[3],
    ],
    normalized:false,
  }))

  useEffect(()=>{setImageSize({width:0,height:0});setIsAnnotating(false);setIsEditingVlm(false);setAnnotationBoxes([]);setInitialAnnotationBoxes([]);setVlmPrompt('');setVlmResponse('');setInitialVlmPrompt('');setInitialVlmResponse('');setSelectedBoxIndex(null);setDraftAnnotationBox(null)},[selectedSample?.id,activeVersion])
  useEffect(()=>{
    const onKeyDown=(event:KeyboardEvent)=>{
      if(!isAnnotating||selectedBoxIndex===null||!['Delete','Backspace'].includes(event.key))return
      if(event.target instanceof HTMLInputElement||event.target instanceof HTMLSelectElement||event.target instanceof HTMLTextAreaElement)return
      event.preventDefault()
      setAnnotationBoxes((boxes)=>boxes.filter((_,index)=>index!==selectedBoxIndex))
      setSelectedBoxIndex(null)
    }
    window.addEventListener('keydown',onKeyDown)
    return()=>window.removeEventListener('keydown',onKeyDown)
  },[isAnnotating,selectedBoxIndex])
  useEffect(()=>{
    let active=true
    setImportPreviewBusy(true)
    void inspectImportPairs(imageFiles,annotationFiles).then((preview)=>{if(active)setImportPreview(preview)}).finally(()=>{if(active)setImportPreviewBusy(false)})
    return()=>{active=false}
  },[imageFiles,annotationFiles])

  const openSampleBrowser=(datasetId=selected?.id)=>{
    if(!datasetId)return flash('请先选择数据集','error')
    setSelectedId(datasetId)
    setSelectedVersion(null)
    setSamplePage(1)
    setReviewFilter('all')
    setSelectedSampleId('')
    setShowBoxes(true)
    setShowDetail(true)
  }

  const flash = (message: string, tone: 'success' | 'error' = 'success') => {
    setNotice(message)
    setNoticeTone(tone)
    window.setTimeout(() => setNotice(''), 2400)
  }

  const leaveAnnotationEditor=()=>{
    setIsAnnotating(false)
    setIsEditingVlm(false)
    setAnnotationBoxes([])
    setInitialAnnotationBoxes([])
    setVlmPrompt('')
    setVlmResponse('')
    setInitialVlmPrompt('')
    setInitialVlmResponse('')
    setSelectedBoxIndex(null)
    setDraftAnnotationBox(null)
    annotationPointerStart.current=null
  }

  const confirmAnnotationLeave=async()=>{
    if(!isAnnotating&&!isEditingVlm)return true
    const unchanged=isAnnotating
      ?JSON.stringify(annotationBoxes)===JSON.stringify(initialAnnotationBoxes)
      :vlmPrompt===initialVlmPrompt&&vlmResponse===initialVlmResponse
    if(unchanged){leaveAnnotationEditor();return true}
    if(!await confirm({title:'放弃未保存的标注',message:`当前图片的${isEditingVlm?'图文答案':'画框'}修改还没有保存。继续切换会丢失本次修改。`,confirmLabel:'放弃修改',tone:'warning'}))return false
    leaveAnnotationEditor()
    return true
  }

  const selectSample=async(sampleId:string)=>{
    if(!await confirmAnnotationLeave())return
    setSelectedSampleId(sampleId)
  }

  const selectDatasetVersion=async(version:number)=>{
    if(!await confirmAnnotationLeave())return
    setSelectedVersion(version)
    setSamplePage(1)
    setSelectedSampleId('')
  }

  const closeSampleBrowser=async()=>{
    if(!await confirmAnnotationLeave())return
    setShowDetail(false)
    setReviewFilter('all')
    setSamplePage(1)
    setSelectedSampleId('')
  }

  const changeSamplePage=async(page:number)=>{
    if(!await confirmAnnotationLeave())return
    setSamplePage(page)
    setSelectedSampleId('')
  }

  const changeReviewFilter=async(filter:ReviewFilter)=>{
    if(filter===reviewFilter)return
    if(!await confirmAnnotationLeave())return
    setReviewFilter(filter)
    setSamplePage(1)
    setSelectedSampleId('')
  }

  const continueReview=async()=>{
    if(!reviewCounts.pending)return flash('当前版本没有待复核样本')
    if(!await confirmAnnotationLeave())return
    setReviewFilter('pending')
    setSamplePage(1)
    setSelectedSampleId('')
  }

  const startAnnotation=()=>{
    if(!selectedSample||selectedSample.media_type!=='image')return flash('当前样本不是图片','error')
    if(!isCurrentVersion)return flash('历史版本只读，请切换到最新版本后再标注','error')
    if(!selectedSample.content_uri)return flash('原图文件已被清理，不能继续标注；请重新导入原图','error')
    if(!imageSize.width||!imageSize.height)return flash('图片尚未加载完成，请稍后重试','error')
    const boxes:PixelAnnotationBox[]=selectedBoxes.map((box)=>({
      class_id:box.class_id,
      label:box.label,
      bbox:[
        box.normalized?box.bbox[0]*imageSize.width:box.bbox[0],
        box.normalized?box.bbox[1]*imageSize.height:box.bbox[1],
        box.normalized?box.bbox[2]*imageSize.width:box.bbox[2],
        box.normalized?box.bbox[3]*imageSize.height:box.bbox[3],
      ],
      normalized:false,
    }))
    setAnnotationBoxes(boxes)
    setInitialAnnotationBoxes(boxes)
    setActiveAnnotationLabel(boxes[0]?.label??Object.keys(selected?.labels??{})[0]??'object')
    setSelectedBoxIndex(null)
    setShowBoxes(true)
    setIsEditingVlm(false)
    setIsAnnotating(true)
  }

  const startVlmAnnotation=()=>{
    if(!selectedSample||selectedSample.media_type!=='image')return flash('当前样本不是图片','error')
    if(!isCurrentVersion)return flash('历史版本只读，请切换到最新版本后再编辑图文答案','error')
    if(!selectedSample.content_uri)return flash('原图文件已被清理，不能继续标注；请重新导入原图','error')
    if(!imageSize.width||!imageSize.height)return flash('图片尚未加载完成，请稍后重试','error')
    const prompt=selectedSample.annotation?.prompt||'请判断图中是否存在明火或烟雾。仅输出JSON，字段为fire、smoke、risk_level、description。'
    const response=selectedSample.annotation?.response||''
    setVlmPrompt(prompt)
    setVlmResponse(response)
    setInitialVlmPrompt(prompt)
    setInitialVlmResponse(response)
    setIsAnnotating(false)
    setIsEditingVlm(true)
  }

  const annotationPoint=(event:React.PointerEvent<SVGSVGElement>)=>{
    const svg=annotationSvgRef.current
    const matrix=svg?.getScreenCTM()
    if(!svg||!matrix)return null
    const point=svg.createSVGPoint()
    point.x=event.clientX
    point.y=event.clientY
    const transformed=point.matrixTransform(matrix.inverse())
    return{x:Math.max(0,Math.min(imageSize.width,transformed.x)),y:Math.max(0,Math.min(imageSize.height,transformed.y))}
  }

  const normalizeDraftBox=(start:{x:number;y:number},end:{x:number;y:number}):[number,number,number,number]=>[
    Math.min(start.x,end.x),Math.min(start.y,end.y),Math.abs(end.x-start.x),Math.abs(end.y-start.y),
  ]

  const beginBox=(event:React.PointerEvent<SVGSVGElement>)=>{
    if(!isAnnotating||annotationSaving)return
    const point=annotationPoint(event)
    if(!point)return
    event.currentTarget.setPointerCapture(event.pointerId)
    annotationPointerStart.current=point
    setDraftAnnotationBox([point.x,point.y,0,0])
    setSelectedBoxIndex(null)
  }

  const moveBox=(event:React.PointerEvent<SVGSVGElement>)=>{
    if(!annotationPointerStart.current)return
    const point=annotationPoint(event)
    if(point)setDraftAnnotationBox(normalizeDraftBox(annotationPointerStart.current,point))
  }

  const finishBox=(event:React.PointerEvent<SVGSVGElement>)=>{
    const start=annotationPointerStart.current
    const point=annotationPoint(event)
    annotationPointerStart.current=null
    setDraftAnnotationBox(null)
    if(event.currentTarget.hasPointerCapture(event.pointerId))event.currentTarget.releasePointerCapture(event.pointerId)
    if(!start||!point)return
    const bbox=normalizeDraftBox(start,point)
    if(bbox[2]<4||bbox[3]<4)return
    const label=activeAnnotationLabel.trim()
    if(!label)return flash('请先填写当前类别','error')
    const classId=Math.max(0,annotationLabelNames.indexOf(label)>=0?annotationLabelNames.indexOf(label):annotationLabelNames.length)
    const nextBoxIndex=annotationBoxes.length
    setAnnotationBoxes((boxes)=>[...boxes,{class_id:classId,label,bbox,normalized:false}])
    setSelectedBoxIndex(nextBoxIndex)
  }

  const changeAnnotationLabel=(label:string)=>{
    setActiveAnnotationLabel(label)
    if(selectedBoxIndex===null)return
    const trimmed=label.trim()
    setAnnotationBoxes((boxes)=>boxes.map((box,index)=>index===selectedBoxIndex?{
      ...box,
      label:trimmed||box.label,
      class_id:Math.max(0,annotationLabelNames.indexOf(trimmed)>=0?annotationLabelNames.indexOf(trimmed):annotationLabelNames.length),
    }:box))
  }

  const deleteSelectedBox=()=>{
    if(selectedBoxIndex===null)return
    setAnnotationBoxes((boxes)=>boxes.filter((_,index)=>index!==selectedBoxIndex))
    setSelectedBoxIndex(null)
  }

  const saveAnnotation=async()=>{
    if(!selected||!selectedSample||!imageSize.width||!imageSize.height)return
    if(!isCurrentVersion)return flash('历史版本只读，请切换到最新版本后再标注','error')
    if(annotationBoxes.some((box)=>!box.label.trim()))return flash('每个标注框都必须填写类别','error')
    setAnnotationSaving(true)
    try{
      const result=await apiRequest<{dataset:DatasetRecord;version:DatasetVersionRecord;sample_id:string}>(`/api/datasets/${selected.id}/samples/${selectedSample.id}/annotation`,{
        method:'PUT',
        body:JSON.stringify({boxes:annotationBoxes,image_width:imageSize.width,image_height:imageSize.height,source_version:activeVersion}),
      })
      leaveAnnotationEditor()
      setSelectedVersion(result.dataset.version)
      setSelectedSampleId(result.sample_id)
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      flash(`标注已保存为数据集 v${result.dataset.version}`)
    }catch(reason){flash(reason instanceof Error?reason.message:'保存标注失败','error')}
    finally{setAnnotationSaving(false)}
  }

  const saveVlmAnnotation=async()=>{
    if(!selected||!selectedSample||!imageSize.width||!imageSize.height)return
    if(!isCurrentVersion)return flash('历史版本只读，请切换到最新版本后再编辑图文答案','error')
    if(!vlmPrompt.trim())return flash('请输入图片问题或识别指令','error')
    if(!vlmResponse.trim())return flash('请输入标准答案 JSON','error')
    let parsedResponse:unknown
    try{parsedResponse=JSON.parse(vlmResponse)}catch{return flash('标准答案必须是有效 JSON','error')}
    if(!parsedResponse||typeof parsedResponse!=='object'||Array.isArray(parsedResponse))return flash('标准答案必须是 JSON 对象','error')
    setAnnotationSaving(true)
    try{
      const result=await apiRequest<{dataset:DatasetRecord;version:DatasetVersionRecord;sample_id:string}>(`/api/datasets/${selected.id}/samples/${selectedSample.id}/annotation`,{
        method:'PUT',
        body:JSON.stringify({prompt:vlmPrompt.trim(),response:parsedResponse,image_width:imageSize.width,image_height:imageSize.height,source_version:activeVersion}),
      })
      leaveAnnotationEditor()
      setSelectedVersion(result.dataset.version)
      setSelectedSampleId(result.sample_id)
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      flash(`图文标注已保存为数据集 v${result.dataset.version}`)
    }catch(reason){flash(reason instanceof Error?reason.message:'保存图文标注失败','error')}
    finally{setAnnotationSaving(false)}
  }

  const reviewSample=async(decision:'approved'|'rejected')=>{
    if(!selected||!selectedSample)return
    if(!isCurrentVersion)return flash('历史版本只读，请切换到最新版本后再复核','error')
    if(decision==='approved'&&!selectedHasAnnotation)return flash('当前图片还没有真值标注或图文答案，不能复核通过','error')
    setReviewBusy(true)
    try{
      const result=await apiRequest<{dataset:DatasetRecord;version:DatasetVersionRecord;decision_label:string}>(`/api/datasets/${selected.id}/reviews`,{
        method:'POST',
        body:JSON.stringify({
          sample_ids:[selectedSample.id],decision,source_version:activeVersion,
          note:decision==='approved'?'图片内容与真值标注已人工核对':'标注内容需要修正后重新复核',
        }),
      })
      const reviewedPending=(selectedSample.review?.status??'pending')==='pending'
      const remainingPending=Math.max(0,reviewCounts.pending-(reviewedPending?1:0))
      setSelectedVersion(result.version.version)
      setSamplePage(1)
      setReviewFilter(remainingPending?'pending':'all')
      setSelectedSampleId(remainingPending?'':selectedSample.id)
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      flash(remainingPending?`${result.decision_label}，已进入下一张待复核图片`:`${result.decision_label}，当前待复核队列已完成`)
    }catch(reason){flash(reason instanceof Error?reason.message:'样本复核失败','error')}
    finally{setReviewBusy(false)}
  }

  const reconcileDatasetCount=async()=>{
    if(!selected||preflightApi.loading||preflightApi.error)return
    const preflight=preflightApi.data
    if(preflight.declared_samples===preflight.analyzed_samples)return flash('登记数与可追踪明细已经一致')
    if(!preflight.analyzed_samples)return flash('没有可追踪明细，不能直接把登记数校准为0','error')
    if(!await confirm({title:'校准数据集登记数量',message:`将登记样本数从 ${preflight.declared_samples} 校准为 ${preflight.analyzed_samples}。此操作不删除文件，会生成新的不可变数据集版本并写入审计记录。`,confirmLabel:'确认校准',tone:'warning'}))return
    setReconcileBusy(true)
    try{
      const result=await apiRequest<{dataset:DatasetRecord;version:DatasetVersionRecord;preflight:DatasetPreflightReport}>(`/api/datasets/${selected.id}/reconcile-count`,{
        method:'POST',
        body:JSON.stringify({
          source_version:selected.version,
          expected_declared_samples:preflight.declared_samples,
          expected_analyzed_samples:preflight.analyzed_samples,
          note:'按平台可追踪样本明细校准登记数量',
        }),
      })
      setSelectedVersion(result.dataset.version)
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      flash(`登记数已校准为 ${result.dataset.sample_count}，生成数据集 v${result.dataset.version}`)
    }catch(reason){flash(reason instanceof Error?reason.message:'校准登记数失败','error')}
    finally{setReconcileBusy(false)}
  }

  const createDataset = async () => {
    if (!draft.name.trim()) return flash('请输入数据集名称', 'error')
    try {
      const created = await apiRequest<DatasetRecord>('/api/datasets', { method: 'POST', body: JSON.stringify(draft) })
      await reload()
      setSelectedId(created.id)
      setShowCreate(false)
      setDraft({ name: '', task_type: '目标检测', description: '' })
      flash(`数据集 ${created.name} 已创建`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '创建失败', 'error')
    }
  }

  const inspect = async () => {
    if (!selected) return
    try {
      const result = await apiRequest<{ dataset: DatasetRecord; report: Record<string, unknown> }>(`/api/datasets/${selected.id}/inspect`, { method: 'POST' })
      setQualityReport(result.report)
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      flash(`体检完成，质量得分 ${result.dataset.quality_score}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '体检失败', 'error')
    }
  }

  const openEdit=(item:DatasetRecord)=>{
    setSelectedId(item.id)
    setEditDraft({name:item.name,description:item.description,status:item.status,labels:JSON.stringify(item.labels,null,2)})
    setShowEdit(true)
  }

  const saveDataset=async()=>{
    if(!selected)return
    try{
      const labels=JSON.parse(editDraft.labels||'{}')
      await apiRequest(`/api/datasets/${selected.id}`,{method:'PATCH',body:JSON.stringify({...editDraft,labels})})
      await Promise.all([reload(),preflightApi.reload()]);setShowEdit(false);flash('数据集信息已保存')
    }catch(reason){flash(reason instanceof SyntaxError?'标签必须是有效JSON':reason instanceof Error?reason.message:'保存数据集失败','error')}
  }

  const deleteDataset=async(item:DatasetRecord)=>{
    if(!await confirm({title:'删除数据集',message:`将删除“${item.name}”及其全部样本文件；被训练、评测或标注任务引用时服务端会阻止删除。`,confirmLabel:'确认删除',tone:'danger'}))return
    try{await apiRequest(`/api/datasets/${item.id}`,{method:'DELETE'});if(selectedId===item.id)setSelectedId('');await reload();flash('数据集已删除')}
    catch(reason){flash(reason instanceof Error?reason.message:'删除数据集失败','error')}
  }

  const newVersion = async () => {
    if (!selected) return
    try {
      const result = await apiRequest<DatasetRecord>(`/api/datasets/${selected.id}/versions`, { method: 'POST', body: JSON.stringify({ added_samples: 0, source: '平台手工创建版本' }) })
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      flash(`已创建数据集 v${result.version}`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '创建版本失败', 'error')
    }
  }

  const openImport=()=>{
    if(!selected)return flash('请先选择数据集','error')
    setImportMode('图片与标注')
    setImageFiles([])
    setAnnotationFiles([])
    setImportSplit('train')
    setImportClassNames(Object.keys(selected.labels).join(', '))
    setAllowUnlabeled(false)
    setArchiveFile(null)
    setShowImport(true)
    setArchivePreview(null)
    setArchiveClassNames('')
  }

  const closeImport=()=>{
    if(importBusy)return
    setShowImport(false)
    setImageFiles([])
    setAnnotationFiles([])
    setArchiveFile(null)
    setArchivePreview(null)
    setArchiveClassNames('')
  }
  const importImageAnnotations=async()=>{
    if(!selected||!imageFiles.length)return flash('请先选择要导入的图片','error')
    if(importPreview.errors.length)return flash('请先处理无法解析的标注文件','error')
    if(importPreview.unmatchedImages.length&&!allowUnlabeled)return flash(`还有 ${importPreview.unmatchedImages.length} 张图片没有匹配标注`,'error')
    if(needsYoloClassNames)return flash('请按类别ID顺序填写 YOLO 类别名称','error')
    setImportBusy(true)
    try{
      const form=new FormData()
      imageFiles.forEach((file)=>form.append('images',file))
      annotationFiles.forEach((file)=>form.append('annotations',file))
      form.append('split',importSplit)
      form.append('class_names',importClassNames)
      form.append('allow_unlabeled',String(allowUnlabeled))
      const result=await apiRequest<{dataset:DatasetRecord;imported:{images:number;matched:number;unmatched_images:string[]}}>(`/api/datasets/${selected.id}/import-files`,{method:'POST',body:form})
      await Promise.all([reload(),versionsApi.reload(),preflightApi.reload()])
      setSelectedVersion(result.dataset.version)
      setSamplePage(1)
      setSelectedSampleId('')
      setShowImport(false)
      setShowDetail(true)
      setImageFiles([])
      setAnnotationFiles([])
      flash(`已导入 ${result.imported.images} 张图片，成功配对 ${result.imported.matched} 份标注`)
    }catch(reason){flash(reason instanceof Error?reason.message:'图片与标注导入失败','error')}
    finally{setImportBusy(false)}
  }

  const previewArchive=async(file:File)=>{
    if(!selected)return
    setArchiveFile(file)
    setArchivePreview(null)
    setArchiveClassNames('')
    setImportBusy(true)
    try {
      const form = new FormData()
      form.append('file',file)
      const result=await apiRequest<ArchiveImportPreview>(`/api/datasets/${selected.id}/import-archive/preview`,{method:'POST',body:form})
      setArchivePreview(result)
      setArchiveClassNames(result.class_names.join(', '))
      if(result.issues.length)flash(`预检发现 ${result.issues.length} 个需处理问题`,'error')
      else flash(`预检完成：${result.summary.images}张图片、${result.summary.videos}段视频`)
    }catch(reason){
      setArchivePreview(null)
      flash(reason instanceof Error?reason.message:'ZIP预检失败','error')
    }finally{setImportBusy(false)}
  }

  const importArchive = async () => {
    if (!selected || !archiveFile || !archivePreview) return flash('请先选择ZIP并完成预检', 'error')
    if(!archiveCanConfirm)return flash('请先处理类别映射冲突并补齐类别名称','error')
    setImportBusy(true)
    try {
      const result = await apiRequest<{dataset:DatasetRecord;imported:{images:number;videos:number;labels:number}}>(`/api/datasets/${selected.id}/import-archive/confirm`, {
        method:'POST',
        body:JSON.stringify({preview_token:archivePreview.preview_token,class_names:archiveResolvedClassNames,confirmed:true}),
      })
      await Promise.all([reload(),versionsApi.reload(),samplesApi.reload(),preflightApi.reload()])
      setShowImport(false)
      setArchiveFile(null)
      setArchivePreview(null)
      setArchiveClassNames('')
      flash(`导入完成：${result.imported.images}张图片、${result.imported.videos}段视频、${result.imported.labels}个标签文件`)
    } catch (reason) {
      flash(reason instanceof Error ? reason.message : '导入失败', 'error')
    }finally{setImportBusy(false)}
  }

  const openAnnotationCreate=()=>{
    if(!selected)return flash('请先选择数据集','error')
    const service=annotationServicesApi.data.items.find((item)=>['已连接','配置有效'].includes(item.status))??annotationServicesApi.data.items[0]
    setAnnotationDraft({
      name:`${selected.name} 标注任务`,
      integration_id:service?.id??'',
      labels:Object.keys(selected.labels).join(','),
      instructions:'',
      sample_limit:Math.min(100,Math.max(1,samplesApi.data.total||selected.sample_count||1)),
    })
    setShowAnnotationCreate(true)
  }

  const createAnnotationTask=async()=>{
    if(!selected)return
    if(!annotationDraft.name.trim())return flash('请输入标注任务名称','error')
    if(!annotationDraft.integration_id)return flash('请选择 Label Studio 或 CVAT 接入','error')
    setAnnotationBusy('create')
    try{
      const created=await apiRequest<AnnotationTaskRecord>('/api/annotation-tasks',{method:'POST',body:JSON.stringify({
        dataset_id:selected.id,
        integration_id:annotationDraft.integration_id,
        name:annotationDraft.name.trim(),
        instructions:annotationDraft.instructions,
        labels:annotationDraft.labels.split(/[,，\n]/).map((value)=>value.trim()).filter(Boolean),
        sample_limit:annotationDraft.sample_limit,
      })})
      await annotationTasksApi.reload()
      setShowAnnotationCreate(false)
      flash(`已在 ${created.provider} 创建外部任务 ${created.external_id}`)
    }catch(reason){flash(reason instanceof Error?reason.message:'创建标注任务失败','error')}
    finally{setAnnotationBusy('')}
  }

  const syncAnnotationTask=async(task:AnnotationTaskRecord)=>{
    setAnnotationBusy(task.id)
    try{
      const result=await apiRequest<AnnotationTaskRecord>(`/api/annotation-tasks/${task.id}/sync`,{method:'POST',body:JSON.stringify({import_annotations:true})})
      await Promise.all([annotationTasksApi.reload(),reload(),versionsApi.reload(),samplesApi.reload(),preflightApi.reload()])
      flash(result.imported_annotations?`已回流 ${result.imported_annotations} 条标注并生成数据集 v${result.dataset_version}`:`同步完成：${result.progress.toFixed(1)}%`)
    }catch(reason){flash(reason instanceof Error?reason.message:'同步标注任务失败','error')}
    finally{setAnnotationBusy('')}
  }

  const openAnnotationEdit=(task:AnnotationTaskRecord)=>{
    setAnnotationDetail(null)
    setAnnotationEditTask(task)
    setAnnotationEditDraft({name:task.name,instructions:String(task.config.instructions??'')})
  }

  const saveAnnotationTask=async()=>{
    if(!annotationEditTask)return
    if(!annotationEditDraft.name.trim())return flash('请输入标注任务名称','error')
    setAnnotationBusy(`${annotationEditTask.id}:edit`)
    try{
      const updated=await apiRequest<AnnotationTaskRecord>(`/api/annotation-tasks/${annotationEditTask.id}`,{
        method:'PATCH',body:JSON.stringify({name:annotationEditDraft.name.trim(),instructions:annotationEditDraft.instructions}),
      })
      await annotationTasksApi.reload()
      setAnnotationDetail(updated)
      setAnnotationEditTask(null)
      flash(`任务信息已同步到 ${updated.provider}`)
    }catch(reason){flash(reason instanceof Error?reason.message:'更新标注任务失败','error')}
    finally{setAnnotationBusy('')}
  }

  const executeAnnotationConfirm=async()=>{
    if(!annotationConfirm)return
    const {task,action}=annotationConfirm
    setAnnotationBusy(`${task.id}:${action}`)
    try{
      if(action==='cancel'){
        const cancelled=await apiRequest<AnnotationTaskRecord>(`/api/annotation-tasks/${task.id}/cancel`,{method:'POST'})
        await annotationTasksApi.reload()
        setAnnotationDetail(cancelled)
        flash(`已取消 ${cancelled.provider} 远端任务，平台保留审计记录`)
      }else{
        await apiRequest<void>(`/api/annotation-tasks/${task.id}`,{method:'DELETE'})
        await annotationTasksApi.reload()
        if(annotationDetail?.id===task.id)setAnnotationDetail(null)
        flash('已删除平台标注任务记录，审计日志继续保留')
      }
      setAnnotationConfirm(null)
    }catch(reason){flash(reason instanceof Error?reason.message:`${action==='cancel'?'取消':'删除'}标注任务失败`,'error')}
    finally{setAnnotationBusy('')}
  }

  return <div className="page data-page">
    <Notice message={notice} tone={noticeTone} />
    <PageHeader title="数据中心" description="管理数据集、样本、标注、质检和训练血缘" actions={<><Button icon={<ClipboardCheck size={16}/>} onClick={openAnnotationCreate}>发起标注</Button><Button icon={<Image size={16}/>} onClick={()=>openSampleBrowser()}>浏览图片与标注</Button><Button icon={<UploadCloud size={16}/>} onClick={openImport}>导入图片/标注</Button><Button onClick={() => void newVersion()}>创建新版本</Button><PrimaryCreate onClick={() => setShowCreate(true)}>创建数据集</PrimaryCreate></>} />
    {error ? <InlineState error={error} problem={problem} onRetry={() => void reload()} /> : null}
    <section className="metrics-grid four"><Metric label="数据集" value={String(data.total)} delta={`可训练 ${data.items.filter((item) => item.status === '可训练').length}`} detail="持久化资产"/><Metric label="样本总量" value={totalSamples.toLocaleString()} delta="图片与视频" detail="带版本血缘" tone="purple"/><Metric label="待治理" value={String(data.items.filter((item) => !['可训练','空数据集'].includes(item.status)).length)} delta="标注/质检任务" detail="自动体检" tone="amber"/><Metric label="平均质量" value={`${averageQuality.toFixed(1)}%`} delta="实时计算" detail="4类质量规则" tone="green"/></section>
    <div className="data-layout">
      <section className="panel dataset-table">
        <Toolbar onRefresh={reload}><div className="inner-search wide"><Search size={15}/><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索数据集名称、编号或标签" /></div></Toolbar>
        {loading ? <InlineState loading /> : <table><thead><tr><th>数据集</th><th>样本数</th><th>任务类型</th><th>质量得分</th><th>最新状态</th><th>更新时间</th><th>操作</th></tr></thead><tbody>{visibleRows.map((row) => <tr key={row.id} onClick={() => setSelectedId(row.id)} className={`clickable-row ${row.id === selected?.id ? 'selected-row' : ''}`}><td><div className="name-cell"><span className="dataset-icon"><Database size={16}/></span><p><strong>{row.name}</strong><small>{row.id} · v{row.version}</small></p></div></td><td><strong>{row.sample_count.toLocaleString()}</strong></td><td>{row.task_type}</td><td><div className="quality-cell"><Progress value={row.quality_score} tone={row.quality_score < 92 ? 'amber' : 'green'}/><span>{row.quality_score.toFixed(1)}%</span></div></td><td><Status tone={row.status === '可训练' ? 'green' : row.status === '空数据集' ? 'gray' : 'amber'}>{row.status}</Status></td><td>{new Date(row.updated_at).toLocaleDateString('zh-CN')}</td><td onClick={(event)=>event.stopPropagation()}><div className="row-actions"><Button icon={<Image size={14}/>} disabled={!row.sample_count} onClick={()=>openSampleBrowser(row.id)}>查看</Button><Button variant="ghost" icon={<Pencil size={14}/>} title="编辑数据集" onClick={()=>openEdit(row)}/><Button variant="ghost" icon={<Trash2 size={14}/>} title="删除数据集" onClick={()=>void deleteDataset(row)}/></div></td></tr>)}</tbody></table>}
      </section>
      <aside className="panel data-insights"><div className="panel-header"><div><h2>数据分布</h2><p>{selected ? `${selected.name} · v${selected.version} · ${detailedSamples?`${detailedSamples}条明细`:'无样本清单'}` : '请选择数据集'}</p></div><Button variant="ghost" onClick={() => void inspect()}>执行体检</Button></div><div className="distribution"><div><span>训练集</span><Progress value={percent(splitCounts.train??0)}/><b>{splitCounts.train??0}</b></div><div><span>验证集</span><Progress value={percent(splitCounts.val??0)} tone="purple"/><b>{splitCounts.val??0}</b></div><div><span>测试集</span><Progress value={percent(splitCounts.test??0)} tone="amber"/><b>{splitCounts.test??0}</b></div></div><div className="label-cloud"><h3>标签分布</h3><div>{selected && Object.keys(selected.labels).length ? Object.entries(selected.labels).slice(0,4).map(([label, count]) => <span key={label}>{label} <b>{count.toLocaleString()}</b></span>) : <span>尚无标签 <b>0</b></span>}</div></div><div className="quality-rules"><h3>最近体检</h3><p><FileCheck2 size={16}/><span>重复样本</span><b>{String(activeReport.duplicate_count??'未检查')}</b></p><p><Image size={16}/><span>低质量图像</span><b>{String(activeReport.low_quality_count??'未检查')}</b></p><p><Tags size={16}/><span>缺失标签</span><b>{String(activeReport.missing_label_count??'未检查')}</b></p><p><Video size={16}/><span>跨Split泄漏</span><b>{String(activeReport.leakage_count??'未检查')}</b></p></div></aside>
    </div>
    <section className="panel annotation-panel">
      <div className="annotation-head"><div><span><ClipboardCheck size={17}/></span><div><h2>外部标注任务</h2><p>{selected?`${selected.name} · Label Studio / CVAT 状态与标注回流`:'请选择数据集'}</p></div></div><div><Status tone={annotationServicesApi.data.total?'green':'amber'}>{annotationServicesApi.data.total?`${annotationServicesApi.data.total} 个标注接入`:'未配置标注接入'}</Status><Button icon={<RefreshCw size={14}/>} onClick={()=>void annotationTasksApi.reload()}>刷新</Button><Button variant="primary" onClick={openAnnotationCreate}>新建任务</Button></div></div>
      {annotationTasksApi.loading?<InlineState loading/>:annotationTasksApi.data.items.length?<div className="annotation-table-scroll"><table><thead><tr><th>任务</th><th>服务</th><th>样本</th><th>进度</th><th>状态</th><th>最近同步</th><th>操作</th></tr></thead><tbody>{annotationTasksApi.data.items.map((task)=><tr key={task.id}>
        <td><strong>{task.name}</strong><small className="block">{task.id} · 外部 {task.external_id||'未创建'}</small></td>
        <td>{task.integration_name}<small className="block">{task.provider}</small></td>
        <td>{task.annotated_count} / {task.item_count}</td>
        <td><div className="table-progress"><Progress value={task.progress} tone={task.status==='同步失败'?'red':'green'}/><span>{task.progress.toFixed(1)}%</span></div></td>
        <td><Status tone={annotationTaskTone(task)}>{task.status}</Status>{task.error?<small className="annotation-error" title={task.error}>{task.error}</small>:null}</td>
        <td>{formatAnnotationTime(task.last_synced_at)}</td>
        <td><div className="annotation-actions">
          <Button icon={<Eye size={14}/>} onClick={()=>setAnnotationDetail(task)}>详情</Button>
          <Button icon={<Pencil size={14}/>} disabled={!annotationTaskCanEdit(task)||Boolean(annotationBusy)} title={annotationTaskCanEdit(task)?'编辑任务':'已取消任务不可编辑'} onClick={()=>openAnnotationEdit(task)}>编辑</Button>
          {task.remote_url?<a className="button secondary" href={task.remote_url} target="_blank" rel="noreferrer"><ExternalLink size={14}/>外部平台</a>:null}
          <Button disabled={!annotationTaskCanSync(task)||Boolean(annotationBusy)} title={task.status==='已取消'?'已取消任务不可同步':task.status==='已回流'?'标注已回流到数据集':''} onClick={()=>void syncAnnotationTask(task)}>{annotationBusy===task.id?'同步中…':task.status==='已回流'?'已回流':'同步并回流'}</Button>
          <details className="more-menu annotation-more-menu"><summary aria-label={`${task.name} 更多操作`} title="更多操作"><MoreHorizontal size={15}/></summary><div>
            <button disabled={!annotationTaskCanCancel(task)||Boolean(annotationBusy)} title={task.status==='已回流'?'已回流任务必须保留数据集血缘':task.status==='已取消'?'任务已经取消':''} onClick={(event)=>{event.currentTarget.closest('details')?.removeAttribute('open');setAnnotationConfirm({task,action:'cancel'})}}><CircleX size={14}/>取消远端任务</button>
            <button className="danger" disabled={!annotationTaskCanDelete(task)||Boolean(annotationBusy)} title={!annotationTaskCanDelete(task)?'只有已取消或未创建远端任务的失败记录可删除':''} onClick={(event)=>{event.currentTarget.closest('details')?.removeAttribute('open');setAnnotationConfirm({task,action:'delete'})}}><Trash2 size={14}/>删除平台记录</button>
          </div></details>
        </div></td>
      </tr>)}</tbody></table></div>:<div className="annotation-empty"><ClipboardCheck size={23}/><strong>当前数据集还没有外部标注任务</strong><span>配置 Label Studio 或 CVAT 接入后，可下发真实样本并同步标注结果</span><Button variant="primary" onClick={openAnnotationCreate}>发起标注</Button></div>}
    </section>
    {showAnnotationCreate?<Modal title="发起外部标注" description={`${selected?.name??'当前数据集'} · 将真实样本下发到 Label Studio 或 CVAT`} onClose={()=>!annotationBusy&&setShowAnnotationCreate(false)} footer={<><Button disabled={!!annotationBusy} onClick={()=>setShowAnnotationCreate(false)}>取消</Button><Button variant="primary" disabled={!!annotationBusy||!annotationServicesApi.data.total} onClick={()=>void createAnnotationTask()}>{annotationBusy==='create'?'正在创建外部任务…':'创建并下发样本'}</Button></>}><div className="modal-form two"><label className="span-two">任务名称<input value={annotationDraft.name} onChange={(event)=>setAnnotationDraft({...annotationDraft,name:event.target.value})}/></label><label>标注服务<select value={annotationDraft.integration_id} onChange={(event)=>setAnnotationDraft({...annotationDraft,integration_id:event.target.value})}><option value="">请选择接入</option>{annotationServicesApi.data.items.map((service)=><option value={service.id} key={service.id}>{service.name} · {service.provider} · {service.status}</option>)}</select></label><label>下发样本上限<input type="number" min="1" max="200" value={annotationDraft.sample_limit} onChange={(event)=>setAnnotationDraft({...annotationDraft,sample_limit:Number(event.target.value)})}/></label><label className="span-two">标签名称<input value={annotationDraft.labels} onChange={(event)=>setAnnotationDraft({...annotationDraft,labels:event.target.value})} placeholder="smoke, fire, person"/></label><label className="span-two">标注说明<textarea value={annotationDraft.instructions} onChange={(event)=>setAnnotationDraft({...annotationDraft,instructions:event.target.value})} placeholder="描述框选规范、难例边界和质检要求"/></label>{!annotationServicesApi.data.total?<div className="span-two annotation-service-warning">当前平台未配置标注服务。请先到“系统管理 → 接入配置”创建 Label Studio 或 CVAT，并完成连接测试。</div>:null}</div></Modal>:null}
    {annotationDetail?<Modal title={annotationDetail.name} description={`${annotationDetail.id} · ${annotationDetail.provider} 外部任务 ${annotationDetail.external_id||'未创建'}`} onClose={()=>setAnnotationDetail(null)} footer={<><Button onClick={()=>setAnnotationDetail(null)}>关闭</Button>{annotationTaskCanEdit(annotationDetail)?<Button icon={<Pencil size={14}/>} onClick={()=>openAnnotationEdit(annotationDetail)}>编辑任务</Button>:null}{annotationDetail.remote_url?<a className="button primary" href={annotationDetail.remote_url} target="_blank" rel="noreferrer"><ExternalLink size={14}/>打开外部平台</a>:null}</>}><div className="annotation-task-detail">
      <section className="annotation-task-summary"><div><Status tone={annotationTaskTone(annotationDetail)}>{annotationDetail.status}</Status><strong>{annotationDetail.annotated_count} / {annotationDetail.item_count} 个样本已标注</strong></div><Progress value={annotationDetail.progress} tone={annotationDetail.status.includes('失败')?'red':'green'}/><span>{annotationDetail.progress.toFixed(1)}%</span></section>
      <dl className="annotation-task-facts"><div><dt>标注服务</dt><dd>{annotationDetail.integration_name||'—'} · {annotationDetail.provider}</dd></div><div><dt>数据集版本</dt><dd>v{annotationDetail.config.dataset_version??annotationDetail.dataset_version??'—'}</dd></div><div><dt>创建人</dt><dd>{annotationDetail.created_by||'—'}</dd></div><div><dt>最近同步</dt><dd>{formatAnnotationTime(annotationDetail.last_synced_at)}</dd></div><div><dt>创建时间</dt><dd>{formatAnnotationTime(annotationDetail.created_at)}</dd></div><div><dt>更新时间</dt><dd>{formatAnnotationTime(annotationDetail.updated_at)}</dd></div></dl>
      <section><h3>标签范围</h3><div className="annotation-task-tags">{annotationDetail.config.labels?.length?annotationDetail.config.labels.map((label)=><span key={label}>{label}</span>):<span>未限定标签</span>}</div></section>
      <section><h3>标注说明</h3><p>{annotationDetail.config.instructions||'未填写标注说明'}</p></section>
      {annotationDetail.error?<div className="annotation-task-warning error"><AlertTriangle size={16}/><span><strong>最近一次操作失败</strong><small>{annotationDetail.error}</small></span></div>:null}
      {annotationDetail.status==='已回流'?<div className="annotation-task-warning success"><CheckCircle2 size={16}/><span><strong>数据集血缘已锁定</strong><small>标注已经回流到数据集 v{annotationDetail.dataset_version??annotationDetail.config.dataset_version??'—'}，该任务不可取消或删除。</small></span></div>:null}
      {annotationDetail.status==='已取消'?<div className="annotation-task-warning"><CircleX size={16}/><span><strong>远端任务已取消</strong><small>平台仅保留审计记录，可在更多操作中删除该记录。</small></span></div>:null}
    </div></Modal>:null}
    {annotationEditTask?<Modal title={`编辑标注任务 · ${annotationEditTask.name}`} description="任务名称和说明会同步更新到外部标注平台" onClose={()=>!annotationBusy&&setAnnotationEditTask(null)} footer={<><Button disabled={!!annotationBusy} onClick={()=>setAnnotationEditTask(null)}>取消</Button><Button variant="primary" disabled={!!annotationBusy||!annotationEditDraft.name.trim()} onClick={()=>void saveAnnotationTask()}>{annotationBusy===`${annotationEditTask.id}:edit`?'保存中…':'保存并同步'}</Button></>}><div className="modal-form annotation-task-edit"><label>任务名称<input value={annotationEditDraft.name} onChange={(event)=>setAnnotationEditDraft({...annotationEditDraft,name:event.target.value})}/></label><label>标注说明<textarea value={annotationEditDraft.instructions} onChange={(event)=>setAnnotationEditDraft({...annotationEditDraft,instructions:event.target.value})} placeholder="描述框选边界、难例标准和质检规则"/></label><div className="annotation-task-warning"><AlertTriangle size={16}/><span><strong>仅修改任务元数据</strong><small>样本、标注结果和数据集版本不会被更改。</small></span></div></div></Modal>:null}
    {annotationConfirm?<Modal title={annotationConfirm.action==='cancel'?'取消远端标注任务':'删除平台标注记录'} description={`${annotationConfirm.task.name} · ${annotationConfirm.task.id}`} onClose={()=>!annotationBusy&&setAnnotationConfirm(null)} footer={<><Button disabled={!!annotationBusy} onClick={()=>setAnnotationConfirm(null)}>返回</Button><Button variant="danger" disabled={!!annotationBusy} onClick={()=>void executeAnnotationConfirm()}>{annotationBusy===`${annotationConfirm.task.id}:${annotationConfirm.action}`?'处理中…':annotationConfirm.action==='cancel'?'确认取消':'确认删除'}</Button></>}><div className={`annotation-task-confirm ${annotationConfirm.action==='delete'?'danger':''}`}>{annotationConfirm.action==='cancel'?<CircleX size={22}/>:<Trash2 size={22}/>}<span><strong>{annotationConfirm.action==='cancel'?'这会同步删除外部平台中的任务':'平台任务记录将被永久删除'}</strong><small>{annotationConfirm.action==='cancel'?'取消后保留平台审计记录和原外部地址；确认没有标注员仍在作业。':'外部任务已经取消或从未创建。审计日志仍会保留，但这条任务记录无法恢复。'}</small></span></div></Modal>:null}
    {showCreate ? <Modal title="创建数据集" description="空数据集创建后可通过截帧回流或导入补充样本" onClose={() => setShowCreate(false)} footer={<><Button onClick={() => setShowCreate(false)}>取消</Button><Button variant="primary" onClick={() => void createDataset()}>创建</Button></>}><div className="modal-form"><label>数据集名称<input value={draft.name} onChange={(event) => setDraft({...draft, name:event.target.value})} placeholder="例如：园区烟火难例集" /></label><label>任务类型<select value={draft.task_type} onChange={(event) => setDraft({...draft, task_type:event.target.value})}><option>目标检测</option><option>图像分类</option><option>视频事件</option><option>多模态</option></select></label><label>说明<textarea value={draft.description} onChange={(event) => setDraft({...draft, description:event.target.value})} placeholder="描述来源、用途和适用范围" /></label></div></Modal> : null}
    {showEdit&&selected?<Modal title={`编辑数据集 · ${selected.name}`} description={`${selected.id} · 样本与版本不会因修改基础信息而变化`} onClose={()=>setShowEdit(false)} footer={<><Button onClick={()=>setShowEdit(false)}>取消</Button><Button variant="primary" onClick={()=>void saveDataset()}>保存修改</Button></>}><div className="modal-form"><label>数据集名称<input value={editDraft.name} onChange={event=>setEditDraft({...editDraft,name:event.target.value})}/></label><label>状态<select value={editDraft.status} onChange={event=>setEditDraft({...editDraft,status:event.target.value})}><option>空数据集</option><option>待质检</option><option>待标注</option><option>可训练</option><option>已冻结</option></select></label><label>说明<textarea value={editDraft.description} onChange={event=>setEditDraft({...editDraft,description:event.target.value})}/></label><label>标签 JSON<textarea className="code-textarea" value={editDraft.labels} onChange={event=>setEditDraft({...editDraft,labels:event.target.value})}/></label></div></Modal>:null}
    {showImport ? <Modal title="导入图片与标注" description={`目标数据集：${selected?.name ?? '未选择'} · 导入成功后自动生成新版本`} onClose={closeImport} footer={<><Button disabled={importBusy} onClick={closeImport}>取消</Button>{importMode==='图片与标注'?<Button variant="primary" disabled={importBusy||!imageFiles.length||!!importPreview.errors.length||needsYoloClassNames||(!allowUnlabeled&&!!importPreview.unmatchedImages.length)} onClick={()=>void importImageAnnotations()}>{importBusy?'正在校验并导入…':`导入 ${imageFiles.length||0} 张图片`}</Button>:<Button variant="primary" disabled={importBusy||!archiveCanConfirm} onClick={()=>void importArchive()}>{importBusy?'正在处理…':archivePreview?'确认映射并导入':'请先选择ZIP'}</Button>}</>}><div className="dataset-import-workspace">
      <Segmented items={['图片与标注','ZIP压缩包']} active={importMode} onChange={(value)=>setImportMode(value as DatasetImportMode)}/>
      {importMode==='图片与标注'?<>
        <div className="dataset-import-files">
          <label className={imageFiles.length?'has-files':''}><Images size={22}/><span><strong>图片文件</strong><small>JPG、PNG、BMP、WEBP，可多选</small></span><b>{imageFiles.length?`${imageFiles.length} 张`:'选择图片'}</b><input type="file" accept=".jpg,.jpeg,.png,.bmp,.webp,image/*" multiple onChange={(event)=>setImageFiles(Array.from(event.target.files??[]))}/></label>
          <label className={annotationFiles.length?'has-files':''}><FileJson size={22}/><span><strong>标注文件</strong><small>YOLO TXT、COCO/LabelMe JSON、VOC XML、图文 JSONL</small></span><b>{annotationFiles.length?`${annotationFiles.length} 个`:'选择标注'}</b><input type="file" accept=".txt,.json,.jsonl,.xml,text/plain,application/json,application/xml" multiple onChange={(event)=>setAnnotationFiles(Array.from(event.target.files??[]))}/></label>
        </div>
        <section className="dataset-pair-result">
          <div><span>图片</span><strong>{imageFiles.length}</strong></div><div className="success"><span>已配对</span><strong>{importPreviewBusy?'…':importPreview.matched}</strong></div><div className={importPreview.unmatchedImages.length?'warning':''}><span>未配对</span><strong>{importPreviewBusy?'…':importPreview.unmatchedImages.length}</strong></div><div><span>识别格式</span><strong>{importPreview.formats.join(' / ')||'—'}</strong></div>
        </section>
        {importPreview.errors.length?<div className="dataset-import-message error"><AlertTriangle size={17}/><span><strong>标注文件无法解析</strong><small>{importPreview.errors.join('；')}</small></span></div>:importPreview.unmatchedImages.length?<div className="dataset-import-message warning"><AlertTriangle size={17}/><span><strong>{importPreview.unmatchedImages.length} 张图片尚未匹配标注</strong><small>{importPreview.unmatchedImages.slice(0,6).join('、')}{importPreview.unmatchedImages.length>6?'…':''}</small></span></div>:imageFiles.length?<div className="dataset-import-message success"><CheckCircle2 size={17}/><span><strong>图片与标注已全部配对</strong><small>{importPreview.matched} 张图片可直接进入数据集版本</small></span></div>:null}
        {importPreview.orphanAnnotations.length?<div className="dataset-import-orphans">未找到对应图片的标注：{importPreview.orphanAnnotations.slice(0,6).join('、')}{importPreview.orphanAnnotations.length>6?'…':''}</div>:null}
        <div className="modal-form two dataset-import-options"><label>数据切分<select value={importSplit} onChange={(event)=>setImportSplit(event.target.value)}><option value="train">训练集 train</option><option value="val">验证集 val</option><option value="test">测试集 test</option><option value="unassigned">暂不分配</option></select></label><label>YOLO 类别名称<input value={importClassNames} onChange={(event)=>setImportClassNames(event.target.value)} placeholder="按ID填写：fire, smoke"/><small>当前数据集已有类别会自动带入，顺序不能更改。</small></label></div>
        {needsYoloClassNames?<div className="dataset-import-message warning"><AlertTriangle size={17}/><span><strong>请填写 YOLO 类别名称</strong><small>类别顺序对应标注文件中的 ID：0=第一个，1=第二个。</small></span></div>:null}
        <label className="dataset-import-toggle"><input type="checkbox" checked={allowUnlabeled} onChange={(event)=>setAllowUnlabeled(event.target.checked)}/><span><strong>允许导入未标注图片</strong><small>未配对图片将保留为待标注样本。</small></span></label>
      </>:<div className="dataset-archive-import"><label><UploadCloud size={24}/><span><strong>ZIP 数据集压缩包</strong><small>支持 YOLO 目录及图片、视频、TXT、JSON、XML 文件</small></span><b>{archiveFile?.name??'选择ZIP并预检'}</b><input type="file" accept=".zip,application/zip" onChange={(event)=>{const file=event.target.files?.[0]??null;setArchiveFile(file);setArchivePreview(null);if(file)void previewArchive(file)}}/></label><p>最大 5GB；先检查类别映射、标注配对和抽样框图，确认后才生成数据集版本。</p>{importBusy&&!archivePreview?<InlineState loading/>:archivePreview?<><section className="dataset-pair-result"><div><span>图片</span><strong>{archivePreview.summary.images}</strong></div><div><span>视频</span><strong>{archivePreview.summary.videos}</strong></div><div className={archivePreview.summary.unmatched_images?'warning':'success'}><span>未配对图片</span><strong>{archivePreview.summary.unmatched_images}</strong></div><div><span>标签文件</span><strong>{archivePreview.summary.labels}</strong></div></section>{archivePreview.requires_class_confirmation?<label className="dataset-archive-class-map"><span><strong>确认类别 ID → 名称</strong><small>{archivePreview.class_map_source?`来源：${archivePreview.class_map_source}`:'压缩包没有类别字典，请人工确认'}；按ID从0开始填写</small></span><input value={archiveClassNames} onChange={(event)=>setArchiveClassNames(event.target.value)} placeholder="fire, smoke, negative"/></label>:null}{archivePreview.issues.map((issue)=><div className={`dataset-import-message ${issue.startsWith('YOLO标注使用类别ID')?'warning':'error'}`} key={issue}><AlertTriangle size={17}/><span><strong>{issue}</strong><small>{issue.startsWith('YOLO标注使用类别ID')?'补齐上方类别名称后可继续':'该冲突会阻止导入，请修正压缩包'}</small></span></div>)}{archivePreview.preview.length?<div className="dataset-archive-preview-grid">{archivePreview.preview.map((item)=><figure key={item.content_uri}><AuthenticatedImage src={item.content_uri} alt={`${item.filename} 标注预览`}/><figcaption><strong>{item.filename}</strong><span>{item.box_count} 个标注框</span></figcaption></figure>)}</div>:archivePreview.summary.labels?<div className="dataset-import-message warning"><AlertTriangle size={17}/><span><strong>没有可生成的带框抽检图</strong><small>请确认标注格式与图片文件名是否正确配对。</small></span></div>:null}</>:null}</div>}
    </div></Modal> : null}
    {showDetail&&selected?<Modal title={`${selected.name} · 图片与标注`} description={`${selected.id} · v${activeVersion} · ${detailedSamples} 条可追溯样本`} onClose={()=>void closeSampleBrowser()} footer={<Button onClick={()=>void closeSampleBrowser()}>关闭查看器</Button>}><><section className={`dataset-readiness-overview ${countMismatch?'blocked':preflightApi.data.can_production_evaluate?'ready':''}`}>
      <header><div>{countMismatch||!preflightApi.data.can_production_evaluate?<AlertTriangle size={18}/>:<CheckCircle2 size={18}/>}<span><strong>{preflightApi.loading?'正在核对生产评测准入…':countMismatch?'登记数量需要治理':preflightApi.data.can_production_evaluate?'可进入生产评测':'人工复核尚未完成'}</strong><small>当前最新版本 v{selected.version} · 生产评测只读取已复核且带真值的图片</small></span></div>{countMismatch?<Button variant="primary" icon={<RefreshCw size={14}/>} disabled={reconcileBusy||preflightApi.loading} onClick={()=>void reconcileDatasetCount()}>{reconcileBusy?'校准中…':'校准登记数'}</Button>:<Status tone={preflightApi.data.can_production_evaluate?'green':'amber'}>{preflightApi.data.can_production_evaluate?'准入就绪':'准入阻断'}</Status>}</header>
      {preflightApi.error?<p className="dataset-readiness-error">{preflightApi.error}</p>:<><dl><div><dt>登记数量</dt><dd>{preflightApi.data.declared_samples}</dd></div><div><dt>可追踪明细</dt><dd>{preflightApi.data.analyzed_samples}</dd></div><div><dt>已复核</dt><dd>{preflightApi.data.approved_review_count}</dd></div><div><dt>待复核</dt><dd>{preflightApi.data.pending_review_count}</dd></div><div><dt>评测可用</dt><dd>{preflightApi.data.production_evaluation_eligible_count}</dd></div></dl>{countMismatch?<p><strong>为什么阻断：</strong>登记数和可追踪明细不一致。校准只修正登记元数据，不删除图片或标注，并生成新版本。</p>:preflightApi.data.production_evaluation_blocking_issues.length?<p><strong>下一步：</strong>{preflightApi.data.production_evaluation_blocking_issues.slice(0,2).join('；')}</p>:null}{!isCurrentVersion?<p className="history"><strong>历史版本只读：</strong>切回最新版本 v{selected.version} 后才能编辑标注或提交复核。</p>:null}</>}
    </section><div className="dataset-browser">
      <aside>
        <div className="dataset-version-list">
          <strong>数据集版本</strong>
          <div>{versionsApi.data.items.map((version)=><button className={(activeVersion??selected.version)===version.version?'active':''} key={version.version} onClick={()=>void selectDatasetVersion(version.version)}><span>v{version.version}</span><p><strong>{version.status}</strong><small>{version.sample_count.toLocaleString()} 个样本</small><small>创建人：{version.created_by||'系统'}</small></p><div><Status tone={version.locked?'green':'amber'}>{version.locked?'已锁定':'可编辑'}</Status><time>{new Date(version.created_at).toLocaleDateString('zh-CN')}</time></div></button>)}</div>
        </div>
        <div className="dataset-sample-head"><strong>图片与视频样本</strong><span>第 {samplePage} / {samplePageCount} 页</span></div>
        <section className="dataset-review-queue">
          <header><span><strong>人工复核工作台</strong><small>已处理 {reviewedSamples} / {reviewCounts.all}</small></span><Button icon={<ClipboardCheck size={14}/>} disabled={!reviewCounts.pending||samplesApi.loading} onClick={()=>void continueReview()}>继续复核</Button></header>
          <Progress value={reviewProgress} tone={reviewCounts.pending?'amber':'green'}/>
          <div role="tablist" aria-label="按复核状态筛选样本">
            {([['all','全部'],['pending','待复核'],['approved','已复核'],['rejected','已退回']] as Array<[ReviewFilter,string]>).map(([value,label])=><button type="button" role="tab" aria-selected={reviewFilter===value} className={`${reviewFilter===value?'active ':''}${value}`} onClick={()=>void changeReviewFilter(value)} key={value}><span>{label}</span><b>{reviewCounts[value]}</b></button>)}
          </div>
        </section>
        {samplesApi.loading?<InlineState loading/>:samplesApi.error?<InlineState error={samplesApi.error} problem={samplesApi.problem} onRetry={()=>void samplesApi.reload()}/>:<div className="dataset-browser-list">{pageSamples.map((sample)=>{
          const boxCount=sample.annotation?.boxes.length??0
          const hasVlm=Boolean(sample.annotation?.prompt||sample.annotation?.response)
          return <button className={sample.id===selectedSample?.id?'active':''} key={sample.id} onClick={()=>void selectSample(sample.id)}>{sample.media_type==='image'&&sample.content_uri?<AuthenticatedImage src={sample.content_uri} alt={String(sample.metadata.filename??sample.id)} loading="lazy"/>:<span>{sample.media_type==='video'?<Video size={18}/>:<Image size={18}/>}</span>}<p><strong>{String(sample.metadata.filename??sample.id)}</strong><small>{sample.content_state==='missing'?'原图已清理':`${sample.split} · ${boxCount?`${boxCount} 个框`:hasVlm?'图文标注':sample.label_uri?'已标注 · 无目标':'未标注'}`}</small><em className={`dataset-review-state ${sample.review?.status??'pending'}`}>{sample.review?.label??'待人工复核'}</em></p></button>
        })}</div>}
        <div className="dataset-sample-pagination"><Button title="上一页" icon={<ChevronLeft size={15}/>} disabled={samplePage<=1||samplesApi.loading} onClick={()=>void changeSamplePage(Math.max(1,samplePage-1))}/><span>{Math.min((samplePage-1)*SAMPLE_PAGE_SIZE+1,samplesApi.data.total)}-{Math.min(samplePage*SAMPLE_PAGE_SIZE,samplesApi.data.total)} / {samplesApi.data.total}</span><Button title="下一页" icon={<ChevronRight size={15}/>} disabled={samplePage>=samplePageCount||samplesApi.loading} onClick={()=>void changeSamplePage(Math.min(samplePageCount,samplePage+1))}/></div>
      </aside>
      <main>{samplesApi.loading?<InlineState loading/>:selectedSample?<>
        <div className="dataset-viewer-toolbar">
          <div><Button title="上一张" icon={<ChevronLeft size={15}/>} disabled={selectedSampleIndex<=0} onClick={()=>void selectSample(pageSamples[selectedSampleIndex-1].id)}/><Button title="下一张" icon={<ChevronRight size={15}/>} disabled={selectedSampleIndex>=pageSamples.length-1} onClick={()=>void selectSample(pageSamples[selectedSampleIndex+1].id)}/></div>
          <span>{sampleOrdinal} / {samplesApi.data.total} · {String(selectedSample.metadata.filename??selectedSample.id)}</span>
          {!isAnnotating&&selectedBoxes.length?<Button className="dataset-box-toggle" icon={showBoxes?<EyeOff size={14}/>:<Eye size={14}/>} onClick={()=>setShowBoxes((value)=>!value)}>{showBoxes?'隐藏标注框':'显示标注框'}</Button>:null}
          {!isAnnotating&&!isEditingVlm&&selectedSample.media_type==='image'?<div className="dataset-annotation-actions"><Button className="dataset-annotate-action" icon={<Boxes size={14}/>} title={!isCurrentVersion?'历史版本只读':undefined} disabled={!isCurrentVersion||!selectedSample.content_uri} onClick={startAnnotation}>{!isCurrentVersion?'只读':selectedBoxes.length?'编辑画框':'画框标注'}</Button><Button className="dataset-annotate-action" variant={selectedHasVlm?'primary':'secondary'} icon={<FileJson size={14}/>} title={!isCurrentVersion?'历史版本只读':undefined} disabled={!isCurrentVersion||!selectedSample.content_uri} onClick={startVlmAnnotation}>{selectedHasVlm?'编辑图文答案':'添加图文答案'}</Button></div>:null}
          {!isAnnotating&&!isEditingVlm&&selectedSample.media_type==='image'?<div className="dataset-review-actions"><Button title={!isCurrentVersion?'历史版本只读':undefined} disabled={!isCurrentVersion||reviewBusy||!selectedHasAnnotation} onClick={()=>void reviewSample('approved')} icon={<CheckCircle2 size={14}/>}>复核通过</Button><Button variant="danger" title={!isCurrentVersion?'历史版本只读':undefined} disabled={!isCurrentVersion||reviewBusy} onClick={()=>void reviewSample('rejected')}>退回</Button></div>:null}
          <Status tone={!isCurrentVersion?'gray':isAnnotating||isEditingVlm?'blue':selectedHasAnnotation?'green':'amber'}>{!isCurrentVersion?'历史版本只读':isAnnotating?`画框中 · ${annotationBoxes.length} 个框`:isEditingVlm?'编辑图文答案':annotationKind}</Status>
        </div>
        {isAnnotating?<div className="dataset-annotation-toolbar">
          <label><span>当前类别</span><input list="dataset-annotation-labels" value={activeAnnotationLabel} onChange={(event)=>changeAnnotationLabel(event.target.value)} placeholder="输入类别名称"/><datalist id="dataset-annotation-labels">{annotationLabelNames.map((label)=><option value={label} key={label}/>)}</datalist></label>
          <strong>{annotationBoxes.length} 个框</strong>
          <Button title="删除选中的标注框，也可按 Delete" icon={<Trash2 size={14}/>} disabled={selectedBoxIndex===null||annotationSaving} onClick={deleteSelectedBox}>删除所选</Button>
          <Button disabled={annotationSaving} onClick={leaveAnnotationEditor}>取消</Button>
          <Button variant="primary" icon={<Save size={14}/>} disabled={annotationSaving||!activeAnnotationLabel.trim()} onClick={()=>void saveAnnotation()}>{annotationSaving?'保存中…':'保存为新版本'}</Button>
        </div>:null}
        {isEditingVlm?<section className="dataset-vlm-editor"><header><span><FileJson size={18}/><strong>编辑图片问题与标准答案</strong></span><small>标准答案必须是 JSON 对象；保存后生成新的不可变数据集版本。</small></header><div><label>图片问题 / 识别指令<textarea value={vlmPrompt} onChange={(event)=>setVlmPrompt(event.target.value)} placeholder="例如：判断图片中是否有明火或烟雾，并返回风险等级。"/></label><label>标准答案 JSON<textarea className="code-textarea" value={vlmResponse} onChange={(event)=>setVlmResponse(event.target.value)} placeholder={'{"fire":true,"smoke":false,"risk_level":"high","description":"画面中存在明火"}'}/></label></div><footer><Button disabled={annotationSaving} onClick={leaveAnnotationEditor}>取消</Button><Button variant="primary" icon={<Save size={14}/>} disabled={annotationSaving||!vlmPrompt.trim()||!vlmResponse.trim()} onClick={()=>void saveVlmAnnotation()}>{annotationSaving?'保存中…':'保存图文标注'}</Button></footer></section>:null}
        <figure className={`dataset-annotated-image ${isAnnotating?'editing':''}`}>{selectedSample.media_type==='image'&&selectedSample.content_uri?<div className="dataset-image-stage" style={imageSize.width&&imageSize.height?{aspectRatio:`${imageSize.width} / ${imageSize.height}`,width:`min(100%, ${(imageSize.width/imageSize.height)*(isAnnotating?48:56)}vh)`}:undefined}>
          <AuthenticatedImage src={selectedSample.content_uri} alt={String(selectedSample.metadata.filename??selectedSample.id)} onLoad={(event)=>setImageSize({width:event.currentTarget.naturalWidth,height:event.currentTarget.naturalHeight})}/>
          {imageSize.width>0&&(isAnnotating||(showBoxes&&renderedBoxes.length))?<svg ref={annotationSvgRef} className={`dataset-box-overlay ${isAnnotating?'editing':''}`} viewBox={`0 0 ${imageSize.width} ${imageSize.height}`} preserveAspectRatio="xMidYMid meet" aria-label={isAnnotating?'图片画框标注区':'标注框叠加层'} onPointerDown={beginBox} onPointerMove={moveBox} onPointerUp={finishBox} onPointerCancel={()=>{annotationPointerStart.current=null;setDraftAnnotationBox(null)}}>{renderedBoxes.map((box,index)=>{
            const [x,y,width,height]=box.bbox
            const fontSize=Math.max(14,imageSize.width*.014)
            return <g key={`${box.label}-${index}`} className={selectedBoxIndex===index?'selected':''}><rect data-box-index={index} className="dataset-detection-box" x={x} y={y} width={Math.max(0,width)} height={Math.max(0,height)} onPointerDown={(event)=>{if(!isAnnotating)return;event.stopPropagation();setSelectedBoxIndex(index);setActiveAnnotationLabel(box.label)}}/><text x={Math.max(4,x+4)} y={Math.max(fontSize+4,y-5)} fontSize={fontSize}>{box.label}</text></g>
          })}{draftAnnotationBox?<rect className="dataset-draft-box" x={draftAnnotationBox[0]} y={draftAnnotationBox[1]} width={draftAnnotationBox[2]} height={draftAnnotationBox[3]}/>:null}</svg>:null}
        </div>:<div className="preview-empty">{selectedSample.media_type==='video'?<Video size={28}/>:<Image size={28}/>}<strong>{selectedSample.media_type==='video'?'视频样本':'原图文件已被清理'}</strong><p>{selectedSample.media_type==='video'?'视频本体可追溯；逐帧识别结果请在评测中心查看。':'样本编号和标注记录仍然保留；重新导入原图后才能查看或继续标注。'}</p></div>}</figure>
        <div className="dataset-sample-meta"><div><span>样本编号</span><strong>{selectedSample.id}</strong></div><div><span>当前版本 / 切分</span><strong>v{activeVersion} / {selectedSample.split}</strong></div><div><span>来源</span><strong title={selectedSample.source}>{selectedSample.source||'未记录'}</strong></div><div><span>标注类型</span><strong>{annotationKind}</strong></div><div><span>人工复核</span><strong>{selectedSample.review?.label??'待人工复核'}</strong>{selectedSample.review?.reviewer_name?<small>{selectedSample.review.reviewer_name} · {selectedSample.review.reviewed_at?new Date(selectedSample.review.reviewed_at).toLocaleString('zh-CN',{hour12:false}):'时间未记录'}</small>:null}</div></div>
        <section className="dataset-annotation-detail"><header><div><Boxes size={17}/><span><strong>标注内容</strong><small>{selectedSample.label_state==='missing'?'原始标注文件已清理':isAnnotating?`${annotationBoxes.length} 个待保存框`:isEditingVlm?'图文答案编辑中':annotationKind}</small></span></div><div>{selectedSample.label_content_uri&&!isAnnotating&&!isEditingVlm?<a className="button secondary" href={selectedSample.label_content_uri} target="_blank" rel="noreferrer">打开原始标注文件</a>:null}{!isAnnotating&&!isEditingVlm&&selectedSample.media_type==='image'?<><Button icon={<Boxes size={14}/>} title={!isCurrentVersion?'历史版本只读':undefined} disabled={!isCurrentVersion||!selectedSample.content_uri} onClick={startAnnotation}>{selectedBoxes.length?'编辑画框':'画框标注'}</Button><Button icon={<FileJson size={14}/>} title={!isCurrentVersion?'历史版本只读':undefined} disabled={!isCurrentVersion||!selectedSample.content_uri} onClick={startVlmAnnotation}>{selectedHasVlm?'编辑图文答案':'添加图文答案'}</Button></>:null}</div></header>
          {isAnnotating?(annotationBoxes.length?<div className="dataset-box-list editing">{annotationBoxes.map((box,index)=><div className={selectedBoxIndex===index?'selected':''} key={`${box.label}-${index}`} onClick={()=>{setSelectedBoxIndex(index);setActiveAnnotationLabel(box.label)}}><b>{index+1}</b><span><strong>{box.label}</strong><small>类别 {box.class_id} · 像素坐标</small></span><code>x/y/w/h [{box.bbox.map((value)=>value.toFixed(1)).join(', ')}]</code><Button title="删除此标注框" icon={<Trash2 size={13}/>} onClick={(event)=>{event.stopPropagation();setAnnotationBoxes((boxes)=>boxes.filter((_,boxIndex)=>boxIndex!==index));setSelectedBoxIndex(null)}}/></div>)}</div>:<div className="dataset-no-annotation"><Tags size={18}/>当前图片将保存为无目标样本</div>):selectedBoxes.length?<div className="dataset-box-list">{selectedBoxes.map((box,index)=><div key={`${box.label}-${index}`}><b>{index+1}</b><span><strong>{box.label}</strong><small>类别 {box.class_id} · {box.normalized?'归一化坐标':'像素坐标'}</small></span><code>x/y/w/h [{box.bbox.map((value)=>value.toFixed(4)).join(', ')}]</code></div>)}</div>:selectedHasVlm?<div className="dataset-vlm-label"><label>图片问题 / 指令<p>{selectedSample.annotation?.prompt||'未提供'}</p></label><label>期望文字答案<pre>{selectedSample.annotation?.response||'未提供'}</pre></label></div>:<div className="dataset-no-annotation"><Tags size={18}/>{selectedSample.label_uri?'已完成标注，当前图片没有目标框':'当前样本还没有框标注或图文答案'}</div>}
          {!isAnnotating&&selectedSample.annotation?.text?<details className="dataset-raw-annotation"><summary>查看解析前的原始标注内容</summary><pre>{selectedSample.annotation.text}</pre></details>:null}
        </section>
      </>:<div className="preview-empty"><Image size={24}/><strong>当前版本没有样本明细</strong><p>请导入图片、视频及对应标注文件。</p></div>}</main>
    </div></></Modal>:null}
  </div>
}
