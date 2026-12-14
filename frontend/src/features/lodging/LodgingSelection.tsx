/** 住宿选择卡片组件：展示住宿推荐 Agent 核验后的候选门店、价格/房态提示与来源链接。 */
import type { CandidateEvidence } from "../../types";

export function LodgingSelection({ candidates, blocked, select, cancel }: {
  candidates: CandidateEvidence[]; blocked: boolean;
  select: (candidateId: string) => Promise<void>; cancel: () => Promise<void>;
}) {
  return <div id="lodging-selection" className="lodging-selection">
    {candidates.map((candidate) => <article key={candidate.poi_id} className="lodging-candidate" data-candidate={candidate.poi_id}>
      <h3>{candidate.name}</h3>
      {candidate.address && <p className="lodging-address">{candidate.address}</p>}
      <p>{candidate.reason}</p>
      <p className="lodging-availability">价格与房态待核实</p>
      <CandidateSources evidence={candidate.evidence} />
      <button type="button" className="button primary" disabled={blocked}
        aria-label={`选择${candidate.name}`} onClick={() => void select(candidate.poi_id)}>选择此住宿</button>
    </article>)}
    <button type="button" className="button text-button" disabled={blocked} onClick={() => void cancel()}>取消本次规划</button>
  </div>;
}

function CandidateSources({ evidence }: { evidence: CandidateEvidence["evidence"] }) {
  const sources = evidence.map((item) => item.source).filter((source, index, items) => items.indexOf(source) === index);
  const labels: Record<string, string> = { amap: "高德地点查询", catalog: "已核对资料" };
  return <div className="service-links lodging-sources">{sources.map((source) => {
    let url: URL;
    try { url = new URL(source); } catch { return <span key={source}>来源 · {labels[source] ?? source}</span>; }
    if (!["http:", "https:"].includes(url.protocol)) return <span key={source}>来源待核实</span>;
    return <a key={source} href={url.href} target="_blank" rel="noopener noreferrer">查看信息来源</a>;
  })}</div>;
}
