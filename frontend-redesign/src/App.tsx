import { CheckCircle2, ChevronRight, CircleHelp, CloudOff, Menu, Search, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { AssistantFab, AssistantPanel, MobileNavigation, SettingsButton, Sidebar } from './components/Navigation';
import { WriteWorkspace } from './components/WriteWorkspace';
import { MaterialsWorkspace } from './components/MaterialsWorkspace';
import { DeliveryWorkspace } from './components/DeliveryWorkspace';
import { Button, Logo, Modal, Tag } from './components/ui';
import { initialMaterials, initialProjects, initialSections } from './data';
import type { Material, Project, ToastMessage, WorkspaceView } from './data';
import { downloadWord } from './features/exportWord';
import './styles.css';

function App() {
  const [view, setView] = useState<WorkspaceView>('write');
  const [projects, setProjects] = useState(initialProjects);
  const [projectId, setProjectId] = useState('canteen');
  const [sections, setSections] = useState(initialSections);
  const [materials, setMaterials] = useState<Material[]>(initialMaterials);
  const [activeSectionId, setActiveSectionId] = useState('method');
  const [fixedIssueIds, setFixedIssueIds] = useState<string[]>([]);
  const [mobileMenu, setMobileMenu] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [modal, setModal] = useState<'new' | 'help' | 'projects' | null>(null);
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const [exporting, setExporting] = useState(false);
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const project = projects.find((item) => item.id === projectId) ?? projects[0];

  useEffect(() => {
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key === 'Escape') { setModal(null); setMobileMenu(false); setAssistantOpen(false); }
    }
    document.addEventListener('keydown', closeOnEscape);
    return () => { document.removeEventListener('keydown', closeOnEscape); if (toastTimer.current) clearTimeout(toastTimer.current); };
  }, []);

  function notify(text: string, detail?: string) {
    if (toastTimer.current) clearTimeout(toastTimer.current);
    setToast({ id: Date.now(), text, detail });
    toastTimer.current = setTimeout(() => setToast(null), 4400);
  }

  function navigate(next: WorkspaceView) { setView(next); setMobileMenu(false); setAssistantOpen(false); }

  function changeSection(id: string, content: string) {
    setSections((current) => current.map((section) => section.id === id ? { ...section, content, status: 'draft' } : section));
  }

  function saveSection(id: string) {
    setSections((current) => current.map((section) => section.id === id ? { ...section, status: 'saved' } : section));
    notify('本章已保存', '原型数据仅保留在当前页面会话。');
  }

  function fixIssue(id: string) {
    if (id === 'interview-progress') {
      setSections((current) => current.map((section) => section.id === 'method' ? { ...section, content: section.content.replace('团队已访谈三位食堂管理人员', '团队拟访谈三位食堂管理人员'), status: 'draft' } : section));
      setFixedIssueIds((current) => [...new Set([...current, id])]);
      notify('已改回「拟访谈」', '事实偏差已处理，保存本章后更新交付状态。');
    } else resolvePlaceholder('负责人：林同学；成员分工：问卷设计、访谈整理与数据分析。请在提交前核对姓名与分工。');
  }

  function resolvePlaceholder(value: string) {
    setSections((current) => current.map((section) => section.id === activeSectionId ? { ...section, content: section.content.replace(/【待补充】[^\n]*/g, value), status: 'draft' } : section));
    setFixedIssueIds((current) => [...new Set([...current, 'team-members'])]);
    notify('已填入示例信息', '请自行核对内容，确认后保存本章。');
  }

  function selectProject(id: string) {
    const next = projects.find((item) => item.id === id);
    if (!next) return;
    setProjectId(id);
    if (id === 'canteen') { setSections(initialSections); setMaterials(initialMaterials); setActiveSectionId('method'); setFixedIssueIds([]); }
    else { setSections([]); setMaterials([]); setActiveSectionId(''); setFixedIssueIds([]); navigate('materials'); }
    setMobileMenu(false);
    notify(`已打开「${next.title}」`, next.id === 'canteen' ? '示例项目与原文证据已就绪。' : '空项目可上传材料，完整章节流程请查看食堂示例。');
  }

  function createProject(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const title = String(form.get('title') || '').trim();
    const category = String(form.get('category') || '大创 · 创新训练');
    if (!title) return;
    const newProject: Project = { id: `project-${projects.length + 1}`, title, category, school: '待补充学校', year: '2026', updated: '刚刚', step: 0, materialCount: 0, progress: 0 };
    setProjects((current) => [...current, newProject]);
    setProjectId(newProject.id);
    setMaterials([]); setSections([]); setActiveSectionId(''); setFixedIssueIds([]);
    setModal(null); navigate('materials');
    notify('项目已创建', '先添加材料；原型中的完整写作流程可查看食堂示例。');
  }

  function addMaterial(material: Material) {
    setMaterials((current) => [...current.filter((item) => item.id !== material.id), material]);
    setProjects((current) => current.map((item) => item.id === projectId ? { ...item, materialCount: item.materialCount + 1 } : item));
  }

  async function exportDocument() {
    if (!sections.length) { notify('暂无章节可导出', '请先完成项目正文。'); return; }
    setExporting(true);
    try { await downloadWord(project, sections); notify('演示 Word 已生成', '未调用服务端模板回填，请在 Word 中继续核对。'); }
    catch { notify('导出未完成', '请重试，或稍后再试。'); }
    finally { setExporting(false); }
  }

  return <div className="app">
    <a className="skip-link" href="#main-content">跳到正文</a>
    <Sidebar project={project} projects={projects} view={view} onView={navigate} onProject={selectProject} onNewProject={() => setModal('new')} onHelp={() => setModal('help')} collapsed={sidebarCollapsed} onCollapse={() => setSidebarCollapsed(!sidebarCollapsed)} />
    {mobileMenu && <div className="mobile-menu-backdrop" onClick={() => setMobileMenu(false)}><div onClick={(event) => event.stopPropagation()}><Sidebar project={project} projects={projects} view={view} onView={navigate} onProject={selectProject} onNewProject={() => { setModal('new'); setMobileMenu(false); }} onHelp={() => setModal('help')} mobile onClose={() => setMobileMenu(false)} /></div></div>}
    <div className="main-shell">
      <header className="topbar"><div className="topbar-left"><button className="mobile-menu-trigger" onClick={() => setMobileMenu(true)} aria-label="打开项目导航"><Menu size={20} /></button><Logo compact /><span className="topbar-divider" /><button className="topbar-project" onClick={() => setModal('projects')}><span>我的项目</span><ChevronRight size={13} /><strong>{project.title}</strong></button></div><div className="topbar-actions"><span className="prototype-indicator"><CloudOff size={13} />交互原型</span><button className="search-trigger" onClick={() => setModal('projects')}><Search size={16} /><span>查找项目</span><kbd>⌘ K</kbd></button><button className="topbar-icon" onClick={() => setModal('help')} aria-label="帮助"><CircleHelp size={18} /></button><SettingsButton onClick={() => setModal('help')} /><span className="topbar-avatar">林</span></div></header>
      <main className="main-content" id="main-content">
        {view === 'write' && (sections.length ? <WriteWorkspace project={project} sections={sections} materials={materials} activeSectionId={activeSectionId} onSelectSection={setActiveSectionId} onChangeSection={changeSection} onSaveSection={saveSection} onFixIssue={fixIssue} onResolvePlaceholder={resolvePlaceholder} fixedIssueIds={fixedIssueIds} onMaterials={() => navigate('materials')} onDelivery={() => navigate('delivery')} notify={notify} /> : <EmptyProject onMaterials={() => navigate('materials')} />)}
        {view === 'materials' && <MaterialsWorkspace project={project} materials={materials} onAddMaterial={addMaterial} onConfirm={(id) => { setMaterials((current) => current.map((item) => item.id === id ? { ...item, status: 'confirmed', detail: '原型演示确认 · 未真实识别' } : item)); notify('已确认示例文件记录', '正式版将先展示真实识别文本供核对。'); }} onWrite={() => navigate('write')} notify={notify} />}
        {view === 'delivery' && <DeliveryWorkspace project={project} sections={sections} materials={materials} fixedIssueIds={fixedIssueIds} exporting={exporting} onExport={exportDocument} onWrite={() => navigate('write')} onMaterials={() => navigate('materials')} onResolve={() => { setActiveSectionId('schedule'); navigate('write'); }} />}
      </main>
      <footer className="app-footer"><span>星尘 Stardust<span className="footer-divider">/</span>有依据地写，放心地交。</span><button onClick={() => setModal('help')}>关于这次重构<ChevronRight size={12} /></button></footer>
    </div>
    <MobileNavigation view={view} onView={navigate} onMenu={() => setMobileMenu(true)} />
    <AssistantFab onClick={() => setAssistantOpen(true)} />
    {assistantOpen && <AssistantPanel onClose={() => setAssistantOpen(false)} />}
    {modal === 'new' && <Modal title="开始一份新的申报材料" onClose={() => setModal(null)}><form className="new-project-form" onSubmit={createProject}><p>先确定要准备什么，材料与正文可以慢慢补齐。</p><label><span>项目名称</span><input name="title" required placeholder="例如：校园旧物循环利用调查" /></label><label><span>材料类型</span><select name="category" defaultValue="大创 · 创新训练"><option>大创 · 创新训练</option><option>挑战杯 · 课外学术科技作品</option><option>国家奖学金</option><option>三下乡 · 社会调查</option><option>保研推免材料</option></select></label><div className="form-note"><CheckCircle2 size={16} /><span>创建后先整理材料。正式版可自动识别申报类型。</span></div><div className="modal-actions"><Button onClick={() => setModal(null)}>取消</Button><Button variant="primary" type="submit">创建项目<ChevronRight size={16} /></Button></div></form></Modal>}
    {modal === 'help' && <Modal title="一次围绕「依据」的重构" onClose={() => setModal(null)} wide><div className="help-content"><Tag tone="blue">前端交互原型 · 非正式产品</Tag><h2>不是换一个皮肤，<br />是把核对放到写作旁边。</h2><p>原型以原项目 README 中的食堂食物浪费示例为基础，将材料、章节、原文依据和交付检查串成一条工作流。</p><div className="help-grid"><div><span>01</span><h3>整理材料</h3><p>先确认原件，再允许它成为正文依据。</p></div><div><span>02</span><h3>撰写与核对</h3><p>点击正文引用，直接查看原文与适用边界。</p></div><div><span>03</span><h3>检查与导出</h3><p>把缺失与事实偏差留在提交前解决。</p></div></div><div className="prototype-boundary"><CloudOff size={18} /><div><strong>当前没有连接真实后端</strong><p>项目、材料和生成建议是虚构示例。文件选择仅记录文件名，不读取内容；导出的 Word 是浏览器生成的演示文稿。原前端和后端未被改动。</p></div></div><Button variant="primary" onClick={() => setModal(null)}>继续体验原型<ChevronRight size={16} /></Button></div></Modal>}
    {modal === 'projects' && <Modal title="我的项目" onClose={() => setModal(null)}><div className="project-picker"><p>选择一个项目继续。食堂示例包含完整交互。</p>{projects.map((item) => <button key={item.id} onClick={() => { selectProject(item.id); setModal(null); }} className={projectId === item.id ? 'selected' : ''}><span><strong>{item.title}</strong><small>{item.category} · {item.updated}</small></span><ChevronRight size={17} /></button>)}</div></Modal>}
    {toast && <div className="toast" role="status"><CheckCircle2 size={18} /><div><strong>{toast.text}</strong>{toast.detail && <p>{toast.detail}</p>}</div><button onClick={() => setToast(null)} aria-label="关闭提示"><X size={16} /></button></div>}
  </div>;
}

function EmptyProject({ onMaterials }: { onMaterials: () => void }) {
  return <div className="empty-project"><FileTextPlaceholder /><h1>先从材料开始。</h1><p>这个项目还没有章节。确认第一批材料后，再建立申报书目录。</p><Button variant="primary" onClick={onMaterials}>去整理材料<ChevronRight size={16} /></Button></div>;
}
function FileTextPlaceholder() { return <div className="empty-project-icon"><CloudOff size={34} /></div>; }

export default App;
