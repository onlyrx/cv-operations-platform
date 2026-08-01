import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { apiRequest, setActiveProjectId } from "../api/client";
import type { AuthResult, SessionData } from "../api/types";

type AuthStatus = "loading" | "authenticated" | "anonymous";

interface AuthContextValue {
  status: AuthStatus;
  session: SessionData | null;
  login: (email: string, password: string) => Promise<AuthResult>;
  verifyMfa: (challengeId: string, code: string) => Promise<AuthResult>;
  completeOidc: (
    code: string,
    state: string,
    redirectUri: string,
  ) => Promise<AuthResult>;
  logout: () => Promise<void>;
  reloadSession: () => Promise<SessionData | null>;
  enrollMfa: () => Promise<{ secret: string; otpauth_uri: string }>;
  confirmMfa: (code: string) => Promise<void>;
  disableMfa: (password: string) => Promise<void>;
  changePassword: (currentPassword: string, newPassword: string) => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [session, setSession] = useState<SessionData | null>(null);

  const reloadSession = useCallback(async () => {
    try {
      const next = await apiRequest<SessionData>("/api/session");
      setSession(next);
      setStatus("authenticated");
      return next;
    } catch {
      setSession(null);
      setStatus("anonymous");
      return null;
    }
  }, []);

  useEffect(() => {
    void reloadSession();
    const expire = () => {
      setSession(null);
      setStatus("anonymous");
    };
    window.addEventListener("cvops:auth-expired", expire);
    return () => window.removeEventListener("cvops:auth-expired", expire);
  }, [reloadSession]);

  const acceptResult = useCallback(
    async (result: AuthResult) => {
      if (result.status === "authenticated") await reloadSession();
      return result;
    },
    [reloadSession],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      session,
      login: async (email, password) =>
        acceptResult(
          await apiRequest<AuthResult>("/api/auth/login", {
            method: "POST",
            body: JSON.stringify({ email, password }),
          }),
        ),
      verifyMfa: async (challengeId, code) =>
        acceptResult(
          await apiRequest<AuthResult>("/api/auth/mfa/verify", {
            method: "POST",
            body: JSON.stringify({ challenge_id: challengeId, code }),
          }),
        ),
      completeOidc: async (code, state, redirectUri) =>
        acceptResult(
          await apiRequest<AuthResult>("/api/auth/oidc/callback", {
            method: "POST",
            body: JSON.stringify({ code, state, redirect_uri: redirectUri }),
          }),
        ),
      logout: async () => {
        try {
          await apiRequest("/api/auth/logout", { method: "POST" });
        } finally {
          setActiveProjectId("");
          setSession(null);
          setStatus("anonymous");
        }
      },
      reloadSession,
      enrollMfa: () => apiRequest("/api/auth/mfa/enroll", { method: "POST" }),
      confirmMfa: async (code) => {
        await apiRequest("/api/auth/mfa/confirm", {
          method: "POST",
          body: JSON.stringify({ code }),
        });
        await reloadSession();
      },
      disableMfa: async (password) => {
        await apiRequest("/api/auth/mfa/disable", {
          method: "POST",
          body: JSON.stringify({ password }),
        });
        await reloadSession();
      },
      changePassword: async (currentPassword, newPassword) => {
        await apiRequest("/api/auth/password", {
          method: "POST",
          body: JSON.stringify({
            current_password: currentPassword,
            new_password: newPassword,
          }),
        });
        await reloadSession();
      },
    }),
    [acceptResult, reloadSession, session, status],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth must be used within AuthProvider");
  return value;
}
