export type WorkspaceView = 'write' | 'materials' | 'delivery';
export type SourceFilter = 'all' | 'official' | 'project';
export type Citation = {
  id: string;
  documentId: string;
  page: string;
  quote: string;
  note: string;
};

export type Material = {
  id: string;
  name: string;
  type: string;
  category: 'official' | 'project';
  detail: string;
  pages: number;
  status: 'confirmed' | 'pending';
  paragraphs: { reference: string; text: string }[];
};

export type SectionStatus = 'saved' | 'draft' | 'review' | 'empty';
export type DraftSection = {
  id: string;
  number: string;
  title: string;
  summary: string;
  content: string;
  status: SectionStatus;
  citations: Citation[];
};

export type Project = {
  id: string;
  title: string;
  category: string;
  school: string;
  year: string;
  updated: string;
  step: number;
  materialCount: number;
  progress: number;
};

export type ToastMessage = { id: number; text: string; detail?: string };

export const initialProjects: Project[] = [
  {
    id: 'canteen',
    title: '校园食堂食物浪费调查',
    category: '大创 · 创新训练',
    school: '南方理工大学',
    year: '2026',
    updated: '刚刚',
    step: 2,
    materialCount: 4,
    progress: 62,
  },
  {
    id: 'scholarship',
    title: '国家奖学金申请材料',
    category: '国家奖学金',
    school: '南方理工大学',
    year: '2026',
    updated: '昨天',
    step: 0,
    materialCount: 0,
    progress: 12,
  },
  {
    id: 'challenge-cup',
    title: '城市无障碍出行调研',
    category: '挑战杯 · 课外学术科技作品',
    school: '南方理工大学',
    year: '2025',
    updated: '12 月 08 日',
    step: 3,
    materialCount: 7,
    progress: 86,
  },
];

export const initialMaterials: Material[] = [
  {
    id: 'notice',
    name: '2026年大学生创新训练项目申报通知',
    type: 'PDF',
    category: 'official',
    detail: '教务处 · 2026.03.12 · 已核对',
    pages: 6,
    status: 'confirmed',
    paragraphs: [
      { reference: '第 1 页 · 申报要求', text: '项目面向全日制在校本科生，鼓励学生结合社会需求与学科专业开展创新性研究。项目选题应目标明确、内容具体、方案可行。' },
      { reference: '第 3 页 · 申报材料', text: '申报书应包含项目简介、立项依据、研究内容、研究方法与技术路线、项目特色与创新点、进度安排、经费预算及预期成果。' },
      { reference: '第 4 页 · 时间要求', text: '请各学院于 4 月 18 日 17:00 前完成申报书审核与推荐，逾期不予受理。' },
    ],
  },
  {
    id: 'interview',
    name: '食堂食物浪费访谈计划_v3',
    type: 'DOCX',
    category: 'project',
    detail: '3 月 18 日更新 · 已核对',
    pages: 3,
    status: 'confirmed',
    paragraphs: [
      { reference: '第 1 页 · 访谈计划', text: '拟访谈三位食堂管理人员，了解食材采购、备餐数量与厨余回收的日常记录方式。访谈拟于四月上旬开展。' },
      { reference: '第 1 页 · 访谈对象', text: '拟选取第一食堂、第二食堂与清真食堂各一位管理人员。访谈提纲包括剩餐构成、统计口径与高峰期备餐调整。' },
      { reference: '第 2 页 · 记录方式', text: '访谈前向受访者说明研究用途并取得同意，记录仅用于本项目的匿名汇总分析。' },
    ],
  },
  {
    id: 'survey',
    name: '前期问卷结果_小样本',
    type: 'PDF',
    category: 'project',
    detail: '32 份 · 预调研数据 · 已核对',
    pages: 8,
    status: 'confirmed',
    paragraphs: [
      { reference: '第 2 页 · 样本说明', text: '本次预调研共回收有效问卷 32 份，受访者均为本校本科生，结果仅用于完善正式问卷，不代表全校学生情况。' },
      { reference: '第 3 页 · 开放题', text: '多名受访者提到“菜量选择少”和“用餐高峰期等待时间长”，正式问卷将补充菜品分量与价格选项。' },
    ],
  },
  {
    id: 'template',
    name: '创新训练项目申报书_学校空表',
    type: 'DOCX',
    category: 'official',
    detail: '学校模板 · 已识别 12 个栏目',
    pages: 12,
    status: 'confirmed',
    paragraphs: [
      { reference: '第 2 页 · 项目简介', text: '项目简介：限 500 字。简明介绍研究目标、主要内容和预期成果。' },
      { reference: '第 5 页 · 研究方法', text: '说明采用的研究方法、实施步骤及技术路线，内容应具体可行。' },
    ],
  },
];

export const initialSections: DraftSection[] = [
  {
    id: 'background',
    number: '01',
    title: '项目背景与问题',
    summary: '从校园餐饮场景切入，说明研究问题与实际价值。',
    status: 'saved',
    content: '校园食堂承担着学生日常餐饮保障的重要职责。随着供餐方式与消费需求日益多样，如何在保证用餐体验的同时减少食物浪费，成为校园精细化管理中的具体问题。\n\n本项目拟以校内食堂为观察对象，从菜品分量、备餐节奏和剩餐回收等环节入手，了解食物浪费发生的具体情境，为后续开展减量实践提供依据。',
    citations: [
      { id: 'c-background', documentId: 'notice', page: '第 1 页 · 申报要求', quote: '项目选题应目标明确、内容具体、方案可行。', note: '用于确定项目的问题导向，不用于证明校园浪费现状。' },
    ],
  },
  {
    id: 'objective',
    number: '02',
    title: '研究目标与内容',
    summary: '界定调查范围，拆解核心问题与预期产出。',
    status: 'saved',
    content: '本项目旨在形成一套适用于校园食堂场景的食物浪费调查方法，识别剩餐产生的主要环节及其影响因素，并提出具有可执行性的改进建议。\n\n研究内容包括三个部分：一是梳理食材采购、备餐、就餐与回收各环节的记录方式；二是通过问卷与访谈了解师生和食堂工作人员的实际体验；三是汇总不同食堂的记录，分析分量设置与剩餐情况之间的关系。',
    citations: [
      { id: 'c-objective', documentId: 'interview', page: '第 1 页 · 访谈对象', quote: '拟选取第一食堂、第二食堂与清真食堂各一位管理人员。访谈提纲包括剩餐构成、统计口径与高峰期备餐调整。', note: '研究对象与访谈内容来自已确认的项目计划。' },
    ],
  },
  {
    id: 'method',
    number: '03',
    title: '研究方法与技术路线',
    summary: '访谈计划已经写入，注意计划与已完成事实的边界。',
    status: 'review',
    content: '本项目采用问卷调查、半结构化访谈与现场观察相结合的方式开展研究。\n\n团队已访谈三位食堂管理人员，了解食材采购、备餐数量与厨余回收的日常记录方式。访谈内容将作为分析食物浪费影响因素的重要依据。\n\n在问卷部分，团队将结合预调研反馈完善题项，重点关注菜品分量、价格与用餐体验。正式调查将明确样本范围，并如实记录无效问卷的处理方式。\n\n研究资料经匿名化处理后进行汇总分析，最终形成调查报告与食堂减量建议。',
    citations: [
      { id: 'c-method', documentId: 'interview', page: '第 1 页 · 访谈计划', quote: '拟访谈三位食堂管理人员，了解食材采购、备餐数量与厨余回收的日常记录方式。访谈拟于四月上旬开展。', note: '原文是“拟访谈”，不能作为已经完成访谈的证明。' },
      { id: 'c-survey', documentId: 'survey', page: '第 3 页 · 开放题', quote: '多名受访者提到“菜量选择少”和“用餐高峰期等待时间长”，正式问卷将补充菜品分量与价格选项。', note: '预调研只用于完善问卷，不应推断为全校普遍情况。' },
    ],
  },
  {
    id: 'innovation',
    number: '04',
    title: '项目特色与创新',
    summary: '用真实差异化替代“填补空白”等空泛表述。',
    status: 'draft',
    content: '本项目的特色在于将管理人员的操作记录与学生用餐体验放在同一研究框架中，关注食物浪费发生的具体环节，而不只测量剩餐总量。\n\n【待补充】请确认现有研究基础、可用的食堂记录范围，以及与普通满意度调查的差异。',
    citations: [],
  },
  {
    id: 'schedule',
    number: '05',
    title: '进度安排与分工',
    summary: '按学校通知的截止日期倒排项目节点。',
    status: 'draft',
    content: '第一阶段：完善访谈提纲与问卷，完成伦理与隐私说明。\n第二阶段：开展问卷、访谈及现场观察，整理匿名化记录。\n第三阶段：分析调查数据，形成减量建议与研究报告。\n\n【待补充】项目负责人、团队成员及具体分工。',
    citations: [
      { id: 'c-schedule', documentId: 'notice', page: '第 4 页 · 时间要求', quote: '请各学院于 4 月 18 日 17:00 前完成申报书审核与推荐，逾期不予受理。', note: '截止日期来自学校通知；提交前仍需核对当年适用版本。' },
    ],
  },
  {
    id: 'outcome',
    number: '06',
    title: '预期成果',
    summary: '补齐可交付成果，不写无法证实的承诺。',
    status: 'empty',
    content: '【待补充】请填写研究报告、调查数据集或实践方案等预期成果，并明确完成时间。',
    citations: [],
  },
];

export const citationForSentence: Record<number, string> = { 2: 'c-method', 4: 'c-survey', 6: 'c-schedule' };
