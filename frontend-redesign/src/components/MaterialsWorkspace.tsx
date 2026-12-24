import { ArrowLeft, ArrowRight, Check, CheckCircle2, ChevronRight, FileCheck2, FolderOpen, MoreHorizontal, Search, ShieldCheck, UploadCloud, X } from 'lucide-react';
import { useRef, useState } from 'react';
import type { Material, Project, SourceFilter } from '../data';
import { Button, EmptyState, Tag } from './ui';

export function MaterialsWorkspace({ project, materials, onAddMaterial, onConfirm, onWrite, notify }: {
  project: Project;
  materials: Material[];
  onAddMaterial: (material: Material) => void;
  onConfirm: (id: string) => void;
  onWrite: () => void;
  notify: (text: string, detail?: string) => void;
}) {
  const [selectedId, setSelectedId] = useState('interview');
  const [filter, setFilter] = useState<SourceFilter>('all');
  const [query, setQuery] = useState('');
  const [uploadOpen, setUploadOpen] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const selected = materials.find((item) => item.id === selectedId);
  const filtered = materials.filter((item) => (filter === 'all' || item.category === filter) && item.name.toLowerCase().includes(query.toLowerCase()));

  function selectUpload(file?: File) {
    if (!file) return;
    if (file.size > 50_000_000) { notify('文件超过 50 MB', '请拆分后重新上传。'); return; }
    const extension = file.name.split('.').pop()?.toLowerCase();
    const allowed = ['pdf', 'docx', 'txt', 'md', 'png', 'jpg', 'jpeg', 'webp'];
    if (!extension || !allowed.includes(extension)) { notify('暂不支持这个文件格式', '请选择 Word、PDF、TXT、Markdown 或图片。'); return; }
    const id = `local-${file.name}-${file.size}`;
    onAddMaterial({ id, name: file.name, type: extension === 'docx' ? 'DOCX' : 'PDF', category: 'project', detail: '仅记录文件名 · 待确认识别文字', pages: 1, status: 'pending', paragraphs: [{ reference: '原型演示', text: '当前原型只保存文件名，不读取、上传或识别文件内容。接入原项目接口后，在此核对识别文本，再确认入库。' }] });
    setSelectedId(id);
    setUploadOpen(false);
    notify('已添加文件记录', '原型未读取文件内容，正式版需调用材料识别接口。');
  }

  return <>
    <div className="page-heading materials-heading"><div className="heading-breadcrumb"><span>当前项目</span><ChevronRight size={13} /><span>整理材料</span></div><div className="project-heading-row"><div><div className="project-category"><span className="category-symbol">↗</span>{project.category}<span className="category-divider" />项目材料库</div><h1>先把依据，放在一起。</h1><p>学校通知、访谈计划和已有记录，各自清楚地留在原处。</p></div><Button variant="primary" onClick={() => setUploadOpen(!uploadOpen)}><UploadCloud size={17} />上传材料</Button></div><div className="materials-overview"><span><strong>{materials.length}</strong> 份材料</span><span className="overview-divider" /><span><CheckCircle2 size={15} />{materials.filter((item) => item.status === 'confirmed').length} 份已确认</span><span className="overview-divider" /><span>{materials.filter((item) => item.category === 'official').length} 份学校文件</span><button onClick={() => notify('材料如何使用？', '确认入库后，正文引用才能定位到原文。')}>了解材料确认规则<ArrowRight size={14} /></button></div></div>
    <div className="materials-layout">
      <section className="materials-library"><div className="library-toolbar"><div className="filter-tabs">{([['all', '全部材料'], ['official', '学校文件'], ['project', '项目资料']] as [SourceFilter, string][]).map(([id, label]) => <button key={id} className={filter === id ? 'active' : ''} onClick={() => setFilter(id)}>{label}<span>{id === 'all' ? materials.length : materials.filter((item) => item.category === id).length}</span></button>)}</div><label className="search-field"><Search size={16} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="搜索材料名称" aria-label="搜索材料名称" /></label></div>
        {uploadOpen && <div className="upload-panel"><div className="upload-heading"><div><h3>添加项目材料</h3><p>原型只记录文件名，不会读取或上传文件内容。</p></div><button onClick={() => setUploadOpen(false)} aria-label="关闭上传面板"><X size={18} /></button></div><button className="upload-dropzone" onClick={() => fileInput.current?.click()}><UploadCloud size={27} /><strong>选择本机文件</strong><span>Word、PDF、TXT、Markdown 或图片 · 最大 50 MB</span></button><input ref={fileInput} type="file" hidden accept=".docx,.pdf,.txt,.md,.png,.jpg,.jpeg,.webp" onChange={(event) => selectUpload(event.target.files?.[0])} /></div>}
        <div className="material-list-heading"><span>文件名称</span><span>状态</span><span>格式</span></div>
        <div className="material-list">{filtered.length ? filtered.map((material) => <button className={`material-row ${selectedId === material.id ? 'selected' : ''}`} key={material.id} onClick={() => setSelectedId(material.id)}><span className={`file-icon file-${material.type.toLowerCase()}`}>{material.type === 'PDF' ? 'P' : 'W'}</span><span className="material-info"><strong>{material.name}</strong><small>{material.detail}</small></span><Tag tone={material.status === 'confirmed' ? 'blue' : 'warning'}>{material.status === 'confirmed' ? '已确认' : '待确认'}</Tag><span className="material-format">{material.type}<ChevronRight size={14} /></span></button>) : <EmptyState icon={<Search size={25} />} title="没有找到相关材料" description="换个关键词，或查看其他分类。"><Button onClick={() => { setFilter('all'); setQuery(''); }}>查看全部材料</Button></EmptyState>}</div>
        <div className="material-library-note"><ShieldCheck size={15} /><span>材料原件与识别文本分别保存。确认前，不作为正文事实依据。</span><button onClick={() => notify('隐私边界', '当前原型不连接云端，所有修改仅存在于本页面会话。')}>隐私说明</button></div>
      </section>
      <aside className="material-preview">{selected ? <><div className="preview-heading"><span>原文预览</span><button aria-label="更多文件选项" onClick={() => notify('材料管理', '原型提供原文预览与入库确认。')}><MoreHorizontal size={20} /></button></div><div className="preview-file-meta"><span className={`file-icon file-${selected.type.toLowerCase()}`}>{selected.type === 'PDF' ? 'P' : 'W'}</span><div><h3>{selected.name}</h3><p>{selected.pages} 页<span>·</span>{selected.type === 'PDF' ? '文本识别' : 'Word 文档'}</p></div></div><div className="preview-paper"><div className="preview-paper-top"><span>STARDUST / SOURCE</span><span>01 — {String(selected.pages).padStart(2, '0')}</span></div><h2>{selected.name.replace(/\.[^.]+$/, '')}</h2>{selected.paragraphs.map((paragraph) => <div className="preview-paragraph" key={paragraph.reference}><span>{paragraph.reference}</span><p>{paragraph.text}</p></div>)}<div className="preview-page-line" /><span className="preview-page-number">01</span></div><div className="preview-actions">{selected.status === 'pending' ? <Button variant="primary" onClick={() => onConfirm(selected.id)}><FileCheck2 size={16} />确认识别并入库</Button> : <span className="confirmed-material"><Check size={15} />已核对，可在正文中引用</span>}<button onClick={() => notify('引用方式', '回到章节编辑，点击正文中的引用标记可定位原文。')}>如何引用原文？<ArrowRight size={14} /></button></div></> : <EmptyState icon={<FolderOpen size={27} />} title="选择一份材料" description="查看识别文本与原文出处。" />}</aside>
    </div>
    <div className="materials-next"><button onClick={onWrite}><ArrowLeft size={16} />返回当前章节</button><div><span>材料齐了，就可以开始写。</span><Button variant="primary" onClick={onWrite}>继续撰写<ArrowRight size={16} /></Button></div></div>
  </>;
}
