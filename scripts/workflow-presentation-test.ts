import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const workflowSource = readFileSync(new URL('../src/pages/Workflow.tsx', import.meta.url), 'utf8')
const runtimeSource = readFileSync(new URL('../server/workflow_runtime.py', import.meta.url), 'utf8')

assert.match(workflowSource, /function isWorkflowPortCompatible/, 'workflow editor must define explicit port compatibility')
assert.match(workflowSource, /isValidConnection=\{isValidConnection\}/, 'React Flow must reject incompatible connections before creation')
assert.match(workflowSource, /const contextNodeOptions = useMemo/, 'drag-to-create menu must derive compatible node options')
assert.match(workflowSource, /isWorkflowPortCompatible\(outputType, node\[3\]\)/, 'drag-to-create menu must filter by the source output type')
assert.match(workflowSource, /const displayNodes = useMemo/, 'node runtime summaries must be projected onto the canvas')
assert.match(workflowSource, /const displayEdges = useMemo/, 'edge transfer summaries must be projected onto the canvas')
assert.match(workflowSource, /workflow-node-condition-summary/, 'threshold nodes must expose true and false branch summaries')
assert.match(workflowSource, /runResult\?\.summary\.edge_transfers/, 'canvas feedback must consume server edge transfer counts')
assert.match(workflowSource, /useState\(\(\) => window\.innerWidth > 980\)/, 'desktop workflows must open in an overview-focused canvas')
assert.match(workflowSource, /node-inspector \$\{selectedNode \? "has-selection"/, 'focused canvas must reveal the inspector only for a selected node')
assert.match(runtimeSource, /"edge_transfers": self\._edge_transfers/, 'workflow runtime must persist edge transfer counts')

const styleSource = readFileSync(new URL('../src/styles.css', import.meta.url), 'utf8')
assert.match(styleSource, /react-flow__minimap-svg\{width:100%!important;height:100%!important\}/, 'minimap SVG must stay inside its responsive container')

console.log('Workflow presentation regression passed')
