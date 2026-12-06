import React, { useState } from "react";
import { NavLink, Outlet } from "react-router-dom";
import {
  BookOpenIcon,
  FolderIcon,
  LogOutIcon,
  PlugIcon,
  SearchIcon,
  ShieldCheckIcon,
} from "../components/Icons";
import { useAuth } from "../hooks/AuthContext";

export function AppShell() {
  const { user, loading, error, refreshAuth, signOut } = useAuth();
  const [signingOut, setSigningOut] = useState(false);

  async function handleSignOut() {
    setSigningOut(true);
    try {
      await signOut();
    } catch {
      setSigningOut(false);
    }
  }

  const navLinkClass = ({ isActive }: { isActive: boolean }) =>
    `inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
      isActive
        ? "bg-indigo-50 text-indigo-700"
        : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
    }`;

  const initials = (user?.display_name || user?.email || "U")
    .split(/[\s@._-]+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((s) => s[0]?.toUpperCase() ?? "")
    .join("");

  return (
    <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900">
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur-sm">
        <div className="mx-auto flex h-14 max-w-[1600px] items-center justify-between gap-4 px-4 sm:px-6">
          <div className="flex items-center gap-6">
            <NavLink to="/search" className="flex items-center gap-2 text-left">
              <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-600 text-xs font-bold text-white shadow-sm">
                T
              </div>
              <span className="text-base font-bold tracking-tight text-slate-900">
                Tracehound
              </span>
              <span className="hidden rounded-full bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 ring-1 ring-inset ring-indigo-200 sm:inline-block">
                Workbench
              </span>
            </NavLink>

            <nav className="flex items-center gap-1" aria-label="Primary navigation">
              <NavLink to="/search" className={navLinkClass}>
                <SearchIcon className="h-3.5 w-3.5" />
                <span>Search</span>
              </NavLink>
              <NavLink to="/rooms" className={navLinkClass}>
                <FolderIcon className="h-3.5 w-3.5" />
                <span>Rooms</span>
              </NavLink>
              <NavLink to="/skills" className={navLinkClass}>
                <BookOpenIcon className="h-3.5 w-3.5" />
                <span>Skills</span>
              </NavLink>
              <NavLink to="/mcp" className={navLinkClass}>
                <PlugIcon className="h-3.5 w-3.5" />
                <span>MCP Servers</span>
              </NavLink>
              {user?.is_admin && (
                <NavLink to="/admin" className={navLinkClass}>
                  <ShieldCheckIcon className="h-3.5 w-3.5" />
                  <span>Admin</span>
                </NavLink>
              )}
            </nav>
          </div>

          <div className="flex items-center gap-2.5">
            {loading ? (
              <div className="h-7 w-32 animate-pulse rounded-lg bg-slate-100" />
            ) : user ? (
              <>
                <div
                  className="hidden items-center gap-2 rounded-lg border border-slate-200 bg-slate-50/80 px-2.5 py-1 sm:flex"
                  title={`${user.display_name || user.email} (${user.subject})`}
                >
                  <div className="flex h-5 w-5 items-center justify-center rounded-full bg-indigo-600 text-[10px] font-bold text-white">
                    {initials || "U"}
                  </div>
                  <div className="max-w-[180px] truncate text-xs font-medium text-slate-700">
                    {user.display_name || user.email}
                  </div>
                  {user.is_admin && (
                    <span className="rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                      Admin
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  disabled={signingOut}
                  onClick={() => void handleSignOut()}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:border-slate-300 hover:bg-slate-50 disabled:opacity-50"
                >
                  <LogOutIcon className="h-3.5 w-3.5 text-slate-500" />
                  <span>{signingOut ? "Signing out..." : "Sign Out"}</span>
                </button>
              </>
            ) : (
              <button
                type="button"
                onClick={() => void refreshAuth()}
                className="rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                Sign In
              </button>
            )}
          </div>
        </div>
      </header>

      {error && !user && !loading && (
        <div className="border-b border-amber-200 bg-amber-50 px-6 py-2.5 text-xs text-amber-900">
          <div className="mx-auto flex max-w-[1600px] items-center justify-between gap-4">
            <span>Unable to verify session: {error}</span>
            <button
              type="button"
              onClick={() => void refreshAuth()}
              className="rounded border border-amber-300 bg-white px-2.5 py-1 font-semibold text-amber-800 hover:bg-amber-100"
            >
              Retry
            </button>
          </div>
        </div>
      )}

      <main className="flex flex-1 flex-col">
        <Outlet />
      </main>
    </div>
  );
}
