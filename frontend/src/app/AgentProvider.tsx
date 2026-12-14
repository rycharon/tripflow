/**
 * CopilotKit 与 AG-UI 接入层：
 * 创建指向后端 `/api/agui` 的 HttpAgent 实例，并通过 CopilotKitContext 向下层 hook 暴露 `tripflow` 智能体。
 */
import { useState, type ReactNode } from "react";
import { HttpAgent } from "@ag-ui/client";
import { CopilotKitContext, CopilotKitCoreReact, EMPTY_SET } from "@copilotkit/react-core/v2/context";

export function AgentProvider({ children }: { children: ReactNode }) {
  const [remote] = useState(() => new HttpAgent({
    agentId: "tripflow",
    url: new URL("/api/agui", location.origin).href,
    threadId: crypto.randomUUID(),
  }));
  // 本地工作台采用自管直连方式（官方标注仅限本地演示使用，生产部署需另配运行时与鉴权）。
  const [copilotkit] = useState(() => new CopilotKitCoreReact({ agents__unsafe_dev_only: { tripflow: remote } }));
  return <CopilotKitContext.Provider value={{ copilotkit, executingToolCallIds: EMPTY_SET, showIntelligenceIndicator: false }}>{children}</CopilotKitContext.Provider>;
}
