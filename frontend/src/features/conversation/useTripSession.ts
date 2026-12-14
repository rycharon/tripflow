/**
 * TripFlow AI-Native 会话 Hook：
 * - 直接通过 CopilotKit / AG-UI (`POST /api/agui`) 消费 LangGraph `astream(updates + custom)` 实时事件；
 * - 在 localStorage 与 URL `?trip=` 中持久化当前 thread_id；
 * - 通过 `state_revision` 单调递增校验快照一致性。
 */
import { useEffect, useRef, useState } from "react";
import { useAgent } from "@copilotkit/react-core/v2/headless";
import { api, ApiError, readStored, tripPath, writeStored } from "../../lib/api";
import type { Demo, Health, LiveTraceItem, Reply, Snapshot } from "../../types";

const activeKey = "tripflow.active-trip";
const userKey = "tripflow.user-id";

export function useTripSession() {
  const { agent, isReady } = useAgent({ agentId: "tripflow" });
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [userId, setUserId] = useState<string>(() => readStored(userKey)?.trim() || "default");
  const [health, setHealth] = useState<Health | null>(null);
  const [demo, setDemo] = useState<Demo | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [liveTraces, setLiveTraces] = useState<LiveTraceItem[]>([]);
  const [activeNode, setActiveNode] = useState<string | null>(null);

  const current = useRef<Snapshot | null>(null);
  const initialized = useRef(false);
  const mounted = useRef(true);
  const epoch = useRef(0);

  function rememberThread(thread: string) {
    writeStored(activeKey, thread);
    const url = new URL(location.href);
    url.searchParams.set("trip", thread);
    history.replaceState(null, "", url);
  }

  function accept(next: Snapshot) {
    if (!mounted.current) return;
    const previous = current.current;
    if (previous?.thread_id === next.thread_id && (next.state_revision ?? 0) < (previous.state_revision ?? 0)) {
      return;
    }
    current.current = next;
    setSnapshot(next);
    if (next.user_id) {
      setUserId(next.user_id);
      writeStored(userKey, next.user_id);
    }
    agent.threadId = next.thread_id;
    agent.setState(next);
    rememberThread(next.thread_id);
  }

  useEffect(() => {
    if (!isReady || initialized.current) return;
    initialized.current = true;
    async function initialize() {
      try {
        const [activeHealth, examples] = await Promise.all([api<Health>("/api/health"), api<Demo>("/api/examples")]);
        if (!mounted.current) return;
        setHealth(activeHealth);
        setDemo(examples);
        const explicit = new URLSearchParams(location.search).get("trip");
        const id = explicit || readStored(activeKey);
        if (id) {
          try {
            accept(await api<Snapshot>(tripPath(id) + "/state"));
          } catch (failure) {
            if (failure instanceof ApiError && failure.status === 404) {
              writeStored(activeKey, null);
            } else {
              throw failure;
            }
          }
        }
      } catch (failure) {
        if (mounted.current) setError(failure instanceof Error ? failure.message : "连接服务失败。");
      } finally {
        if (mounted.current) setBusy(false);
      }
    }
    void initialize();
  }, [isReady]);

  useEffect(() => () => {
    mounted.current = false;
    agent.abortRun();
  }, [agent]);

  async function execute(action: "create" | "replan" | "resume", text = "", response?: Reply) {
    if (busy || !isReady) return;
    const generation = ++epoch.current;
    const before = current.current;
    const props: Record<string, unknown> = { action };
    if (action === "create") props.user_id = userId;
    if (action !== "create" && before) props.expected_version = before.version;
    if (action === "resume" && before?.run.pending) {
      Object.assign(props, {
        run_id: before.run.run_id,
        request_id: before.run.pending.request_id,
        response,
      });
    }

    setBusy(true);
    setError("");
    setLiveTraces([]);
    setActiveNode(null);
    agent.threadId = action === "create" ? crypto.randomUUID() : before!.thread_id;
    agent.setMessages(text ? [{ id: crypto.randomUUID(), role: "user", content: text }] : []);

    try {
      await agent.runAgent(
        { forwardedProps: props },
        {
          onCustomEvent: ({ event }) => {
            if (!mounted.current || epoch.current !== generation) return;
            if (event.name === "tripflow.node") {
              const value = event.value as { node?: string };
              if (value.node) setActiveNode(value.node);
            } else if (event.name === "tripflow.trace") {
              const payload = event.value as Record<string, unknown>;
              const item: LiveTraceItem = {
                id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
                kind: String(payload.kind ?? "trace"),
                agent: String(payload.agent ?? "planner"),
                summary: String(payload.summary ?? ""),
                status: String(payload.status ?? "running"),
                tool_name: (payload.tool_name as string | null) ?? null,
                parallel_group: (payload.parallel_group as string | null) ?? null,
                tokens: typeof payload.tokens === "number" ? payload.tokens : null,
                candidates: Array.isArray(payload.candidates) ? payload.candidates : undefined,
                changes: Array.isArray(payload.changes) ? payload.changes : undefined,
                errors: Array.isArray(payload.errors) ? payload.errors : undefined,
                context_metrics:
                  payload.context_metrics && typeof payload.context_metrics === "object"
                    ? (payload.context_metrics as LiveTraceItem["context_metrics"])
                    : undefined,
              };
              setLiveTraces((prev) => [...prev.slice(-24), item]);
            }
          },
          onStateSnapshotEvent: ({ event }) => {
            if (mounted.current && epoch.current === generation && event.snapshot) {
              accept(event.snapshot as Snapshot);
            }
          },
          onRunErrorEvent: ({ event }) => {
            if (mounted.current && epoch.current === generation) {
              setError(event.message || "执行请求失败。");
            }
          },
        },
      );
    } catch (failure) {
      if (mounted.current && epoch.current === generation) {
        setError(failure instanceof Error ? failure.message : "连接实时执行流失败。");
      }
    } finally {
      if (mounted.current && epoch.current === generation) {
        setBusy(false);
        setActiveNode(null);
      }
    }
  }

  function send(message: string) {
    const state = current.current;
    if (state?.run.pending?.type === "clarification") {
      return execute("resume", "", { action: "answer", text: message });
    }
    if (state?.run.pending) return;
    return execute(state?.trip ? "replan" : "create", message);
  }

  function respond(action: string) {
    return execute("resume", "", { action });
  }

  function selectLodging(candidateId: string) {
    return execute("resume", "", { action: "select", candidate_id: candidateId });
  }

  async function refresh() {
    if (!current.current) return;
    setError("");
    try {
      const next = await api<Snapshot>(tripPath(current.current.thread_id) + "/state");
      accept(next);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "刷新状态失败。");
    }
  }

  function newTrip() {
    if (busy) return;
    epoch.current += 1;
    current.current = null;
    setSnapshot(null);
    setLiveTraces([]);
    setActiveNode(null);
    setError("");
    writeStored(activeKey, null);
    const url = new URL(location.href);
    url.searchParams.delete("trip");
    history.replaceState(null, "", url);
  }

  function switchUser(nextUserId: string) {
    if (busy) return;
    const cleaned = nextUserId.trim().slice(0, 64) || "default";
    setUserId(cleaned);
    writeStored(userKey, cleaned);
    if (current.current && (current.current.user_id || "default") !== cleaned) {
      newTrip();
    }
  }

  return {
    snapshot,
    userId,
    health,
    demo,
    busy,
    error,
    liveTraces,
    activeNode,
    send,
    respond,
    selectLodging,
    refresh,
    newTrip,
    switchUser,
  };
}
