import { Component, type ErrorInfo, type ReactNode } from 'react'
import { AlertTriangle, RefreshCw } from 'lucide-react'
import { Button } from './Primitives'
import { isModuleLoadFailure } from '../moduleLoadRecovery'

interface Props { children:ReactNode; resetKey:string }
interface State { error:Error|null }

export class ErrorBoundary extends Component<Props,State> {
  state:State={error:null}

  static getDerivedStateFromError(error:Error):State {
    return{error}
  }

  componentDidCatch(error:Error,info:ErrorInfo) {
    console.error('模块渲染失败',error,info.componentStack)
  }

  componentDidUpdate(previous:Props) {
    if(previous.resetKey!==this.props.resetKey&&this.state.error)this.setState({error:null})
  }

  render(){
    if(!this.state.error)return this.props.children
    const staleVersion=isModuleLoadFailure(this.state.error)
    return <section className="panel module-error"><span><AlertTriangle size={24}/></span><div><h2>{staleVersion?'页面版本需要重新加载':'当前模块运行异常'}</h2><p>{staleVersion?'平台已尝试自动加载最新版，但当前资源仍不可用。请重新加载页面；若仍失败，请检查前端服务。':'该模块发生未预期异常，其他模块不受影响。重新加载页面可恢复到当前版本。'}</p><Button icon={<RefreshCw size={15}/>} onClick={()=>window.location.reload()}>重新加载页面</Button></div></section>
  }
}
