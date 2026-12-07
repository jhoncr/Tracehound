import React, { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useWorkbench } from "../context/WorkbenchContext";
import type { Artifact, Chat, PersonalSkill, Room } from "../types/contracts";
import { copyTextToClipboard } from "../utils/exportCopy";
import {
  ArrowRightIcon,
  BookOpenIcon,
  ChatIcon,
  CloseIcon,
  FileTextIcon,
  FolderIcon,
  SearchIcon,
} from "./Icons";

export const WORKBENCH_INSERT_SKILL_EVENT = "workbench:insert-skill";

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
}

type CommandCategory = "search" | "room" | "chat" | "artifact" | "skill";

interface IndexedChat {
  chat: Chat;
  roomName: string;
}

interface IndexedArtifact {
  artifact: Artifact;
  roomName: string;
}

interface IndexedSkill {
  slug: string;
  name: string;
  description: string;
  tags: string[];
  scope: "org" | "personal";
}

interface CommandItem {
  id: string;
  category: CommandCategory;
  title: string;
  subtitle: string;
  badge: string;
  actionHint: string;
  run: () => void;
  secondaryAction?: {
    label: string;
    run: () => void;
  };
}

export function CommandPalette({ open, onClose }: CommandPaletteProps) {
  const navigate = useNavigate();
  const location = useLocation();
  const { repo, catalog, searchCapabilities, workspaceVersion } = useWorkbench();

  const inputRef = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const [loading, setLoading] = useState(false);

  const [rooms, setRooms] = useState<Room[]>([]);
  const [chats, setChats] = useState<IndexedChat[]>([]);
  const [artifacts, setArtifacts] = useState<IndexedArtifact[]>([]);
  const [personalSkills, setPersonalSkills] = useState<PersonalSkill[]>([]);

  const isInRoomWorkspace = location.pathname.startsWith("/rooms/");

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setActiveIndex(0);

    // Focus search box on open
    const raf = window.requestAnimationFrame(() => {
      inputRef.current?.focus();
    });

    let cancelled = false;
    setLoading(true);

    const loadIndex = async () => {
      try {
        const [roomList, pSkills] = await Promise.all([
          repo?.listRooms ? repo.listRooms().catch(() => [] as Room[]) : Promise.resolve([] as Room[]),
          repo?.listPersonalSkills
            ? repo.listPersonalSkills().catch(() => [] as PersonalSkill[])
            : Promise.resolve([] as PersonalSkill[]),
        ]);

        const sortedRooms = [...roomList].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));

        const perRoomResults = await Promise.all(
          sortedRooms.map(async (room) => {
            const [roomChats, roomArts] = await Promise.all([
              repo?.listChats ? repo.listChats(room.id).catch(() => [] as Chat[]) : Promise.resolve([] as Chat[]),
              repo?.listArtifacts
                ? repo.listArtifacts(room.id).catch(() => [] as Artifact[])
                : Promise.resolve([] as Artifact[]),
            ]);
            return {
              chats: roomChats.map((chat) => ({ chat, roomName: room.name })),
              artifacts: roomArts.map((artifact) => ({ artifact, roomName: room.name })),
            };
          })
        );

        if (cancelled) return;

        const allChats = perRoomResults
          .flatMap((r) => r.chats)
          .sort((a, b) => b.chat.updatedAt.localeCompare(a.chat.updatedAt));
        const allArtifacts = perRoomResults
          .flatMap((r) => r.artifacts)
          .sort((a, b) => b.artifact.updatedAt.localeCompare(a.artifact.updatedAt));

        setRooms(sortedRooms);
        setChats(allChats);
        setArtifacts(allArtifacts);
        setPersonalSkills(pSkills);
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    };

    void loadIndex();

    return () => {
      cancelled = true;
      window.cancelAnimationFrame(raf);
    };
  }, [open, repo, workspaceVersion]);

  const allSkills: IndexedSkill[] = useMemo(() => {
    const seen = new Set<string>();
    const list: IndexedSkill[] = [];

    for (const s of personalSkills) {
      const key = s.slug.trim().toLowerCase();
      if (!key || seen.has(key)) continue;
      seen.add(key);
      list.push({
        slug: s.slug.trim(),
        name: s.name || s.slug,
        description: s.description || "",
        tags: [],
        scope: "personal",
      });
    }

    for (const s of catalog.skills) {
      const key = s.slug.trim().toLowerCase();
      if (!key || seen.has(key)) continue;
      seen.add(key);
      list.push({
        slug: s.slug.trim(),
        name: s.name || s.slug,
        description: s.description || "",
        tags: s.tags ?? [],
        scope: "org",
      });
    }

    return list;
  }, [catalog.skills, personalSkills]);

  const items: CommandItem[] = useMemo(() => {
    const trimmed = query.trim();
    const lower = trimmed.toLowerCase();
    const isSlashQuery = lower.startsWith("/");
    const skillNeedle = isSlashQuery ? lower.slice(1) : lower;

    const roomItems: CommandItem[] = rooms
      .filter((r) => {
        if (!lower) return true;
        if (isSlashQuery) return false;
        return (
          r.name.toLowerCase().includes(lower) ||
          (r.description || "").toLowerCase().includes(lower)
        );
      })
      .slice(0, lower ? 8 : 5)
      .map((r) => ({
        id: `room:${r.id}`,
        category: "room",
        title: r.name,
        subtitle: r.description || "Local room workspace",
        badge: "Room",
        actionHint: "Open room",
        run: () => {
          onClose();
          navigate(`/rooms/${r.id}`);
        },
      }));

    const chatItems: CommandItem[] = chats
      .filter(({ chat, roomName }) => {
        if (!lower) return true;
        if (isSlashQuery) return false;
        return (
          chat.title.toLowerCase().includes(lower) ||
          roomName.toLowerCase().includes(lower)
        );
      })
      .slice(0, lower ? 8 : 4)
      .map(({ chat, roomName }) => ({
        id: `chat:${chat.id}`,
        category: "chat",
        title: chat.title,
        subtitle: `Chat in ${roomName}`,
        badge: "Chat",
        actionHint: "Jump to chat",
        run: () => {
          onClose();
          navigate(`/rooms/${chat.roomId}/chats/${chat.id}`);
        },
      }));

    const artifactItems: CommandItem[] = artifacts
      .filter(({ artifact, roomName }) => {
        if (!lower) return true;
        if (isSlashQuery) return false;
        return (
          artifact.name.toLowerCase().includes(lower) ||
          artifact.kind.toLowerCase().includes(lower) ||
          roomName.toLowerCase().includes(lower)
        );
      })
      .slice(0, lower ? 8 : 4)
      .map(({ artifact, roomName }) => ({
        id: `artifact:${artifact.id}`,
        category: "artifact",
        title: artifact.name,
        subtitle: `${artifact.kind.toUpperCase()} v${artifact.currentVersion} · ${roomName}`,
        badge: "Artifact",
        actionHint: "Open artifact",
        run: () => {
          onClose();
          navigate(`/rooms/${artifact.roomId}`, {
            state: { openArtifactId: artifact.id },
          });
        },
      }));

    const skillItems: CommandItem[] = allSkills
      .filter((s) => {
        if (!skillNeedle) return true;
        return (
          s.slug.toLowerCase().includes(skillNeedle) ||
          `/${s.slug.toLowerCase()}`.includes(lower) ||
          s.name.toLowerCase().includes(skillNeedle) ||
          s.description.toLowerCase().includes(skillNeedle) ||
          s.tags.some((t) => t.toLowerCase().includes(skillNeedle))
        );
      })
      .sort((a, b) => {
        if (!skillNeedle) return a.slug.localeCompare(b.slug);
        const aStarts = a.slug.toLowerCase().startsWith(skillNeedle) ? 0 : 1;
        const bStarts = b.slug.toLowerCase().startsWith(skillNeedle) ? 0 : 1;
        if (aStarts !== bStarts) return aStarts - bStarts;
        return a.slug.localeCompare(b.slug);
      })
      .slice(0, lower ? 10 : 5)
      .map((s) => ({
        id: `skill:${s.scope}:${s.slug}`,
        category: "skill",
        title: `/${s.slug}`,
        subtitle: `${s.name}${s.description ? ` — ${s.description}` : ""}`,
        badge: s.scope === "org" ? "Org Skill" : "Personal Skill",
        actionHint: isInRoomWorkspace ? "Insert & copy" : "Copy & open",
        run: () => {
          void copyTextToClipboard(`/${s.slug} `);
          if (isInRoomWorkspace) {
            window.dispatchEvent(
              new CustomEvent(WORKBENCH_INSERT_SKILL_EVENT, {
                detail: { slug: s.slug },
              })
            );
            onClose();
          } else {
            onClose();
            navigate(`/skills-mcp?skill=${encodeURIComponent(s.slug)}`);
          }
        },
        secondaryAction: {
          label: isInRoomWorkspace ? "Open Skills" : "Copy /slug",
          run: () => {
            if (isInRoomWorkspace) {
              onClose();
              navigate(`/skills-mcp?skill=${encodeURIComponent(s.slug)}`);
            } else {
              void copyTextToClipboard(`/${s.slug} `);
              onClose();
            }
          },
        },
      }));

    const searchItem: CommandItem | null =
      searchCapabilities.enabled && trimmed.length > 0 && !isSlashQuery
        ? {
            id: `enterprise-search:${trimmed}`,
            category: "search",
            title: `Search ${searchCapabilities.display_name} for "${trimmed}"`,
            subtitle: `Run enterprise search across ${searchCapabilities.provider || "configured"} sources`,
            badge: "Enterprise Search",
            actionHint: "Search now",
            run: () => {
              onClose();
              navigate(`/search?q=${encodeURIComponent(trimmed)}`);
            },
          }
        : null;

    if (isSlashQuery) {
      return skillItems;
    }

    const combined = [...roomItems, ...chatItems, ...artifactItems, ...skillItems];
    if (searchItem) {
      // If there are no local matches, put Enterprise Search first so Enter triggers it immediately;
      // otherwise append it cleanly so users can jump to local items OR run Enterprise Search.
      if (combined.length === 0) {
        return [searchItem];
      }
      return [...combined, searchItem];
    }
    return combined;
  }, [
    allSkills,
    artifacts,
    chats,
    isInRoomWorkspace,
    navigate,
    onClose,
    query,
    rooms,
    searchCapabilities.display_name,
    searchCapabilities.enabled,
    searchCapabilities.provider,
  ]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  useEffect(() => {
    if (activeIndex >= items.length && items.length > 0) {
      setActiveIndex(0);
    }
  }, [activeIndex, items.length]);

  if (!open) return null;

  function handleKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Escape") {
      e.preventDefault();
      onClose();
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (items.length > 0) {
        setActiveIndex((prev) => (prev + 1) % items.length);
      }
      return;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      if (items.length > 0) {
        setActiveIndex((prev) => (prev - 1 + items.length) % items.length);
      }
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      if ((e.metaKey || e.ctrlKey) && searchCapabilities.enabled && query.trim()) {
        onClose();
        navigate(`/search?q=${encodeURIComponent(query.trim())}`);
        return;
      }
      const selected = items[activeIndex];
      if (selected) {
        selected.run();
      } else if (searchCapabilities.enabled && query.trim()) {
        onClose();
        navigate(`/search?q=${encodeURIComponent(query.trim())}`);
      }
    }
  }

  function renderCategoryIcon(category: CommandCategory) {
    switch (category) {
      case "search":
        return <SearchIcon className="h-4 w-4 shrink-0 text-indigo-600" />;
      case "room":
        return <FolderIcon className="h-4 w-4 shrink-0 text-indigo-600" />;
      case "chat":
        return <ChatIcon className="h-4 w-4 shrink-0 text-sky-600" />;
      case "artifact":
        return <FileTextIcon className="h-4 w-4 shrink-0 text-emerald-600" />;
      case "skill":
        return <BookOpenIcon className="h-4 w-4 shrink-0 text-violet-600" />;
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-slate-900/50 px-4 pt-[12vh] backdrop-blur-sm"
      role="dialog"
      aria-modal="true"
      aria-label="Global Command Palette"
      onClick={onClose}
    >
      <div
        className="w-full max-w-2xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Search Input Header */}
        <div className="flex items-center gap-3 border-b border-slate-200 px-4 py-3">
          <SearchIcon className="h-4 w-4 shrink-0 text-slate-400" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            role="combobox"
            aria-expanded="true"
            aria-controls="command-palette-listbox"
            aria-activedescendant={items[activeIndex] ? `cmd-opt-${activeIndex}` : undefined}
            aria-label="Search rooms, chats, artifacts, skills, or enterprise knowledge"
            placeholder={
              searchCapabilities.enabled
                ? "Jump to room, chat, artifact, /skill-name, or search enterprise knowledge..."
                : "Jump to room, chat, artifact, or /skill-name..."
            }
            className="flex-1 bg-transparent text-sm text-slate-900 placeholder:text-slate-400 focus:outline-none"
          />
          {query && (
            <button
              type="button"
              onClick={() => {
                setQuery("");
                inputRef.current?.focus();
              }}
              className="rounded p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-600"
              aria-label="Clear command search"
            >
              <CloseIcon className="h-3.5 w-3.5" />
            </button>
          )}
          <kbd className="hidden rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-500 sm:inline-block">
            ESC
          </kbd>
        </div>

        {/* Results List */}
        <div
          id="command-palette-listbox"
          role="listbox"
          aria-label="Command palette results"
          className="max-h-[55vh] overflow-y-auto p-2"
        >
          {loading && items.length === 0 && (
            <div className="px-3 py-6 text-center text-xs text-slate-500">
              Indexing local rooms, artifacts, and skills...
            </div>
          )}

          {!loading && items.length === 0 && (
            <div className="px-3 py-8 text-center text-xs text-slate-500">
              No matching rooms, chats, artifacts, or skills found.
            </div>
          )}

          {items.map((item, idx) => {
            const isSelected = idx === activeIndex;
            return (
              <div
                key={item.id}
                id={`cmd-opt-${idx}`}
                role="option"
                aria-selected={isSelected}
                onMouseEnter={() => setActiveIndex(idx)}
                onClick={() => item.run()}
                className={`flex cursor-pointer items-center justify-between gap-3 rounded-xl px-3 py-2.5 text-left transition ${
                  isSelected
                    ? "bg-indigo-50 text-indigo-950 ring-1 ring-inset ring-indigo-200"
                    : "text-slate-800 hover:bg-slate-50"
                }`}
              >
                <div className="flex min-w-0 items-center gap-2.5">
                  {renderCategoryIcon(item.category)}
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span
                        className={`truncate text-xs font-semibold ${
                          item.category === "skill" ? "font-mono text-indigo-700" : "text-slate-900"
                        }`}
                      >
                        {item.title}
                      </span>
                      <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold text-slate-600">
                        {item.badge}
                      </span>
                    </div>
                    <p className="truncate text-[11px] text-slate-500">{item.subtitle}</p>
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-2">
                  {item.secondaryAction && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        item.secondaryAction?.run();
                      }}
                      className="rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[10px] font-semibold text-slate-600 hover:border-indigo-300 hover:text-indigo-700"
                    >
                      {item.secondaryAction.label}
                    </button>
                  )}
                  <span
                    className={`inline-flex items-center gap-1 text-[10px] font-semibold ${
                      isSelected ? "text-indigo-700" : "text-slate-400"
                    }`}
                  >
                    <span>{item.actionHint}</span>
                    <ArrowRightIcon className="h-3 w-3" />
                  </span>
                </div>
              </div>
            );
          })}
        </div>

        {/* Keyboard Footer */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 bg-slate-50/80 px-4 py-2 text-[11px] text-slate-500">
          <div className="flex items-center gap-3">
            <span>
              <kbd className="rounded border border-slate-200 bg-white px-1 font-mono text-[10px]">
                ↑↓
              </kbd>{" "}
              Navigate
            </span>
            <span>
              <kbd className="rounded border border-slate-200 bg-white px-1 font-mono text-[10px]">
                ↵
              </kbd>{" "}
              Open
            </span>
            <span>
              <kbd className="rounded border border-slate-200 bg-white px-1 font-mono text-[10px]">
                /
              </kbd>{" "}
              Skills
            </span>
          </div>
          {searchCapabilities.enabled && (
            <span className="text-[10px] text-slate-400">
              Tip: Press <kbd className="font-mono">⌘/Ctrl+↵</kbd> to run {searchCapabilities.display_name} directly
            </span>
          )}
        </div>
      </div>
    </div>
  );
}
