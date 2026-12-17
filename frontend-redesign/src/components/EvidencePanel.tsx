import { ArrowRight, Check, CheckCircle2, ChevronRight, CircleAlert, ExternalLink, FileText, Link2, Pencil, ShieldCheck, X } from 'lucide-react';
import type { Citation, DraftSection, Material } from '../data';
import { defaultIssues } from '../features/evidence';
import { Button, EmptyState, Tag } from './ui';

export function EvidencePanel({ section, materials, citation, tab, onTab, onFixIssue, onResolvePlaceholder, fixedIssueIds, onMaterials, onClose }: {
  section: DraftSection;
  materials: Material[];
  citation?: Citation;
  tab: 'evidence' | 'issues';
  onTab: (tab: 'evidence' | 'issues') => void;
  onFixIssue: (id: string) => void;
  onResolvePlaceholder: (value: string) => void;
  fixedIssueIds: string[];
  onMaterials: () => void;
  onClose: () => void;
}) {
  const material = materials.find((item) => item.id === citation?.documentId) ?? materials[1];
  const paragraph = material.paragraphs.find((item) => item.reference === citation?.page) ?? material.paragraphs[0];
  const pendingCount = defaultIssues.filter((issue) => !fixedIssueIds.includes(issue.id)).length;

  return <aside className="evidence-panel" aria-label="材料依据与事实核对">
    <div className="inspector-tabs"><button className={tab === 'evidence' ? 'active' : ''} onClick={() => onTab('evidence')}>材料依据{section.citations.length > 0 && <span>{section.citations.length}</span>}</button><button className={tab === 'issues' ? 'active' : ''} onClick={() => onTab('issues')}>待核对{pendingCount > 0 && <span className="warning-count">{pendingCount}</span>}</button><button className="inspector-close" onClick={onClose} aria-label="关闭依据面板"><X size={16} /></button></div>
    {tab === 'evidence' ? <div className="inspector-content">
      {citation ? <>
        <div className="source-document-label"><span className={`file-icon file-${material.type.toLowerCase()}`}>{material.type === 'PDF' ? 'P' : 'W'}</span><div><strong>{material.name}</strong><span>{material.detail}</span></div></div>
        <div className="source-page-heading"><span>原文定位</span><Tag tone="blue">{citation.page}</Tag></div>
        <div className="source-quote"><span className="quote-mark">“</span><blockquote>{paragraph.text}</blockquote><div className="quote-reference">{citation.page}<span>·</span>已确认入库</div></div>
        <div className="source-divider"><span>与正文的关系</span></div>
        <div className="citation-usage"><span className="usage-icon"><Link2 size={15} /></span><p>{citation.note}</p></div>
        {section.id === 'method' && citation.id === 'c-method' && <div className="comparison-box"><div className="comparison-title"><CircleAlert size={15} /><span>注意事实进度</span></div><div className="comparison-item"><span>材料原文</span><del>拟访谈三位食堂管理人员</del></div><div className="comparison-item"><span>当前正文</span><strong>已访谈三位食堂管理人员</strong></div><p>计划不能作为已发生事实的依据。建议保留“拟访谈”，或在完成访谈后上传记录。</p></div>}
        <Button className="view-source-button" onClick={onMaterials}>在材料库中查看原文<ExternalLink size={14} /></Button>
        <div className="source-bottom-note"><ShieldCheck size={14} />引用只证明原文存在，不代表观点成立。</div>
      </> : <EmptyState icon={<Link2 size={28} />} title="这一章还没有引用" description="先在材料库确认相关原件，再回到正文补充依据。"><Button onClick={onMaterials}>前往材料库<ArrowRight size={15} /></Button></EmptyState>}
      {section.citations.length > 1 && <div className="other-citations"><h3>本章其他依据</h3>{section.citations.filter((item) => item.id !== citation?.id).map((item) => <div className="other-citation" key={item.id}><FileText size={15} /><div><strong>{materials.find((doc) => doc.id === item.documentId)?.name}</strong><span>{item.page}</span></div><ChevronRight size={14} /></div>)}</div>}
    </div> : <div className="inspector-content issues-content"><div className="issue-intro"><h3>先核对，再保存。</h3><p>把事实和写作建议分开。只列出需要你确认的地方。</p></div>{defaultIssues.map((issue) => <article key={issue.id} className={`issue-card ${fixedIssueIds.includes(issue.id) ? 'resolved' : ''}`}><header><span className={`issue-icon ${issue.severity}`} >{fixedIssueIds.includes(issue.id) ? <Check size={15} /> : issue.severity === 'risk' ? <CircleAlert size={15} /> : <Pencil size={15} />}</span><div><h4>{issue.title}</h4><Tag tone={fixedIssueIds.includes(issue.id) ? 'blue' : 'warning'}>{fixedIssueIds.includes(issue.id) ? '已处理' : issue.severity === 'risk' ? '事实偏差' : '信息缺失'}</Tag></div></header><p>{issue.detail}</p>{!fixedIssueIds.includes(issue.id) && issue.id === 'interview-progress' && <><blockquote>{issue.sourceQuote}</blockquote><Button variant="primary" onClick={() => onFixIssue(issue.id)}><CheckCircle2 size={15} />改回「拟访谈」</Button></>}{!fixedIssueIds.includes(issue.id) && issue.id === 'team-members' && <Button onClick={() => onResolvePlaceholder('负责人：林同学；成员分工：问卷设计、访谈整理与数据分析。请在提交前核对姓名与分工。')}><Pencil size={14} />补充团队信息</Button>}</article>)}<div className="issue-privacy"><ShieldCheck size={16} /><p>所有核对建议仅供你参考，不会自动修改已确认的项目事实。</p></div></div>}
  </aside>;
}
