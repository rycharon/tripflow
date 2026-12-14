/** 与后端 Pydantic 契约一一对应的前端 TypeScript 类型定义（行程、运行、多 Agent 候选、上下文指标与记忆）。 */
export interface Coordinate { lng: number; lat: number }
export interface Place extends Coordinate { poi_id: string; name: string }
export interface Stop extends Place {
  arrival_time: string; visit_start_time: string; departure_time: string; commute_from_prev_min: number;
}
export interface DayPlan {
  day_index: number; date: string; stops: Stop[]; total_commute_min: number; return_time: string;
}
export interface DayChange { before_day: DayPlan; after_day: DayPlan }
export interface Proposal extends DayChange { additional_days?: DayChange[] }
export interface Budget {
  limit: string | null; known_total: string; estimated_total: string; needs_confirmation: boolean;
  known_over_limit: boolean; missing_items: string[];
}
export interface Trip {
  intent: {
    destination: string; days: number; start_date: string; transport_mode: string; lodging: Place;
    must_visit_poi_ids: string[];
  };
  days: DayPlan[]; budget: Budget;
}
export interface Trace {
  step: number; kind: string; status: string; duration_ms: number; summary: string; tool_name: string | null;
  agent?: "planner" | "attractions" | "lodging" | "memory";
  task_id?: string | null;
  tool_input?: Record<string, unknown> | null;
  tool_output?: Record<string, unknown> | null;
  tokens?: number | null;
  parallel_group?: string | null;
}
export interface CandidateEvidence extends Place {
  address?: string; reason: string; missing_fields: string[];
  evidence: { source: string; fields?: string[]; checked_on?: string | null }[];
}
export interface SpecialistResult {
  task_id: string; role: "attractions" | "lodging"; purpose?: string;
  status: string; candidates: CandidateEvidence[]; issues?: string[]; steps_used: number;
}
export interface PreferenceRecord {
  value: unknown; source_quote: string; source_thread_id: string;
}
export interface PreferenceChange {
  field: string; operation: "set" | "delete"; value?: unknown; source_quote: string;
}
export interface ContextMetrics {
  raw_tokens?: number;
  final_tokens?: number;
  compaction_ratio?: number;
  compacted_items?: number;
  window_size?: number;
  output_reserve?: number;
  summary_through?: number;
  budget_tokens?: number;
}
export interface Run {
  run_id: string; kind: string; status: string;
  pending: { type: string; request_id: string; message: string; candidates?: CandidateEvidence[] } | null;
  tasks?: SpecialistResult[];
  proposal: Proposal | null; trace: Trace[]; issues: { code: string; message: string }[];
  disruption: { type: string; affected_day: number; destination_day?: number; target_poi_id?: string } | null;
  applied_preferences?: Record<string, PreferenceRecord>;
  preference_changes?: PreferenceChange[];
  preference_errors?: string[];
  repair_rounds?: number;
  context_metrics?: ContextMetrics;
}
export interface Snapshot {
  thread_id: string; user_id?: string; version: number; trip: Trip | null; run: Run;
  state_revision?: number; schema_version?: number; workflow_version?: string;
  messages?: { role: string; content: string }[];
}
export interface Demo {
  example_message: string; examples: Record<string, string>; places: Place[]; city_places: Record<string, Place[]>;
  lodging_examples?: Record<string, string>;
  map: { key: string; service_host: string } | null;
}
export interface Health { status: string; model: string; map_provider: string }
export interface LiveTraceItem {
  id: string;
  kind: string;
  agent: string;
  summary: string;
  status: string;
  tool_name?: string | null;
  parallel_group?: string | null;
  tokens?: number | null;
  candidates?: CandidateEvidence[];
  changes?: PreferenceChange[];
  errors?: string[];
  context_metrics?: ContextMetrics;
}
export interface Reply { action: string; text?: string; candidate_id?: string }
