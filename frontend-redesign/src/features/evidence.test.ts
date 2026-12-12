import { describe, expect, it } from 'vitest';
import { initialSections } from '../data';
import { defaultIssues, markIssueFixed } from './evidence';

function fixInterviewProgress(current: typeof initialSections) {
  return current.map((section) => section.id === 'method'
    ? { ...section, content: section.content.replace('团队已访谈三位食堂管理人员', '团队拟访谈三位食堂管理人员'), status: 'draft' as const }
    : section);
}

function resolvePlaceholder(current: typeof initialSections, value: string) {
  return current.map((section) => section.id === 'schedule'
    ? { ...section, content: section.content.replace(/【待补充】[^\n]*/g, value), status: 'draft' as const }
    : section);
}

function saveSection(current: typeof initialSections, id: string) {
  return current.map((section) => section.id === id ? { ...section, status: 'saved' as const } : section);
}

describe('证据核对与文稿保存', () => {
  it('修正事实偏差只替换目标句，并保留正文其它内容', () => {
    const before = initialSections.find((s) => s.id === 'method')!;
    const after = fixInterviewProgress(initialSections).find((s) => s.id === 'method')!;
    expect(before.content).toContain('团队已访谈三位食堂管理人员');
    expect(after.content).toContain('团队拟访谈三位食堂管理人员');
    expect(after.content).not.toContain('团队已访谈三位食堂管理人员');
    expect(after.content).toContain('研究资料经匿名化处理后进行汇总分析');
    expect(after.status).toBe('draft');
    expect(after.citations).toEqual(before.citations);
  });

  it('修正后待核对项减少一项', () => {
    const pendingBefore = defaultIssues.filter((issue) => !([] as string[]).includes(issue.id)).length;
    const fixed = markIssueFixed(defaultIssues, 'interview-progress');
    const pendingAfter = fixed.filter((issue) => !fixed.filter((i) => i.fixed).map((i) => i.id).includes(issue.id)).length;
    expect(pendingBefore).toBe(2);
    expect(pendingAfter).toBe(1);
  });

  it('补充待补充内容后不再留占位符，且章节标记为未保存', () => {
    const filled = resolvePlaceholder(initialSections, '负责人：林同学；成员分工：问卷设计、访谈整理与数据分析。');
    const schedule = filled.find((s) => s.id === 'schedule')!;
    expect(schedule.content).toContain('负责人：林同学');
    expect(schedule.content).not.toContain('【待补充】');
    expect(schedule.status).toBe('draft');
  });

  it('保存章节更新状态，且不影响其它章节', () => {
    const saved = saveSection(initialSections, 'method');
    expect(saved.find((s) => s.id === 'method')!.status).toBe('saved');
    expect(saved.find((s) => s.id === 'innovation')!.status).toBe('draft');
    expect(saved.length).toBe(initialSections.length);
  });
});
