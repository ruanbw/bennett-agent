import { describe, expect, it } from 'vitest';

import {
  ATTACHMENT_ACCEPT,
  ATTACHMENT_MAX_BYTES,
  ATTACHMENT_MAX_TEXT_BYTES,
  attachmentUrl,
  inspectAttachment,
  shrinkImageForUpload,
  storedAttachmentsFromRuntime,
  toChatAttachmentRefs,
  toRuntimeAttachments,
} from './attachments';

const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 0]);

function file(name: string, bytes: Uint8Array | string, type = ''): File {
  // TS 5.7 把 Uint8Array 的底层 buffer 视作 ArrayBufferLike（可能共享）；File 只收
  // ArrayBuffer，切一份自己的副本最直接。
  const data =
    typeof bytes === 'string'
      ? bytes
      : (bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer);
  return new File([data], name, { type });
}

describe('inspectAttachment', () => {
  it('按魔数确认图片，而不是只信扩展名与 MIME', async () => {
    const inspected = await inspectAttachment(file('照片.png', PNG, 'image/png'));
    expect(inspected).toMatchObject({ kind: 'image', contentType: 'image/png' });
  });

  it('改名成 .png 的二进制文件当场拒绝', async () => {
    await expect(inspectAttachment(file('照片.png', new Uint8Array([0x4d, 0x5a]), 'image/png'))).rejects.toThrow(
      '扩展名和内容不一致'
    );
  });

  it('文本文件接受常见后缀', async () => {
    const inspected = await inspectAttachment(file('日志.log', '第一行\n', 'text/plain'));
    expect(inspected).toMatchObject({ kind: 'text', contentType: 'text/plain' });
  });

  it('代码与配置文本接受新扩展名，且 accept 列表同步包含它们', async () => {
    for (const name of ['main.py', 'app.ts', 'query.sql', 'run.sh', 'config.toml']) {
      const inspected = await inspectAttachment(file(name, '第一行\n', 'text/plain'));
      expect(inspected).toMatchObject({ kind: 'text', contentType: 'text/plain' });
      expect(ATTACHMENT_ACCEPT).toContain(`.${name.split('.').pop()}`);
    }
  });

  it('代码扩展名带 NUL 仍按二进制拒绝', async () => {
    await expect(
      inspectAttachment(file('main.py', new Uint8Array([0x61, 0x00, 0x62]), 'text/plain'))
    ).rejects.toThrow('二进制');
  });

  it('带 NUL 的文本按二进制拒绝', async () => {
    await expect(
      inspectAttachment(file('假的.txt', new Uint8Array([0x61, 0x00, 0x62]), 'text/plain'))
    ).rejects.toThrow('二进制');
  });

  it('文本超过上限时给出 KB 数', async () => {
    const oversized = new Uint8Array(ATTACHMENT_MAX_TEXT_BYTES + 1);
    await expect(inspectAttachment(file('大.txt', oversized, 'text/plain'))).rejects.toThrow('KB 上限');
  });

  it('图片超过上限时给出 MB 数', async () => {
    const oversized = new Uint8Array(ATTACHMENT_MAX_BYTES + 1);
    oversized.set(PNG);
    await expect(inspectAttachment(file('大.png', oversized, 'image/png'))).rejects.toThrow('MB 上限');
  });

  it('不支持的类型列出可选项，而不是只说失败', async () => {
    await expect(inspectAttachment(file('报告.pdf', '%PDF-1.7', 'application/pdf'))).rejects.toThrow(
      '不支持这种文件类型'
    );
  });

  it('SVG 不在图片白名单里（可执行脚本，不当图片也不当文本）', async () => {
    await expect(inspectAttachment(file('logo.svg', '<svg/>', 'image/svg+xml'))).rejects.toThrow(
      '不支持这种文件类型'
    );
  });
});

describe('附件 URL 与数据形状', () => {
  it('URL 指向服务端端点并对 id 编码', () => {
    expect(attachmentUrl('abc-123')).toBe('/api/attachments/abc-123');
  });

  it('从 assistant-ui 发送消息提取可落库的元数据', () => {
    expect(
      storedAttachmentsFromRuntime([
        { id: 'a1', name: '图.png', contentType: 'image/png', type: 'image' },
        { id: 'a2', name: '日志.log', contentType: 'text/plain', type: 'document' },
        { id: 'a3' },
      ])
    ).toEqual([
      { id: 'a1', name: '图.png', contentType: 'image/png', kind: 'image', size: 0 },
      { id: 'a2', name: '日志.log', contentType: 'text/plain', kind: 'text', size: 0 },
      { id: 'a3', name: '附件', contentType: '', kind: 'text', size: 0 },
    ]);
  });

  it('请求里只带 id：文件名与类型以服务端记录为准', () => {
    expect(toChatAttachmentRefs([{ id: 'a1', name: 'x', contentType: '', kind: 'image', size: 1 }])).toEqual([
      { id: 'a1' },
    ]);
    expect(toChatAttachmentRefs(undefined)).toEqual([]);
  });

  it('历史消息的附件重建为可渲染的运行时分片', () => {
    const [image, text] = toRuntimeAttachments([
      { id: 'a1', name: '图.png', contentType: 'image/png', kind: 'image', size: 10 },
      { id: 'a2', name: '日志.log', contentType: 'text/plain', kind: 'text', size: 10 },
    ]);

    expect(image.type).toBe('image');
    expect(image.content[0]).toMatchObject({ type: 'image', image: '/api/attachments/a1' });
    expect(text.type).toBe('document');
    expect(text.content[0]).toMatchObject({
      type: 'file',
      filename: '日志.log',
      data: '/api/attachments/a2',
      sourceType: 'url',
    });
  });
});

describe('shrinkImageForUpload', () => {
  it('没有 canvas 的环境（如 node 测试）原样返回，绝不因为缩图失败挡住发送', async () => {
    const image = file('照片.png', PNG, 'image/png');
    await expect(shrinkImageForUpload(image)).resolves.toBe(image);
  });

  it('非图片文件不处理', async () => {
    const text = file('日志.log', '内容', 'text/plain');
    await expect(shrinkImageForUpload(text)).resolves.toBe(text);
  });
});
