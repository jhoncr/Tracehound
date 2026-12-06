import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { useWorkbench, WorkbenchProvider } from "./context/WorkbenchContext";
import { RoomsPage } from "./pages/RoomsPage";
import { RoomWorkspacePage } from "./pages/RoomWorkspacePage";
import { SearchPage } from "./pages/SearchPage";
import { SettingsPage } from "./pages/SettingsPage";
import { SkillsMcpPage } from "./pages/SkillsMcpPage";

function DefaultRouteRedirect() {
  const { searchCapabilities, booting } = useWorkbench();
  if (booting) {
    return (
      <div className="flex flex-1 items-center justify-center p-10 text-sm text-slate-500">
        Initializing AI Workbench...
      </div>
    );
  }
  return <Navigate to={searchCapabilities.enabled ? "/search" : "/rooms"} replace />;
}

export function App() {
  return (
    <BrowserRouter>
      <WorkbenchProvider>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<DefaultRouteRedirect />} />
            <Route path="/search" element={<SearchPage />} />
            <Route path="/rooms" element={<RoomsPage />} />
            <Route path="/rooms/:roomId" element={<RoomWorkspacePage />} />
            <Route path="/rooms/:roomId/chats/:chatId" element={<RoomWorkspacePage />} />
            <Route path="/skills-mcp" element={<SkillsMcpPage />} />
            <Route path="/skills" element={<Navigate to="/skills-mcp" replace />} />
            <Route path="/mcp" element={<Navigate to="/skills-mcp?tab=mcp" replace />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<DefaultRouteRedirect />} />
          </Route>
        </Routes>
      </WorkbenchProvider>
    </BrowserRouter>
  );
}

export default App;
