import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { buildLoginRedirectUrl, fetchAuthMe, logoutSession } from "../api/client";
import type { AuthMeResponse } from "../api/types";

interface AuthContextValue {
  user: AuthMeResponse | null;
  loading: boolean;
  error: string | null;
  refreshAuth: () => Promise<void>;
  signOut: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthMeResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refreshAuth = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const me = await fetchAuthMe();
      setUser(me);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load user session");
      setUser(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshAuth();
  }, [refreshAuth]);

  const signOut = useCallback(async () => {
    try {
      await logoutSession();
    } finally {
      setUser(null);
      window.location.assign(buildLoginRedirectUrl("/"));
    }
  }, []);

  return (
    <AuthContext.Provider value={{ user, loading, error, refreshAuth, signOut }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}
