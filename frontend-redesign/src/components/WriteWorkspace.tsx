import { ArrowLeft, ArrowRight, Check, ChevronDown, ChevronRight, CircleAlert, FileCheck2, Link2, LoaderCircle, Pencil, RefreshCw, Save, ShieldCheck, Sparkles } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { Citation, DraftSection, Material, Project } from '../data';
import { citationForSentence } from '../data';
import { Button } from '../components/ui';
import { EvidencePanel } from './EvidencePanel';

export function WriteWorkspace({ project, sections, materials, activeSectionId, onSelectSection, onChangeSection, onSaveSection, onFixIssue, onResolvePlaceholder, fixedIssueIds, onMaterials, onDelivery, notify }: {
  project: Project;
  sections: DraftSection[];
  materials: Material[];
  activeSectionId: string;
  onSelectSection: (id: string) => void;
  onChangeSection: (id: string, content: string) => void;
  onSaveSection: (id: string) => void;
  onFixIssue: (id: string) => void;
  onResolvePlaceholder: (value: string) => void;
  fixedIssueIds: string[];
  onMaterials: () => void;
  onDelivery: () => void;
  notify: (text: string, detail?: string) => void;
}) {
  const section = sections.find((item) => item.id === activeSectionId) ?? sections[0];
  const sectionIndex = sections.findIndex((item) => item.id === section.id);
  const [evidenceOpen, setEvidenceOpen] = useState(true);
  const [activeCitationId, setActiveCitationId] = useState('c-method');
  const [inspectorTab, setInspectorTab] = useState<'evidence' | 'issues'>('evidence');
  const [generating, setGenerating] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const activeCitation = section.citations.find((citation) => citation.id === activeCitationId);
  const issueFixed = fixedIssueIds.includes('interview-progress');
  const pendingIssueCount = (issueFixed ? 0 : 1) + (fixedIssueIds.includes('team-members') ? 0 : 1);

  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, []);

  function selectSection(id: string) {
    if (timer.current) clearTimeout(timer.current);
    setGenerating(false);
    onSelectSection(id);
    const target = sections.find((item) => item.id === id);
    setActiveCitationId(target?.citations[0]?.id ?? '');
    setEvidenceOpen(true);
  }

  function selectCitation(citation: Citation) {
    setActiveCitationId(citation.id);
    setInspectorTab('evidence');
    setEvidenceOpen(true);
  }

  function generateOutline() {
    setGenerating(true);
    timer.current = setTimeout(() => {
      setGenerating(false);
      notify('示例建议已生成', '原型不会调用模型，也不会替换你确认过的正文。');
    }, 1000);
  }

  return <>
    <div className="write-heading page-heading">
      <div className="heading-breadcrumb"><span>撰写与核对</span><ChevronRight size={13} /><span>{section.title}</span></div>
      <div className="project-heading-row"><div><div className="project-category"><span className="category-symbol">↗</span>{project.category}<span className="category-divider" />{project.year} 年度</div><h1>{project.title}</h1><p>{project.school}<span>·</span>项目编号暂未填写<span>·</span><button onClick={onMaterials}>学校申报通知已确认</button></p></div><Button onClick={onDelivery} className="header-export">检查并导出<ArrowRight size={16} /></Button></div>
      <div className="project-status-row"><div className="outline-progress"><span className="progress-track"><i style={{ width: `${sectionIndex === sections.length - 1 ? 100 : 66}%` }} /></span><span>目录已确认</span><span className="status-separator">/</span><span>{sections.filter((item) => item.status === 'saved').length} / {sections.length} 章节已保存</span></div><button className="outline-settings" onClick={() => notify('目录已在示例项目中确认', '章节内容与顺序可通过左侧目录切换。')}><FileCheck2 size={15} />查看目录<ChevronDown size={14} /></button></div>
    </div>
    <div className={`writing-layout ${evidenceOpen ? '' : 'evidence-closed'}`}>
      <aside className="chapter-outline">
        <div className="chapter-outline-heading"><span>申报书目录</span><button onClick={() => notify('目录共 6 章', '这是已确认的学校通用结构。')} aria-label="目录设置"><ChevronDown size={16} /></button></div>
        <nav aria-label="章节列表">{sections.map((item) => <button key={item.id} className={`chapter-item ${activeSectionId === item.id ? 'active' : ''}`} onClick={() => selectSection(item.id)}><span className="chapter-number">{item.number}</span><span className="chapter-name">{item.title}<small>{item.status === 'saved' ? '已保存' : item.status === 'review' && !issueFixed ? '有 1 处待核对' : item.status === 'empty' ? '待补充' : '编辑中'}</small></span>{item.status === 'saved' ? <span className="chapter-saved"><Check size={13} /></span> : item.status === 'review' && !issueFixed ? <span className="chapter-warning">1</span> : <span className="chapter-draft" />}</button>)}</nav>
        <div className="chapter-summary"><span><Link2 size={14} />引用与依据</span><strong>{sections.reduce((total, item) => total + item.citations.length, 0)}<small> 处</small></strong><p>所有引用都来自已确认材料</p><button onClick={onMaterials}>管理项目材料<ArrowRight size={14} /></button></div>
        <button className="chapter-add" onClick={() => notify('请先确认学校模板', '自定义章节功能将在接入真实目录后启用。')}>＋ 添加自定义章节</button>
      </aside>
      <section className="document-workspace" aria-label="章节正文编辑">
        <div className="document-toolbar"><div className="document-title"><span className="document-chapter-index">{section.number}</span><h2>{section.title}</h2></div><div className="document-actions"><span className={`save-indicator ${section.status === 'saved' ? 'is-saved' : ''}`}><span />{section.status === 'saved' ? '已保存到本机' : '有未保存修改'}</span><button className={`evidence-toggle ${evidenceOpen ? 'active' : ''}`} onClick={() => setEvidenceOpen(!evidenceOpen)} title={evidenceOpen ? '收起依据面板' : '查看材料依据'}><Link2 size={16} /><span>依据</span>{section.citations.length > 0 && <b>{section.citations.length}</b>}</button></div></div>
        <div className="document-scroll"><article className="paper-document">
          <div className="paper-meta"><span>{project.title}</span><span>{section.number} / {String(sections.length).padStart(2, '0')}</span></div>
          <h1>{section.title}</h1>
          <div className="paper-rule" />
          <div className="section-content" key={section.id}>{section.content.split('\n\n').map((paragraph, index) => <div className="paragraph-block" key={`${section.id}-${index}`}>
            <textarea value={paragraph} onChange={(event) => onChangeSection(section.id, section.content.split('\n\n').map((item, i) => i === index ? event.target.value : item).join('\n\n'))} aria-label={`${section.title}第 ${index + 1} 段`} rows={Math.max(2, Math.ceil(paragraph.length / 37))} spellCheck="false" />
            {citationForSentence[index] && section.citations.some((item) => item.id === citationForSentence[index]) && <button className={`inline-citation ${activeCitationId === citationForSentence[index] ? 'selected' : ''}`} onClick={() => selectCitation(section.citations.find((item) => item.id === citationForSentence[index])!)}><Link2 size={12} />{citationForSentence[index] === 'c-survey' ? '预调研问卷 · 第 3 页' : '访谈计划 · 第 1 页'}</button>}
            {section.id === 'method' && index === 1 && !issueFixed && <button className="fact-warning" onClick={() => setInspectorTab('issues')}><CircleAlert size={14} /><span>计划被写成了已完成</span><ChevronRight size={14} /></button>}
            {paragraph.includes('【待补充】') && <button className="placeholder-button" onClick={() => onResolvePlaceholder(section.id === 'innovation' ? '团队已有两次食堂走访记录，并获得管理人员对匿名调研的支持。具体研究基础仍需进一步核对。' : '负责人：林同学；成员分工：问卷设计、访谈整理与数据分析。具体姓名与分工请在提交前再次核对。')}><Pencil size={12} />补充此处信息</button>}
          </div>)}</div>
          {generating && <div className="generating-note"><LoaderCircle size={17} className="spin" />正在整理示例建议…</div>}
          <footer className="paper-footer"><span>{section.content.replace(/\s/g, '').length} 字<span>·</span>{section.citations.length} 处材料依据</span><span>请核对后再写入申报书</span></footer>
        </article></div>
        <div className="document-bottom"><div className="document-navigation"><button onClick={() => selectSection(sections[Math.max(0, sectionIndex - 1)].id)} disabled={sectionIndex === 0} aria-label="上一章"><ArrowLeft size={16} /></button><span>{section.number}<small> / {String(sections.length).padStart(2, '0')}</small></span><button onClick={() => selectSection(sections[Math.min(sections.length - 1, sectionIndex + 1)].id)} disabled={sectionIndex === sections.length - 1} aria-label="下一章"><ArrowRight size={16} /></button></div><div className="document-bottom-actions"><button className="suggest-button" onClick={generateOutline} disabled={generating}><Sparkles size={15} />{generating ? '正在整理' : '给点修改建议'}</button><Button variant="primary" onClick={() => onSaveSection(section.id)}><Save size={16} />保存本章</Button></div></div>
      </section>
      <EvidencePanel section={section} materials={materials} citation={activeCitation} tab={inspectorTab} onTab={setInspectorTab} onFixIssue={onFixIssue} onResolvePlaceholder={onResolvePlaceholder} fixedIssueIds={fixedIssueIds} onMaterials={onMaterials} onClose={() => setEvidenceOpen(false)} />
    </div>
    {!evidenceOpen && <button className="floating-evidence" onClick={() => setEvidenceOpen(true)}><Link2 size={16} />查看材料依据{pendingIssueCount > 0 && <span>{pendingIssueCount}</span>}</button>}
    <div className="workspace-assurance"><ShieldCheck size={13} />原文只是依据，不会替你决定写什么。<button onClick={() => notify('所有示例修改仅保留在当前页面', '正式接入后将沿用原项目的本机存储与云端隔离机制。')}><RefreshCw size={12} />原型存储说明</button></div>
  </>;
}
