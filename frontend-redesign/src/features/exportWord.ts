import { Document, HeadingLevel, Packer, Paragraph, TextRun } from 'docx';
import type { DraftSection, Project } from '../data';

export async function downloadWord(project: Project, sections: DraftSection[]) {
  const document = new Document({
    creator: 'Stardust Agent 原型',
    title: project.title,
    description: '前端原型生成的演示文稿，尚未进行服务端事实核对或学校模板回填。',
    sections: [{
      children: [
        new Paragraph({ text: '大学生创新训练项目申报书', heading: HeadingLevel.TITLE, spacing: { after: 360 } }),
        new Paragraph({ text: project.title, heading: HeadingLevel.HEADING_1 }),
        new Paragraph({ children: [new TextRun({ text: `${project.school} · ${project.category}`, color: '5e6471', size: 22 })], spacing: { after: 400 } }),
        new Paragraph({ children: [new TextRun({ text: '原型演示文稿：请核对当年学校通知及所有事实后使用。', color: '936527', size: 20 })], spacing: { after: 400 } }),
        ...sections.flatMap((section) => [
          new Paragraph({ text: `${section.number} ${section.title}`, heading: HeadingLevel.HEADING_2, spacing: { before: 360, after: 180 } }),
          ...section.content.split('\n\n').map((text) => new Paragraph({
            children: [new TextRun({ text, size: 24 })],
            spacing: { line: 360, after: 180 },
          })),
        ]),
      ],
    }],
  });
  const blob = await Packer.toBlob(document);
  const url = URL.createObjectURL(blob);
  const anchor = documentDownloadAnchor(url, `${project.title}_原型演示.docx`);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function documentDownloadAnchor(url: string, filename: string) {
  const anchor = window.document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  return anchor;
}
