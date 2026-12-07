import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { reconcileStaleApprovals } from "../agent/agentLoop";
import { WorkbenchMcpClient } from "../agent/mcpClient";
import { GatewayClient, GatewayHttpError, TokenExpiredError } from "../api/gatewayClient";
import { PyodideIframeExecutor } from "../security/pyodideSandboxHost";
import { createDeviceLocalStore } from "../storage/deviceLocalStore";
import { createWorkspaceRepository } from "../storage/indexedDbOpfsAdapter";
import { RoomSearchManager } from "../storage/roomBm25";
import type {
  DeviceLocalStore,
  DevicePreferences,
  DiscoveredModel,
  ExecutionProvider,
  GatewayCatalogResponse,
  SearchCapabilitiesResponse,
  StorageHealthInfo,
  TokenPersistenceMode,
  WorkspaceRepository,
  WorkspaceSyncEvent,
} from "../types/contracts";

export type LlmConnectionState = "unconfigured" | "checking" | "connected" | "expired" | "error";

export interface LlmConnectionTestResult {
  ok: boolean;
  status?: number;
  models: DiscoveredModel[];
  recommendedModelId?: string;
  diagnostic: string;
}

export const FALLBACK_CATALOG: GatewayCatalogResponse = {
  app: {
    name: "AI Workbench",
    token_portal_url: "",
    token_portal_label: "Get your personal API token",
    pyodide_base_url: "/assets/pyodide/",
    default_token_ttl_days: 7,
  },
  models: {
    default_capabilities: {
      context_window: 32768,
      default_max_tokens: 4096,
      supports_vision: false,
      supports_tools: false,
      supports_reasoning: false,
      supports_stream_usage: false,
    },
    overrides: [],
  },
  room_templates: [],
  skills: [],
  mcp_servers: [],
  mcp_policy: {
    allow_custom_urls: false,
    allowed_domains: [],
    allowed_ports: [443],
    require_https: true,
  },
};

export const FALLBACK_SEARCH_CAPABILITIES: SearchCapabilitiesResponse = {
  enabled: false,
  provider: "none",
  display_name: "Enterprise Search",
  requires_user_token: false,
  supports_answer: false,
  supports_feedback: false,
  sources: [],
};

export const DEFAULT_STORAGE_HEALTH: StorageHealthInfo = {
  persisted: false,
  usageBytes: 0,
  quotaBytes: 0,
  percentUsed: 0,
  warningAt70Pct: false,
  isLikelyPrivateMode: false,
  storageBackend: "opfs",
};

export const DEFAULT_PREFERENCES: DevicePreferences = {
  selectedModelId: undefined,
  tokenPersistenceMode: "session",
  tokenTtlDays: 7,
  lastBackupAt: null,
  onboardingDismissed: false,
};

/**
 * Merges live `/gw/llm/v1/models` entries with `catalog.yaml` capability overrides
 * and conservative default capabilities, ordering recommended models first.
 */
export function mergeDiscoveredModels(
  rawModels: Array<{ id: string; owned_by?: string }>,
  catalog: GatewayCatalogResponse
): DiscoveredModel[] {
  const defaults = catalog.models.default_capabilities;
  const overrideMap = new Map(catalog.models.overrides.map((o) => [o.id, o]));

  const merged: DiscoveredModel[] = [];
  const seen = new Set<string>();

  for (const raw of rawModels) {
    if (!raw.id || seen.has(raw.id)) continue;
    seen.add(raw.id);
    const ov = overrideMap.get(raw.id);
    merged.push({
      id: raw.id,
      displayName: ov?.display_name || raw.id,
      contextWindow: ov?.context_window ?? defaults.context_window,
      defaultMaxTokens: ov?.default_max_tokens ?? defaults.default_max_tokens,
      supportsVision: ov?.supports_vision ?? defaults.supports_vision,
      supportsTools: ov?.supports_tools ?? defaults.supports_tools,
      supportsReasoning: ov?.supports_reasoning ?? defaults.supports_reasoning,
      supportsStreamUsage: ov?.supports_stream_usage ?? defaults.supports_stream_usage ?? false,
      recommended: Boolean(ov?.recommended),
      source: "gateway",
    });
  }

  merged.sort((a, b) => {
    if (a.recommended !== b.recommended) return a.recommended ? -1 : 1;
    return a.displayName.localeCompare(b.displayName);
  });

  return merged;
}

export function buildCatalogFallbackModels(catalog: GatewayCatalogResponse): DiscoveredModel[] {
  const defaultStreamUsage = catalog.models.default_capabilities.supports_stream_usage ?? false;
  return catalog.models.overrides.map((ov) => ({
    id: ov.id,
    displayName: ov.display_name || ov.id,
    contextWindow: ov.context_window,
    defaultMaxTokens: ov.default_max_tokens,
    supportsVision: ov.supports_vision,
    supportsTools: ov.supports_tools,
    supportsReasoning: ov.supports_reasoning,
    supportsStreamUsage: ov.supports_stream_usage ?? defaultStreamUsage,
    recommended: Boolean(ov.recommended),
    source: "catalog",
  }));
}

export function pickDefaultModelId(
  models: DiscoveredModel[],
  preferredId?: string
): string | undefined {
  if (models.length === 0) return preferredId;
  if (preferredId && models.some((m) => m.id === preferredId)) {
    return preferredId;
  }
  const recommended = models.find((m) => m.recommended);
  return recommended?.id ?? models[0].id;
}

export function formatLlmConnectionDiagnostic(err: unknown): {
  status?: number;
  diagnostic: string;
  isAuthFailure: boolean;
} {
  if (err instanceof TokenExpiredError) {
    if (err.status === 403) {
      return {
        status: 403,
        isAuthFailure: true,
        diagnostic:
          "403 Forbidden — Your API token is valid but does not have permission to list or invoke models on the on-prem LLM gateway.",
      };
    }
    return {
      status: err.status || 401,
      isAuthFailure: true,
      diagnostic:
        "401 Unauthorized — Your personal LLM API token was rejected or has expired. Generate a fresh token and try again.",
    };
  }

  if (err instanceof GatewayHttpError) {
    if (err.status === 401) {
      return {
        status: 401,
        isAuthFailure: true,
        diagnostic:
          "401 Unauthorized — Invalid or expired personal LLM API token. Verify the key from your corporate token portal.",
      };
    }
    if (err.status === 403) {
      return {
        status: 403,
        isAuthFailure: true,
        diagnostic:
          "403 Forbidden — Token lacks access to the configured LLM endpoint or origin check was denied.",
      };
    }
    if (err.status === 502 || err.status === 503 || err.status === 504) {
      return {
        status: err.status,
        isAuthFailure: false,
        diagnostic: `${err.status} Upstream Unavailable — The Workbench gateway could not reach the on-prem LLM cluster. Check VPN connectivity or contact platform ops.`,
      };
    }
    return {
      status: err.status,
      isAuthFailure: false,
      diagnostic: `Gateway returned HTTP ${err.status}: ${err.detail}`,
    };
  }

  const msg = err instanceof Error ? err.message : String(err);
  if (/401|unauthor/i.test(msg)) {
    return {
      status: 401,
      isAuthFailure: true,
      diagnostic: "401 Unauthorized — Invalid or expired personal LLM API token.",
    };
  }
  if (/403|forbid/i.test(msg)) {
    return {
      status: 403,
      isAuthFailure: true,
      diagnostic: "403 Forbidden — Your token does not have permission to access the LLM API.",
    };
  }
  if (/502|503|504|bad gateway|failed to fetch/i.test(msg)) {
    return {
      status: 502,
      isAuthFailure: false,
      diagnostic:
        "502 Bad Gateway — Unable to reach the upstream LLM service through workbench-gateway.",
    };
  }
  return {
    isAuthFailure: false,
    diagnostic: msg || "Failed to connect to the LLM gateway.",
  };
}

export interface WorkbenchContextValue {
  // Core service singletons
  deviceStore: DeviceLocalStore;
  repo: WorkspaceRepository;
  gateway: GatewayClient;
  searchManager: RoomSearchManager;
  executor: ExecutionProvider;
  mcpClient: WorkbenchMcpClient;

  // Bootstrap & identity
  booting: boolean;
  bootstrapError: string | null;
  clientId: string;
  tabSessionId: string;
  catalog: GatewayCatalogResponse;
  searchCapabilities: SearchCapabilitiesResponse;
  preferences: DevicePreferences;
  storageHealth: StorageHealthInfo;

  // Models & credentials status (never exposes raw secrets unnecessarily)
  hasLlmToken: boolean;
  hasSearchToken: boolean;
  llmConnectionState: LlmConnectionState;
  llmConnectionError: string | null;
  models: DiscoveredModel[];
  selectedModelId: string | undefined;
  selectedModel: DiscoveredModel | null;

  // Cross-tab workspace sync revision counter
  workspaceVersion: number;
  lastSyncEvent: WorkspaceSyncEvent | null;

  // Global modals & overlays
  onboardingOpen: boolean;
  openOnboarding: () => void;
  closeOnboarding: (dismissForFuture?: boolean) => Promise<void>;
  zipImportOpen: boolean;
  zipImportInitialFile: File | null;
  openZipImport: (file?: File | null) => void;
  closeZipImport: () => void;
  commandPaletteOpen: boolean;
  setCommandPaletteOpen: React.Dispatch<React.SetStateAction<boolean>>;

  // Actions
  refreshBootstrap: () => Promise<void>;
  refreshModels: (overrideToken?: string) => Promise<LlmConnectionTestResult>;
  testLlmConnection: (overrideToken?: string) => Promise<LlmConnectionTestResult>;
  saveLlmToken: (
    token: string,
    mode: TokenPersistenceMode,
    ttlDays: number
  ) => Promise<LlmConnectionTestResult>;
  saveSearchToken: (
    token: string,
    mode?: TokenPersistenceMode,
    ttlDays?: number
  ) => Promise<void>;
  clearAllCredentials: () => Promise<void>;
  selectModel: (modelId: string) => Promise<void>;
  markTokenExpired: (detail?: string) => void;
  refreshStorageHealth: () => Promise<StorageHealthInfo>;
  requestPersistentStorage: () => Promise<boolean>;
  sweepOrphanBlobs: () => Promise<number>;
  markBackupCompleted: () => Promise<void>;
  resetPythonRuntime: (chatId: string) => Promise<void>;
}

export const WorkbenchContext = createContext<WorkbenchContextValue | null>(null);

export function WorkbenchProvider({ children }: { children: React.ReactNode }) {
  const servicesRef = useRef<{
    deviceStore: DeviceLocalStore;
    repo: WorkspaceRepository;
    gateway: GatewayClient;
    searchManager: RoomSearchManager;
    mcpClient: WorkbenchMcpClient;
  } | null>(null);

  if (!servicesRef.current) {
    const deviceStore = createDeviceLocalStore();
    const repo = createWorkspaceRepository(deviceStore);
    const gateway = new GatewayClient(deviceStore);
    const searchManager = new RoomSearchManager(repo, deviceStore);
    const mcpClient = new WorkbenchMcpClient(gateway);
    servicesRef.current = { deviceStore, repo, gateway, searchManager, mcpClient };
  }

  const { deviceStore, repo, gateway, searchManager, mcpClient } = servicesRef.current;

  const [executor, setExecutor] = useState<ExecutionProvider>(
    () => new PyodideIframeExecutor({ pyodideBaseUrl: "/assets/pyodide/" })
  );
  const pyodideBaseUrlRef = useRef<string>("/assets/pyodide/");

  const [booting, setBooting] = useState(true);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);
  const [clientId, setClientId] = useState("");
  const tabSessionId = useMemo(() => deviceStore.getTabSessionId(), [deviceStore]);

  const [catalog, setCatalog] = useState<GatewayCatalogResponse>(FALLBACK_CATALOG);
  const [searchCapabilities, setSearchCapabilities] = useState<SearchCapabilitiesResponse>(
    FALLBACK_SEARCH_CAPABILITIES
  );
  const [preferences, setPreferences] = useState<DevicePreferences>(DEFAULT_PREFERENCES);
  const [storageHealth, setStorageHealth] = useState<StorageHealthInfo>(DEFAULT_STORAGE_HEALTH);

  const [hasLlmToken, setHasLlmToken] = useState(false);
  const [hasSearchToken, setHasSearchToken] = useState(false);
  const [llmConnectionState, setLlmConnectionState] =
    useState<LlmConnectionState>("unconfigured");
  const [llmConnectionError, setLlmConnectionError] = useState<string | null>(null);
  const [models, setModels] = useState<DiscoveredModel[]>([]);
  const [selectedModelId, setSelectedModelId] = useState<string | undefined>(undefined);

  const [workspaceVersion, setWorkspaceVersion] = useState(0);
  const [lastSyncEvent, setLastSyncEvent] = useState<WorkspaceSyncEvent | null>(null);

  const [onboardingOpen, setOnboardingOpen] = useState(false);
  const [zipImportOpen, setZipImportOpen] = useState(false);
  const [zipImportInitialFile, setZipImportInitialFile] = useState<File | null>(null);
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);

  const catalogRef = useRef(catalog);
  catalogRef.current = catalog;
  const selectedModelIdRef = useRef(selectedModelId);
  selectedModelIdRef.current = selectedModelId;

  const refreshStorageHealth = useCallback(async (): Promise<StorageHealthInfo> => {
    try {
      const health = await repo.getStorageHealth();
      setStorageHealth(health);
      return health;
    } catch {
      return DEFAULT_STORAGE_HEALTH;
    }
  }, [repo]);

  const discoverModelsInternal = useCallback(
    async (
      activeCatalog: GatewayCatalogResponse,
      overrideToken?: string,
      preferredId?: string,
      persistSelected = true
    ): Promise<LlmConnectionTestResult> => {
      setLlmConnectionState("checking");
      setLlmConnectionError(null);
      try {
        const raw = await gateway.listLlmModels(overrideToken);
        const discovered = mergeDiscoveredModels(raw, activeCatalog);
        const finalModels =
          discovered.length > 0 ? discovered : buildCatalogFallbackModels(activeCatalog);
        const chosenId = pickDefaultModelId(
          finalModels,
          preferredId ?? selectedModelIdRef.current
        );

        setModels(finalModels);
        setSelectedModelId(chosenId);
        setLlmConnectionState("connected");
        setLlmConnectionError(null);

        if (persistSelected && chosenId && chosenId !== selectedModelIdRef.current) {
          void deviceStore.updatePreferences({ selectedModelId: chosenId }).catch(() => {});
        }

        const recommendedModelId =
          finalModels.find((m) => m.recommended)?.id ?? finalModels[0]?.id;
        return {
          ok: true,
          status: 200,
          models: finalModels,
          recommendedModelId,
          diagnostic: `Connected — discovered ${finalModels.length} model${
            finalModels.length === 1 ? "" : "s"
          }.`,
        };
      } catch (err) {
        const diag = formatLlmConnectionDiagnostic(err);
        setLlmConnectionState(diag.isAuthFailure ? "expired" : "error");
        setLlmConnectionError(diag.diagnostic);
        return {
          ok: false,
          status: diag.status,
          models: [],
          diagnostic: diag.diagnostic,
        };
      }
    },
    [deviceStore, gateway]
  );

  const testLlmConnection = useCallback(
    async (overrideToken?: string): Promise<LlmConnectionTestResult> => {
      try {
        const raw = await gateway.listLlmModels(overrideToken);
        const discovered = mergeDiscoveredModels(raw, catalogRef.current);
        const finalModels =
          discovered.length > 0 ? discovered : buildCatalogFallbackModels(catalogRef.current);
        const recommendedModelId =
          finalModels.find((m) => m.recommended)?.id ?? finalModels[0]?.id;
        return {
          ok: true,
          status: 200,
          models: finalModels,
          recommendedModelId,
          diagnostic: `Connection verified — ${finalModels.length} model${
            finalModels.length === 1 ? "" : "s"
          } available${recommendedModelId ? ` (recommended: ${recommendedModelId})` : ""}.`,
        };
      } catch (err) {
        const diag = formatLlmConnectionDiagnostic(err);
        return {
          ok: false,
          status: diag.status,
          models: [],
          diagnostic: diag.diagnostic,
        };
      }
    },
    [gateway]
  );

  const refreshModels = useCallback(
    async (overrideToken?: string) => {
      return discoverModelsInternal(catalogRef.current, overrideToken, selectedModelIdRef.current);
    },
    [discoverModelsInternal]
  );

  const refreshBootstrap = useCallback(async () => {
    setBooting(true);
    setBootstrapError(null);

    try {
      const [cid, prefs, llmTok, searchTok, catResult, searchCapResult, health] =
        await Promise.all([
          deviceStore.getClientId(),
          deviceStore.getPreferences(),
          deviceStore.getToken("llm"),
          deviceStore.getToken("search"),
          gateway
            .getCatalog()
            .then((data) => ({ ok: true as const, data }))
            .catch((err) => ({ ok: false as const, err })),
          gateway
            .getSearchCapabilities()
            .then((data) => ({ ok: true as const, data }))
            .catch(() => ({ ok: false as const, data: FALLBACK_SEARCH_CAPABILITIES })),
          repo.getStorageHealth().catch(() => DEFAULT_STORAGE_HEALTH),
        ]);

      setClientId(cid);
      setPreferences(prefs);
      setStorageHealth(health);
      setHasLlmToken(Boolean(llmTok));
      setHasSearchToken(Boolean(searchTok));

      const activeCatalog = catResult.ok ? catResult.data : FALLBACK_CATALOG;
      setCatalog(activeCatalog);
      if (!catResult.ok) {
        setBootstrapError(
          catResult.err instanceof Error
            ? `Unable to reach gateway catalog: ${catResult.err.message}`
            : "Unable to reach gateway catalog."
        );
      }

      if (
        activeCatalog.app.pyodide_base_url &&
        activeCatalog.app.pyodide_base_url !== pyodideBaseUrlRef.current
      ) {
        pyodideBaseUrlRef.current = activeCatalog.app.pyodide_base_url;
        setExecutor(
          new PyodideIframeExecutor({ pyodideBaseUrl: activeCatalog.app.pyodide_base_url })
        );
      }

      const activeSearchCaps = searchCapResult.data;
      setSearchCapabilities(activeSearchCaps);

      if (llmTok) {
        await discoverModelsInternal(activeCatalog, undefined, prefs.selectedModelId, true);
      } else {
        const previewModels = buildCatalogFallbackModels(activeCatalog);
        setModels(previewModels);
        setSelectedModelId(pickDefaultModelId(previewModels, prefs.selectedModelId));
        setLlmConnectionState("unconfigured");
        setLlmConnectionError(null);
      }

      // Reconcile any stale pending approvals left behind from reloaded tabs
      void repo
        .listRooms()
        .then(async (rooms) => {
          for (const room of rooms) {
            await reconcileStaleApprovals(repo, room.id, tabSessionId).catch(() => {});
          }
        })
        .catch(() => {});

      // Non-blocking startup orphan blob GC
      void repo.sweepOrphanBlobs().catch(() => {});
    } finally {
      setBooting(false);
    }
  }, [deviceStore, discoverModelsInternal, gateway, repo, tabSessionId]);

  useEffect(() => {
    void refreshBootstrap();
  }, [refreshBootstrap]);

  // Global Cmd/Ctrl + K shortcut for Command Palette
  useEffect(() => {
    const handleGlobalKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCommandPaletteOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", handleGlobalKeyDown);
    return () => window.removeEventListener("keydown", handleGlobalKeyDown);
  }, []);

  // Cross-tab workspace & credential sync
  useEffect(() => {
    const unsubWorkspace = repo.subscribeChanges((event) => {
      setLastSyncEvent(event);
      setWorkspaceVersion((v) => v + 1);
      void refreshStorageHealth();
    });

    const unsubCreds = deviceStore.subscribeCredentialChanges(() => {
      void Promise.all([
        deviceStore.getToken("llm"),
        deviceStore.getToken("search"),
        deviceStore.getPreferences(),
      ]).then(([llmTok, searchTok, prefs]) => {
        setHasLlmToken(Boolean(llmTok));
        setHasSearchToken(Boolean(searchTok));
        setPreferences(prefs);
        if (llmTok) {
          void discoverModelsInternal(catalogRef.current, undefined, prefs.selectedModelId, false);
        } else {
          setLlmConnectionState("unconfigured");
          setLlmConnectionError(null);
          setModels(buildCatalogFallbackModels(catalogRef.current));
        }
      });
    });

    return () => {
      unsubWorkspace();
      unsubCreds();
    };
  }, [deviceStore, discoverModelsInternal, refreshStorageHealth, repo]);

  const saveLlmToken = useCallback(
    async (
      token: string,
      mode: TokenPersistenceMode,
      ttlDays: number
    ): Promise<LlmConnectionTestResult> => {
      const cleaned = token.trim();
      await deviceStore.setToken("llm", cleaned, mode, ttlDays);
      const updatedPrefs = await deviceStore.updatePreferences({
        tokenPersistenceMode: mode,
        tokenTtlDays: ttlDays,
      });
      setPreferences(updatedPrefs);
      setHasLlmToken(Boolean(cleaned));
      return discoverModelsInternal(catalogRef.current, cleaned, updatedPrefs.selectedModelId, true);
    },
    [deviceStore, discoverModelsInternal]
  );

  const saveSearchToken = useCallback(
    async (token: string, mode?: TokenPersistenceMode, ttlDays?: number): Promise<void> => {
      const cleaned = token.trim();
      if (!cleaned) {
        await deviceStore.deleteToken("search");
        setHasSearchToken(false);
        return;
      }
      await deviceStore.setToken(
        "search",
        cleaned,
        mode ?? preferences.tokenPersistenceMode,
        ttlDays ?? preferences.tokenTtlDays
      );
      setHasSearchToken(true);
    },
    [deviceStore, preferences.tokenPersistenceMode, preferences.tokenTtlDays]
  );

  const clearAllCredentials = useCallback(async () => {
    await deviceStore.clearAllCredentials();
    setHasLlmToken(false);
    setHasSearchToken(false);
    setLlmConnectionState("unconfigured");
    setLlmConnectionError(null);
    setModels(buildCatalogFallbackModels(catalogRef.current));
  }, [deviceStore]);

  const selectModel = useCallback(
    async (modelId: string) => {
      setSelectedModelId(modelId);
      const updated = await deviceStore.updatePreferences({ selectedModelId: modelId });
      setPreferences(updated);
    },
    [deviceStore]
  );

  const markTokenExpired = useCallback((detail?: string) => {
    setLlmConnectionState("expired");
    setLlmConnectionError(
      detail || "Your personal LLM API token expired or was rejected (401/403)."
    );
  }, []);

  const closeOnboarding = useCallback(
    async (dismissForFuture = false) => {
      setOnboardingOpen(false);
      if (dismissForFuture) {
        const updated = await deviceStore.updatePreferences({ onboardingDismissed: true });
        setPreferences(updated);
      }
    },
    [deviceStore]
  );

  const openZipImport = useCallback((file?: File | null) => {
    setZipImportInitialFile(file ?? null);
    setZipImportOpen(true);
  }, []);

  const closeZipImport = useCallback(() => {
    setZipImportOpen(false);
    setZipImportInitialFile(null);
  }, []);

  const requestPersistentStorage = useCallback(async (): Promise<boolean> => {
    if (typeof navigator !== "undefined" && navigator.storage?.persist) {
      try {
        const granted = await navigator.storage.persist();
        await refreshStorageHealth();
        return granted;
      } catch {
        return false;
      }
    }
    return false;
  }, [refreshStorageHealth]);

  const sweepOrphanBlobs = useCallback(async (): Promise<number> => {
    const removed = await repo.sweepOrphanBlobs();
    await refreshStorageHealth();
    return removed;
  }, [refreshStorageHealth, repo]);

  const markBackupCompleted = useCallback(async () => {
    const updated = await deviceStore.updatePreferences({
      lastBackupAt: new Date().toISOString(),
    });
    setPreferences(updated);
  }, [deviceStore]);

  const resetPythonRuntime = useCallback(
    async (chatId: string) => {
      await executor.resetSession(chatId);
    },
    [executor]
  );

  const selectedModel = useMemo(
    () => models.find((m) => m.id === selectedModelId) ?? models[0] ?? null,
    [models, selectedModelId]
  );

  const value: WorkbenchContextValue = useMemo(
    () => ({
      deviceStore,
      repo,
      gateway,
      searchManager,
      executor,
      mcpClient,
      booting,
      bootstrapError,
      clientId,
      tabSessionId,
      catalog,
      searchCapabilities,
      preferences,
      storageHealth,
      hasLlmToken,
      hasSearchToken,
      llmConnectionState,
      llmConnectionError,
      models,
      selectedModelId,
      selectedModel,
      workspaceVersion,
      lastSyncEvent,
      onboardingOpen,
      openOnboarding: () => setOnboardingOpen(true),
      closeOnboarding,
      zipImportOpen,
      zipImportInitialFile,
      openZipImport,
      closeZipImport,
      commandPaletteOpen,
      setCommandPaletteOpen,
      refreshBootstrap,
      refreshModels,
      testLlmConnection,
      saveLlmToken,
      saveSearchToken,
      clearAllCredentials,
      selectModel,
      markTokenExpired,
      refreshStorageHealth,
      requestPersistentStorage,
      sweepOrphanBlobs,
      markBackupCompleted,
      resetPythonRuntime,
    }),
    [
      deviceStore,
      repo,
      gateway,
      searchManager,
      executor,
      mcpClient,
      booting,
      bootstrapError,
      clientId,
      tabSessionId,
      catalog,
      searchCapabilities,
      preferences,
      storageHealth,
      hasLlmToken,
      hasSearchToken,
      llmConnectionState,
      llmConnectionError,
      models,
      selectedModelId,
      selectedModel,
      workspaceVersion,
      lastSyncEvent,
      onboardingOpen,
      closeOnboarding,
      zipImportOpen,
      zipImportInitialFile,
      openZipImport,
      closeZipImport,
      commandPaletteOpen,
      refreshBootstrap,
      refreshModels,
      testLlmConnection,
      saveLlmToken,
      saveSearchToken,
      clearAllCredentials,
      selectModel,
      markTokenExpired,
      refreshStorageHealth,
      requestPersistentStorage,
      sweepOrphanBlobs,
      markBackupCompleted,
      resetPythonRuntime,
    ]
  );

  return <WorkbenchContext.Provider value={value}>{children}</WorkbenchContext.Provider>;
}

export function useWorkbench(): WorkbenchContextValue {
  const ctx = useContext(WorkbenchContext);
  if (!ctx) {
    throw new Error("useWorkbench must be used inside WorkbenchProvider");
  }
  return ctx;
}
