import { BookOpen, ChevronDown, ChevronLeft, ChevronRight, CircleHelp, FileText, FolderOpen, Home, LayoutDashboard, PanelLeftClose, Plus, Search, Send, Settings2, ShieldCheck, Sparkles, X } from 'lucide-react';
import type { Project, WorkspaceView } from '../data';
import { Button, Logo } from '../components/ui';

export const stepItems: { id: WorkspaceView; label: string; caption: string; icon: typeof FileText }[] = [
  { id: 'materials', label: '整理材料', caption: '4 份已入库', icon: FolderOpen },
  { id: 'write', label: '撰写与核对', caption: '6 个章节', icon: FileText },
  { id: 'delivery', label: '检查与导出', caption: '2 项待处理', icon: ShieldCheck },
];

export function Sidebar({ project, projects, view, onView, onProject, onNewProject, onHelp, mobile = false, onClose, collapsed = false, onCollapse }: {
  project: Project;
  projects: Project[];
  view: WorkspaceView;
  onView: (view: WorkspaceView) => void;
  onProject: (id: string) => void;
  onNewProject: () => void;
  onHelp: () => void;
  mobile?: boolean;
  onClose?: () => void;
  collapsed?: boolean;
  onCollapse?: () => void;
}) {
  return <aside className={`sidebar ${mobile ? 'sidebar-mobile' : ''} ${collapsed ? 'sidebar-collapsed' : ''}`}>
    <div className="sidebar-top"><Logo compact={collapsed} />{mobile ? <button className="sidebar-close" onClick={onClose} aria-label="关闭菜单"><X size={20} /></button> : <button className="sidebar-close" onClick={onCollapse} aria-label={collapsed ? '展开侧栏' : '收起侧栏'}><PanelLeftClose size={17} /></button>}</div>
    <Button variant="light" className="new-project-button" onClick={onNewProject}><Plus size={17} /><span>新建申报项目</span></Button>
    {!collapsed && <nav className="sidebar-navigation" aria-label="工作区导航">
      <button className="nav-home" onClick={onHelp}><LayoutDashboard size={17} /><span>我的工作台</span></button>
      <div className="nav-section-label">当前项目</div>
      <button className="current-project-title"><span className="project-dot" /><span>{project.title}</span></button>
      <div className="step-navigation">
        {stepItems.map((item, index) => <button key={item.id} className={`step-item ${view === item.id ? 'active' : ''}`} onClick={() => { onView(item.id); onClose?.(); }} aria-current={view === item.id ? 'page' : undefined}>
          <span className="step-marker">{view === item.id ? <item.icon size={15} /> : String(index + 1).padStart(2, '0')}</span>
          <span>{item.label}<small>{item.id === 'materials' ? `${project.materialCount} 份已入库` : item.caption}</small></span>
          {view === item.id && <ChevronRight size={14} />}
        </button>)}
      </div>
      <div className="nav-section-label project-list-label">最近项目 <span>{projects.length}</span></div>
      <div className="project-list">{projects.filter((item) => item.id !== project.id).map((item) => <button key={item.id} className="project-list-item" onClick={() => onProject(item.id)} title={`打开 ${item.title}`}><FileText size={16} /><span>{item.title}<small>{item.updated} · {item.category}</small></span></button>)}</div>
    </nav>}
    {collapsed && <nav className="collapsed-navigation" aria-label="工作区导航"><button onClick={onHelp} aria-label="我的工作台"><Home size={20} /></button>{stepItems.map((item) => <button key={item.id} className={view === item.id ? 'active' : ''} onClick={() => onView(item.id)} aria-label={item.label}><item.icon size={19} /></button>)}<button onClick={onNewProject} aria-label="搜索项目"><Search size={19} /></button></nav>}
    <div className="sidebar-bottom">{!collapsed && <div className="local-note"><span className="status-dot" /><div>保存在此设备<small>原型数据 · 不连接云端</small></div></div>}<button className="sidebar-user" onClick={onHelp} title="查看使用说明"><span className="avatar">林</span>{!collapsed && <><span>林同学<small>本科生</small></span><ChevronDown size={14} /></>}</button></div>
  </aside>;
}

export function MobileNavigation({ view, onView, onMenu }: { view: WorkspaceView; onView: (view: WorkspaceView) => void; onMenu: () => void }) {
  return <nav className="mobile-navigation" aria-label="项目功能"><button onClick={onMenu}><ChevronLeft size={18} /><span>项目</span></button>{stepItems.map((item) => <button key={item.id} className={view === item.id ? 'active' : ''} onClick={() => onView(item.id)}><item.icon size={18} /><span>{item.id === 'write' ? '撰写' : item.id === 'materials' ? '材料' : '导出'}</span></button>)}</nav>;
}

export function AssistantFab({ onClick }: { onClick: () => void }) {
  return <button className="assistant-fab" onClick={onClick}><Sparkles size={16} /><span>问申报助手</span></button>;
}

export function AssistantPanel({ onClose }: { onClose: () => void }) {
  return <div className="assistant-drawer"><header><span><Sparkles size={18} />申报助手</span><button onClick={onClose} aria-label="关闭助手"><X size={20} /></button></header><div className="assistant-body"><div className="assistant-note"><BookOpen size={20} /><p>我会先找材料中的依据，再帮你起草。计划、自述与已完成的事实会分开标记。</p></div><p className="assistant-greeting">当前项目还缺团队分工，访谈也仍处于计划阶段。可以先补充这两项，再继续生成后续章节。</p><button className="assistant-suggestion" onClick={onClose}>检查「研究方法」的引用</button><div className="assistant-compose"><input aria-label="向助手提问" placeholder="原型暂不支持模型调用" disabled /><button aria-label="发送" disabled><Send size={17} /></button></div><p className="demo-note"><CircleHelp size={14} />原型中不连接真实模型或材料数据。</p></div></div>;
}

export function SettingsButton({ onClick }: { onClick: () => void }) {
  return <button className="topbar-icon" onClick={onClick} title="查看原型说明" aria-label="查看原型说明"><Settings2 size={18} /></button>;
}
