import { AlertTriangle, ArrowRight, Check, ChevronRight, CircleAlert, Download, FileCheck2, FileText, LoaderCircle, ShieldCheck } from 'lucide-react';
import type { DraftSection, Project } from '../data';
import { Button, Tag } from './ui';

export function DeliveryWorkspace({ project, sections, materials, fixedIssueIds, exporting, onExport, onWrite, onMaterials, onResolve }: {
  project: Project;
  sections: DraftSection[];
  materials: { name: string; category: string }[];
  fixedIssueIds: string[];
  exporting: boolean;
  onExport: () => void;
  onWrite: () => void;
  onMaterials: () => void;
  onResolve: () => void;
}) {
  const factResolved = fixedIssueIds.includes('interview-progress');
  const teamResolved = fixedIssueIds.includes('team-members');
  const checks = [
    { id: 'notice', title: '学校通知已确认', detail: '已确认 2026 年申报通知与学校模板。提交前请再次核对适用批次。', done: true, action: onMaterials, label: '查看原件' },
    { id: 'interview-progress', title: '计划与事实的边界', detail: factResolved ? '已将“已访谈”修正为“拟访谈”，与访谈计划保持一致。' : '「研究方法」把拟开展访谈写成了已完成。请核对后再导出。', done: factResolved, action: onWrite, label: '回到正文' },
    { id: 'team-members', title: '团队与分工', detail: teamResolved ? '已添加示例团队信息，请在正式提交前核对姓名与职责。' : '负责人及团队分工还未完整填写，导出时会保留待补充标记。', done: teamResolved, action: onResolve, label: '补充信息' },
    { id: 'sections', title: '章节内容', detail: `${sections.filter((item) => item.status === 'saved').length} / ${sections.length} 章已保存。未保存或待补充内容不会被自动改写。`, done: sections.every((item) => item.status === 'saved'), action: onWrite, label: '查看章节' },
  ];
  const completed = checks.filter((item) => item.done).length;
  return <>
    <div className="page-heading delivery-heading"><div className="heading-breadcrumb"><span>当前项目</span><ChevronRight size={13} /><span>检查与导出</span></div><div className="project-heading-row"><div><div className="project-category"><span className="category-symbol">↗</span>导出前检查<span className="category-divider" />保留你的最终确认</div><h1>交出文稿前，<br />再认真看一遍。</h1><p>不追求“看起来完成”，只确认每一处都有依据。</p></div><div className="delivery-document-icon"><FileCheck2 size={44} strokeWidth={1} /><span>DOCX</span></div></div></div>
    <div className="delivery-layout"><main className="delivery-main"><section className="readiness-panel"><div className="readiness-score"><svg width="112" height="112" viewBox="0 0 112 112" aria-label={`${completed} 项检查通过`}><circle cx="56" cy="56" r="47" fill="none" stroke="#e5e6e8" strokeWidth="7" /><circle cx="56" cy="56" r="47" fill="none" stroke="#314f7b" strokeWidth="7" strokeDasharray={`${completed / checks.length * 295} 295`} strokeLinecap="round" transform="rotate(-90 56 56)" /></svg><div><strong>{completed}<span>/{checks.length}</span></strong><small>检查项通过</small></div></div><div className="readiness-copy"><Tag tone={completed === checks.length ? 'blue' : 'warning'}>{completed === checks.length ? '可以导出' : '还有内容待确认'}</Tag><h2>{completed === checks.length ? '每一处，都经你确认。' : '先处理值得注意的地方。'}</h2><p>缺失的内容会保留标记，不会为了补齐文稿而编造。</p></div></section>
      <section className="checklist-section"><header><h2>提交前检查</h2><span>基于当前项目材料与草稿</span></header><div className="checklist">{checks.map((check) => <article className={`check-item ${check.done ? 'done' : 'pending'}`} key={check.id}><span className="check-status">{check.done ? <Check size={16} /> : <AlertTriangle size={16} />}</span><div><h3>{check.title}</h3><p>{check.detail}</p></div><button onClick={check.action}>{check.label}<ChevronRight size={14} /></button></article>)}</div></section>
      <section className="delivery-next"><div><span className="delivery-next-icon"><ShieldCheck size={21} /></span><div><h3>想先听听另一种意见？</h3><p>模拟评审将从论证与完整性提出建议，不替代真实评审。</p></div></div><Button onClick={() => onWrite()}>回到正文继续修改<ArrowRight size={15} /></Button></section>
    </main><aside className="export-sidebar"><div className="export-card"><div className="export-card-top"><FileText size={22} /><span>交付文稿</span></div><h2>校园食堂食物<br />浪费调查</h2><p>{project.school}<br />{project.category}</p><div className="export-divider" /><dl><div><dt>文稿格式</dt><dd>可编辑 Word</dd></div><div><dt>学校空表</dt><dd><Check size={13} />已识别</dd></div><div><dt>章节</dt><dd>{sections.length} 个</dd></div><div><dt>项目材料</dt><dd>{materials.length} 份</dd></div></dl><Button variant="primary" className="export-button" onClick={onExport} disabled={exporting}>{exporting ? <LoaderCircle className="spin" size={17} /> : <Download size={17} />}{exporting ? '正在生成…' : '导出原型演示文稿'}</Button><p className="export-disclaimer"><CircleAlert size={13} />原型生成的是演示 Word，未调用服务端模板回填与质量检查。</p></div><div className="export-trust"><ShieldCheck size={17} /><p>你的材料，你做主。<br /><span>导出不等于提交。请按本校当年通知核对格式、金额和事实。</span></p></div></aside></div>
  </>;
}
