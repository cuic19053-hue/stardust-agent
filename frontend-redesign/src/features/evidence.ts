import type { Citation, Material } from '../data';

export type Issue = {
  id: string;
  severity: 'risk' | 'missing';
  title: string;
  detail: string;
  sourceQuote: string;
  draftQuote: string;
  fixed: boolean;
};

export const defaultIssues: Issue[] = [
  {
    id: 'interview-progress',
    severity: 'risk',
    title: '把计划写成了已完成',
    detail: '材料只说明访谈计划在四月上旬开展，尚不足以证明访谈已经完成。',
    sourceQuote: '拟访谈三位食堂管理人员……访谈拟于四月上旬开展。',
    draftQuote: '团队已访谈三位食堂管理人员',
    fixed: false,
  },
  {
    id: 'team-members',
    severity: 'missing',
    title: '团队分工还未补充',
    detail: '进度安排已拟定，但负责人和成员分工仍为空。导出时会保留待补充标记。',
    sourceQuote: '',
    draftQuote: '【待补充】项目负责人、团队成员及具体分工。',
    fixed: false,
  },
];

export function citationMaterial(materials: Material[], citation?: Citation) {
  return materials.find((item) => item.id === citation?.documentId);
}

export function markIssueFixed(issues: Issue[], id: string) {
  return issues.map((issue) => issue.id === id ? { ...issue, fixed: true } : issue);
}
