/** 应用挂载入口：装配 CopilotKit AgentProvider 与工作台根组件 Workbench。 */
import { createRoot } from "react-dom/client";
import { AgentProvider } from "./app/AgentProvider";
import { Workbench } from "./app/Workbench";
import "./styles/workbench.css";

createRoot(document.getElementById("root")!).render(<AgentProvider><Workbench /></AgentProvider>);
