interface AreaChartProps {
  color?: string
  secondary?: string
  primaryValues?: number[]
  secondaryValues?: number[]
  labels?: string[]
  maxValue?: number
  ariaLabel?: string
}

export function AreaChart({
  color = '#315ef5',
  secondary = '#7b8aa5',
  primaryValues,
  secondaryValues,
  labels,
  maxValue,
  ariaLabel = '趋势图',
}: AreaChartProps) {
  const allValues=[...(primaryValues??[]),...(secondaryValues??[])]
  const maximum=Math.max(1,maxValue??0,...allValues)
  const toPoints=(values:number[])=>(values.length?values:[0]).map((value,index)=>{
    const x=values.length===1?4:4+index/(values.length-1)*712
    const y=190-value/maximum*145
    return`${x.toFixed(1)},${y.toFixed(1)}`
  }).join(' ')
  const primaryPoints=primaryValues?toPoints(primaryValues):''
  const secondaryPoints=secondaryValues?toPoints(secondaryValues):''
  const defaultLabels=['00:00','04:00','08:00','12:00','16:00','20:00','现在']
  const sourceLabels=labels?.length?labels:defaultLabels
  const labelIndexes=sourceLabels.length<=7
    ? sourceLabels.map((_,index)=>index)
    : Array.from({length:7},(_,index)=>Math.round(index*(sourceLabels.length-1)/6))
  return (
    <div className="area-chart">
      <svg className="chart-svg" viewBox="0 0 720 202" preserveAspectRatio="none" role="img" aria-label={ariaLabel}>
        <defs>
          <linearGradient id="areaFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor={color} stopOpacity="0.24" />
            <stop offset="1" stopColor={color} stopOpacity="0" />
          </linearGradient>
        </defs>
        {[30, 70, 110, 150, 190].map((y) => <line key={y} x1="0" y1={y} x2="720" y2={y} stroke="#e8edf3" strokeWidth="1" />)}
        {primaryValues?<><polygon points={`4,200 ${primaryPoints} 716,200`} fill="url(#areaFill)"/><polyline points={primaryPoints} fill="none" stroke={color} strokeWidth="2.5"/></>:<><path d="M0 173 C48 150 67 159 105 130 S175 122 210 137 S286 91 330 110 S410 71 453 92 S524 42 570 67 S640 23 720 46 L720 202 L0 202 Z" fill="url(#areaFill)" /><path d="M0 173 C48 150 67 159 105 130 S175 122 210 137 S286 91 330 110 S410 71 453 92 S524 42 570 67 S640 23 720 46" fill="none" stroke={color} strokeWidth="2.5" /></>}
        {secondaryValues?<polyline points={secondaryPoints} fill="none" stroke={secondary} strokeWidth="1.5" strokeDasharray="5 5"/>:<path d="M0 190 C45 182 74 166 112 175 S179 144 228 155 S300 119 350 138 S420 105 467 119 S534 83 584 98 S650 65 720 78" fill="none" stroke={secondary} strokeWidth="1.5" strokeDasharray="5 5" />}
      </svg>
      <div className="area-chart-labels" aria-hidden="true">
        {labelIndexes.map((sourceIndex) => <span key={`${sourceIndex}-${sourceLabels[sourceIndex]}`}>{sourceLabels[sourceIndex]}</span>)}
      </div>
    </div>
  )
}

export function Donut({ value = 78, color = '#315ef5', label = '利用率' }: { value?: number; color?: string; label?: string }) {
  const r = 46
  const c = 2 * Math.PI * r
  return (
    <div className="donut-wrap">
      <svg viewBox="0 0 120 120"><circle cx="60" cy="60" r={r} className="donut-track" /><circle cx="60" cy="60" r={r} className="donut-value" stroke={color} strokeDasharray={`${c * value / 100} ${c}`} /></svg>
      <div><strong>{value}%</strong><span>{label}</span></div>
    </div>
  )
}

export function Bars({ values = [54, 72, 45, 88, 67, 92, 76], color = '#315ef5' }: { values?: number[]; color?: string }) {
  return <div className="mini-bars">{values.map((value, i) => <div key={i}><span style={{ height: `${value}%`, background: color }} /></div>)}</div>
}
