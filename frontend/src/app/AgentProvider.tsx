import { useState, type ReactNode } from "react";
import { HttpAgent } from "@ag-ui/client";
import { CopilotKitContext, CopilotKitCoreReact, EMPTY_SET } from "@copilotkit/react-core/v2/context";

export function AgentProvider({ children }: { children: ReactNode }) {
  const [remote] = useState(() => new HttpAgent({
    agentId: "tripflow",
    url: new URL("/api/agui", location.origin).href,
    threadId: crypto.randomUUID(),
  }));
  const [copilotkit] = useState(() => new CopilotKitCoreReact({ agents__unsafe_dev_only: { tripflow: remote } }));
  return <CopilotKitContext.Provider value={{ copilotkit, executingToolCallIds: EMPTY_SET, showIntelligenceIndicator: false }}>{children}</CopilotKitContext.Provider>;
}
