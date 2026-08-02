import { useEffect, useRef, useState } from "react";
import {
  Bell,
  ChevronDown,
  CircleHelp,
  Command,
  KeyRound,
  LogOut,
  Menu,
  SearchCheck,
  Search,
  ShieldCheck,
  X,
} from "lucide-react";
import { apiRequest, useApi } from "../api/client";
import type { ListResponse } from "../api/types";
import { useAuth } from "../auth/AuthContext";
import { navItems } from "../data";
import type { ModuleKey } from "../types";
import { ProtectedAssetNavigation } from "./AuthenticatedImage";
import { AuthorCredit } from "./AuthorCredit";
import { Button, Modal, Status } from "./Primitives";

interface ShellProps {
  active: ModuleKey;
  onNavigate: (key: ModuleKey) => void;
  children: React.ReactNode;
}

interface SearchResult { id:string; kind:string; module:ModuleKey; title:string; subtitle:string }
interface NotificationRecord { id:string; type:string; title:string; message:string; severity:string; entity_type:string; entity_id:string; read_at?:string|null; created_at:string }
interface NotificationResponse extends ListResponse<NotificationRecord> { unread:number }
interface HealthRecord { status:string; service:string; version:string; build_sha?:string; started_at?:string; schema_version?:string; time:string; storage?:{state:string;free_gb:number;free_percent:number;write_guard_enabled:boolean} }
const emptySearch: ListResponse<SearchResult> = {items:[],total:0};
const emptyNotifications: NotificationResponse = {items:[],total:0,unread:0};
const emptyHealth: HealthRecord = {status:"unknown",service:"cvops-api",version:"—",time:""};
const modulePermissions: Partial<Record<ModuleKey,string>> = {
  overview: "overview.view", wallboard: "overview.view", video: "video.view", capture: "data.view",
  data: "data.view", models: "model.view", training: "model.view", evaluation: "model.view",
  workflow: "workflow.view", tasks: "workflow.view", alarms: "event.view", events: "event.view",
  deployment: "deploy.view", resources: "resource.view", system: "system.view",
};

export function Shell({ active, onNavigate, children }: ShellProps) {
  const { session, logout, reloadSession, enrollMfa, confirmMfa, disableMfa, changePassword } =
    useAuth();
  const [userMenuOpen, setUserMenuOpen] = useState(false);
  const [showSecurity, setShowSecurity] = useState(false);
  const [mfaSetup, setMfaSetup] = useState<{
    secret: string;
    otpauth_uri: string;
  } | null>(null);
  const [mfaCode, setMfaCode] = useState("");
  const [password, setPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [securityError, setSecurityError] = useState("");
  const [securityBusy, setSecurityBusy] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [deferredQuery, setDeferredQuery] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [showHelp, setShowHelp] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const searchInput = useRef<HTMLInputElement>(null);
  const mainContent = useRef<HTMLElement>(null);
  const forcedPasswordChange = Boolean(session?.user.password_change_required);
  const forcedMfaEnrollment = Boolean(session?.user.mfa_enrollment_required && !session.user.mfa);
  const securityGateActive = forcedPasswordChange || forcedMfaEnrollment;
  const searchApi = useApi<ListResponse<SearchResult>>(!securityGateActive && deferredQuery.length >= 2 ? `/api/search?q=${encodeURIComponent(deferredQuery)}` : null, emptySearch);
  const notificationsApi = useApi<NotificationResponse>(securityGateActive ? null : "/api/notifications", emptyNotifications);
  const healthApi = useApi<HealthRecord>(securityGateActive ? null : "/api/health", emptyHealth);
  const healthLoading = healthApi.loading && !healthApi.error;
  const apiReachable = healthApi.data.status === "ok" || healthApi.data.status === "degraded";
  const healthLabel = healthLoading ? "正在读取" : healthApi.data.status === "ok" ? "API正常" : healthApi.data.status === "degraded" ? "存储受限" : "连接异常";
  const healthDetail = healthLoading ? "正在读取控制面状态" : apiReachable
    ? `控制面 ${healthApi.data.version}${healthApi.data.storage ? ` · 剩余 ${healthApi.data.storage.free_gb.toFixed(1)} GB` : ""}`
    : "无法连接控制面";
  const canAccessModule = (key: ModuleKey) => {
    const required = modulePermissions[key];
    return !required || Boolean(session?.permissions.includes("*") || session?.permissions.includes(required));
  };
  useEffect(() => {
    const refreshProjects = () => {
      void reloadSession();
    };
    window.addEventListener("cvops:projects-changed", refreshProjects);
    return () =>
      window.removeEventListener("cvops:projects-changed", refreshProjects);
  }, [reloadSession]);
  useEffect(() => {
    const timer = window.setTimeout(() => setDeferredQuery(searchQuery.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [searchQuery]);
  useEffect(() => {
    mainContent.current?.scrollTo({ top: 0, left: 0, behavior: "auto" });
    setMobileNavOpen(false);
  }, [active]);
  useEffect(() => {
    if (forcedMfaEnrollment) setShowSecurity(true);
  }, [forcedMfaEnrollment]);
  useEffect(() => {
    if (!session || canAccessModule(active)) return;
    const firstAllowed = navItems.find((item) => canAccessModule(item.key));
    if (firstAllowed) onNavigate(firstAllowed.key);
  }, [active, onNavigate, session]);
  useEffect(() => {
    const openSearch = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault(); setSearchOpen(true); searchInput.current?.focus();
      }
      if (event.key === "Escape") { setSearchOpen(false); setNotificationsOpen(false); setMobileNavOpen(false); }
    };
    window.addEventListener("keydown", openSearch);
    return () => window.removeEventListener("keydown", openSearch);
  }, []);
  const startMfaEnrollment = async () => {
    setSecurityBusy(true);
    setSecurityError("");
    try {
      setMfaSetup(await enrollMfa());
    } catch (reason) {
      setSecurityError(
        reason instanceof Error ? reason.message : "无法开始MFA绑定",
      );
    } finally {
      setSecurityBusy(false);
    }
  };
  const finishMfaEnrollment = async () => {
    setSecurityBusy(true);
    setSecurityError("");
    try {
      await confirmMfa(mfaCode);
      setShowSecurity(false);
      setMfaSetup(null);
      setMfaCode("");
    } catch (reason) {
      setSecurityError(
        reason instanceof Error ? reason.message : "动态验证码错误",
      );
    } finally {
      setSecurityBusy(false);
    }
  };
  const turnOffMfa = async () => {
    setSecurityBusy(true);
    setSecurityError("");
    try {
      await disableMfa(password);
      setShowSecurity(false);
      setPassword("");
    } catch (reason) {
      setSecurityError(
        reason instanceof Error ? reason.message : "停用MFA失败",
      );
    } finally {
      setSecurityBusy(false);
    }
  };
  const openSearchResult = (result: SearchResult) => {
    onNavigate(result.module); setSearchOpen(false); setSearchQuery(""); setDeferredQuery("");
  };
  const notificationModule = (item: NotificationRecord): ModuleKey => ({event:"alarms",deployment:"deployment",release_approval:"models",model:"models",camera:"video"} as Record<string,ModuleKey>)[item.entity_type] ?? "overview";
  const openNotification = async (item: NotificationRecord) => {
    if (!item.read_at) await apiRequest(`/api/notifications/${item.id}/read`,{method:"POST"});
    await notificationsApi.reload(); setNotificationsOpen(false); onNavigate(notificationModule(item));
  };
  const readAllNotifications = async () => {
    await apiRequest("/api/notifications/read-all",{method:"POST"}); await notificationsApi.reload();
  };
  const finishPasswordChange = async () => {
    if (newPassword !== confirmPassword) {
      setSecurityError("两次输入的新密码不一致");
      return;
    }
    setSecurityBusy(true);
    setSecurityError("");
    try {
      await changePassword(password, newPassword);
      setPassword("");
      setNewPassword("");
      setConfirmPassword("");
    } catch (reason) {
      setSecurityError(reason instanceof Error ? reason.message : "修改密码失败");
    } finally {
      setSecurityBusy(false);
    }
  };
  const renderNavigationItems = (closeDrawer = false) => navItems.filter((item) => canAccessModule(item.key)).map((item) => {
    const Icon = item.icon;
    return (
      <button
        key={item.key}
        className={active === item.key ? "nav-item active" : "nav-item"}
        onClick={() => {
          onNavigate(item.key);
          if (closeDrawer) setMobileNavOpen(false);
        }}
        title={item.label}
        aria-current={active === item.key ? "page" : undefined}
      >
        <Icon size={18} strokeWidth={1.8} />
        <span>{item.label}</span>
        {item.badge ? <b>{item.badge}</b> : null}
      </button>
    );
  });
  if (!session) return null;
  if (forcedPasswordChange) return (
    <div className="mfa-access-gate">
      <main>
        <header>
          <div className="brand-mark"><span/><span/><span/></div>
          <div><strong>CV运营管理平台</strong><small>首次登录安全设置</small></div>
        </header>
        <section>
          <div className="mfa-gate-icon"><KeyRound size={28}/></div>
          <h1>请先修改临时密码</h1>
          <p>当前账号使用公开体验密码。修改完成前，平台不会加载视频、数据集、模型或系统配置。</p>
          <ol>
            <li className="done"><b>1</b><span><strong>临时账号已验证</strong><small>{session.user.email}</small></span></li>
            <li className="active"><b>2</b><span><strong>设置新的管理员密码</strong><small>至少 10 个字符，不得与临时密码相同</small></span></li>
            <li><b>3</b><span><strong>进入统一管理空间</strong><small>管理员拥有平台配置和业务管理权限</small></span></li>
          </ol>
          <div className="mfa-gate-form password-gate-form">
            <label>当前临时密码<input type="password" autoComplete="current-password" value={password} onChange={(event)=>setPassword(event.target.value)}/></label>
            <label>新密码<input type="password" autoComplete="new-password" value={newPassword} onChange={(event)=>setNewPassword(event.target.value)}/><small>至少 10 个字符</small></label>
            <label>确认新密码<input type="password" autoComplete="new-password" value={confirmPassword} onChange={(event)=>setConfirmPassword(event.target.value)}/></label>
          </div>
          {securityError?<p className="form-error">{securityError}</p>:null}
          <div className="mfa-gate-actions">
            <Button icon={<LogOut size={15}/>} disabled={securityBusy} onClick={()=>void logout()}>退出登录</Button>
            <Button variant="primary" icon={<KeyRound size={15}/>} disabled={securityBusy||!password||newPassword.length<10||newPassword!==confirmPassword} onClick={()=>void finishPasswordChange()}>{securityBusy?'正在保存…':'修改密码并进入平台'}</Button>
          </div>
        </section>
        <footer>临时密码仅用于本机首次启动</footer>
      </main>
    </div>
  );
  if (forcedMfaEnrollment) return (
    <div className="mfa-access-gate">
      <main>
        <header>
          <div className="brand-mark"><span/><span/><span/></div>
          <div><strong>CV运营管理平台</strong><small>账户安全验证</small></div>
        </header>
        <section>
          <div className="mfa-gate-icon"><ShieldCheck size={28}/></div>
          <h1>完成多因素认证后进入平台</h1>
          <p>当前账号具有管理权限。绑定完成前，平台不会加载视频、数据集、模型或告警信息。</p>
          <ol>
            <li className="done"><b>1</b><span><strong>账号密码已验证</strong><small>{session.user.email}</small></span></li>
            <li className={mfaSetup?'active':''}><b>2</b><span><strong>绑定身份验证器</strong><small>使用任意 TOTP 验证器保存密钥</small></span></li>
            <li><b>3</b><span><strong>输入动态验证码</strong><small>验证成功后自动加载业务数据</small></span></li>
          </ol>
          {mfaSetup?<div className="mfa-gate-form">
            <label>身份验证器密钥<input value={mfaSetup.secret} readOnly onFocus={(event)=>event.currentTarget.select()}/><small>密钥只显示本次；请先添加到身份验证器。</small></label>
            <label>6位动态验证码<input inputMode="numeric" autoComplete="one-time-code" maxLength={6} value={mfaCode} onChange={(event)=>setMfaCode(event.target.value.replace(/\D/g,'').slice(0,6))} placeholder="000000"/></label>
          </div>:<div className="mfa-gate-pending"><KeyRound size={18}/><span><strong>尚未生成绑定密钥</strong><small>开始绑定后，平台会生成一次性 TOTP 密钥。</small></span></div>}
          {securityError?<p className="form-error">{securityError}</p>:null}
          <div className="mfa-gate-actions">
            <Button icon={<LogOut size={15}/>} disabled={securityBusy} onClick={()=>void logout()}>退出登录</Button>
            {mfaSetup?<Button variant="primary" icon={<ShieldCheck size={15}/>} disabled={securityBusy||mfaCode.length!==6} onClick={()=>void finishMfaEnrollment()}>{securityBusy?'正在验证…':'确认绑定并进入平台'}</Button>:<Button variant="primary" icon={<KeyRound size={15}/>} disabled={securityBusy} onClick={()=>void startMfaEnrollment()}>{securityBusy?'正在生成…':'开始绑定'}</Button>}
          </div>
        </section>
        <footer>安全策略由平台管理员统一配置</footer>
      </main>
    </div>
  );
  return (
    <div className="app-shell">
      <ProtectedAssetNavigation />
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">
            <span />
            <span />
            <span />
          </div>
          <div>
            <strong>CV运营管理平台</strong>
            <small>VISION OPERATIONS</small>
          </div>
        </div>
        <div className="workspace-switcher single-space">
          <div className="workspace-select">
            <div className="workspace-avatar">
              {session.project.workspace_name.slice(0, 1)}
            </div>
            <div>
              <small>统一管理空间</small>
              <strong>{session.project.workspace_name}</strong>
            </div>
            <ShieldCheck size={14} />
          </div>
        </div>
        <nav className="side-nav" aria-label="主导航">
          {renderNavigationItems()}
        </nav>
        <div className={`sidebar-health ${healthApi.data.status}`}>
          <div className="health-line">
            <span>生产环境</span>
            <i>{healthLabel}</i>
          </div>
          <div className="health-meter">
            <span style={{ width: healthApi.data.status === "ok" ? "100%" : healthApi.data.status === "degraded" ? "65%" : "0%" }} />
          </div>
          <small>{healthDetail}</small>
        </div>
        <AuthorCredit />
      </aside>
      {mobileNavOpen ? (
        <>
          <button className="mobile-nav-backdrop" aria-label="关闭导航菜单" onClick={() => setMobileNavOpen(false)} />
          <aside className="mobile-nav-drawer" id="mobile-navigation-drawer" aria-label="移动端主导航">
            <header className="mobile-nav-header">
              <div className="brand-mark"><span/><span/><span/></div>
              <div><strong>CV运营管理平台</strong><small>功能导航</small></div>
              <button aria-label="关闭导航菜单" title="关闭" onClick={() => setMobileNavOpen(false)}><X size={18}/></button>
            </header>
            <div className="mobile-nav-workspace">
              <div className="workspace-avatar">{session.project.workspace_name.slice(0, 1)}</div>
              <div><small>统一管理空间</small><strong>{session.project.workspace_name}</strong></div>
              <ShieldCheck size={15}/>
            </div>
            <nav className="side-nav" aria-label="完整功能导航">{renderNavigationItems(true)}</nav>
            <div className={`sidebar-health ${healthApi.data.status}`}>
              <div className="health-line"><span>生产环境</span><i>{healthLabel}</i></div>
              <div className="health-meter"><span style={{ width: healthApi.data.status === "ok" ? "100%" : healthApi.data.status === "degraded" ? "65%" : "0%" }} /></div>
              <small>{healthDetail}</small>
            </div>
            <AuthorCredit />
          </aside>
        </>
      ) : null}
      <section className="workspace">
        <header className="topbar">
          <button
            className="mobile-nav-toggle"
            aria-label="打开导航菜单"
            aria-controls="mobile-navigation-drawer"
            aria-expanded={mobileNavOpen}
            onClick={() => setMobileNavOpen(true)}
          >
            <Menu size={18}/><span>菜单</span>
          </button>
          <div className="search-box">
            <Search size={16} />
            <input
              ref={searchInput}
              aria-label="全局搜索"
              placeholder="搜索模型、点位、工作流或事件"
              value={searchQuery}
              onFocus={() => setSearchOpen(true)}
              onChange={(event) => setSearchQuery(event.target.value)}
            />
            <kbd>
              <Command size={12} /> K
            </kbd>
            {searchOpen ? <div className="topbar-popover search-results" role="dialog" aria-label="全局搜索结果"><header><strong>全局搜索</strong><small>{deferredQuery.length >= 2 ? `${searchApi.data.total} 条结果` : '至少输入 2 个字符'}</small></header>{searchApi.loading && deferredQuery.length >= 2 ? <div className="topbar-loading">正在搜索…</div> : deferredQuery.length >= 2 && searchApi.data.items.length ? <div>{searchApi.data.items.map((result)=><button key={`${result.kind}-${result.id}`} onClick={()=>openSearchResult(result)}><span><SearchCheck size={15}/></span><p><strong>{result.title}</strong><small>{result.kind} · {result.subtitle}</small></p><kbd>打开</kbd></button>)}</div> : deferredQuery.length >= 2 ? <div className="topbar-empty">没有匹配的模型、点位、数据集、工作流、部署或事件</div> : <div className="search-scope"><span>模型</span><span>点位</span><span>数据集</span><span>工作流</span><span>部署</span><span>事件</span></div>}</div> : null}
          </div>
          <div className="top-actions">
            <button className="icon-button" aria-label="帮助" onClick={()=>{setShowHelp(true);setSearchOpen(false);setNotificationsOpen(false)}}>
              <CircleHelp size={18} />
            </button>
            <button className={`icon-button ${notificationsApi.data.unread ? 'has-dot' : ''}`} aria-label="通知" onClick={()=>{setNotificationsOpen((value)=>!value);setSearchOpen(false)}} aria-expanded={notificationsOpen}>
              <Bell size={18} />
              {notificationsApi.data.unread ? <b>{Math.min(99,notificationsApi.data.unread)}</b> : null}
            </button>
            {notificationsOpen ? <div className="topbar-popover notification-panel" role="dialog" aria-label="通知中心"><header><div><strong>通知中心</strong><small>{notificationsApi.data.unread} 条未读</small></div>{notificationsApi.data.unread ? <button onClick={()=>void readAllNotifications()}>全部已读</button> : null}</header>{notificationsApi.data.items.length ? <div>{notificationsApi.data.items.map((item)=><button key={item.id} className={item.read_at?'read':''} onClick={()=>void openNotification(item)}><i className={item.severity==='高'?'high':item.severity==='中'?'medium':'info'}/><p><strong>{item.title}</strong><span>{item.message}</span><small>{new Date(item.created_at).toLocaleString('zh-CN',{hour12:false})}</small></p>{!item.read_at?<em/>:null}</button>)}</div> : <div className="topbar-empty">暂无通知</div>}</div> : null}
            <div className="user-menu-wrap">
              <button
                className="user-entry"
                onClick={() => setUserMenuOpen((value) => !value)}
                aria-expanded={userMenuOpen}
              >
                <span>{session.user.name.slice(0, 1)}</span>
                <div>
                  <strong>{session.user.name}</strong>
                  <small>{session.user.role}</small>
                </div>
                <ChevronDown size={14} />
              </button>
              {userMenuOpen ? (
                <div className="user-menu">
                  <div>
                    <strong>{session.user.name}</strong>
                    <small>{session.user.email}</small>
                  </div>
                  <button
                    onClick={() => {
                      setUserMenuOpen(false);
                      setShowSecurity(true);
                      setSecurityError("");
                    }}
                  >
                    <KeyRound size={15} />
                    账户安全
                    <Status tone={session.user.mfa ? "green" : "amber"}>
                      {session.user.mfa ? "动态验证码已启用" : "未启用"}
                    </Status>
                  </button>
                  <button onClick={() => void logout()}>
                    <LogOut size={15} />
                    退出登录
                  </button>
                </div>
              ) : null}
            </div>
          </div>
        </header>
        <main
          ref={mainContent}
          className={
            active === "workflow" ? "main-content editor-page" : "main-content"
          }
        >
          {children}
        </main>
      </section>
      {showHelp ? (
        <Modal
          title="平台支持与诊断"
          description="当前运行环境的服务状态"
          onClose={() => setShowHelp(false)}
          footer={<><Button onClick={() => setShowHelp(false)}>关闭</Button><Button variant="primary" onClick={() => { setShowHelp(false); onNavigate("system") }}>打开系统管理</Button></>}
        >
          <div className="help-diagnostic">
            <div><span>API 服务</span><Status tone={healthApi.data.status === "ok" ? "green" : healthApi.data.status === "degraded" ? "amber" : "red"}>{healthApi.data.status === "ok" ? "运行正常" : healthApi.data.status === "degraded" ? "运行中，存储写入受限" : "连接异常"}</Status></div>
            <div><span>服务标识</span><strong>{healthApi.data.service}</strong></div>
            <div><span>后端版本</span><strong>{healthApi.data.version}</strong></div>
            <div><span>磁盘可用</span><strong>{healthApi.data.storage ? `${healthApi.data.storage.free_gb.toFixed(2)} GB · ${healthApi.data.storage.free_percent.toFixed(2)}%` : "—"}</strong></div>
            <div><span>服务时间</span><strong>{healthApi.data.time ? new Date(healthApi.data.time).toLocaleString("zh-CN", {hour12:false}) : "—"}</strong></div>
          </div>
        </Modal>
      ) : null}
      {showSecurity ? (
        <Modal
          title={forcedMfaEnrollment ? "绑定MFA后继续" : "账户安全"}
          description={forcedMfaEnrollment ? "平台安全策略要求管理权限账号启用多因素认证" : `${session.user.email} · ${session.user.auth_provider ?? "local"}`}
          onClose={() => {
            if (forcedMfaEnrollment) return;
            setShowSecurity(false);
            setSecurityError("");
          }}
          footer={
            session.user.mfa ? (
              <>
                <Button onClick={() => setShowSecurity(false)}>取消</Button>
                <Button
                  variant="danger"
                  onClick={() => void turnOffMfa()}
                  disabled={securityBusy || !password}
                >
                  停用MFA
                </Button>
              </>
            ) : mfaSetup ? (
              <>
                {!forcedMfaEnrollment ? <Button onClick={() => setShowSecurity(false)}>稍后处理</Button> : null}
                <Button
                  variant="primary"
                  onClick={() => void finishMfaEnrollment()}
                  disabled={securityBusy || mfaCode.length !== 6}
                >
                  确认绑定
                </Button>
              </>
            ) : (
              <>
                {!forcedMfaEnrollment ? <Button onClick={() => setShowSecurity(false)}>关闭</Button> : null}
                <Button
                  variant="primary"
                  icon={<ShieldCheck size={15} />}
                  onClick={() => void startMfaEnrollment()}
                  disabled={securityBusy}
                >
                  启用动态验证码
                </Button>
              </>
            )
          }
        >
          {session.user.mfa ? (
            <div className="security-account-form">
              <div className="security-account-state">
                <ShieldCheck size={22} />
                <div>
                  <strong>多因素认证已启用</strong>
                  <small>登录时需要密码和动态验证码</small>
                </div>
              </div>
              <label>
                当前密码
                <input
                  type="password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  autoComplete="current-password"
                  placeholder="停用前验证当前密码"
                />
              </label>
              {securityError ? (
                <p className="form-error">{securityError}</p>
              ) : null}
            </div>
          ) : mfaSetup ? (
            <div className="security-account-form">
              <div className="security-account-state">
                <KeyRound size={22} />
                <div>
                  <strong>绑定身份验证器</strong>
                  <small>密钥只在本次绑定中显示</small>
                </div>
              </div>
              <label>
                手动密钥
                <input
                  value={mfaSetup.secret}
                  readOnly
                  onFocus={(event) => event.currentTarget.select()}
                />
              </label>
              <label>
                6位动态验证码
                <input
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  value={mfaCode}
                  onChange={(event) =>
                    setMfaCode(
                      event.target.value.replace(/\D/g, "").slice(0, 6),
                    )
                  }
                  placeholder="000000"
                />
              </label>
              {securityError ? (
                <p className="form-error">{securityError}</p>
              ) : null}
            </div>
          ) : (
            <div className="security-account-form">
              <div className="security-account-state pending">
                <ShieldCheck size={22} />
                <div>
                  <strong>多因素认证尚未启用</strong>
                  <small>绑定后，密码泄露也不能直接登录</small>
                </div>
              </div>
              {securityError ? (
                <p className="form-error">{securityError}</p>
              ) : null}
            </div>
          )}
        </Modal>
      ) : null}
    </div>
  );
}
