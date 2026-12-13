"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";

import { api, streamUrl } from "./api";
import type { Actor, AuditEvent, Meta } from "./types";

interface Session {
  actor: Actor | null;
  setActorId: (id: string) => void;
  meta: Meta | null;
  metaError: string | null;
  client: ReturnType<typeof api>;
  can: (permission: string) => boolean;
  connected: boolean;
  /** Subscribe to every committed audit event (one shared SSE connection). */
  subscribe: (fn: (e: AuditEvent) => void) => () => void;
}

const Ctx = createContext<Session | null>(null);
const STORAGE_KEY = "aops.actor";
const DEFAULT_ACTOR = "omar.operator";

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [actorId, setActorIdState] = useState<string>(DEFAULT_ACTOR);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [metaError, setMetaError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const listeners = useRef(new Set<(e: AuditEvent) => void>());

  useEffect(() => {
    const stored = window.localStorage.getItem(STORAGE_KEY);
    if (stored) setActorIdState(stored);
  }, []);

  const setActorId = useCallback((id: string) => {
    window.localStorage.setItem(STORAGE_KEY, id);
    setActorIdState(id);
  }, []);

  const client = useMemo(() => api(actorId), [actorId]);

  useEffect(() => {
    client
      .meta()
      .then((m) => {
        setMeta(m);
        setMetaError(null);
      })
      .catch((e: Error) => setMetaError(e.message));
  }, [client]);

  // One live connection for the whole app; the browser reconnects with Last-Event-ID on its own.
  useEffect(() => {
    const es = new EventSource(streamUrl(actorId));
    es.onopen = () => setConnected(true);
    es.onerror = () => setConnected(false);
    es.addEventListener("audit", (msg) => {
      const event = JSON.parse((msg as MessageEvent).data) as AuditEvent;
      listeners.current.forEach((fn) => fn(event));
    });
    return () => es.close();
  }, [actorId]);

  const subscribe = useCallback((fn: (e: AuditEvent) => void) => {
    listeners.current.add(fn);
    return () => {
      listeners.current.delete(fn);
    };
  }, []);

  const actor = meta?.actors.find((a) => a.id === actorId) ?? null;
  const can = useCallback(
    (permission: string) => (actor && meta ? (meta.roles[actor.role] ?? []).includes(permission) : false),
    [actor, meta],
  );

  return (
    <Ctx.Provider value={{ actor, setActorId, meta, metaError, client, can, connected, subscribe }}>
      {children}
    </Ctx.Provider>
  );
}

export function useSession(): Session {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useSession outside SessionProvider");
  return ctx;
}

/** Re-run `load` whenever a matching live event arrives (coalesced to one call per frame burst). */
export function useLiveReload(load: () => void, filter: (e: AuditEvent) => boolean = () => true) {
  const { subscribe } = useSession();
  const loadRef = useRef(load);
  const filterRef = useRef(filter);
  loadRef.current = load;
  filterRef.current = filter;
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | null = null;
    const unsub = subscribe((e) => {
      if (!filterRef.current(e)) return;
      if (timer) return;
      timer = setTimeout(() => {
        timer = null;
        loadRef.current();
      }, 150);
    });
    return () => {
      unsub();
      if (timer) clearTimeout(timer);
    };
  }, [subscribe]);
}
