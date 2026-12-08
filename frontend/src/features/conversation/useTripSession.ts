import { useCallback, useEffect, useRef, useState } from "react";
import { useAgent } from "@copilotkit/react-core/v2/headless";
import { api, ApiError, readStored, tripPath, writeStored } from "../../lib/api";
import type { Demo, Health, Operation, Reply, Snapshot } from "../../types";

const activeKey = "tripflow.active-trip";
const operationKey = "tripflow.active-operation";

export function useTripSession() {
  const { agent, isReady } = useAgent({ agentId: "tripflow" });
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [demo, setDemo] = useState<Demo | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [operation, setOperation] = useState<Operation | null>(null);
  const operationId = useRef<string | null>(null);
  const current = useRef<Snapshot | null>(null);
  const initialized = useRef(false);

  const releaseOperation = useCallback(() => {
    operationId.current = null;
    writeStored(operationKey, null);
    setOperation(null);
  }, []);

  const accept = useCallback((next: Snapshot) => {
    if (current.current?.thread_id === next.thread_id && (next.state_revision ?? 0) < (current.current.state_revision ?? 0)) return;
    current.current = next;
    setSnapshot(next);
    agent.threadId = next.thread_id;
    writeStored(activeKey, next.thread_id);
    const url = new URL(location.href);
    url.searchParams.set("trip", next.thread_id);
    history.replaceState(null, "", url);
  }, [agent]);

  const readOperation = useCallback(async (id: string) => {
    let result: Operation;
    try { result = await api<Operation>("/api/operations/" + encodeURIComponent(id)); }
    catch (failure) {
      if (failure instanceof ApiError && failure.status === 404 && operationId.current === id) releaseOperation();
      throw failure;
    }
    if (operationId.current !== id) return result;
    setOperation(result);
    if (result.snapshot) accept(result.snapshot);
    const recoverable = result.can_recover === true || ["interrupted", "recoverable"].includes(result.status);
    const finished = !recoverable && ["completed", "failed", "cancelled"].includes(result.status);
    setBusy(!finished && !recoverable);
    if (finished) {
      releaseOperation();
      if (result.error) setError(typeof result.error === "string" ? result.error : result.error.message ?? "本次操作未完成。");
    }
    return result;
  }, [accept, releaseOperation]);

  useEffect(() => {
    if (!isReady || initialized.current) return;
    initialized.current = true;
    async function initialize() {
      try {
        const [activeHealth, examples] = await Promise.all([api<Health>("/api/health"), api<Demo>("/api/demo")]);
        setHealth(activeHealth);
        setDemo(examples);
        const explicit = new URLSearchParams(location.search).get("trip");
        const stored = readStored(operationKey);
        if (stored) {
          try {
            const saved = await api<Operation>("/api/operations/" + encodeURIComponent(stored));
            if (!explicit || saved.thread_id === explicit) {
              operationId.current = stored;
              await readOperation(stored);
              return;
            }
            releaseOperation();
          } catch (failure) {
            if (!(failure instanceof ApiError && failure.status === 404)) throw failure;
            releaseOperation();
          }
        }
        const id = explicit || readStored(activeKey);
        if (id) {
          try { accept(await api<Snapshot>(tripPath(id) + "/state")); }
          catch (failure) {
            if (failure instanceof ApiError && failure.status === 404) writeStored(activeKey, null);
            throw failure;
          }
        }
      } catch (failure) {
        setError(failure instanceof Error ? failure.message : "连接服务失败。");
        setBusy(false);
      } finally {
        if (!operationId.current) setBusy(false);
      }
    }
    void initialize();
  }, [isReady, accept, readOperation, releaseOperation]);

  useEffect(() => {
    if (!operationId.current || !busy) return;
    const timer = window.setInterval(() => {
      const id = operationId.current;
      if (id) void readOperation(id).catch((failure: Error) => { setError(failure.message); setBusy(false); });
    }, 1500);
    return () => clearInterval(timer);
  }, [busy, operation, readOperation]);

  async function execute(action: "create" | "replan" | "resume", text = "", response?: Reply) {
    if (busy || !isReady || operationId.current) return;
    const before = current.current;
    const id = crypto.randomUUID();
    const props: Record<string, unknown> = { action, operation_id: id };
    if (action !== "create" && before) props.expected_version = before.version;
    if (action === "resume" && before?.run.pending) {
      Object.assign(props, { run_id: before.run.run_id, request_id: before.run.pending.request_id, response });
    }
    operationId.current = id;
    writeStored(operationKey, id);
    setBusy(true);
    setError("");
    setOperation(null);
    agent.threadId = action === "create" ? crypto.randomUUID() : before!.thread_id;
    agent.setMessages(text ? [{ id: crypto.randomUUID(), role: "user", content: text }] : []);
    let streamFailure = "";
    try {
      await agent.runAgent({ forwardedProps: props }, {
        onRunErrorEvent: ({ event }) => { streamFailure = event.message; },
        onStateSnapshotEvent: ({ event }) => {
          const state = event.snapshot as Snapshot;
          if (state?.thread_id && operationId.current === id) accept(state);
        },
      });
      const state = agent.state as Snapshot;
      if (state?.thread_id && operationId.current === id) accept(state);
      await readOperation(id);
      if (streamFailure) setError(streamFailure);
    } catch (failure) {
      try { await readOperation(id); }
      catch { setBusy(false); setError(failure instanceof Error ? failure.message : "连接中断，请重新连接本次操作。"); }
    }
  }

  function send(message: string) {
    const state = current.current;
    if (state?.run.pending?.type === "clarification") return execute("resume", "", { action: "answer", text: message });
    if (state?.run.pending) return;
    return execute(state?.trip ? "replan" : "create", message);
  }
  function respond(action: string) { return execute("resume", "", { action }); }
  function selectLodging(candidateId: string) { return execute("resume", "", { action: "select", candidate_id: candidateId }); }
  async function refresh() {
    setError("");
    try {
      if (operationId.current) await readOperation(operationId.current);
      else if (current.current) accept(await api<Snapshot>(tripPath(current.current.thread_id) + "/state"));
    } catch (failure) { setError((failure as Error).message); }
  }
  async function recover() {
    if (!operationId.current) return;
    setBusy(true);
    setError("");
    try {
      const id = operationId.current;
      await api<Operation>("/api/operations/" + encodeURIComponent(id) + "/recover", {});
      await readOperation(id);
    } catch (failure) { setBusy(false); setError((failure as Error).message); }
  }
  function newTrip() {
    if (busy || operationId.current) return;
    current.current = null;
    setSnapshot(null);
    setOperation(null);
    setError("");
    writeStored(activeKey, null);
    const url = new URL(location.href);
    url.searchParams.delete("trip");
    history.replaceState(null, "", url);
  }

  return { snapshot, health, demo, busy, error, operation, send, respond, selectLodging, refresh, recover, newTrip };
}
