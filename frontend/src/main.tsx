import { createRoot } from "react-dom/client";
import { AgentProvider } from "./app/AgentProvider";
import { Workbench } from "./app/Workbench";
import "./styles/workbench.css";

createRoot(document.getElementById("root")!).render(<AgentProvider><Workbench /></AgentProvider>);
