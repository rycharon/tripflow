"""Six durable nodes; the main Agent chooses investigations and writes itinerary drafts."""

from langgraph.graph import START, StateGraph

from backend.app.agents.planner.agent import PlannerAgent
from backend.app.agents.attractions.agent import AttractionAgent
from backend.app.agents.lodging.agent import LodgingAgent
from backend.app.schemas.workflow import WorkflowState
from backend.app.services.itineraries import ItineraryService
from backend.app.services.replanning import ReplanData
from backend.app.workflows.nodes.approval import ApprovalNodes
from backend.app.workflows.nodes.supervision import PlanningWorkflow


def build_graph(checkpointer, open_tools, initial_model, replan_model, *, step_limit: int,
                specialist_client=None, agent_step_limit=24, settings=None, planner_model=None):
    data = ReplanData(settings=settings)
    service = ItineraryService(data, open_tools, settings)
    workflow = PlanningWorkflow(service, initial_model, replan_model,
        planner_model or PlannerAgent(specialist_client, settings),
        AttractionAgent(open_tools, specialist_client, settings=settings),
        LodgingAgent(open_tools, specialist_client, settings=settings),
        step_limit=step_limit, agent_step_limit=agent_step_limit, settings=settings)
    approval = ApprovalNodes(service, settings=settings, client=specialist_client)
    graph = StateGraph(WorkflowState)
    for name, node in (("collect", workflow.collect), ("planner", workflow.planner),
                       ("execute", workflow.execute), ("validate", workflow.validate),
                       ("wait", approval.wait), ("commit", approval.commit)):
        graph.add_node(name, workflow.context_node(node) if name in ("collect", "planner", "execute") else node)
    graph.add_edge(START, "collect")
    return graph.compile(checkpointer)
