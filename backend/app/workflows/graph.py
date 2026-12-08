"""Compose the stable planning and replanning checkpoint graph."""

from langgraph.graph import START, StateGraph

from backend.app.services.replanning import ReplanData
from backend.app.schemas.workflow import WorkflowState
from backend.app.workflows.nodes.planning import PlanningNodes
from backend.app.workflows.nodes.replanning import ReplanningNodes
from backend.app.workflows.nodes.approval import ApprovalNodes
from backend.app.workflows.nodes.supervision import SupervisionNodes
from backend.app.agents.planner.supervisor import PlanningSupervisor
from backend.app.agents.attractions.agent import AttractionAgent
from backend.app.agents.lodging.agent import LodgingAgent


def build_graph(checkpointer, open_tools, initial_model, replan_model, *, fixture: bool, step_limit: int,
                specialist_client=None, agent_step_limit=24):
    data = ReplanData(fixture)
    coordinator = SupervisionNodes(open_tools, initial_model, PlanningSupervisor(specialist_client),
        AttractionAgent(open_tools, specialist_client), LodgingAgent(open_tools, specialist_client),
        step_limit=step_limit, agent_step_limit=agent_step_limit)
    planning = PlanningNodes(open_tools, initial_model, coordinator)
    replanning = ReplanningNodes(data, open_tools, replan_model, step_limit, coordinator)
    approval = ApprovalNodes(data)
    graph = StateGraph(WorkflowState)
    for name, node in (
        ("plan", planning.plan),
        ("parse_replan", replanning.parse_replan),
        ("decide", replanning.decide),
        ("tool", replanning.call_tool),
        ("solve", replanning.solve),
        ("move", replanning.move),
        ("wait", approval.wait),
        ("commit", approval.commit),
        ("supervise", coordinator.supervise),
        ("schedule", coordinator.schedule),
        ("research", replanning.research),
    ):
        graph.add_node(name, node)
    graph.add_conditional_edges(
        START,
        lambda state: "plan" if state["run"]["kind"] == "plan" else "parse_replan",
        ["plan", "parse_replan"],
    )
    return graph.compile(checkpointer)
