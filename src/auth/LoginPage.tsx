import { useEffect, useState } from "react";
import {
  Eye,
  EyeOff,
  KeyRound,
  LoaderCircle,
  LogIn,
  ShieldCheck,
} from "lucide-react";
import { apiRequest } from "../api/client";
import type { OidcConfig } from "../api/types";
import { useAuth } from "./AuthContext";

const emptyOidc: OidcConfig = { enabled: false, issuer: "", client_id: "" };

export function LoginPage() {
  const { login, verifyMfa, completeOidc } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [challengeId, setChallengeId] = useState("");
  const [challengeUser, setChallengeUser] = useState("");
  const [code, setCode] = useState("");
  const [oidc, setOidc] = useState<OidcConfig>(emptyOidc);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const redirectUri = `${window.location.origin}${window.location.pathname}`;

  useEffect(() => {
    void apiRequest<OidcConfig>("/api/auth/oidc/config")
      .then(setOidc)
      .catch(() => setOidc(emptyOidc));
    const params = new URLSearchParams(window.location.search);
    const oidcCode = params.get("code");
    const state = params.get("state");
    if (!oidcCode || !state) return;
    setBusy(true);
    void completeOidc(oidcCode, state, redirectUri)
      .then((result) => {
        window.history.replaceState({}, "", window.location.pathname);
        if (result.status === "mfa_required") {
          setChallengeId(result.challenge_id);
          setChallengeUser(result.user.email);
        }
      })
      .catch((reason) =>
        setError(reason instanceof Error ? reason.message : "统一登录失败"),
      )
      .finally(() => setBusy(false));
  }, [completeOidc, redirectUri]);

  const submitLogin = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await login(email, password);
      if (result.status === "mfa_required") {
        setChallengeId(result.challenge_id);
        setChallengeUser(result.user.email);
        setCode("");
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "登录失败");
    } finally {
      setBusy(false);
    }
  };

  const submitMfa = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await verifyMfa(challengeId, code);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "动态验证码错误");
    } finally {
      setBusy(false);
    }
  };

  const startOidc = async () => {
    setBusy(true);
    setError("");
    try {
      const result = await apiRequest<{ authorization_url: string }>(
        "/api/auth/oidc/start",
        { method: "POST", body: JSON.stringify({ redirect_uri: redirectUri }) },
      );
      window.location.assign(result.authorization_url);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "统一登录暂不可用");
      setBusy(false);
    }
  };

  return (
    <main className="login-screen">
      <section className="login-brand-band" aria-label="平台标识">
        <div className="login-brand-lockup">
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
        <div className="login-environment">
          <span />
          <div>
            <strong>生产控制面</strong>
            <small>模型、视频与数据运营</small>
          </div>
        </div>
      </section>
      <section className="login-workspace">
        <div className="login-form-wrap">
          <header>
            <div className="login-symbol">
              {challengeId ? <ShieldCheck size={22} /> : <KeyRound size={22} />}
            </div>
            <h1>{challengeId ? "双重身份验证" : "登录运营平台"}</h1>
            <p>
              {challengeId
                ? `输入 ${challengeUser} 绑定的 6 位动态验证码`
                : "使用手机号或邮箱账号继续"}
            </p>
          </header>
          {challengeId ? (
            <form onSubmit={submitMfa}>
              <label>
                动态验证码
                <input
                  autoFocus
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  value={code}
                  onChange={(event) =>
                    setCode(event.target.value.replace(/\D/g, "").slice(0, 6))
                  }
                  placeholder="000000"
                />
              </label>
              {error ? (
                <div className="login-error" role="alert">
                  {error}
                </div>
              ) : null}
              <button
                className="login-submit"
                disabled={busy || code.length !== 6}
              >
                {busy ? (
                  <LoaderCircle className="spin" size={17} />
                ) : (
                  <ShieldCheck size={17} />
                )}
                验证并登录
              </button>
              <button
                type="button"
                className="login-back"
                onClick={() => {
                  setChallengeId("");
                  setCode("");
                  setError("");
                }}
              >
                返回账号登录
              </button>
            </form>
          ) : (
            <form onSubmit={submitLogin}>
              <label>
                登录账号
                <input
                  autoFocus
                  type="text"
                  autoComplete="username"
                  value={email}
                  onChange={(event) => setEmail(event.target.value)}
                  placeholder="手机号或邮箱"
                />
              </label>
              <label>
                密码
                <div className="password-field">
                  <input
                    type={showPassword ? "text" : "password"}
                    autoComplete="current-password"
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                    placeholder="输入密码"
                  />
                  <button
                    type="button"
                    aria-label={showPassword ? "隐藏密码" : "显示密码"}
                    onClick={() => setShowPassword((value) => !value)}
                  >
                    {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
                  </button>
                </div>
              </label>
              {error ? (
                <div className="login-error" role="alert">
                  {error}
                </div>
              ) : null}
              <button
                className="login-submit"
                disabled={busy || !email || !password}
              >
                {busy ? (
                  <LoaderCircle className="spin" size={17} />
                ) : (
                  <LogIn size={17} />
                )}
                登录
              </button>
              {oidc.enabled ? (
                <>
                  <div className="login-divider">
                    <span>或</span>
                  </div>
                  <button
                    type="button"
                    className="login-sso"
                    onClick={() => void startOidc()}
                    disabled={busy}
                  >
                    <ShieldCheck size={16} />
                    统一身份登录
                  </button>
                </>
              ) : null}
            </form>
          )}
          <footer>登录行为将写入平台审计日志</footer>
        </div>
      </section>
    </main>
  );
}
